# Local server

Every pack is served by one daemon on this machine, owned by the plugin. It belongs to no claude.ai account and no
session, so a page keeps working after an account switch, a new session or a restart.

## Start, stop, check
- `decision-pack ensure` starts it (or does nothing when a daemon at least as new runs) and prints its URL. The
  SessionStart hook runs it in the background; `publish`, `open`, `url`, `migrate`, the monitor and the mod call it
  when needed. There is no launchd job: `ensure` on demand is the whole keep-alive.
- `decision-pack status` prints the daemon state (port, version, pid, queued messages, sessions listening) and each
  pack's URL.
- A newer daemon wins: an older one is asked to stop and replaced; a session on an older plugin keeps using the newer
  daemon.
- Log: `~/.claude/decision-pack/daemon.log`. Stop it: `kill <pid>` (from `status`); the next CLI call restarts it.

## Port and state
- Port 47851, bound to 127.0.0.1 only. If something else holds it: 47852-47860. Ports other local tools use are
  skipped (47821-47831, 47901-47910). `DP_PORT` picks another.
- State dir `~/.claude/decision-pack/` (mode 700; `DP_STATE_DIR` moves it): `daemon.json` `{port, pid, token, version,
  started_at}` (600), `token` (600, made once, kept across restarts so open pages keep working), `daemon.lock`,
  `serve.lock`, `daemon.log`, `queue.sqlite` (600), `summary.json` (the mod reads it), `seq`, `assets.json`.
- Homes: the configured `home` and `~/.decision-pack`. A project name is served once; on a clash the configured home
  wins and the clash is logged.

## Per pack
`<home>/<project>/pack.json` stays Claude's: the daemon never writes it. It checks each pack.json every second (and at
once when the CLI posts `/internal/changed` after a write) and pushes changed cards to open pages. Page data lives in
`<project>/store/`: `responses/<id>.json`, `assets/`, `events.jsonl` (SSE replay), `revs.json` (doc versions),
`comments.jsonl`, `served.json`. Every write is atomic (tmp, fsync, rename) under `<project>/.lock`.

## Routes
| Route | |
|---|---|
| `GET /` | every pack, open ones first |
| `GET /p/<project>/` | the page (pack.html with `window.DP_SERVER` and `assets/dp-local.js` injected) |
| `GET /p/<project>/shots/<name>`, `/shots/crops/<name>` | only names the pack's own shots list; anything else is 404 |
| `GET /_blob/<asset id>` | an uploaded image |
| `GET /api/p/<project>/snapshot`, `/events?t=` | the page's first read, then SSE (`meta`, `decision`, `response`, `removed`, `send`, `comment` (a whole thread with `replies` and `resolved`), `ping`) |
| `GET /api/p/<project>/listening` | `{listening}`: is a Claude session there to take Send to Claude now (the page hides Send when not) |
| `PUT /api/p/<project>/responses/<id>` | an answer (`{data, if_version?}`; 409 on a stale `if_version`) |
| `POST /api/p/<project>/assets`, `/send`, `/comments` | an image (PNG, JPEG, WebP, GIF, 10 MB), Send to Claude (`delivery`: `routed`, or `queued` when no session listens), a region comment |
| `GET /health` | `{ok, version, pid, port, homes, packs, queue, receivers}` |
| `/internal/*` | the CLI, the monitor and the mod (`changed`, `status`, `shutdown`, `stream`, `claim`, `ack`, `hello`) |

## Guards
- Every request: `Host` must be `127.0.0.1:<port>` or `localhost:<port>` (no DNS rebinding).
- Page writes: `X-DP: 1`, the token in `X-DP-Token`, `Origin: http://<host>`, and `Sec-Fetch-Site: same-origin` when
  sent. Reads of page data need the token (SSE takes `?t=`), and no cross-site fetch. Shots and uploads refuse
  cross-site loads. The token reaches the page only inside its own HTML.
- `/internal/*`: no `Origin` header at all, and `Authorization: Bearer <token>` from `daemon.json`.
- Responses: the id must be a card of the pack, the body at most 64 KB, `kind` one of the answer kinds, text capped.

## How answers reach Claude
1. The page saves the answer to `store/responses/` first; the daemon then queues it. Answers from one pack batch into
   one message that waits 2 s for more clicks (60 s at most). Send to Claude flushes the batch at once; a region
   comment goes at once.
2. Routing, first live one wins: the pack's `local.owner_session`, the session picked on its page
   (`local.route_session`, the "Answers go to" picker, which lists the live sessions in the pack's folder by their
   job name), then the configured `default_session` (config.json or `$DP_DEFAULT_SESSION`; a prefix such as
   `3c943f60` works). Otherwise the answer waits and the page asks which session should take it. It never goes to
   whichever session happens to share the folder, and a session starting there never takes the pack over. A
   subagent or workflow child (`CLAUDE_CODE_CHILD_SESSION`) never owns a pack and runs no monitor,
   so a pack a child publishes or migrates still answers to the main session (`--session` names one explicitly).
   A monitor sends its Claude's pid; when that process dies the session stops counting as live at once.
3. Channel A, the plugin monitor (`decision-pack monitor`, in `monitors/monitors.json`): holds `/internal/stream`
   open, prints one line per message (which wakes the session), then acks it.
4. Channel B, the mod (`hooks/register.ts`): every 5 s it reads `summary.json`; a message routed to its session that
   no monitor took within 30 s is claimed, submitted as the next prompt (`[dp:<project>:<msg id>] …`) and acked.
   When that turn ends the page's send state is told.
5. Leases: 60 s, at most 5 tries; an acked message is never handed out again, and a channel that lost its ack only
   resends the ack.
6. `decision-pack sync <project> --apply` records the answers and clears the pack's waiting batches that did not
   change while it ran (a batch that grew during the sync stays and wakes the session once more).
7. Region comments: the page draws a pin per open thread (click it for the thread and replies) and a "Comment" toggle
   for click-anywhere comments. `decision-pack comment <project>` lists open threads;
   `decision-pack comment <project> <id> --reply "<text>" [--resolve]` answers or closes one, and the page shows it.

## Troubleshooting
- Page says "Could not load decisions. Run `decision-pack ensure`": the daemon is down. Run it, reload.
- Page loads but answers never wake the session: `decision-pack status` (is a session listening?), then check
  `local.cwd` and `local.owner_session` in pack.json; `decision-pack publish <project>` from the right session
  re-owns it. `decision-pack sync <project>` always reads the store directly.
- An old `decision-pack poll` cron from before the local server: CronDelete it. Until then `poll --json` prints
  `watch: []` (the packs are under `local`), so the old cron deletes itself on its next run.
- Packs from before the local server: `decision-pack migrate --all` (dry run first with `--dry-run`).
