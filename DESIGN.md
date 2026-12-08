---
name: Decision Pack
description: A calm review console for deciding agent-raised questions, one card per decision.
colors:
  ground: "#f6f6f7"
  surface: "#ffffff"
  raised: "#f9f9fa"
  ink: "#0b0b0c"
  muted: "#62626b"
  line: "#e5e5e8"
  line-strong: "#d6d6db"
  inverse-fg: "#ffffff"
  press-tint: "#f1f1f3"
  state-blue: "#2563eb"
  warn: "#b45309"
  warn-soft: "#fef3e2"
  bad: "#dc2626"
  bad-soft: "#fdecec"
  ok: "#16a34a"
  callout-red: "#e5484d"
  ground-dark: "#09090a"
  surface-dark: "#111113"
  raised-dark: "#17171a"
  ink-dark: "#ededef"
  muted-dark: "#8e8e98"
  line-dark: "#222226"
  line-strong-dark: "#2e2e34"
  press-tint-dark: "#1c1c20"
  state-blue-dark: "#60a5fa"
  warn-dark: "#f5a524"
  warn-soft-dark: "#2b1f0a"
  bad-dark: "#f87171"
  bad-soft-dark: "#2c1414"
  ok-dark: "#4ade80"
typography:
  headline:
    fontFamily: "system-ui, -apple-system, 'SF Pro Text', 'Segoe UI', Roboto, 'Helvetica Neue', Arial, sans-serif"
    fontSize: "1.5rem"
    fontWeight: 600
    lineHeight: 1.25
    letterSpacing: "-0.022em"
  title:
    fontFamily: "system-ui, -apple-system, 'SF Pro Text', 'Segoe UI', Roboto, 'Helvetica Neue', Arial, sans-serif"
    fontSize: "0.98rem"
    fontWeight: 600
    lineHeight: 1.25
    letterSpacing: "-0.01em"
  body-strong:
    fontFamily: "system-ui, -apple-system, 'SF Pro Text', 'Segoe UI', Roboto, 'Helvetica Neue', Arial, sans-serif"
    fontSize: "0.98rem"
    fontWeight: 500
    lineHeight: 1.5
  body:
    fontFamily: "system-ui, -apple-system, 'SF Pro Text', 'Segoe UI', Roboto, 'Helvetica Neue', Arial, sans-serif"
    fontSize: "15px"
    fontWeight: 400
    lineHeight: 1.55
    letterSpacing: "-0.006em"
  label:
    fontFamily: "system-ui, -apple-system, 'SF Pro Text', 'Segoe UI', Roboto, 'Helvetica Neue', Arial, sans-serif"
    fontSize: "0.8rem"
    fontWeight: 500
    lineHeight: 1.4
  mono:
    fontFamily: "ui-monospace, 'SF Mono', SFMono-Regular, Menlo, monospace"
    fontSize: "0.76rem"
    fontWeight: 500
    lineHeight: 1.3
    fontFeature: "'tnum'"
rounded:
  hairline: "4px"
  key: "6px"
  inset: "7px"
  chip-row: "8px"
  control: "10px"
  group: "12px"
  card: "14px"
  sheet: "16px"
spacing:
  xs: "4px"
  sm: "8px"
  md: "12px"
  lg: "16px"
  xl: "20px"
  card-gap: "24px"
  card-pad: "28px"
  card-pad-x: "32px"
  column-gap: "36px"
components:
  card:
    backgroundColor: "{colors.surface}"
    textColor: "{colors.ink}"
    rounded: "{rounded.card}"
    padding: "28px 32px"
  card-phone:
    backgroundColor: "{colors.surface}"
    rounded: "{rounded.card}"
    padding: "20px 16px"
  card-closed:
    textColor: "{colors.muted}"
    rounded: "{rounded.group}"
    padding: "16px 20px"
  answer-group:
    backgroundColor: "{colors.surface}"
    rounded: "{rounded.group}"
  answer-row:
    backgroundColor: "{colors.surface}"
    textColor: "{colors.ink}"
    padding: "14px 16px"
    height: "60px"
  answer-row-hover:
    backgroundColor: "{colors.raised}"
  answer-row-active:
    backgroundColor: "{colors.press-tint}"
  answer-pick:
    backgroundColor: "{colors.ink}"
    textColor: "{colors.inverse-fg}"
    padding: "14px 16px"
  key-cap:
    backgroundColor: "{colors.raised}"
    textColor: "{colors.muted}"
    typography: "{typography.mono}"
    rounded: "{rounded.key}"
    size: "22px"
  key-cap-selected:
    backgroundColor: "{colors.state-blue}"
    textColor: "{colors.inverse-fg}"
  pick-reason:
    backgroundColor: "{colors.raised}"
    textColor: "{colors.ink}"
    typography: "{typography.body-strong}"
    rounded: "{rounded.control}"
    padding: "12px 14px"
  chip-row:
    textColor: "{colors.muted}"
    rounded: "{rounded.chip-row}"
    height: "28px"
    padding: "0 10px"
  button-primary:
    backgroundColor: "{colors.ink}"
    textColor: "{colors.inverse-fg}"
    rounded: "{rounded.control}"
    padding: "0 16px"
    height: "44px"
  button-secondary:
    backgroundColor: "{colors.surface}"
    textColor: "{colors.ink}"
    rounded: "{rounded.control}"
    padding: "0 14px"
    height: "44px"
  button-secondary-hover:
    backgroundColor: "{colors.raised}"
  more-link:
    textColor: "{colors.state-blue}"
    rounded: "{rounded.key}"
    padding: "0 8px"
    height: "32px"
  segmented:
    backgroundColor: "{colors.raised}"
    textColor: "{colors.muted}"
    rounded: "{rounded.control}"
    padding: "3px"
  segmented-on:
    backgroundColor: "{colors.surface}"
    textColor: "{colors.ink}"
    rounded: "{rounded.inset}"
    height: "38px"
  evidence-toggle:
    textColor: "{colors.ink}"
    height: "48px"
  send-toast:
    backgroundColor: "{colors.ink}"
    textColor: "{colors.inverse-fg}"
    rounded: "{rounded.card}"
    padding: "8px 8px 8px 18px"
    width: "min(680px, calc(100% - 24px))"
  picture-well:
    backgroundColor: "{colors.raised}"
    rounded: "{rounded.group}"
---

# Design System: Decision Pack

## Overview

**Creative North Star: "The Review Console"**

The page behaves like a code-review tool the reader already trusts: zinc neutrals, 1px rules, a soft layered shadow, mono for anything machine-made (ids, counts, captions, option keys). The chrome stays quiet so that exactly one thing per card is loud: the inverted pick row. Everything else is gray, ruled, and aligned on label/value rows.

Density is high but legible. Cards are generous (28 to 32px padding, 24px apart); inside them, information sits in ruled rows rather than boxes. Light and dark are peers: the same roles invert, and the pick flips from black-on-white to white-on-black with the theme. The reader decides in short bursts on a 1440 desktop and a 390 phone, so the phone reorders the card into reading order rather than shrinking the desktop grid.

Confirmed rejections: AI gradients, glassmorphism, tinted brand panels used as decoration, loose pill clusters, color used as ornament.

**Key Characteristics:**
- Monochrome zinc chrome; ink is the primary, blue is state.
- One inverted element per card: the pick.
- Status is a 6px dot with a soft halo, never a filled badge.
- Tight clusters become one rounded container with 1px ruled insides.
- Mono for ids, counts, captions and keycaps.
- Context stays on the card face; only evidence folds away.

## Colors

A two-theme zinc ramp with ink as the primary, one blue reserved for state, and a small warm/red/green status set that appears as dots and text.

### Primary
- **Inverted Ink** (ink / ink-dark): the primary action color. Fills the pick row, Take all, the send toast and the sheet's primary button; flips with the theme so the loud element is always the theme's opposite.

### Secondary
- **State Blue** (state-blue / state-blue-dark): selection rings, the selected keycap, links, More, focus outlines, the After label, the point-at-it toggle when pressed, and drawn marks on pictures. Nothing else.

### Tertiary
- **Callout Red** (callout-red): numbered callouts and hot regions on screenshots only. It belongs to the evidence, not the chrome.

### Neutral
- **Zinc Ground** (ground / ground-dark): page background and the sticky header.
- **Card White / Card Graphite** (surface / surface-dark): cards, grouped lists, secondary buttons.
- **Raised Zinc** (raised / raised-dark): hover fill, the pick-reason box, the picture well, segmented tracks, the id chip, the Today half of the comparison.
- **Muted Zinc** (muted / muted-dark): labels, captions, option reasons, chip text.
- **Hairline / Strong Hairline** (line, line-strong and dark pairs): every rule and container edge; strong for keycap borders, hover borders and the inactive dot.
- **Press Tint** (press-tint / press-tint-dark): an answer row while pressed.
- **Status set** (warn, bad, ok with soft and dark pairs): warn for pending and hard-to-undo, bad for needs-your-tap and errors, ok for decided and easy-to-undo. Soft fills appear only on the hard-to-undo chip and the changed-answer notice.

### Named Rules
**The One Inversion Rule.** The pick is the only inverted element on a card. No other row, chip or panel takes the ink fill; the page-level Take all and the floating send toast are the only other ink surfaces, and both sit outside the cards.

**The Blue Is State Rule.** Blue marks selection, links, focus, More, and the After side of a comparison. It never decorates, never fills a panel, and never colors a heading.

**The Dot Rule.** Status is a 6px dot with a 3px halo at 18 to 20% of its own color (inactive: strong hairline, no halo). Status never becomes a filled pill or a colored card.

## Typography

**Body Font:** the platform UI stack (system-ui, then SF Pro Text, Segoe UI, Roboto)
**Label/Mono Font:** the platform mono stack (ui-monospace, SF Mono, Menlo)

**Character:** Plain, tight, tool-like. Negative tracking on headings and body, tabular numerals on counts and chips. The page must run offline with no fetched fonts, so the UI stack carries everything; hierarchy comes from weight and size, not a display face.

### Hierarchy
- **Headline** (600, 1.5rem desktop, 1.22rem phone, 1.25): the question on an open card. One per card.
- **Title** (600, 0.98rem): page title in the sticky header; option labels at 0.95rem, 600.
- **Body strong** (500, 0.98rem, 1.5): the why line and the pick reason.
- **Body** (400, 15px, 1.55): values in context and facts rows (0.94rem, facts 0.9rem); evidence capped at 80ch.
- **Label** (500, 0.8rem, muted): left-column row labels, section headings at 0.82rem/600.
- **Mono** (500, 0.72 to 0.78rem): ids, counts, picture captions, jump-strip links, keycaps (600).

### Named Rules
**The Machine Text Rule.** Anything a machine generated or a finger presses as a key (ids, counts, captions, option letters) is mono; everything a person reads as prose is the UI stack.

## Layout

A single column capped at 1160px with 16px side padding (safe-area aware) and 120px bottom room for the toast. Cards stack 24px apart.

- **Desktop (900px and up):** an open card is a two-column grid, 36px column gap. With a picture: picture 3fr, decision side 2fr. With heavy context: 11fr / 9fr. Text-only: a single 760px column. Header, evidence and the context strip span both columns. Never an empty picture column.
- **Context strip (desktop):** why, risk and today/after sit in a flex row between two hairlines, 16px by 32px gaps; why takes double width.
- **Phone (below 900px):** the card becomes one flex column, 20px by 16px padding, 12px gap, reordered: chips and question, why, pick, today/after, risk, picture, answers, facts, escapes, note, evidence. Comparison halves stack. Below 520px the escape row stacks; below 420px the evidence summary wraps to two lines.
- **Rows:** label/value grid of 8rem and the rest, 20px gap, 11px vertical padding, 1px rule between rows, none above the first.
- **Rhythm:** 4, 8, 12, 16, 20, 24, 28/32, 36.

## Elevation & Depth

Mostly flat with one soft layered shadow. Cards, banners and the sheet carry a 1px ring plus a faint long drop; grouped containers use an inset 1px ring instead. Depth inside a card comes from tone (raised zinc) and rules, not shadow. The toast is the only element with a heavy drop, because it floats over content.

### Shadow Vocabulary
- **Card** (`0 0 0 1px line, 0 1px 2px rgba(11,11,12,.04), 0 12px 32px -16px rgba(11,11,12,.12)`; dark: `0 0 0 1px line, inset 0 1px 0 rgba(255,255,255,.03), 0 16px 40px -20px rgba(0,0,0,.7)`): cards, banners, sheet, skeleton.
- **Ring** (`inset 0 0 0 1px line`): grouped containers, chip row, pick reason, picture well, segmented tracks.
- **Toast** (`0 12px 40px -12px rgba(0,0,0,.45)`): the send toast only.
- **Lift** (`0 0 0 1px line, 0 1px 2px rgba(0,0,0,.08)`): the active segment in a segmented control.

### Named Rules
**The Ring Not Border Rule.** Container edges are 1px rings (box-shadow), so a selection ring of 2px blue can replace them without shifting layout.

## Shapes

Radius scales with clear space. Cards (14px) sit 24px apart; grouped lists, the picture well and closed cards take 12px; controls 10px; the chip row 8px; keycaps and More 6px; marks on pictures 4px; dots are circles.

**The Clear Space Rule.** A standalone rounded corner needs about 24px of clear space around it. Elements that sit closer than that do not each get rounded: they join into one rounded container and are separated inside by 1px rules, with square inner corners. The jump strip, the chip row, the answer list, the escape row, the today/after pair, the picture controls and the decided log all follow this.

## Components

### Answer group and pick row (signature)
- **Shape:** one rounded container (12px) with an inset ring; rows are square, divided by 1px rules, at least 60px tall, 14px by 16px padding, keycap column 24px.
- **Default row:** surface, ink label (600, 0.95rem), muted reason, muted undo class.
- **Pick row:** inverted ink fill; reason at 78% and undo line at 62% of the inverse color, prefixed "My pick". The rule below it disappears. Recommended, never pre-selected.
- **Hover / press:** raised fill; press tint while pressed (160ms). The pick dims to 94% opacity on hover.
- **Selected:** a 2px inset blue ring; the keycap fills blue with white text. A selected pick keeps its ink fill and gains the ring.

### Keycaps
22px square, 6px radius, strong-hairline border, raised fill, mono 600 0.72rem. On the pick row the cap goes transparent with a 35% inverse border.

### Chip row
- **Style:** one joined row, 8px radius, inset ring, 28px tall, cells ruled by 1px. The id cell is mono on raised zinc with no dot.
- **State:** each other cell leads with a dot: ok for easy to undo, warn (with soft fill) for hard to undo, bad with halo for needs your tap, blue for saved.

### Context rows, More and comparison
- **Why and risk** clamp to two lines with a blue More control (32px, 6px radius) that expands in place; on phone risk clamps to one line and More moves beside the label. More shows only when text is actually cut.
- **Today / After:** a joined pair of raised and surface cells, 10px outer corners, label followed by a 5px dot; After's label and dot are blue.

### Evidence
Starts closed. A full-width 48px row shows the label, a one-line muted summary, and a bordered Show/Hide control with a chevron that rotates 180 degrees (200ms). The body opens beneath, capped at 80ch, entering once with a 4px fade-down.

### Buttons
- **Primary (Take all, sheet primary):** ink fill, inverse text, 10px radius, 44px tall, 600.
- **Secondary:** surface fill, 1px hairline, 10px radius, 44px; hover raises the fill and strengthens the border.
- **Ghost (note, More):** transparent, muted or blue text, raised fill on hover.
- **Press:** compact buttons scale to 0.96 over 150ms; full-width rows tint instead of scaling.
- **Focus:** 2px blue outline, 2px offset, everywhere.

### Segmented controls and picture
Raised track, 3px padding, 10px radius; segments 38px tall, 7px radius; the active segment lifts onto surface. Multiple segments join in one track, ruled between. The picture sits in a 12px well of raised zinc with a 14px dot grid; captions are mono. The point toggle turns solid blue when on.

### Jump strip and header
The header is one sticky row on the ground color with a bottom hairline: title left, mono tabular counts right. The jump strip is one ruled container of mono links (40px tall), each with a status dot.

### Send toast
A floating ink bar, 14px radius, up to 680px wide, 16px above the bottom safe area. It enters with a 12px rise and fade (320ms). Its button is the inverse of the bar. A missing route is flagged with a blue ring on the select.

### Inputs
Note textarea: surface, 1px hairline, 10px radius, 84px minimum. Focus swaps the outline for a blue border plus a 3px blue glow at 22%.

## Do's and Don'ts

### Do:
- **Do** keep exactly one inverted row per card: the pick.
- **Do** use blue only for selection, links, focus, More and After.
- **Do** show status as a 6px dot with a 3px halo of its own color.
- **Do** give any standalone rounded corner about 24px of clear space; join tighter clusters into one rounded container with 1px ruled insides.
- **Do** clamp why and risk to two lines with More (risk to one line on phone), and leave all other context on the card face.
- **Do** start evidence closed with a one-line summary visible.
- **Do** set ids, counts, captions and keycaps in mono with tabular numerals.
- **Do** keep targets at 44px or more, a visible 2px blue focus outline, and reduced motion honored (no transforms, animations or transitions).
- **Do** use the 0.2, 0.8, 0.2, 1 press curve: 150ms for press, 160ms for row tint, 200ms for enters.

### Don't:
- **Don't** fill a second element with ink on a card, or invert a chip, label or panel.
- **Don't** use blue for headings, decoration or tinted panels.
- **Don't** render status as a filled pill or colored card.
- **Don't** place separately rounded buttons or chips a few pixels apart.
- **Don't** hide why, today/after or risk behind a disclosure.
- **Don't** open evidence by default.
- **Don't** use gradients, glass blur or a brand color as decoration.
- **Don't** pre-select the pick.
