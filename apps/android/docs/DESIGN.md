# Design

Operate surface, Android WebView, dark only. Written by hand from the built UI.

- **World:** pivot panorama (Metro-style typographic pivots). Section names are the interface: 60px light lowercase words in the section hue, the next word peeking from the right edge, glide-synced to the pager. Roboto is kept on purpose: system face, no CDN or font files allowed (detector flags it as a warning; accepted).
- **Colour:** background `#000`; cards `#121212` (pressed `#1a1a1a`); ink `#f2f2f2`/`#a8a8a8`/`#7c7c7c`. One hue per section owns that pane's pivot word, codes, selected move button: working `#2cc4ee`, pending `#f2a93b`, to-do `#93d44f`, enhance `#e068c8`, ideas `#a9a1e0`. `#ff6b5b` = high priority/overdue only.
- **Surfaces:** flat, no border, no shadow, no gradient. Radius 4px.
- **Motion:** card press tilts toward the thumb (perspective 3deg); detail slides up (exp ease-out); reduced-motion removes both.
- **Thumb zone:** filter segments, search, refresh in a 56dp bottom bar; section move buttons (52dp) at the bottom of detail. Tap targets >= 48dp.
- **Deliberate gaps:** no kicker labels, no card-with-icon grids, no colour-bar card edges. The unselected pivot word is dimmed (opacity .28, decorative; the same names are in the tab roles).

- **Sections (Rule L):** a board only gets a pane, pill slot or sheet row for a section/priority with at least one active task, counted over all tasks (not the profile filter), so the pane set never jumps while filtering or searching. Zero live: one Working pane. Move-to in detail still lists every known section.
- **Pins:** the section pill shows up to 3 pinned sections plus More (only when more than 4 panes). Stored pins that are live, else the first 3 live; a pin on an empty section is dormant (stored, hidden) and returns with its tasks. Cannot pin a 4th or unpin the last.
- **Sheet and Back:** More opens the sections sheet (pin toggles, 48dp rows); the pager follows the section id, not its index. Back closes sheet, then detail, then search, then exits.
