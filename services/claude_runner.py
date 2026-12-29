"""Claude CLI subprocess lifecycle abstraction.

Provides two seams used by every router that spawns `claude`:

  - run_blocking: capture-all-output + timeout + cancel-aware. Used by
    instruct_planning and instruct_implementation, which need the full
    text response back as one string.

  - streaming_subprocess: context manager that spawns claude with
    line-buffered stdout, attaches the proc to JobManager so cancel can
    SIGTERM, yields the live Popen, and detaches on exit. Used by
    /chat/stream, which iterates stdout JSONL line by line.

Both seams attach + detach via JobManager so /jobs/<id>/cancel routes
to the right subprocess group regardless of which path spawned it.
Both also set start_new_session=True so killpg reaches descendants
(git, file tools, mcp servers) that Claude Code spawns.

Tests patch this module's `run_blocking` / `streaming_subprocess` rather
than poking subprocess directly — keeps callers' subprocess use opaque.
"""

from __future__ import annotations

import subprocess
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Iterator

from jobs import job_manager


def probe_claude_binary(timeout_seconds: float = 5.0) -> tuple[bool, str]:
    """Run ``<CLAUDE_BIN_PATH> --version`` so the operator finds out at
    boot — not at first chat — that the CLI is missing or broken.

    Three failure modes the operator will hit on a fresh install:

      * ``FileNotFoundError`` — `claude` not on PATH and CLAUDE_BIN_PATH
        unset (or pointing at a stale path after an NVM upgrade).
      * Non-zero exit — claude installed but auth expired / corrupted.
      * Timeout — claude hung on a network call (rare but possible
        during the auth refresh path).

    Returns ``(ok, message)``: ``message`` is the version string on
    success or a short diagnostic on failure. Caller is expected to
    log + continue (the bridge stays useful for /health and
    /auth/verify even when claude isn't invocable, so we never crash
    the boot).
    """
    from config import CLAUDE_BIN_PATH

    try:
        result = subprocess.run(
            [CLAUDE_BIN_PATH, "--version"],
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
        )
    except FileNotFoundError:
        return False, (
            f"`{CLAUDE_BIN_PATH}` not found on PATH. Set CLAUDE_BIN_PATH "
            f"in .env to the absolute path that `which claude` returns "
            f"(common for NVM / nodenv / asdf users)."
        )
    except subprocess.TimeoutExpired:
        return False, f"`{CLAUDE_BIN_PATH} --version` timed out after {timeout_seconds}s"
    except OSError as err:
        return False, f"`{CLAUDE_BIN_PATH} --version` failed to spawn: {err}"

    if result.returncode != 0:
        # Surface stderr where it exists; fall back to stdout because
        # some `claude` versions print version info to stdout even on
        # failure (auth-prompt scenario).
        detail = (result.stderr or result.stdout or "").strip()
        return False, (
            f"`{CLAUDE_BIN_PATH} --version` exited with code {result.returncode}: "
            f"{detail or '<no output>'}"
        )
    return True, (result.stdout or "").strip() or "<version unknown>"


@dataclass
class ClaudeResult:
    """Outcome of a blocking claude run. Discriminated by which fields
    are populated:
      - spawn_error set: claude binary missing / OSError on Popen
      - timed_out True: communicate hit the timeout (process killed)
      - cancelled True: external cancel landed during the run
      - returncode == 0 and none of the above: clean run, stdout is the answer
    """

    returncode: int
    stdout: str
    stderr: str
    timed_out: bool
    cancelled: bool
    duration_seconds: float
    spawn_error: str | None = None


def build_claude_args(
    prompt: str,
    model: str,
    output_format: str = "text",
    extra_flags: list[str] | None = None,
) -> list[str]:
    """Centralized claude CLI arg construction. Always includes
    --dangerously-skip-permissions because every coder caller runs
    headless from a webhook — the user can't approve permission
    prompts from the platform UI.

    The binary path comes from ``config.CLAUDE_BIN_PATH`` (env var
    ``CLAUDE_BIN_PATH``) so NVM / nodenv / asdf users with ``claude``
    living under ``~/.nvm/.../bin`` can pin it without relying on
    uvicorn's inherited PATH. ``config`` is imported lazily inside
    the function so a future test that monkey-patches the env can
    take effect without re-importing this module.
    """
    from config import CLAUDE_BIN_PATH

    args = [
        CLAUDE_BIN_PATH,
        "-p",
        prompt,
        "--model",
        model,
        "--output-format",
        output_format,
        "--dangerously-skip-permissions",
    ]
    if extra_flags:
        args.extend(extra_flags)
    return args


def run_blocking(
    args: list[str],
    cwd: str,
    timeout_seconds: int,
    job_id: str,
) -> ClaudeResult:
    """Spawn claude, attach to job_manager, communicate with timeout,
    return the captured output. Caller dispatches on the result fields:
    spawn_error / timed_out / cancelled / returncode.

    start_new_session=True puts claude in its own process group so
    JobManager.cancel can killpg the whole tree (git, mcp servers, etc).
    """
    started = time.time()
    try:
        proc = subprocess.Popen(
            args,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            cwd=cwd,
            start_new_session=True,
        )
    except FileNotFoundError as err:
        return ClaudeResult(
            returncode=-1,
            stdout="",
            stderr="",
            timed_out=False,
            cancelled=False,
            duration_seconds=round(time.time() - started, 2),
            spawn_error=f"failed to spawn claude: {err}",
        )

    job_manager.attach_process(job_id, proc)
    timed_out = False
    try:
        try:
            stdout, stderr = proc.communicate(timeout=timeout_seconds)
        except subprocess.TimeoutExpired:
            proc.kill()
            stdout, stderr = proc.communicate()
            timed_out = True
    finally:
        job_manager.detach_process(job_id)

    return ClaudeResult(
        returncode=proc.returncode,
        stdout=stdout or "",
        stderr=stderr or "",
        timed_out=timed_out,
        cancelled=job_manager.is_cancelled(job_id),
        duration_seconds=round(time.time() - started, 2),
    )


def run_blocking_stdin(
    args: list[str],
    cwd: str,
    timeout_seconds: int,
    job_id: str,
    stdin_data: str,
) -> ClaudeResult:
    """run_blocking that also feeds ``stdin_data`` (for --input-format
    stream-json image messages in the queue worker)."""
    started = time.time()
    try:
        proc = subprocess.Popen(
            args,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            cwd=cwd,
            start_new_session=True,
        )
    except FileNotFoundError as err:
        return ClaudeResult(
            returncode=-1, stdout="", stderr="", timed_out=False, cancelled=False,
            duration_seconds=round(time.time() - started, 2),
            spawn_error=f"failed to spawn claude: {err}",
        )

    job_manager.attach_process(job_id, proc)
    timed_out = False
    try:
        try:
            stdout, stderr = proc.communicate(input=stdin_data, timeout=timeout_seconds)
        except subprocess.TimeoutExpired:
            proc.kill()
            stdout, stderr = proc.communicate()
            timed_out = True
    finally:
        job_manager.detach_process(job_id)

    return ClaudeResult(
        returncode=proc.returncode,
        stdout=stdout or "",
        stderr=stderr or "",
        timed_out=timed_out,
        cancelled=job_manager.is_cancelled(job_id),
        duration_seconds=round(time.time() - started, 2),
    )


@contextmanager
def streaming_subprocess(
    args: list[str],
    cwd: str,
    job_id: str,
) -> Iterator[subprocess.Popen]:
    """Spawn claude with line-buffered stdout for callers that need to
    iterate output as it arrives (chat_stream's stream-json events).
    Attaches to JobManager + detaches on exit; caller is responsible
    for waiting on the proc and reading stdout/stderr.

    Re-raises FileNotFoundError so the caller can emit a domain-specific
    SSE error event; everything else is the caller's problem.
    """
    proc = subprocess.Popen(
        args,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        # Line buffered so JSONL lines flush as Claude emits them
        # instead of pooling into a 4KB block. Without this, the
        # browser sees no SSE chunks until ~4KB of text accumulates.
        bufsize=1,
        cwd=cwd,
        start_new_session=True,
    )
    job_manager.attach_process(job_id, proc)
    try:
        yield proc
    finally:
        job_manager.detach_process(job_id)


def build_claude_stdin_args(
    model: str,
    output_format: str = "stream-json",
    extra_flags: list[str] | None = None,
) -> list[str]:
    """Args for feeding a message via ``--input-format stream-json`` on
    stdin (used for image content blocks, which can't go on the CLI). No
    positional prompt — the message JSON is written to the process's
    stdin. Mirrors build_claude_args otherwise (skip-permissions, model)."""
    from config import CLAUDE_BIN_PATH

    args = [
        CLAUDE_BIN_PATH,
        "-p",
        "--model",
        model,
        "--input-format",
        "stream-json",
        "--output-format",
        output_format,
        "--dangerously-skip-permissions",
    ]
    if extra_flags:
        args.extend(extra_flags)
    return args


@contextmanager
def streaming_subprocess_stdin(
    args: list[str],
    cwd: str,
    job_id: str,
    stdin_data: str,
) -> Iterator[subprocess.Popen]:
    """Like streaming_subprocess but also writes ``stdin_data`` to the
    process (for --input-format stream-json). The write runs on a thread
    so a large payload (base64 images) can't deadlock against our reading
    of stdout when it exceeds the OS pipe buffer."""
    proc = subprocess.Popen(
        args,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
        cwd=cwd,
        start_new_session=True,
    )
    job_manager.attach_process(job_id, proc)

    def _feed() -> None:
        try:
            proc.stdin.write(stdin_data)
            proc.stdin.close()
        except (BrokenPipeError, ValueError, OSError):
            pass

    threading.Thread(target=_feed, daemon=True).start()
    try:
        yield proc
    finally:
        job_manager.detach_process(job_id)


@contextmanager
def streaming_subprocess_open(
    args: list[str],
    cwd: str,
    job_id: str,
    env: dict[str, str] | None = None,
) -> Iterator[subprocess.Popen]:
    """Like streaming_subprocess_stdin, but writes nothing and leaves stdin
    OPEN: the caller writes stream-json lines itself (the first message,
    then messages sent mid-turn, or an interrupt) through
    ``services.turn_input`` and closes stdin when the turn's ``result``
    arrives, which lets claude exit (ticket 26). ``env`` replaces the
    bridge's environment for claude (None keeps it)."""
    proc = subprocess.Popen(
        args,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
        cwd=cwd,
        env=env,
        start_new_session=True,
    )
    job_manager.attach_process(job_id, proc)
    try:
        yield proc
    finally:
        job_manager.detach_process(job_id)


def descendant_groups(pid: int, ps_output: str | None = None) -> list[int]:
    """Process groups of every descendant of ``pid`` other than its own.
    Claude Code runs a background Bash command in its own group, so ending
    a turn's group alone leaves, say, a `shopify theme dev` it started
    running (2026-11-05). ``ps_output`` is for tests."""
    if ps_output is None:
        try:
            ps_output = subprocess.run(
                ["ps", "-axo", "pid=,ppid=,pgid="], capture_output=True, text=True, timeout=5
            ).stdout
        except (OSError, subprocess.SubprocessError):
            return []
    children: dict[int, list[int]] = {}
    pgid_of: dict[int, int] = {}
    for line in ps_output.splitlines():
        parts = line.split()
        if len(parts) != 3 or not all(p.isdigit() for p in parts):
            continue
        p, pp, g = (int(x) for x in parts)
        children.setdefault(pp, []).append(p)
        pgid_of[p] = g
    own = pgid_of.get(pid, pid)
    groups: list[int] = []
    stack = list(children.get(pid, []))
    while stack:
        p = stack.pop()
        g = pgid_of.get(p)
        if g is not None and g != own and g not in groups:
            groups.append(g)
        stack.extend(children.get(p, []))
    return groups


def groups_listening(groups: list[int], run=None) -> bool:
    """True when a process in ``groups`` listens on a TCP port: a server
    (``shopify theme dev``, a preview), as opposed to a job that ends by
    itself (a render, a build). When lsof can't answer this says True, so
    the caller falls back to ending what was left (ticket 34). ``run`` is
    for tests."""
    if not groups:
        return False
    run = run or subprocess.run
    try:
        r = run(
            ["lsof", "-nP", "-a", "-g", ",".join(str(g) for g in groups), "-iTCP", "-sTCP:LISTEN", "-t"],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return True
    if r.returncode not in (0, 1):  # 1 = nothing matched
        return True
    return bool(r.stdout.split())


def only_servers(groups: list[int]) -> bool:
    """True when every group in ``groups`` is a server. A render beside
    its vite server is still a job that ends by itself, so the turn waits
    for it; once only the server is left, the turn can end (ticket 37)."""
    if not groups:
        return False
    return all(groups_listening([g]) for g in groups)


def end_groups(groups: list[int]) -> None:
    """SIGTERM each process group; missing ones are skipped."""
    import os
    import signal

    for g in groups:
        try:
            os.killpg(g, signal.SIGTERM)
        except (ProcessLookupError, PermissionError, OSError):
            pass
