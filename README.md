# decision-pack

A Claude Code plugin. When Claude needs your input, feedback or a decision, it stops asking in chat
text. It builds one page per project, served on your machine by a small local server the plugin runs
(`http://127.0.0.1:47851/p/<project>/`), with one card per decision:

- the question in plain words, and Claude's pick with one line of why;
- a picture per option, with numbered callouts burned in (tap one to point at it);
- 2-3 big answer buttons, "Something else…", "Disagree but go", "Show me more first";
- a note box (dictation, paste an image), and "Point at it" to drop a pin or draw a box on the picture;
- one "Send to Claude" press that wakes the session with every saved answer and its context.

Answers save to disk as you tap, so nothing is lost when a session ends, and they reach the waiting session by
themselves through the plugin monitor. A page belongs to no claude.ai account and no session: it keeps working
after an account switch or a restart. "ok" in chat
takes all of Claude's picks on two-way (easy to undo) cards.

Spec: `SPEC.md`. How Claude runs it: `skills/decision-pack/SKILL.md`.

## Parts
- `skills/decision-pack/SKILL.md` and `references/` — when to run, the act-or-ask gate, card and
  picture rules, the answer round trip, the local server, the rare artifact export, a worked example.
- `assets/pack.html` — the one page template. Light and dark, phone first. `assets/dp-local.js` — the
  runtime the local server injects, so the page reads cards and saves answers through it.
- `lib/dpd.py` — the daemon: serves every pack, takes the page's answers, queues them for a session.
  `lib/store.py` — the storage both sides share (atomic writes, locks, versions, events, queue).
  `lib/daemon_ctl.py` — `ensure`, the monitor and the internal calls. `lib/migrate.py` — `migrate`.
- `bin/decision-pack` → `lib/dp.py` — `init, check, backfill-log, add, shoot, mark, pair, crop, shrink, trim, viewed,
  lint, vet, sweep, publish, url, open, sync, ingest, record, mirrored, outcome, due, status, sync-plan, tw-link,
  local, register, poll, sent, hook, ensure, serve, monitor, ctl, migrate, export-artifact` (and
  `render`, `seed` for an export). Stdlib plus Pillow; `shoot` needs Playwright with Chromium.
- `lib/schema.py` — pack.json checks. `lib/jargon.json` — words the card face may not use, each with its plain word
  (add your own in `~/.config/decision-pack/jargon.txt` or a pack's `glossary_banned`). `lib/vendor/` — pinned copies of the screenshot and
  annotation helpers (`shoot.py`, `annotate.py`, `_page.py`).
- `hooks/hooks.json` — a SessionStart hook (starts the daemon, names packs to read back, runs `sweep`) and a Stop
  hook (flags a chat question with no pack link). `monitors/monitors.json` — the monitor that wakes the
  session when answers land. `hooks/register.ts` — a status line ("3 open · next due 5:00 PM EST · 1 not
  closed", UI only), `/decision-pack [status | open <project> | poll | sync <project> | due | local <project>]`,
  and the fallback channel when no monitor runs.
- Tests: `python3 -m pytest -q lib/` (unit, daemon, migrate and headless page tests).

## Requirements
- Python 3 (stdlib) for the CLI and the daemon. Pillow for `mark`, `pair`, `crop` and `shrink`;
  Playwright with Chromium for `shoot` and the page tests. Every entry point runs `python3 -I`, which
  ignores user site-packages and `PYTHONPATH`, so install Pillow and Playwright into the interpreter's
  own site-packages (`python3 -m pip install pillow playwright`, not `--user`).
- Claude Code with plugin monitors, so answers wake the session. On a build without them, the hooks
  module (`hooks/register.ts`) delivers them; without either, `decision-pack sync <project>` reads them
  whenever it runs.
- The claude.ai Artifact tools only for `export-artifact`, the rare public share.

## Install
This repo is its own marketplace. In Claude Code 2.1.275 or later, one line:
```
/plugin install decision-pack --marketplace chadboyda/claude-decision-pack
```
On older versions:
```
claude plugin marketplace add chadboyda/claude-decision-pack
claude plugin install decision-pack@decision-pack
```
Then `/reload-plugins` in an open session. To try it without installing:
`claude --plugin-dir /path/to/decision-pack`.

## Configuration
Everything works with no configuration. Each setting resolves in this order: environment variable,
then the config file, then the default.

Config file: `${XDG_CONFIG_HOME:-~/.config}/decision-pack/config.json`
```json
{
  "home": "~/decision-packs",
  "timezone": "America/New_York",
  "ledger_path": "~/notes/decisions-ledger.md",
  "memory_dir": "~/notes/memory",
  "transcripts_dir": "~/.claude/projects/<project-folder>",
  "todo_watch_bin": "/usr/local/bin/tw"
}
```

| Key | Env override | Default | What it does |
|---|---|---|---|
| `home` | `DECISION_PACK_HOME` | `~/.decision-pack` | Where new packs, the answer log and the registry live. The daemon, `poll`, `status` and the SessionStart hook also read packs left in `~/.decision-pack`, and any command finds a pack by name in either. |
| `timezone` | `DP_TIMEZONE` | the system's local zone | IANA zone for every time label. Labels use the zone's own abbreviation (EST, CET, …). |
| `ledger_path` | `DP_LEDGER` | off | A markdown file of standing rules. `check` searches it; answers on cards with a `standing_rule` append a line to it. |
| `memory_dir` | `DP_MEMORY_DIR` | off | A folder of markdown notes `check` searches for earlier decisions. |
| `transcripts_dir` | `DP_TRANSCRIPTS_DIR` | off | A Claude Code transcript folder (`*.jsonl`); `check` searches your own turns in it. |
| `todo_watch_bin` | `DP_TW_BIN` | off | Path to a Todo Watch `tw` CLI. When set, decided cards close their linked task. |
| `stop_hook` | `DP_STOP_HOOK` | on | `"off"` turns off the Stop hook. It runs in every project once the plugin is enabled. |
| `cwd` | — | the cwd of `publish` | The working folder `migrate` records for packs that never had one; answers go to a session started there. |
| — | `DP_PORT` | 47851 | The daemon's port (47852-47860 when it is taken). |
| — | `DP_STATE_DIR` | `~/.claude/decision-pack` | The daemon's state (token, queue, log). |
| — | `DP_NO_DAEMON` | off | `1` keeps the CLI and hooks from starting the daemon (tests, scripted runs). |

Paths accept `~` and `$VARS`. An unset optional key turns that feature off cleanly: `check` skips the
source, `record` skips the ledger line or task close, and nothing reports as "not closed" because of it.

Other switches: `DP_NOW` (UTC ISO) fixes "now" for tests.

## Data
Under `home`:
```
registry.json              project -> local URL, owner session, template version (older artifact fields kept)
decisions.jsonl            every answer, append-only
<project>/pack.json        source of truth for the cards; `local` = {url, cwd, owner_session, served_since}
<project>/shots/           PNG and JPEG shots, callouts, crops/
<project>/store/           page answers (responses/), uploads (assets/), events, doc versions, comments
<project>/outbox/          page updates and response docs (used by an artifact export)
<project>/local.html       view-only copy (no server needed)
```
The daemon keeps its own state in `~/.claude/decision-pack/` (port, token, queue, log):
`skills/decision-pack/references/local-server.md`. Packs written by older versions used `*_ct`
time-label keys. They are read as `*_local`, and the page template accepts both.

## Hooks
The plugin registers both hooks in `hooks/hooks.json` and the monitor in `monitors/monitors.json`;
nothing to add to settings.json.
- `session-start` starts the daemon in the background and prints into context each pack with open or
  unclosed cards, its local URL, what is past due and the answers waiting in this cwd. It never takes a
  pack over and never applies a default. A pack whose owner session is gone waits for the page's
  "Answers go to" pick, or the `default_session` in config.json.
- `stop` blocks the end of a turn once when the final message asks the user a question in chat
  ("…?", "Want me to…", "Should I…") with no pack link (a local pack URL counts). The retry carries
  `stop_hook_active`, so it can never loop.

## How answers reach the session
The page saves each answer to `<project>/store/responses/` through the daemon. The daemon batches a
pack's answers (2 s after the last click; Send to Claude goes at once) and hands the batch to the
pack's owner session, or the oldest live session in the pack's cwd. The plugin monitor prints one
line, which wakes the session: `[decision-pack price-first-flow] 3 new answers (Q-4 pick B, Q-7 ok,
Q-9 note) — run: decision-pack sync price-first-flow`. If no monitor takes it within 30 s, the hooks
module submits it as the next prompt. `decision-pack sync <project> --apply` records the answers; the
page shows each card decided within a second.

## Moving packs off claude.ai Artifacts
Packs published before 0.6.0 lived in claude.ai Artifacts, which only the publishing account can read.
`decision-pack migrate --all --dry-run` shows what moves; `decision-pack migrate --all` rebuilds each
pack's answers from what is on disk (artifact dumps, chat answers, the answer log), adds its local URL,
keeps every card's status, and queues the answers that never reached a session. `--open` opens the
pages that have open cards. A second run changes nothing.

## Sharing one pack
`decision-pack export-artifact <project>` makes the claude.ai Artifact copy for the rare public share
(`skills/decision-pack/references/artifact-export.md`).
