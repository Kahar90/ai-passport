---
name: verify-passport
description: Launch and drive the real Passport Windows tray app (passport.py, bridge/) in a private, hidden copy and capture proof. Use after changing the tray app, dictation, Ask, ▼ requests, Hermes handoff, setup or pairing windows, or when asked to run, screenshot or verify Passport. Not for firmware screens or the packaged installer.
---

# Verify Passport

Passport is a Windows tray app. People touch it through the keyboard and the PC's microphone
(hold Right Ctrl to dictate, tap or hold Ctrl+Alt+Space to ask), through a Bluetooth handset
(▲ and ▼), a tray menu and a few Tk windows. Both ways in must be as good as each other.

`scripts/verify.py` runs the real `passport.main()` from this checkout on a hidden
Windows desktop. Nothing appears on the user's screen, and their own Passport keeps
running. Only the outside world is replaced:

| Real | Stand-in |
|---|---|
| `passport.py`, `bridge/`, every window, the tray menu, the settings code | Bluetooth radio and handset: same packets, real Opus audio |
| The speech engine from `engine\dist`, with the user's model | Hermes: a `hermes.cmd` and a local WebSocket gateway |
| Dictation settings, the encrypted key and the request to the AI service | The AI service, which puts `[tidy]` in front, and the model download, which copies the user's own model |
| Passport's own MCP server, called over HTTP | The app in front: a window called `Document (stand-in)` |
| Quit and second start, through the app's own signals | Clipboard, Ctrl+V, browser, global shortcut keys |
| The key rules, on their own thread | The keys themselves, and the microphone: a quiet room until `v hold` speaks |

Run everything from the repository root in PowerShell. Shell functions don't survive
between tool calls, so start each call with these two lines:

```powershell
[Console]::OutputEncoding = [Text.Encoding]::UTF8
function v { .\.venv\Scripts\python.exe .claude\skills\verify-passport\scripts\verify.py @args }
```

`v --help` lists the commands. Each one exits 0 when it worked and 1 when it didn't.

## Launch

Once per checkout or worktree, build the environment:

```powershell
C:\Python314\python.exe -m venv .venv
.\.venv\Scripts\python.exe -m pip install --quiet -r bridge\requirements.txt
```

Any python.org Python 3.12 or later works. Don't use one from the Python install manager
(`AppData\Local\Python\pythoncore-*`): programs it starts can't write to AppData. `home` in
`.venv\pyvenv.cfg` says which one a `.venv` uses. Build the speech engine once with
`engine\build.ps1`, or the run uses the one of the installed Passport. The user needs a downloaded
speech model.

```powershell
v start --run myfix               # settings saved, handset connected, Hermes ready
v start --run myfix --first-run   # nothing saved: opens Set up Passport
```

`start` takes 1 to 3 seconds. It returns when the app is usable: the handset is connected
and has been greeted, the shortcuts are registered and Hermes knows Passport's tools. With
`--first-run`, it returns when the setup window is visible. It starts from an empty settings folder
each time. Other options: `--passport off|pairing`, `--hermes absent|real`,
`--scale 100|150|200` for the size of everything on such a display, `--no-model` for a computer
without a speech model.
`--settings TEXT` writes that text into `config.json`, broken or not.

Pick a new `--run` name for each proof. Runs with different names can go at the same time,
so drive unrelated features in parallel. One name is one app: `start` refuses a name that is
already running. About 16 runs fit at once. Don't drive a run you didn't start.

## Doctor

```powershell
v doctor --run myfix
```

Read-only. It checks that the process is alive, that it runs this checkout and version,
that the source hasn't changed since the start, and that settings, Hermes and shortcuts are
private. Run it first when anything looks off. `FAIL source unchanged since start` means
you edited code after `start`: stop and start again.

## Drive

Read the matching file in [features/](features/README.md) first. The main commands:

| Command | What it does |
|---|---|
| `v tree` | Lists visible windows with their texts, buttons, switches and text boxes |
| `v click "Continue"` | Clicks a button or switch by the text `tree` shows |
| `v click "Download" --below "Qwen3-ASR 0.6B"` | The first such button after that label. `v type` has `--below` too |
| `v type "words"`, `v key Return` | Sends real key events to the text box |
| `v hotkey companion` | Ctrl+Alt+Space. `ask` is Ctrl+Alt+/, `escape` is Esc while Ask is open |
| `v hold dictate "words"` | Holds Right Ctrl, says the words into the PC's microphone, lets go. `v hold ask` holds Ctrl+Alt+Space. `--hands-free` taps twice and once more at the end, `--cancel` presses Esc |
| `v tap ask`, `v tap dictate --times 2` | Taps a key. Any letter works too, to prove that shortcuts still do, and so do key codes: `v tap 91+16+134` is the Copilot key |
| `v mic muted`, `v mic gone` | Takes the microphone away. `v mic on` brings it back |
| `v speak "words"` | Holds ▲, says the words in real time, lets go. `--button down` for ▼ |
| `v speak "words" --cut 20` | The Bluetooth link drops after 20 packets. `v passport on` brings the handset back. `--lose 5` loses every fifth packet once |
| `v type "a long text" --paste` | Puts text in the box at once, as Ctrl+V does. Without it, line breaks press Return |
| `v document "text" --select` | Fills the app in front. Without text, reads it |
| `v menu`, `v menu Advanced "Speak Ask answers"` | Prints the tray menu, or chooses an item |
| `v hermes reply "text"`, `v hermes offline` | Scripts the next answer, or breaks the connection |
| `v hermes fail error`, `v hermes delay 0.5`, `v hermes restart` | Makes the next answer fail (`error`, `drop`, `hang`, `deaf`, `busy`, `gone`, `stopped`), slows answers, or restarts Hermes |
| `v hermes starting 6` | Hermes was closed, and needs 6 seconds to start at the next request |
| `v hermes fail approval`, `v hermes approve` | Hermes stops to ask for permission, then gets it |
| `v hermes draw_to_explain "topic"`, `v drawing NAME` | Hermes asks for the drawing rules in the next answer; script the program with `v hermes reply`. `v drawing` tells how far the drawing is and saves a picture of it |
| `v passport off` | Turns the handset off or on |
| `v wait "text"`, `v wait --log "event pasted"` | Waits up to 10 s (`--timeout`) |
| `v open` | Starts Passport again, which shows its main window |

Add `--run NAME` to every command. Always `wait` for the result; don't sleep.

## Evidence

Proof goes to `build\verify\NAME\evidence` (ignored by git). `actions.log` there records
every command with its output and exit code.

- `v shot NAME` saves a picture and the text of every visible window. Take one before the
  action and one after. Look at the pictures. A line that ends in `BLANK` isn't proof.
- `v sent hermes|passport|paste|replace|clipboard|opened|notifications|polish` shows what left the
  app: prompts sent, handset packets, typed text. `v log` shows `bridge.log`. `v settings`
  shows the saved settings.
- A proof has the user's action, the visible result and the matching side effect. For
  dictation that is `speak`, the text in `document`, and `TYPED` in `sent passport`.
- Go through the user's path. Don't import `bridge` to call or set things directly.
- Report what a stand-in covered. "Typed into the stand-in document" is true. "Typed into
  Word" is not.

## Cleanup

```powershell
v stop --run myfix
```

It quits through the app's own `--quit` path, waits up to 15 seconds, copies the logs and
the `sent` records into `evidence` and deletes the private state. It usually takes 1 to 3
seconds. `FORCED` in the output means the app didn't quit by itself, which is a finding.
Speech workers end with the app. Evidence is never deleted.

Never stop `Passport.exe`, `passport-engine.exe` or `python.exe` by name, and don't run
`packaging\quit_passport.ps1`. Those are the user's.

## Not covered here

Say so when a change touches one of these. Don't count a run of this skill as proof.

| Area | Use instead |
|---|---|
| Handset screens and firmware logic | `python checks/render_screens.py out`, `python checks/contract.py radio handset` |
| Real Bluetooth and a real handset | `python checks/drive_passport.py COM11 state`, and the user |
| Ctrl+V into other apps, reading a selection from other apps | The user dictates into Notepad with their Passport |
| Screen snips, questions about the screen, walkthroughs | Screen capture is blocked. Unit tests in `checks/test_guide_*.py` |
| The real Right Ctrl and Ctrl+Alt+Space, and a real voice | The user, or `keyboard listening=True` in `bridge.log` for the first half |
| Computer tasks | DeepSeek Harness is hidden from the run. `python checks/render_motion.py out` films the card |
| Real Hermes answers | `v start --hermes real`, only if the user agrees: it costs money, leaves its chats in the user's Hermes, and Hermes can run commands on the PC. Quit the installed Passport first and start it again afterwards, because Hermes calls Passport's tools at one fixed address |
| Packaged `Passport.exe`, install, start at sign-in | `packaging\build.ps1`, then `dist\Passport.exe --version` |
| The user's real AI service, the real model download, VB-Cable mode | The user's **Test** button. `curl -r 0-99 -L` on the address in `bridge/speech.py` |

## Helpers

- `scripts/verify.py`: the command above. Standard library only.
- `scripts/tray_host.py`: runs inside the app process and holds the stand-ins. When a rename
  in `bridge/` breaks `start`, fix `install_stand_ins()`. It must keep every line that
  blocks Bluetooth, key injection, screen capture and the real shortcuts.
- `scripts/hermes_stub.py`: what the stand-in `hermes` command answers.
