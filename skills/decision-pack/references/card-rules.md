# Card rules

One card is one decision. Write for someone reading on a phone between meetings.

- **Title**: the question in plain words, 60 characters or fewer, ends in "?". No PR, ticket, branch or file IDs (lint blocks `#123`, `ABC-123`, `PR`, `x.py`).
  - Good: "Reminder emails: start with a set date?" Bad: "Merge #123 with default dates on?"
- **BLUF** (`bluf`): "I recommend A: <one-line why>." 160 characters or fewer.
- **Options**: 2 or 3. Exactly one has `recommended: true`. `button` is one or two words (18 characters max). `result` says what happens if the user picks it (90 max). `undo`: easy or hard.
- **Doors**: `two_way` when it is easy to reverse; `one_way` otherwise. One-way doors never take a default and always need their own tap.
- **Gates**: `checkout`, `pricing`, `new_visual`, `sign_in`, `deploy`, `freeze`. A gated card has no default. Items inside a change freeze are always `gate: freeze`.
- **Defaults**: two-way, ungated cards only. Set `default_key`, `default_at` (UTC ISO) and `default_at_local` ("Wed Nov 18 6:00 PM EST", from `decision-pack` in the configured zone). Check the weekday against a calendar.
- **Context** (`context`, every open card): the brief the card shows first, with no click. The reader has no memory of the item.
  - `why_here`: who asked or what started it, and the date. Up to 3 bullets (`- `), each 14 words or fewer. `today`: what happens now, 20 words or fewer. `after`: what happens with my pick, 20 words or fewer. `risk`: the risk in one line, with the switch or rollback, 20 words or fewer. `how_often` (120 characters, optional): volume, with the number. `examples` (optional, up to 3 lines of 120): real cases.
  - The word caps keep a card readable from the first screen: why, today, after, risk, my pick and the recommended answer fit in one 1440 screen. Lint fails an open card over a cap and prints the exact bullet or field to cut. Detail beyond the caps goes in `details_md` (Evidence).
  - `context_md` (markdown: CAPITAL or `##` headings, `-`/`1.` lists, `**bold**`) is the fallback for a brief that does not fit the fields. The same word caps apply to its WHY, TODAY, AFTER and RISK sections. An open card with neither is a lint error (render and seed stop), and the page shows "Why it's here: Not given" in its place.
- **No picture** (`no_visual_reason`): one short line (120 max) on why there is no picture. Never the brief: lint warns when it is long or has line breaks, and the page shows an old long one as the context.
- **Cost of waiting** (`cost_of_wait`, 120 max): what is stuck while the user decides.
- **Impact** (200 max): dollars, customer effect, how to undo. **Unknowns** (200 max): what we still do not know.
- **Impact, cost of waiting, unknowns** always show on the card (lint warns when one is empty on an open card).
- **Evidence** (`details_md`, markdown): PR numbers, paths and links live here and only here. `details_summary` (90 max) is the one line shown while it is closed, such as "2 PRs, switch name, 30-day backtest"; without it the page builds one from the bold labels, PR count and switch name.
- **No bundling**: "Merge it and turn on the switch?" is two cards (lint warns on "and/then + verb").
- **Plain words**: short sentences, no jargon, no internal names the user would have to look up.
- **One final answer**: when a card changes, rewrite it in place (same id, `version + 1`). Never write "Update:", "was/now" or "Nov 12 update" (lint blocks them).
- **Earlier answer** (`history_check.result: doubtful`): set `quote_choice_key` to the option the quote picked. If that is not my pick, set `new_fact`: what changed since, one short line ("in tests about half the fixes were wrong."). Never leave a bare "Yes, that stands": the same words would mean different options on two cards.
- **Standing rule** (`standing_rule`, 200 max): set it when the answer should become a standing rule. The answer then goes to the decisions ledger on its own (when `ledger_path` is configured).
- **Already agreed or covered by a standing rule?** Do not make a card. Put it in `done_without_asking` with the user's words, and act.
- **Not a decision?** Merge order, status, FYI: put it in `fyi` as a picture with no buttons.
