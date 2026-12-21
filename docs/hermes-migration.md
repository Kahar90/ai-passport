# Hermes for everything: migration plan

> **Superseded.** This plan is not being followed. Passport now uses one Hermes brain with Passport as its hands: every spoken ▼ request goes to Hermes Desktop's Hermes, which calls Passport's tools to replace a selection, run a task or start a walkthrough. Passport keeps its own windows. See "Talk to Hermes Desktop" in the README.

Hermes Agent becomes the only engine that answers, edits, plans and acts. Hermes Desktop becomes the only conversation window. Passport keeps the device, local dictation, and the Windows abilities that Hermes does not have. Hermes calls those abilities as tools.

Today the opt-in **Talk to Hermes Desktop** setting sends ▼ to Hermes only when nothing is selected. Every other ▼ request goes to DeepSeek through Minutes or to DeepSeek Harness. Passport also has its own conversation windows: the workspace, the Ask panel and the task card.

## Target

| Passport keeps | Hermes takes over | Passport deletes |
|---|---|---|
| Bluetooth, pairing, the device screens | Every ▼ answer, edit, walkthrough plan and task | The workspace (`workspace_window.py`, `workspace_app.py`, `workspace_store.py`, `doc_preview.py`) |
| ▲ dictation, fast dictation, polishing, **Remember spelling** | Conversation history and memory | The Ask panel conversation view (`ask_panel.py`) |
| The **Set up Passport** window, the tray, **Dictation settings…** | Computer use | The task card and DeepSeek Harness engine (`task_panel.py`, `task_controller.py`, `dsh_engine.py`) |
| Reading and replacing the selection, Excel cells, screen snips | Web search | The per-scope ACP engine (`hermes_engine.py`) |
| The walkthrough pointer that draws over other apps | Office skills | The DeepSeek Ask and edit calls through Minutes |

The deleted modules hold about 14,100 lines, and their tests hold about 7,600 more (`wc -l`, 21 Dec 2026).

### Two windows that I recommend keeping

- **The walkthrough pointer.** Hermes Desktop can't draw over another app. Without it, "show me how to freeze the top row" becomes written steps only. Hermes would call a `show_pointer` tool, and Passport would draw the highlight.
- **A one-line answer bubble.** When Hermes Desktop is minimized and you ask from Excel, the answer has to appear somewhere. Hermes Desktop has no deep link that opens a chat or its floating window. `hermes://launch` only focuses the main window, and that steals focus from Excel. Prototype P0c decides between a small Passport bubble with **Open in Hermes**, and bringing Hermes forward.

## How Hermes reaches Passport

Passport runs a local MCP server on `127.0.0.1`. Hermes lists it under `mcp_servers` in its config. Hermes supports MCP servers over stdio and over a URL. The server offers these tools:

| Tool | What it does | Replaces |
|---|---|---|
| `read_selection` | Returns the selected text, or the selected Excel cells as rows | Selection capture in the Ask path |
| `replace_selection` | Puts text into the same selection after it checks that the selection hasn't changed | `MinutesEditor` |
| `capture_screen_area` | Lets you drag a rectangle, then returns the image | The Ctrl+Alt+/ snip |
| `show_pointer` | Highlights one control in the foreground window | The walkthrough planner |

A ▼ request with a selection or a snip sends the text or the image with the prompt. The gateway's `image.attach_bytes` queues an image for the next `prompt.submit`.

## Units in landing order

Each unit lands on its own and ends in a check against the real app. Phase 0 settles the unknowns before any deletion.

```
P0a ─┬─ U1 ─ U2 ─┬─ U5 ─ U6
P0b ─┼─ U3 ──────┤
P0c ─┘           ├─ U4
P0d ─────────────┴─ U7 ─ U8
```

### P0a. Prototype: Hermes edits a selection through Passport's tools

- [ ] Depends on nothing.
- [ ] Files: a throwaway MCP server under `build/`, and a test profile's Hermes config.
- [ ] Change: Hermes calls `read_selection` and `replace_selection`.
- [ ] Result: you select a word in Notepad, hold ▼, say "change this to hello", and the word changes. The Hermes chat shows the tool call.
- [ ] Perf: measure the time from release of ▼ to the new text. First measure today's Minutes edit path on the same sentence. The prototype fails at more than twice that time.

### P0b. Prototype: Hermes computer use on this PC

- [ ] Depends on nothing.
- [ ] Change: none. Run "open Notepad and write a three-item shopping list" in a Hermes Desktop chat.
- [ ] Result: Notepad shows the list. On failure, Passport offers DeepSeek Harness to Hermes as a `run_task` tool, and U3 changes to match.

### P0c. Prototype: where an answer appears while Hermes is in the background

- [ ] Depends on nothing.
- [ ] Change: two builds. One shows a one-line Passport bubble with **Open in Hermes**. The other opens the linked chat with the plugin's `host.openSession` and `hermes://launch`.
- [ ] Result: a screen recording of each, asked from Excel. You choose.

### P0d. Prototype: customer scopes and off-the-record turns as Hermes profiles

- [ ] Depends on nothing.
- [ ] Change: none. Check whether a second Hermes profile has its own gateway that Passport can attach to, and whether Hermes can run a turn that stays out of memory.
- [ ] Result: a yes or no for each, with the command that proves it. A no keeps scopes as they are until Hermes supports them.

### U1. Every ▼ request goes to Hermes

- [ ] Depends on P0a and P0c.
- [ ] Files: `bridge/direct.py`, `passport.py`, `bridge/hermes_gateway.py`, the MCP server module, `integrations/hermes-desktop/plugin.js`.
- [ ] Change: selected text, Excel cells, snips and voice edits go to the linked Hermes chat. The **Talk to Hermes Desktop** setting goes away because Hermes is the only route. Passport writes its MCP entry into the Hermes config.
- [ ] Unit: the `test_hermes_talk.py` cases assert the new routes. The tests for the DeepSeek Ask route are deleted with it.
- [ ] Live: the probe in `build/` drives ▼ with recorded speech for four cases: nothing selected, Notepad text, three Excel cells and a snip. Each answer arrives in the linked chat. The Notepad edit changes the text.
- [ ] Perf: the time from release to answer for each case, compared with the same case on 0.12.0.

### U2. Walkthroughs through Hermes

- [ ] Depends on U1.
- [ ] Files: `bridge/guide*.py`, the MCP server module.
- [ ] Change: Hermes plans the steps and calls `show_pointer`. Passport keeps only the overlay that draws the highlight.
- [ ] Live: "show me how to freeze the top row in Excel" highlights **View** and then **Freeze Panes**.

### U3. Tasks through Hermes computer use

- [ ] Depends on P0b.
- [ ] Change: "do it for me" and task requests go to Hermes. The P0b result picks Hermes's own computer use or the `run_task` tool.
- [ ] Live: the P0b shopping list runs from ▼ with Hermes Desktop minimized.

### U4. Delete the workspace

- [ ] Depends on U1.
- [ ] Change: delete the workspace modules, their tests, Ctrl+Alt+W and the tray entry.
- [ ] Unit: the full suite passes without them. The `rg workspace_` command finds no callers.

### U5. Delete the Ask panel conversation view

- [ ] Depends on U1 and U2.
- [ ] Change: delete `ask_panel.py` and the controller code that drives it. Keep the P0c answer surface.

### U6. Delete the task card and DeepSeek Harness

- [ ] Depends on U3 and U5.
- [ ] Change: delete `task_panel.py`, `task_controller.py` and, when P0b passed, `dsh_engine.py`. Remove **Let Passport use my computer** and **Forget allowed apps** from the tray.

### U7. Delete the per-scope ACP engine

- [ ] Depends on U1 and P0d.
- [ ] Change: delete `hermes_engine.py` except the launcher lookup that `hermes_gateway.py` uses. Move scopes to Hermes profiles when P0d allows.

### U8. Rewrite the user docs

- [ ] Depends on U4 through U7.
- [ ] Files: `README.md`, `SETUP.md`, `AGENTS.md`.
- [ ] Change: the docs describe Hermes Desktop setup, linking a chat, and the ▲ and ▼ buttons. Every removed feature is gone from them.

## Not proven yet

- The whole plan runs without the Passport hardware. The recorded-speech probe feeds the same Bluetooth packets that the device sends. The last step is a run with the device.
- Hermes answers through DeepSeek Flash on this PC. Answer quality for Excel and snips against today's Ask is unmeasured until U1.
