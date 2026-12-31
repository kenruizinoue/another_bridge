# Changelog

All notable changes to this project are documented here. The format is
based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the
project adheres to [Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added

- `terminal.shells`: the commands a Mac tab left running after its turn (ticket
  58). The session looked idle on the phone during a long install. They don't
  hold messages.
- Talk mode in Synced: the first sentence of a spoken part goes to the phone
  while Claude still writes the rest (ticket 55), so the voice starts sooner.
- A phone message gets its Enter in the same script as its text, and the
  spoken part starts with a shorter sentence (ticket 56).
- The spoken lines come from Claude Code's MessageDisplay hook as soon as they
  are finished (ticket 57), not from the screen, which is up to a second old in
  a background tab. Install it with `python3 scripts/install_talk_hook.py`.
  Without it the screen is read as before. A tab is also found faster.
- In talk mode Claude says a line before its first tool, always (ticket 53).
  Before, only when it expected more than 15 s of work, and it guessed wrong.
- One timeline of what the phone and the bridge did (ticket 52): `POST /trace`
  takes the app's events, the bridge adds its own, and
  `scripts/trace_view.py` prints them, or each spoken message with where its
  time went. Kept 7 days on the Mac, never keys or request bodies. App 1.35.0.
- `GET /sessions/live` answers as soon as a Mac tab starts or stops working,
  or after 25 s (ticket 50). The app's home list keeps one open, so it is
  right without asking again and again. App 1.33.0.
- `/messages` has a tool line where the conversation was compacted, with the
  time and the tokens before and after (ticket 48). Older turns move up by
  one per line, so the app reads its saved chats again. App 1.31.1.
- `/resume/status` says when the Mac tab is compacting the chat, and for how
  long (`terminal.compacting`, ticket 47). App 1.31.0.
- In talk mode Claude says what it is about to do, and how it goes, while it
  works (ticket 46): a "SPEECH UPDATE:" paragraph is spoken at once and the
  phone goes on waiting for the answer. App 1.30.0 for Phone mode; Synced
  needs no new app.
- `GET /sessions/{id}/talk` (ticket 44) gives the spoken part of an answer
  as soon as it is on the Mac tab's screen, seconds before the message is
  complete (`services/talk_watch.py`). Each event says how many of Ken's
  voice messages it answers, so messages added while Claude works are never
  answered twice or left out. `/resume/queue` returns `talk` for a voice
  message. App 1.23.0.
- `/sessions/{id}/stop` returns once the Mac tab has really stopped, and
  what Claude had half said is not sent to talk mode (ticket 45). App 1.24.0.
- Talk mode works in Synced (ticket 43): a voice message typed into the Mac
  tab ends with a microphone, and the tab's hook then asks Claude for the
  short spoken answer. The note lives in `services/spoken_reply_note.txt`,
  shared with phone turns. App 1.22.0.

### Fixed

- A permission question with a countdown ("will automatically block this
  request in 1:59") got a new id every second (ticket 54): taps on Yes were
  refused, the app said it again and again, and Automatic mode never answered.
- Unsent text in the Mac tab no longer holds a message from the phone
  (ticket 51). It is set aside with Claude Code's stash key and comes back
  after the message. Every message to a tab with a gray hint is also 1 to 2 s
  faster, since the hint need not be told from a draft. It still waits while
  Ken types there.
- The phone stops saying "working in the Mac terminal" as soon as a /compact,
  another slash command or an Esc ends in the Mac tab (ticket 49). It used to
  wait 20 s, because Claude Code writes no end-of-turn line for those.
- Claude ignored what the bridge tells it about a phone turn in every chat
  that already existed: Claude Code records a chat's system prompt once and
  resumes with that record, whatever `--append-system-prompt` says. So talk
  mode got no spoken answer there, and long jobs, servers and connectors had
  no rules. The notes now travel in the message (`services/phone_note.py`)
  and are taken out wherever it is read back. Slash commands get none.
- Talk mode's note asks for what a person would say in a call, and allows a
  formula or code in plain words only when Ken asks to hear it.

### Added

- Automatic mode (ticket 42), off for every chat and off again after a
  restart. `POST /sessions/{id}/auto` turns it on: questions in the
  session's Mac tab are answered after 4 seconds (`services/auto_answer.py`).
  Permissions get a one-time Yes, Claude's questions the recommended choice
  or "you decide". Commands that could wipe files or a disk get a No, and
  Claude is told to find a safer way. Money and sign-in stay with Ken.
  `/resume/status` carries `auto` with the last 20 answers. App 1.19.0.
- The phone can answer what a Mac tab asks (ticket 41). `/resume/status`
  carries `question` (its text and choices, read from the tab's screen) and
  `POST /sessions/{id}/answer` picks one: it moves to the choice, checks on
  the screen that it got there, then presses Enter. It answers 409 and
  presses nothing when the question changed since the phone showed it. App
  1.18.0.
- Synced mode (ticket 40): `synced: true` on `/sessions/{id}/resume/queue`
  types the message into the session's own iTerm2 tab instead of running a
  phone turn. It waits while Claude works or asks something there, never
  types over unsent text, opens a tab when there is none, and reloads the
  chat in the tab first when phone turns were added outside it. A message
  leaves the queue only once it shows up in the transcript.
  `POST /sessions/{id}/resume/queue/mode` moves waiting messages between
  the two modes. `/resume/status` carries `synced`, new `held` reasons and
  `terminal.waiting`. App 1.17.0.
- `connectors: false` starts a phone turn without connectors (MCP servers),
  whose tool lists cost tokens on every message. The app sends it unless
  the chat's Connectors switch is on. Ticket 40.
- The phone sees and picks the model (ticket 39). `GET /sessions/models`
  lists `ANOTHER_BRIDGE_PHONE_MODELS`, `POST /sessions/{id}/model` sets it
  for the next phone turns, `/resume/status` carries `model` (`current`,
  `next`), and `/sessions/new/stream` takes `model`. A pick ends once a
  reply has used it, so a later switch in a Mac tab is followed again.
  Lines Claude Code writes itself (`<synthetic>`, after an API error) no
  longer count as the session's model. App 1.15.0.
  New phone sessions start on Opus 5.6 (was 5.5).
- Talk mode on the phone (ticket 38): `spoken: true` on
  `/sessions/{id}/resume/stream` and `/resume/queue` adds
  `SPOKEN_REPLY_NOTE` to the turn's system prompt, so Claude opens its
  final answer with a short "SPEECH:" paragraph written to be heard (no
  code, formulas, paths or tables). The turn still streams, and Ken's
  message no longer carries the app's old "[voice mode: ...]" note. Queued
  talk-mode messages keep the flag. App 1.15.0.
- The README opens with a diagram of the security layers
  (`docs/images/security_layers.png`): the eight checks a request passes
  on its way to Claude Code, and what they don't cover yet.
- The phone reaches the bridge over Tailscale: `tailscale serve` publishes
  it on the tailnet only, and ngrok is off. With
  `ANOTHER_BRIDGE_TAILSCALE_LOGIN` set, a proxied request must carry the
  matching `Tailscale-User-Login` header serve adds, else 401
  `not_tailnet` (counted toward the lockout). Requests made on the Mac
  straight to 127.0.0.1 are not affected. another_bridge_mobile 1.14.0
  uses the tailnet address. Ticket 31.

- Lighter file lists: `GET /files/thumb` serves a small JPEG of an image
  (made once with `sips`, kept in `~/.another_coder/thumbs`), folders list
  `preview_modified`, and `v` on raw and thumb URLs makes the response
  cacheable for good. JSON replies of 1 KB or more are gzipped; files and
  the live stream are not. `GET /sessions/{id}/messages?with_status=true`
  carries the resume status, so a catch-up check is one request.
  another_bridge_mobile 1.14.0 uses all three. Ticket 36.

- Sessions started from the phone show in Claude Code's /resume. When a
  phone turn ends and nothing else holds the session, the bridge marks its
  first turn as a terminal one (one value, changed in place). Ticket 33.

- `scripts/bridge_service.py` runs the server and ngrok as launchd
  services that start at login and restart when they stop (`on`, `off`,
  `restart`, `status`, for both or one). The server starts through the
  login shell so phone turns keep the terminal's PATH. It refuses while
  a phone turn runs unless `--force`. `ANOTHER_BRIDGE_NGROK_URL` in
  `.env` holds the tunnel's URL. Ticket 32.

- `POST /sessions/{id}/stop` with `{"confirm": "<id>", "commands"}`
  stops what a session is doing wherever it runs: a phone turn is
  interrupted (the queue pauses); a Mac tab that is working gets Esc in
  its iTerm2 tab, found by the process's terminal device (an idle tab
  gets nothing, so a half-typed message there is safe); `commands` also
  ends every Bash command its Claude runs. `turn` is `phone`, `mac_tab`,
  `none` or `unsupported` (a working window outside iTerm2). Ticket 30.

- `GET /processes` lists every live Claude Code process (Mac tabs and
  phone turns, from Claude's `sessions/<pid>.json` records) with the Bash
  commands running under it: command (taken out of the Bash tool's zsh
  wrapper, keys and passwords redacted), running time, CPU and process
  count. `POST /processes/{pid}/stop` with `{"confirm": pid}` ends one of
  those commands' process groups (SIGTERM, then SIGKILL after 3 s); any
  other pid is 404. Ticket 29.

- `DELETE /sessions/{id}` with `{"confirm": "<id>"}` deletes a session
  from the phone. Its transcript, folder and phone attachments move to
  `ANOTHER_BRIDGE_TRASH_DIR/<time>_<id>/` (default
  `~/.another_coder/trash/sessions`) with an `origin.txt`, so moving them
  back undoes it. 422 when `confirm` isn't the id, 409 while a phone turn
  runs or messages wait, or while a Mac tab holds it. Ticket 28.

- Talk to a running phone turn (ticket 26). Every streamed phone turn
  runs with an open stream-json stdin and `--replay-user-messages`.
  `POST /sessions/{id}/resume/inject` writes a message into the running
  turn; claude reads it at its next step (tested 2026-11-05) and the live
  stream sends `steer` events (`sent`, then `read`). 409 when no running
  turn can take it. The `result` closes stdin, so claude exits as before.
- `POST /sessions/{id}/resume/stop` interrupts the running turn (a
  `control_request` interrupt) and pauses the queue when messages wait;
  `POST /sessions/{id}/resume/queue/run` resumes it.
- Queued messages have ids. `DELETE /sessions/{id}/resume/queue/{item}`
  (kept 10 minutes for `POST .../{item}/restore`, the phone's Undo),
  `PATCH .../{item}` edits the text and keeps the files,
  `POST .../{item}/send-now` sends it into the running turn when it can,
  else first in line past any hold, and `POST .../queue/send-all-now`.
- `/resume/status` carries `queue_items`, `can_inject`, `steers` and
  `paused`; `held` can be `"paused"`.

- `POST /sessions/new/stream` starts a new session from the phone. The
  bridge picks its id, sends it in a first `session` event once the
  transcript exists, then streams the turn like `/resume/stream`. An
  optional `name` goes to `claude --name`. It runs in
  `ANOTHER_BRIDGE_NEW_SESSION_CWD` (home by default). Ticket 25.
- `POST /sessions/{id}/open-on-mac` opens the session in a new iTerm2 tab
  (Terminal when iTerm2 isn't installed, `ANOTHER_BRIDGE_TERMINAL_APP`)
  running `claude --dangerously-skip-permissions --resume <id>` in its
  folder (`ANOTHER_BRIDGE_OPEN_SKIP_PERMISSIONS=false` drops the flag).
  While a phone turn writes the session it waits and opens when the turn
  ends; `/resume/status` shows `opening_on_mac`. A session already open
  in a tab answers `already_open`, including a tab still at Claude Code's
  "trust this folder" question, which it asks in the home folder every
  time. Ticket 25.
- Every phone turn gets `--append-system-prompt` telling it to run long
  work in the foreground: a headless `claude -p` stops its background
  agents about 10 minutes after its reply, which stalled a reel on
  2026-11-04. Ticket 24.

- A phone message to a session that is working in a terminal tab waits in
  the queue instead of starting a second copy of the session. "Working"
  means the tab is busy, or its own lines or its agents changed in the
  last 120 s (`ANOTHER_BRIDGE_TERMINAL_ACTIVE_SECONDS`). `/resume/stream`
  answers with a `queued` event and `done`; `/resume` answers 409.
- A terminal tab whose turn ended counts as working for only 20 s after
  its own last line (`ANOTHER_BRIDGE_TERMINAL_LINE_SECONDS`); its agents
  keep the 120 s window. With 120 s for both, every chat Ken had just
  touched in a terminal (a /compact, a /sync-mobile) queued phone messages
  for 2 minutes, so the queue seemed to follow him between chats.
- At most 3 phone turns run at once across sessions
  (`ANOTHER_BRIDGE_MAX_RUNNING_TURNS`); more wait in the queue, and
  `/resume/status` names the sessions holding the slots in `held_by`.
  The first default of 2 held a quick message behind a half-hour reel
  build and an audit in two other sessions.
- "Send anyway": `"force": true` on a send, or
  `POST /sessions/{id}/resume/queue/release` for what is already queued.
- `terminal` on `/sessions` cards and `/resume/status`, and `held` on
  `/resume/status`.
- `scripts/terminal_catch_up.py`, a Claude Code `UserPromptSubmit` hook
  that catches a terminal tab up on phone turns it hasn't seen, like
  /sync-mobile, once per turn.

- `GET /sessions/{id}/resume/attach`: a phone that left the chat (or was
  frozen by iOS) watches the rest of a running turn stream in live. Every
  resume path now publishes its `text` and `tool` events to an in-memory
  live run, whether or not a phone is connected. Matching client change
  in another_bridge_mobile 1.5.0.

- Read-only Files for the phone: `GET /files/roots`, `GET /files/list`,
  `GET /files/raw` (Range requests, so videos stream) and
  `GET /files/locate`. Only the folders named in
  `ANOTHER_BRIDGE_FILE_ROOTS` are reachable, by root name and relative
  path. Hidden and key files are never listed or served. Matching client
  change in another_bridge_mobile 1.4.0.
- `GuardMiddleware` checks the key before any request body is read and
  caps bodies at 40 MB on the resume routes and 64 KB elsewhere (413).
  Ten failed key checks in a minute from one address get 429.
- A separate phone key, `ANOTHER_BRIDGE_PHONE_KEY`. The phone routes no
  longer accept `ANOTHER_CODER_API_KEY`, which now opens only the
  AnotherAgent routes. `/auth/verify` takes either key.

### Fixed

- "Working in the Mac terminal" clears as soon as the tab's reply ends. It
  stayed up to 20 more seconds, and held phone messages that long, because
  Claude Code's end-of-turn line was ignored. App 1.17.1.
- A finished helper agent in the tab counted as working for 2 more minutes;
  now it stops at its final answer. One that is silent during a long command
  counts for up to 30 minutes while the tab waits for it (was 2 minutes, so
  a phone message could start a second copy meanwhile).
- A long job started from the phone (a reel's 2-hour voicing, a render)
  now runs to the end. Phone turns wait up to 8 hours for background work
  (was 3), the phone note asks for long jobs as tracked background
  commands with an 8-hour timeout instead of detached ones, and a job
  running beside a server (a render beside vite) keeps the turn. Ticket 37.

- Chats open and update fast however big the transcript is. The bridge
  reads only the lines added since the last request instead of the whole
  file (4.6 s per poll on the 2.6 GB Gaming session, now about 1 ms), cuts
  base64 screenshots out before decoding, takes the model from the same
  reading (4.3 s per send before), skips subagent files, keeps turn lists
  for the 20 latest chats, and reads every card and the 5 newest chats at
  startup. `GET /sessions/{id}/messages?after=<index>` returns only newer
  turns and echoes `after` (422 with `before`); another_bridge_mobile
  1.13.0 uses it. Ticket 35.

- Long background work asked for from the phone (a reel builder agent, a
  background render) is no longer cut 10 minutes after the reply. Phone
  turns run with `CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS` set from
  `ANOTHER_BRIDGE_BACKGROUND_WAIT_SECONDS` (default 3 hours), the bridge
  tracks claude's background agents, and its 2 minute stop for a finished
  turn now ends only a turn kept alive by a server or by nothing. Work
  still running at the limit plus 5 minutes is ended. Blocking voice turns
  get their own note (they end after 5 minutes). Ticket 34.

- `/processes` and `/processes/{pid}/stop` answered 401 to the phone key:
  the guard sent the new path to the AnotherAgent surface. `processes` is
  now a phone segment, with surface tests (2026-11-07).

- Tests can't write to the real attachments folder or trash any more
  (one wrote seven files to `~/.another_coder/attachments` on
  2026-11-05), and the comment on the real-claude guard records the five
  Opus sessions the new-session tests started before it existed.

- A phone turn whose reply is done but whose process stays alive with no
  output for `ANOTHER_BRIDGE_LINGER_SECONDS` (120 s) is ended, and Stop
  ends such a process too. On 2026-11-05 a Kodama turn replied at 18:06
  and left `shopify theme dev` running in the background; the process
  never exited, so the session and its 2 queued messages waited 40
  minutes. The phone note now also says not to leave servers running.
  Ticket 27.

- Session cards show the time of the last real message, and the list
  sorts by it. The file's mtime said "41 min ago" on a session idle for
  two days, because open Claude Code tabs touch their transcripts with no
  new turn. Ticket 22.
- Session cards show the newest name: a `custom-title` from
  `claude --name` or `/rename` first, else the latest `ai-title`.
  Ticket 23.

### Changed

- The ngrok service reads its authtoken from the macOS Keychain
  (`another-bridge-ngrok-authtoken`) and runs with its own token-free
  config, `~/.another_coder/ngrok_service.yml`. No file holds the token.
- The fallback model for phone turns (`ANOTHER_CODER_RESUME_MODEL`) is now
  `claude-opus-5-5` instead of `claude-opus-4-8`. It applies only to
  sessions with no model recorded; others keep their last model.
- Queued text turns (`/resume/queue`) stream like a live send, so a phone
  can attach to them. They are no longer cut off after 300 s.
- The server refuses to start when a key is shorter than 32 characters,
  when both keys are the same, or when a file root is invalid.
- A key header with non-ASCII characters gets 401 instead of 500.
- `/docs`, `/redoc`, `/openapi.json` and unknown paths now need the
  AnotherAgent key.
- Images on the resume routes are capped at about 10 MB each (422).

## [0.3.0] - 2026-07-29

### Added

- Voice turns: `voice: true` on the resume endpoints (`/resume`,
  `/resume/stream`, `/resume/queue`) switches the run to
  `--output-format json --json-schema` with a `{reply, speech}` schema,
  so every conversation-mode turn is guaranteed to carry a short,
  code-free spoken summary. The stream variant runs blocking on a worker
  thread with SSE keepalives, then emits the full reply as one text
  chunk, a new `speech` event, and `done`. The transcript view unwraps
  the structured turn so clients render the reply, not JSON.
- `POST /tts` proxies a local OpenAI-compatible speech endpoint (Kokoro
  by default) for the mobile client's high-quality voice option. 503
  when unconfigured or unreachable, 502 on upstream errors, 2000-char
  cap. Configurable via `ANOTHER_CODER_TTS_URL`,
  `ANOTHER_CODER_TTS_VOICE`, and `ANOTHER_CODER_TTS_TIMEOUT_SECONDS`.

### Changed

- Every mobile-driven resume disallows the Mac's VoiceMode MCP tools, so
  a phone conversation can never speak or listen on the Mac.

## [0.2.0] - 2026-07-02

### Added

- File attachments on the resume endpoints (`/resume`, `/resume/stream`,
  `/resume/queue`): a `files` list of base64 payloads (PDF, txt, md, csv,
  json, code files, and other readable text formats). Files are saved
  under `~/.another_coder/attachments/<session_id>/` and the message
  gains a footer pointing Claude at the saved paths so it reads them
  with its own Read tool. Max 5 files, 20MB each, extension allowlist,
  filenames sanitized against path traversal.
- `ANOTHER_CODER_ATTACHMENTS_DIR` setting to relocate the attachments
  root.
- Queue previews distinguish images from files ("2 image(s), 1 file(s)").

## [0.1.0] - 2026-05-01

### Added

- Initial release: chat/stream bridge, planning + implementation
  webhooks, read-only session browsing API, mobile resume with SSE
  streaming, image attachments, server-side send queue, reconnection
  status endpoint.
