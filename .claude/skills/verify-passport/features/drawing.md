# Drawing

The user asks for something to be drawn or shown in 3D. Passport draws it on the screen beside
the Ask panel, one step at a time, with captions. The panel then holds the words.

## Sub-features

- `draw-answer` draws the program that Hermes writes.
- `draw-follow` adds to the drawing that is up, or answers in words and leaves it up.
- `draw-buttons` plays it again, saves a picture, closes it, and asks about a clicked part.
- `draw-voice` speaks the lines when **Speak Ask answers** is on.
- `draw-fail` clears a half drawing and shows the error with `Retry`.

## How to get to it (user POV)

- Type or say "Draw how ... works" or "show me in 3D" in Ask.

## Driving it with verify.py

Preconditions:

- A baseline run. Programs to use are in `checks/drawing/samples/`.

- **Draw.** Run `v hermes draw_to_explain "tides" --run NAME`, then `v hermes reply` with a sample inside a js code block, `v hotkey companion`, `v type "Draw how tides work"` and `v key Return`. `v drawing` goes from `"showing": true` to `"finished": true` with `"errors": 0`. The panel has the spoken lines and no code.
- **No long think.** In `v sent hermes`, a question with "draw" or "in 3D" has `"thinking": "none"` and `"drawing_rules": true`. Any other question that Hermes answers with the tool has a second prompt, "Draw it on my screen.", which has both.
- **Follow-up.** Script a program that starts with `keep()` and ask again. `v log` has `event drawing 1`. A plain reply leaves the drawing up.
- **Buttons.** `v drawing --act save` logs `event drawing_saved 1` and puts a PNG in the evidence folder under `Passport`. `--act replay`, `--act close`, and `--act figurePart --text "fan"` do the rest.
- **Hermes fails.** Run `v hermes fail error --after 30` before asking. The half drawing goes and the panel has `Retry`.
- **A click elsewhere.** `v click-away` leaves the panel and the drawing up.
- **Esc and new conversation.** `v key Escape --window "Ask panel"` or `v hotkey companion` takes the drawing away.
- **Proof.** `v drawing NAME --run NAME` saves what the page shows. `v shot` can't see it.

## Gotchas

- `"finished"` waits for the captions, so a long sample takes 30 seconds or more.
- The stand-in only calls the tool when scripted, once for each answer.
- Whether real Hermes writes good programs isn't covered here. Ask the real one.
