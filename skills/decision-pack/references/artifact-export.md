# Artifact export (the rare public share)

Packs live on the local server (`local-server.md`). Use this only to share one with someone off this machine:
`decision-pack export-artifact <project>` prints the page, the files map, the seed batches and the capabilities below;
publish them with the Artifact tools as before. The shared copy runs on the claude.ai runtime (the local shim is not in
it). Answers come back with an ArtifactData query of `responses`, then `decision-pack poll --new <project> <dump.json>`
and `decision-pack sync-plan <project> --responses <dir> --apply`. Record the address with
`decision-pack register <project> --artifact <url>`.

## Runtime (contract 0.2.96)

## Capabilities (first publish)
```json
{"db": {"rules": [
   {"path": "meta", "read": "view", "write": "admin"},
   {"path": "decisions", "read": "view", "write": "admin"},
   {"path": "responses", "read": "view", "write": "owner"}]},
 "user": {}, "comments": {"customAnchors": true}, "assets": {}}
```
- Refused with `capabilities.comments: unavailable`: republish with `"comments": {}`. Cards and callout hotspots carry `data-comment-target`; region boxes still live in the response doc.
- Republishes omit `capabilities` to keep them.

## Docs
- `meta/pack`: project, title, done_without_asking, fyi (public shots), timezone (IANA name the page formats times in), updated_at.
- `decisions/<id>`: the public card (no local paths; each shot has `src` = asset URL or `shots/<file>`).
- `responses/<id>`: written by the page (owner only).

## Page behavior
- `claude.use()` may return null for any capability; the page still renders. db null or not owner: "View only here. Reply in chat to answer."
- 10 s with no decisions snapshot: "Could not load decisions. Reload, or tell Claude 'sync <project>'."
- One `set()` per real change (tap, note blur, pin, upload). Never from render or a snapshot callback.
- Send to Claude: `comments.canSendToClaude()` is read at load and re-checked (debounced, 4 s) whenever the send bar shows unsent answers, when the tab becomes visible, and after a rejected send (`claude_unavailable`, `forbidden`). The cached value serves only the synchronous click path. `sendToClaude({anchor, text})` runs synchronously in the click handler with an anchor built ahead by `anchorFor`. `onSendToClaude` is not subscribed. Text: `[decision-pack <project>] Q-1 A (my pick) · Q-2 B note:"…" · Q-4 callout 3 on after-1440` (under 4 KiB).
- "Take all my picks" opens an in-page sheet (cards and picks, Take / Cancel, 48 px). Never `window.confirm()`: modals may be blocked in the artifact iframe. The lightbox has Zoom and Actual size in place, no `target=_blank` popup. If zoom is not enough, `decision-pack local <project>` gives a local copy to open in Chrome.
- `customAnchors` names: `Q-2` for a card, `Q-2:after-1440#c3` for a callout.

## Seed
`decision-pack seed <project> [--versions v.json]` writes `seed/docs/*.json` and `seed/batch-NNN.json` (`{"writes": [...]}`, each entry `{op, collection, doc_id, file_path[, if_version]}`), split at 50 writes and about 1 MiB. Existing docs need `if_version` from a fresh `ArtifactData list` of `meta` and `decisions`; pass them as `{"meta/pack": 2, "decisions/Q-1": 3}`. One unpinned write to an existing doc makes the whole batch write nothing, so `seed` refuses a versions map without `meta/pack` unless `--no-meta` (card-only re-seed, meta left out).

## Verify (once, after first publish)
`ArtifactData list decisions`, `list responses`, and `list responses as_level=view`. Report in one line what was and was not exercised.

## Watch ownership
Only the main session watches.

What arms a wake (checked Dec 2026 against Claude Code 2.1.337, its docs and both tool sets):
- **Built-in Claude Code tools** (`Artifact`, `ArtifactComments`, `ArtifactData`; claude.ai login via `/login`, Claude Code 2.1.228 or later). A publish from this session starts a local watch, and Send to Claude (or an `@claude` comment) reaches the session right away. `ArtifactComments watch` arms it only for a link the user pasted in their own message. The watch can stop: "Stopped watching Artifact: <name> (idle | connection lost | made room for a newer watch)". Republishing restarts it; `/tasks` lists live watches.
- **claude-artifacts MCP server** (`mcp__claude-artifacts__publish_*`, `watch`). Its watch "wakes this chat", and only a cloud (claude.ai) session can be woken. From a local CLI session every publish and watch returns `"wake":{"reason":"no_address","state":"not_armed"}`: the server has no address for a local session. Per its own tool description, nothing on the local side (a session name, a pasted link, a setting) changes that.
- **Not the cause:** Remote Control. The docs do not tie it to artifact wakes (it only lets a `claude remote-control` session publish), and the string `no_address` is not in the CLI.

So: publish and watch with the built-in tools when the session has them, and claim a watch only when the result says it is armed. Then `decision-pack register <project> <url> --wake armed`.

Whenever it is not armed (an MCP publish, a later session, a watch that went idle): `decision-pack register <project> <url> --wake not_armed`, then create or update the one poll cron for the whole session: `CronCreate cron="*/2 * * * *" recurring`, prompt = `decision-pack poll --cron-prompt`. One cron covers every pack in every home; never one cron per pack and never hard-coded slugs. Each run reads `decision-pack poll --json` (`watch`: packs this account can read with an open card or one decided in the last 7 days, since the page lets the user change an answer) and runs one `db_query` per pack on `responses` with `answered_at > since` (the oldest last-synced answer among those cards, less 10 minutes for late writes and clock skew; null while one has never synced). Returned rows go through `decision-pack poll --new <project> '<[{decision_id, answered_at}]>'`, which prints only the answers not synced yet. Nothing new: the run ends with no text. New answers: `sync-plan <project>` and one line to the user. `watch` empty: the run deletes the cron. A failed poll or query is told to the user in one line and the cron stays. Without either, answers still sit in `responses/*` for the next sync.

## Accounts
`register` records `account`: the claude.ai account id this machine is signed in to (`oauthAccount.accountUuid` in `~/.claude.json`, or `$CLAUDE_CONFIG_DIR/.claude.json`; `--account` overrides). Ids only, never emails. A pack is private to the account that published it, so after a switch it reads "not found". `poll` and the SessionStart hook skip a pack whose `account` is not the current one and print "unreadable from this account: switch back or share". A pack with no recorded account is polled until a query fails with not found; the poll then runs `decision-pack poll --unreadable <project>`, which adds the current account (or "unknown") to the pack's `unreadable_from`, and the hook says "could not be read from this account". `register` again (after sharing, or with a new URL) clears the marks; a new URL takes the account signed in now.
