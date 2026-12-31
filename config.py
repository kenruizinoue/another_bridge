"""Typed configuration loaded from .env via pydantic-settings.

Replaces the ad-hoc ``os.environ.get`` calls that used to live here.
Two benefits:

  1. Types are enforced at startup. ``ANOTHER_CODER_JOB_TTL_SECONDS=
     "not-a-number"`` now fails the boot loudly instead of silently
     falling back to a string and crashing the first time the reaper
     tries to subtract it. (Plus a guarded fallback in
     ``services/reaper.build_default_reaper`` keeps malformed env
     values from taking down the runtime — defense in depth.)

  2. Tests can construct ``Settings()`` mid-run after a monkeypatch
     to read fresh values without re-importing the module. This
     unblocks the reaper / session_store env-override tests that
     currently rely on ``os.environ.get`` at function-call time.

Backward-compat: every constant the rest of the codebase imported
from this module (``GITHUB_PAT``, ``CLAUDE_MODEL``, ``WORKSPACE_ROOT``,
etc.) is still exported as a module-level name pointing at
``settings.<field>`` — no router or service needs to change its
imports.
"""

from __future__ import annotations

import os
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Process-level configuration. Reads from environment variables
    and (when present) the ``.env`` file in the project root.

    ``extra="ignore"`` so unrelated entries in .env (or experimental
    vars in dev) don't error the boot. Field names are lowercased
    by convention; pydantic-settings matches them against env vars
    case-insensitively so ``GITHUB_PAT`` populates ``github_pat``.
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # ── GitHub ─────────────────────────────────────────────────────
    github_pat: str = ""
    github_default_repo: str = ""
    # Constant — not env-configurable. Lives here so callers can
    # ``from config import GITHUB_API_BASE`` next to the related
    # GitHub fields rather than in some random services/ module.
    github_api_base: str = "https://api.github.com"

    # ── Claude Code ────────────────────────────────────────────────
    # Model for the platform chat bridge. Set CLAUDE_MODEL in .env for
    # a stronger model (e.g. claude-opus-4-8); unset → cheap default.
    claude_model: str = "claude-haiku-4-5"
    # Empty / unset → falls back to bare "claude" at the consumer
    # (services/claude_runner.py). Stored verbatim here so a misset
    # value (e.g. trailing whitespace) is visible in logs.
    claude_bin_path: str = ""

    # ── Repo locations ─────────────────────────────────────────────
    workspace_root: str = ""
    coding_repo_path: str = ""
    base_branch: str = "dev"

    # ── Bridge auth ────────────────────────────────────────────────
    # Empty value is treated as a misconfiguration by
    # ``auth.verify_api_key`` (returns 503) — refusing to silently
    # allow-all when the operator forgot to set the secret.
    another_coder_api_key: str = ""
    # The phone's own key (another_bridge_mobile). Keys are read from the
    # environment by auth.py; these fields only document them.
    another_bridge_phone_key: str = ""

    # ── Files for the phone ────────────────────────────────────────
    # Read-only folders the phone can browse, as comma separated
    # name=folder pairs, like "outputs=~/agent_outputs". Each folder must
    # exist inside the home folder. Empty turns the Files view off.
    another_bridge_file_roots: str = ""
    another_bridge_rate_limit_files: str = "240/minute"
    # Video players fetch a file in many Range requests, so raw files get
    # a wider limit than listings.
    another_bridge_rate_limit_files_raw: str = "600/minute"

    # ── Terminal copies and the turn cap ───────────────────────────
    # A phone message waits in the queue while the same session is working
    # in a terminal tab: its status is busy, or its lines or its agents
    # changed within this many seconds.
    another_bridge_terminal_active_seconds: int = Field(default=120, ge=10)
    # An idle tab whose last line isn't Claude Code's end-of-turn mark
    # (turn_duration) still counts as working this many
    # seconds after its own last line, to bridge the gap before a finished
    # agent's notice starts its next turn. Its agents use the longer window
    # above. 120 s here made every chat Ken had just touched in a terminal
    # (a /compact, a /sync-mobile) queue phone messages for 2 minutes
    # (October 27, 2026).
    another_bridge_terminal_line_seconds: int = Field(default=20, ge=5)
    # Phone turns running at once across all sessions; more wait in the
    # queue. Several big sessions at once used up the plan's 5-hour limit
    # in about 90 minutes on October 26, 2026. 2 was too few: one reel
    # build holds a slot for half an hour, so a quick message to a third
    # session waited on two unrelated ones (October 27, 2026).
    another_bridge_max_running_turns: int = Field(default=3, ge=1)
    # Claude Code's per-process files (pid, sessionId, status). Empty means
    # <claude-config>/sessions, next to the projects folder.
    another_bridge_claude_sessions_dir: str = ""

    # ── New sessions and Open on Mac (ticket 25) ───────────────────
    # Folder a session started from the phone runs in. Empty means the
    # home folder, where Ken starts his terminal sessions. Must exist.
    another_bridge_new_session_cwd: str = ""
    # Which app "Open on Mac" uses: auto (iTerm2 when installed, else
    # Terminal), iterm or terminal.
    another_bridge_terminal_app: str = "auto"
    # The opened tab runs `claude --dangerously-skip-permissions --resume`,
    # matching how Ken starts his terminal sessions. False drops the flag.
    another_bridge_open_skip_permissions: bool = True
    # How long an "Open on Mac" tap waits for a running phone turn on that
    # session to finish before giving up. A reel build takes about 30 min.
    another_bridge_open_wait_seconds: int = Field(default=3 * 60 * 60, ge=10)
    # A phone turn whose reply is done (its `result` came) but whose claude
    # process stays alive with no new output this long is ended. On
    # 2026-11-05 a Kodama turn replied at 18:06 and left `shopify theme
    # dev` running in the background; the process never exited, so the
    # session and its 2 queued messages waited for 40 minutes (ticket 27).
    another_bridge_linger_seconds: int = Field(default=120, ge=5)
    # How long a phone turn's background work (agents, background commands)
    # may keep running after its last reply. `claude -p` stops background
    # tasks 10 minutes after its last turn by default
    # (CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS, checked in Claude Code 2.1.330);
    # on 2026-11-23 that cut a reel builder agent a phone turn had started.
    # Phone turns get this limit instead, and the bridge ends a turn still
    # alive this long after its last reply (ticket 34). 8 hours since
    # ticket 37 (2026-12-10): a reel's voicing alone can take 2 hours.
    another_bridge_background_wait_seconds: int = Field(default=8 * 60 * 60, ge=60)
    # Where a session deleted from the phone goes (ticket 28): it is moved
    # here, not erased, so a mistake can be undone by moving it back.
    # Empty means ~/.another_coder/trash/sessions.
    another_bridge_trash_dir: str = ""
    # Small copies of shared images for the phone's file list (ticket 36).
    # Empty means ~/.another_coder/thumbs.
    another_bridge_thumbs_dir: str = ""
    # The timeline of phone and bridge events (ticket 52): one file a day,
    # kept this many days. 0 = off. Empty dir = ~/.another_coder/trace.
    another_bridge_trace_days: int = Field(default=7, ge=0)
    another_bridge_trace_dir: str = ""

    # ── Persistence ────────────────────────────────────────────────
    # Empty → resolved to ~/.another_coder/sessions.db at consumer
    # time. Tests override to ``:memory:`` via tests/conftest.py
    # before any import triggers the singleton.
    another_coder_session_db_path: str = ""
    another_coder_job_ttl_seconds: int = Field(default=3600, ge=1)
    another_coder_session_ttl_seconds: int = Field(default=7 * 24 * 60 * 60, ge=1)
    another_coder_reaper_interval_seconds: int = Field(default=600, ge=1)

    # ── Rate limiting ──────────────────────────────────────────────
    # Public ngrok deployments are gated by a single shared
    # X-Coder-Key, so a leaked key would be a full-shell foothold
    # without these caps. Conservative defaults keyed on the
    # X-Coder-Key (or remote IP fallback). Each limit is a slowapi
    # spec like "60/minute" — empty string disables the limit on
    # that surface. Tunable via env so a heavy demo can loosen
    # without code changes.
    another_coder_rate_limit_chat_stream: str = "30/minute"
    another_coder_rate_limit_instruct: str = "10/minute"
    # /jobs/* MUST stay generous — the platform's status-poll
    # cadence is ~5s per active job + the bridge-status proxy
    # mirrors that, so a single mid-flight Claude run can easily
    # generate 12 GETs per minute.
    another_coder_rate_limit_jobs: str = "600/minute"
    another_coder_rate_limit_auth_verify: str = "60/minute"
    # /sessions is a cheap on-disk index read (cached by mtime), so a
    # mobile card list refreshing on pull-to-refresh won't hammer it.
    another_coder_rate_limit_sessions: str = "120/minute"

    # ── Session browsing ───────────────────────────────────────────
    # Max wall-clock for one mobile "continue this session" turn. The
    # resume endpoint runs `claude --resume <id> -p <msg>` blocking, so
    # this bounds how long a single request occupies a worker thread.
    another_coder_resume_timeout_seconds: int = Field(default=300, ge=1)

    # Model for mobile resume/stream ONLY — kept separate from CLAUDE_MODEL
    # (the platform bridge's model) so continuing a session from the phone
    # can use a stronger model without changing the webhook pipeline.
    another_coder_resume_model: str = "claude-opus-5-6"

    # The models the phone's picker offers (ticket 39), comma-separated full
    # ids, in order. Full ids, not aliases, so a pick can be matched with
    # the model the transcript records.
    another_bridge_phone_models: str = (
        "claude-opus-5-6,claude-opus-5-5,claude-fable-5-2,claude-sonnet-5-5,claude-haiku-5-5"
    )

    # OpenAI-compatible speech endpoint the /tts route proxies for the
    # mobile client's high-quality voice option. Defaults to the local
    # Kokoro service VoiceMode installs. Empty string disables /tts (503).
    another_coder_tts_url: str = "http://127.0.0.1:8880/v1/audio/speech"
    another_coder_tts_voice: str = "af_heart"
    another_coder_tts_timeout_seconds: int = Field(default=30, ge=1)

    # Root that Claude Code writes per-conversation JSONL transcripts
    # under (one <encoded-cwd>/ dir per working directory, one
    # <sessionId>.jsonl per conversation). Empty → resolve at import
    # from CLAUDE_CONFIG_DIR (Claude Code's own override) else the
    # ~/.claude default. Exposed so a future test can point it at a
    # fixture tree instead of the real home dir.
    another_coder_claude_projects_dir: str = ""

    # Where mobile-attached files (PDF, CSV, …) are saved so the resumed
    # claude can Read them. Empty → ~/.another_coder/attachments. One
    # subdir per session id. Overridable so tests write to a tmp dir.
    another_coder_attachments_dir: str = ""


# Module-level singleton. Constructed at import; the rest of the
# codebase reads frozen values via the back-compat constants below.
# Tests that need fresh values after a monkeypatch instantiate
# ``Settings()`` directly inside the test body.
settings = Settings()


# ── Backward-compat constants ────────────────────────────────────────
# Existing callers do `from config import CLAUDE_MODEL` etc. Keep
# these working without forcing every router/service to switch to
# `settings.foo`. New code should prefer importing `settings`
# directly so the type annotations follow.
GITHUB_PAT: str = settings.github_pat
GITHUB_DEFAULT_REPO: str = settings.github_default_repo
GITHUB_API_BASE: str = settings.github_api_base

CLAUDE_MODEL: str = settings.claude_model
# Empty / whitespace-only → bare "claude" so PATH resolves the binary.
CLAUDE_BIN_PATH: str = settings.claude_bin_path.strip() or "claude"

WORKSPACE_ROOT: str = settings.workspace_root
CODING_REPO_PATH: str = settings.coding_repo_path
BASE_BRANCH: str = settings.base_branch

ANOTHER_CODER_API_KEY: str = settings.another_coder_api_key


# Session store: when the env var is empty, fall back to the
# user-home default. Computed here (not in the SQLite store itself)
# so the path is visible alongside everything else and a future
# audit just has to grep ``config.py`` for "DEFAULT".
ANOTHER_CODER_SESSION_DB_PATH: str = (
    settings.another_coder_session_db_path
    or str(Path.home() / ".another_coder" / "sessions.db")
)

# Reaper tunables — exposed as constants so the singleton path
# (`build_default_reaper()`) can ``from config import ...``
# without instantiating Settings again. Tests that want to verify
# env-override behavior re-instantiate ``Settings()`` themselves.
ANOTHER_CODER_JOB_TTL_SECONDS: int = settings.another_coder_job_ttl_seconds
ANOTHER_CODER_SESSION_TTL_SECONDS: int = settings.another_coder_session_ttl_seconds
ANOTHER_CODER_REAPER_INTERVAL_SECONDS: int = settings.another_coder_reaper_interval_seconds

# Rate-limit constants — read by services/rate_limiter.py at
# module import. A consumer that wants to tighten / loosen at
# runtime should re-instantiate Settings() rather than mutating
# these (same pattern build_default_reaper uses).
ANOTHER_CODER_RATE_LIMIT_CHAT_STREAM: str = settings.another_coder_rate_limit_chat_stream
ANOTHER_CODER_RATE_LIMIT_INSTRUCT: str = settings.another_coder_rate_limit_instruct
ANOTHER_CODER_RATE_LIMIT_JOBS: str = settings.another_coder_rate_limit_jobs
ANOTHER_CODER_RATE_LIMIT_AUTH_VERIFY: str = settings.another_coder_rate_limit_auth_verify
ANOTHER_CODER_RATE_LIMIT_SESSIONS: str = settings.another_coder_rate_limit_sessions
ANOTHER_BRIDGE_FILE_ROOTS: str = settings.another_bridge_file_roots
ANOTHER_BRIDGE_RATE_LIMIT_FILES: str = settings.another_bridge_rate_limit_files
ANOTHER_BRIDGE_RATE_LIMIT_FILES_RAW: str = settings.another_bridge_rate_limit_files_raw


# Claude Code transcript root. Resolution order mirrors Claude Code's
# own: explicit bridge override → CLAUDE_CONFIG_DIR/projects → the
# ~/.claude/projects default. Computed here so the whole app reads one
# frozen Path and a future audit greps config.py for "projects".
def _resolve_claude_projects_dir() -> Path:
    if settings.another_coder_claude_projects_dir.strip():
        return Path(settings.another_coder_claude_projects_dir).expanduser()
    config_dir = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
    base = Path(config_dir).expanduser() if config_dir else Path.home() / ".claude"
    return base / "projects"


CLAUDE_PROJECTS_DIR: Path = _resolve_claude_projects_dir()

ANOTHER_BRIDGE_TERMINAL_ACTIVE_SECONDS: int = settings.another_bridge_terminal_active_seconds
ANOTHER_BRIDGE_TERMINAL_LINE_SECONDS: int = settings.another_bridge_terminal_line_seconds
ANOTHER_BRIDGE_MAX_RUNNING_TURNS: int = settings.another_bridge_max_running_turns
ANOTHER_BRIDGE_NEW_SESSION_CWD: Path = (
    Path(settings.another_bridge_new_session_cwd).expanduser()
    if settings.another_bridge_new_session_cwd
    else Path.home()
)
ANOTHER_BRIDGE_TERMINAL_APP: str = settings.another_bridge_terminal_app.strip().lower()
ANOTHER_BRIDGE_OPEN_SKIP_PERMISSIONS: bool = settings.another_bridge_open_skip_permissions
ANOTHER_BRIDGE_OPEN_WAIT_SECONDS: int = settings.another_bridge_open_wait_seconds
ANOTHER_BRIDGE_LINGER_SECONDS: int = settings.another_bridge_linger_seconds
ANOTHER_BRIDGE_BACKGROUND_WAIT_SECONDS: int = settings.another_bridge_background_wait_seconds
ANOTHER_BRIDGE_TRASH_DIR: Path = (
    Path(settings.another_bridge_trash_dir).expanduser()
    if settings.another_bridge_trash_dir
    else Path.home() / ".another_coder" / "trash" / "sessions"
)
ANOTHER_BRIDGE_THUMBS_DIR: Path = (
    Path(settings.another_bridge_thumbs_dir).expanduser()
    if settings.another_bridge_thumbs_dir.strip()
    else Path.home() / ".another_coder" / "thumbs"
)
ANOTHER_BRIDGE_TRACE_DAYS: int = settings.another_bridge_trace_days
ANOTHER_BRIDGE_TRACE_DIR: Path = (
    Path(settings.another_bridge_trace_dir).expanduser()
    if settings.another_bridge_trace_dir.strip()
    else Path.home() / ".another_coder" / "trace"
)
ANOTHER_BRIDGE_CLAUDE_SESSIONS_DIR: Path = (
    Path(settings.another_bridge_claude_sessions_dir).expanduser()
    if settings.another_bridge_claude_sessions_dir.strip()
    else CLAUDE_PROJECTS_DIR.parent / "sessions"
)

ANOTHER_CODER_RESUME_TIMEOUT_SECONDS: int = settings.another_coder_resume_timeout_seconds
ANOTHER_CODER_RESUME_MODEL: str = settings.another_coder_resume_model
ANOTHER_BRIDGE_PHONE_MODELS: list[str] = [
    m.strip() for m in settings.another_bridge_phone_models.split(",") if m.strip()
]
ANOTHER_CODER_TTS_URL: str = settings.another_coder_tts_url.strip()
ANOTHER_CODER_TTS_VOICE: str = settings.another_coder_tts_voice
ANOTHER_CODER_TTS_TIMEOUT_SECONDS: int = settings.another_coder_tts_timeout_seconds

# Mobile file attachments land here (one subdir per session id), then
# the resume message references the saved paths for claude to Read.
ANOTHER_CODER_ATTACHMENTS_DIR: Path = (
    Path(settings.another_coder_attachments_dir).expanduser()
    if settings.another_coder_attachments_dir.strip()
    else Path.home() / ".another_coder" / "attachments"
)
