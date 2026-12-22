# Drawings on the screen

Hermes calls Passport's `draw_to_explain` tool, gets `guide.md` back, and answers with one
small JavaScript program. The page in `page/` runs that program in a worker with no network
and draws it: pen strokes, charts, molecules and turning 3D models.

| File | What it is |
|---|---|
| `guide.md` | What Hermes is told. `bridge/explain.py` fills in the `{{names}}`. Keep it under 50,000 characters, where Hermes cuts a tool's answer |
| `page/` | The drawing page. `page/vendor/three` is three.js r172 |
| `WebView2Loader.dll` | Microsoft's loader, x64, 1.0.4258.31. The WebView2 runtime itself comes with Windows |
| `LICENSE-*.txt` | The licences of the parts below |

## Where it comes from

`guide.md` and `page/` come from the `draw-stage` folder of
[prasanthsasikumar/openclicky](https://github.com/prasanthsasikumar/openclicky) (MIT). Its
tests are in `checks/drawing/`. three.js is MIT too. Never copy from `open-heyclicky`: it is
AGPL.

Passport changed these things:

- The buttons are **Play again**, **Save picture** and close. Photos and generated 3D pieces
  are off, because the page gets nothing from the network.
- `takeaway(words)` writes the last line on a strip along the bottom of the card, and moved
  labels stay out of it.
- Words written where an earlier beat's words are take their place. Words with no free place
  are written smaller, or take the place of an earlier beat's.
- `diagram()` places boxes and finds the arrows' way round them. `f.stack()` puts 3D parts on
  each other. Both exist because Hermes gets such places wrong when it works them out itself.
- 3D tags keep their order while the parts move, and grow with the drawing on a big screen.
- At most 60 pictures a second while drawing, 30 when finished, and none after a minute
  without the mouse.

Run `node --test checks/drawing/*.test.mjs` after a change to the page. `checks/drawing/replay.mjs`
runs many programs that Hermes wrote and lists errors and overlapping words.
