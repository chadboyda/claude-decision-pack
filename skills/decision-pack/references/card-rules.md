# Card rules

A card asks the user one question. They have no memory of the work behind it. They read it on a phone, between meetings, for about 10 seconds. If they cannot answer it from the card alone, the card is broken. Fix the card. Do not add a link.

## 1. What may become a card

Make a card only when the call is theirs. It must pass all four checks.

1. **It is their kind of call.** Set `why_you` to one of these:
   - `money`: we spend, or could lose, more than $100 (one time or a month).
   - `price`: a price, a discount, a partner payout or a refund rule changes.
   - `checkout`: a buyer's path from cart to payment changes.
   - `taste`: something buyers, partners or staff see or read changes, and no approved design covers it.
   - `promise`: what we tell buyers or partners changes.
   - `one_way`: we cannot undo it in a day.
   - `policy`: the answer becomes a standing rule for later work.
2. **No earlier answer covers it.** Search their words (`decision-pack check`). If they answered, act on the answer. Never ask again in new words.
3. **It is still true today.** Check the facts on the card today and set `checked_at`. A card about a date that passed, a freeze that ended or a thing that already shipped is not a card.
4. **Two real options exist, and I cannot pick safely alone.** If one option is plainly right, take it and list it in `done_without_asking`.

These are never cards. I decide them, act, and list them in `done_without_asking` with one plain line:
- How we build, test, review or check our own work (warnings, waivers, files in scope, review gaps, "finish X before you look").
- Close, merge or cut something that is done, merged or covered by other work.
- Order, ranking or status of our own work.
- Something we can filter or fix later at no cost (for example, drop bad rows when we train, not when we collect them).
- Status and news. These go in `fyi`.

## 2. The smart friend test

Before you publish, read each card as a smart friend who does not work here. She knows what a store, a buyer, a partner and a refund are. She does not know our tools, our project names or our code.

After 10 seconds she must be able to say:
1. What the question is.
2. Who it affects and what changes for them, with one real case.
3. What each answer does in real life.
4. What I pick, and why, in one sentence.
5. What happens if nobody answers.

If she cannot say all five, rewrite the card. Do not use `--force`.

## 3. The card face, in reading order

The face is everything shown before "More detail". Only these fields go on it, in this order.

1. **Question** (`title`). One question, 60 characters or fewer, 12 words or fewer, one "?" at the end. Name the person or thing it changes. Start with the subject, not a label: no "Rank 11:", no "Surge guard:", no "X: A or B?" with code words.
   - Good: "Show staff the AI's exact score on poor-fit listings?"
   - Bad: "Not-a-fit cards: show the exact fit score?"
   - Bad: "Board lint hits that main already has: fix or waive?"
2. **What changes, for whom** (`who`). One sentence, 25 words or fewer. Name the people (buyers, partners, approvers, a named staff member) and what they see, get, pay or wait for. Do not say how the card got here.
   - Good: "Staff who approve listings. Today they see no AI score. With a yes, each card shows the number."
   - Bad: "Review found a gap in the approve dialog."
3. **Example** (`example`). One real case, 30 words or fewer, with a name, a number or an amount. Show it before and after.
   - Good: "A listing the AI scored 0.22 shows 'Not a fit, 0.22, below the reject line'. With B it shows the words and no number."
4. **Answers** (`options`, 2 or 3). Each answer has:
   - `button`: 2 to 4 plain words, 24 characters or fewer, that say the action ("Show the number", "Words only", "Spend $310"). Never "As built", "As is", "Go", "Option 1" or a code name.
   - `result`: what is true in real life after this answer. Name who, and what they see, get, pay or wait for. 8 to 20 words, 120 characters or fewer. Never an engineering step ("relabel", "rerun", "retune", "waive", "merge").
   - `undo`: easy or hard. The page shows "Hard to undo" on the answer itself.
   - Exactly one has `recommended: true`.
5. **My pick** (`bluf`). One sentence, 25 words or fewer. Start with the button words of my pick, then "because" and the one reason that matters to them. Do not start with "I recommend A".
   - Good: "Show the number, because the support lead asked for it and staff already see it in every override post."
6. **If you do nothing** (`if_nothing`). One sentence, 25 words or fewer. Say what happens to people or money, and from when. Never describe our own work ("the build waits", "the check stays red").
   - Good: "Nothing changes for partners. The checker stays off until you answer."
   - Bad: "The card build waits on which score rule to wire in."
   - A card with a default does not need this field. The page writes it: "No answer by Wed 6:00 PM: <button>. <result>".

## 4. Under "More detail" (folded, one tap)

Put everything else here. They open it only when they want proof.
- `context.why_here`: who asked, when, and what started it.
- `context.today` and `context.after`: the detail behind the example.
- `context.risk`: the risk, and the switch or rollback.
- `context.how_often`, `impact`, `unknowns`: the numbers.
- The picture, when the card is not about a look. When the card is about a look (`why_you: taste`), show the before and after picture under the example, on the face.
- `details_md` (Evidence): PR numbers, links, switch names and file paths. They go here and only here. Set `details_summary` (90 characters or fewer, plain words, no links): "2 changes, one switch, 30-day replay".

## 5. Words

Write in plain English. Use short sentences: 20 words or fewer. Use the active voice. Use one word for one thing on the whole card.

Never use these on the face. Lint blocks them. Use the plain words instead.

| Do not write | Write |
|---|---|
| as built, as is, current impl | say what it does: "the box opens after every approve" |
| spec, scope, agreed files | "the plan you approved" |
| gate, lint, polish check, CI, red/green | do not mention our checks |
| drawer, modal, dialog, chip, tile, band | "side panel", "pop-up", "label", "box" |
| prompt, model, LLM, judge, selector | "the AI", "the question we ask the AI" |
| flag, constance, switch name | "a switch we can turn off" |
| PR, merge, rebase, branch, main, deploy, prod, staging | "put live", "the live site" |
| backtest, shadow run, holdout, smoke run | "replay on past orders", "a trial with no effect on buyers" |
| fold, recall, precision, labels, rows, inputs | "test round", "of the good ones, how many it approves" |
| threshold, cohort, bucket, payload, endpoint, schema | "cut-off line", "group" |
| card IDs (Q-6, R-2), ticket IDs, #123, file names, URLs | nothing; put them in Evidence |
| project names they must look up (your internal tool names, gauntlet) | what the thing does: "the partner portal", "the automatic listing check" |

A project can add its own words to `glossary_banned` in pack.json. Explain any term you must keep in the same sentence.

Also do not write:
- "Update:", "was/now" or "Dec 2 update". Rewrite the card in place (same id, `version + 1`).
- AI tells: "It's not X, it's Y", "The result? ...", em dashes, "seamless", "robust", lists of three for rhythm.
- The same `bluf` or `why` on two cards. If two cards say the same thing, they are one card or no card.

## 6. Earlier answers

- They answered on the page (any answer, also "Something else") or in chat: act on it. Set the card to `decided` or `resolve` it within 24 hours. Never leave it open.
- Their note asked for something new: do the work. If a new question comes out of it, make a new card with a new id and the new facts.
- A fact changed after their answer and that answer now looks wrong: make a new card. Put the change in `example` in one full sentence, and name their earlier answer and the date in `who`.
- Never show a bare quote such as "Recent buyers" on the face.

## 7. Dates, defaults and stale cards

- `checked_at` (UTC): when I last confirmed that the card is still true. Lint fails an open card when this is more than 72 hours old.
- A date on the face that is in the past ("after Dec 2", "Monday's ship") fails lint. Fix it or close the card.
- `gate: freeze` needs `gate_until`. After that date the gate falls away.
- Defaults: only on two-way, ungated cards. `default_at` must be at least 4 hours after the card first shows, and at least 2 hours after its last change. The page never applies a default while they have the card open or have a note drafted on it.
- One-way doors never take a default.

## 8. Pack size

Five open cards or fewer per pack is the goal. Lint warns above 7 and fails above 10. Fifty cards means I did not decide what I should have decided.

---

## Fields and checks (for the writer, not the reader)

New card fields: `who`, `example`, `if_nothing`, `why_you`, `checked_at`, and optional `gate_until`, `written_by`, `vetted_at`. `decision-pack add` stamps `card_format: 2`, `version_at` (when the version changes) and `first_shown_at` is stamped by `publish`. The full shape is `lib/fixtures/sample-pack.json`.

Every card added with `decision-pack add` is held to the face rules above. A card already in a pack from before (no `who`, `example`, `why_you` or `card_format`) keeps loading and gets one warning per card ("old card, not yet on the new face") until it is rewritten. Its old fields (`cost_of_wait`, the brief caps) still apply to it.

`decision-pack lint` runs these on the face (title, who, example, bluf, if_nothing, every button and result): jargon (`lib/jargon.json` + `glossary_banned` + `~/.config/decision-pack/jargon.txt`), code tokens, other card ids, the question's shape, a concrete example, `why_you`, process cards, buttons, results, answers that say the same thing, my pick naming its button and reason, `if_nothing`, sentence length, earlier answers, stale `checked_at` and past dates, freeze end, default timing, `details_summary`, duplicate cards, pack size and unvetted agent cards. `publish --force` skips picture and file checks only, never these. `decision-pack sweep` re-lints every open pack; the SessionStart hook runs it.

On the page, an open new-face card that fails these shows only "I'm rewriting this card. No answer needed yet." A card with `checked_at` over 72 hours old shows "This may be out of date. I'm checking it again." A card with any saved answer shows "You answered on <date>: <answer>. I'm acting on it." None of them shows answer buttons.

Doors, gates and the rest are unchanged: `door` one_way/two_way; `gate` one of checkout, pricing, new_visual, sign_in, deploy, freeze (no default on a gated card); `standing_rule` (200 max) when the answer becomes a rule; `history_check` on every card. Bundled asks ("Merge it and turn on the switch?") are two cards or none.
