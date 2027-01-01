# Install AI Passport for a user

Follow this file when a user asks you to set up AI Passport on their Windows
computer. At the end, a held Right Ctrl types the user's words wherever the
cursor is. With a FoloToy AI Passport, it is flashed and paired, and a held ▲
does the same.

[SETUP.md](SETUP.md) is the same install written for a person. Use it to
explain a step to the user. For development work in this repository, see the
[Develop](README.md#develop) section of the README. To run the app and prove a
change works, follow
[verify-passport](.claude/skills/verify-passport/SKILL.md).

**Ask first whether the user has a FoloToy AI Passport.** Without one, Bluetooth, Python and
the firmware file don't matter: do steps 1, 2 and 3, skip step 4, and in step 5 the user chooses
**No, use my keyboard** and holds Right Ctrl instead of ▲. In step 6, the log ends with
`event pasted` and there is no state line. Many laptops have no Right Ctrl. Then the user selects
**Use another key…** in the last setup step, or **Change dictation key…** in the app window, and
presses the key they want.

## Rules

- Run every command in PowerShell on the user's computer.
- Never ask the user to paste an API key into the chat. The user types the
  key into the **Dictation settings…** window, which stores it encrypted.
- Before you flash a Passport that has already been used, tell the user that
  flashing erases its paired computers. Flash only after they agree.
- The user types the computer name and the pairing code in the **Set up
  Passport** window. Don't click through that window for them.
- Turn on **Polish dictation with AI** only when the user asks. It sends text
  to DeepSeek.
- Ask, ▼ requests, screen snips and walkthroughs need Hermes Desktop installed,
  running, with a model set up. Without it Passport shows **Hermes is offline**.
  ▲ dictation works without Hermes.
- Don't print `hermes config show` or the Hermes `.env` file, which can
  contain keys.
- Stop and report when a check fails. Don't skip a check.

## 1. Check the computer

```powershell
[Environment]::OSVersion.Version
[Environment]::Is64BitOperatingSystem
Get-PnpDevice -Class Bluetooth -Status OK | Select-Object -First 3 FriendlyName
$python = (Get-Command py, python -ErrorAction SilentlyContinue | Select-Object -First 1).Source
if ($python) { & $python --version }
```

Continue with x64 Windows 10 or later when Windows lists at least one
Bluetooth device. You need Python only to flash from the terminal. Without
Python, use the browser flash in step 4.

If the Passport already works with another computer, don't flash it. Flashing
would erase that computer. Skip step 4. In step 5, the user presses OK on the
Passport and chooses **Pair a computer**.

## 2. Download the release

```powershell
$dir = Join-Path "$env:USERPROFILE\Downloads" ("ai-passport-" + [guid]::NewGuid())
New-Item -ItemType Directory -Path $dir -ErrorAction Stop | Out-Null
$base = "https://github.com/Kahar90/ai-passport/releases/download/v0.21.0"
$files = "Passport.exe", "ai-passport-firmware.bin"
foreach ($file in ($files + "SHA256SUMS.txt")) {
	Invoke-WebRequest "$base/$file" -OutFile "$dir\$file"
}
$sums = Get-Content "$dir\SHA256SUMS.txt"
foreach ($file in $files) {
	$actual = (Get-FileHash "$dir\$file" -Algorithm SHA256 -ErrorAction Stop).Hash
	if ($sums -notcontains "$actual  $file") { throw "Checksum mismatch for $file" }
	"$file ok"
}
```

Continue when both files print `ok`.

## 3. Know about the speech model

Passport.exe turns speech into text by itself. There is nothing to install in this step. If the
computer has no speech model yet, the setup window in step 5 offers two. Tell the user to
download **Qwen3-ASR 1.7B** (1.5 GB), or **Qwen3-ASR 0.6B** (0.9 GB) on a computer with little
memory. Dictation also works without a graphics card, only slower.

## 4. Flash the Passport

Ask the user to connect the Passport with a USB-C data cable. Find its port.
The Passport's chip reports USB vendor ID `303A`:

```powershell
$port = Get-CimInstance Win32_PnPEntity |
	Where-Object { $_.DeviceID -like "USB\VID_303A*" -and $_.Name -match "\((COM\d+)\)" } |
	ForEach-Object { $Matches[1] } | Select-Object -First 1
$port
```

If `$port` is empty, ask the user to try another cable or USB port.

Without Python, follow step 3 of [SETUP.md](SETUP.md) in Chrome or Edge.
Confirm the **Welcome** screen and go to step 5. With Python, flash the
firmware from PowerShell:

```powershell
& $python -m pip install --quiet esptool pyserial
& $python -m esptool --chip esp32c3 --port $port write_flash 0x0 "$dir\ai-passport-firmware.bin"
```

Continue when `esptool` prints `Hash of data verified.`

### Check the Passport

The firmware prints its state over USB when it receives the byte `s`:

```powershell
$read = @'
import serial, sys, time
link = serial.Serial(None, 115200, timeout=0.2)
link.port = sys.argv[1]
link.dtr = False
link.rts = False
link.open()
time.sleep(0.5)
link.reset_input_buffer()
link.write(b"s")
end = time.time() + 2
while time.time() < end:
    line = link.readline().decode("utf-8", "replace").strip()
    if line.startswith("state "):
        print(line)
        break
'@
$read | Set-Content "$dir\passport_state.py"
& $python "$dir\passport_state.py" $port
```

A freshly flashed Passport prints `screen=SETUP` and `hosts=0`. Keep the
cable connected. You use this check again in steps 5 and 6.

## 5. Pair the Passport

```powershell
Start-Process "$dir\Passport.exe"
```

The **Set up Passport** window opens. Tell the user to do these steps in it:

1. Type a name for this computer, up to 20 characters.
2. If the window asks for a speech model, select **Download** next to one and wait.
   Setup continues by itself.
3. Wait for the window to find the Passport. The Passport then shows a 6-digit
   code.
4. Type the code in the window.
5. Hold ▲ on the Passport, say a sentence, and let go. The words appear in the
   window's test box.

During pairing, the state line shows the code as `code=` with 6 digits. Read
it to the user if the Passport screen is hard to see.

If the window shows **Download Passport again**, the download is not a release
build. Go back to step 2. If no words appear at the end, ask the user to
right-click the Passport tray icon, choose **Dictation settings…** and check
that one **Speech model** is **In use**.

## 6. Confirm the install

```powershell
Get-Item "$env:LOCALAPPDATA\Programs\Passport\Passport.exe"
Get-Content "$env:LOCALAPPDATA\Passport\bridge.log" -Tail 5
if (Test-Path "$dir\passport_state.py") { & $python "$dir\passport_state.py" $port }
```

The install is done when these three things are true:

- The installed `Passport.exe` exists, and so does
  `DictationEngine\passport-engine.exe` in the same folder.
- The log ends with `event connected`, or a later dictation event such as
  `event pasted`.
- The state line shows `screen=READY`, `radio=3`, and `hosts=1`. For a
  browser flash, confirm the ready screen and a successful paste instead.

For fast dictation, keep **Type directly** selected and ask the user to
dictate for 20 seconds. Look for a new `fast_segments` event in the log. If you
see `fast_fallback` or no fast event, the computer has no graphics card that supports Vulkan, or
its driver is old. Report standard dictation separately from fast dictation. Show the user
**Remember spelling** in the tray menu, which adds a selected word to **Your words** in
**Dictation settings…**.

The setup copies the app to `%LOCALAPPDATA%\Programs\Passport`. The app adds a
Start menu shortcut and starts when the user signs in. Quit the downloaded
app from the tray, launch the installed copy from Start, and confirm it
reconnects before removing the temporary folder:

```powershell
if ((Split-Path -Parent $dir) -eq "$env:USERPROFILE\Downloads" -and
    (Split-Path -Leaf $dir) -match '^ai-passport-[a-f0-9-]{36}$') {
    Remove-Item -LiteralPath $dir -Recurse
}
```

## 7. Optional: turn on the AI features

Do this step only when the user asks for AI polishing. It needs a DeepSeek
API key.

Explain that the user's own words are sent with each AI request. Ask the user to right-click the
Passport tray icon and choose **Dictation settings…**. Under **Polish with AI** they paste their
DeepSeek key into **Key**, select **Test** and wait for **It works.** Then they turn on **Polish my
dictation**. The address `https://api.deepseek.com` and the model are filled in. Another service
works when it speaks the OpenAI chat format.

Polishing sends each transcript to DeepSeek. Audio never leaves the computer.

Ask, ▼ requests, screen snips and walkthroughs need Hermes Desktop installed,
running, with a model set up (see [Set up Hermes](#set-up-hermes)). Without it
Passport shows **Hermes is offline**. ▲ dictation works without Hermes.

**Ask with Ctrl+Alt+/** is on by default in **Advanced**. With text selected
the user holds ▼ and asks a question, or presses Ctrl+Alt+/ to open the Ask
panel and type or speak the question. With nothing selected, Ctrl+Alt+/ starts
a drag-to-capture overlay for a screen area. Answers appear in a panel, with up
to three clickable source sites when web search was used.

**Ctrl+Alt+Space** does everything that ▼ does, without a Passport: tap it to
type a request, or hold it to say one. It knows the selection and the window
in front, and the panel's first line names them.

Plain questions spoken with ▼ and typed with Ctrl+Alt+Space share Hermes
memory. In press-on/off mode, tap ▼ to start and tap again to send. In
hold mode, release ▼ to send. Answers appear as Hermes writes them.
▲ dictation, selected text, screenshots, walkthroughs and computer tasks
keep their existing routes. Passport uses the words in a voice question
to decide whether it needs screen context.

Hermes sends your requests and relevant history to the model you chose in
Hermes and keeps its memory in Hermes Desktop. If Hermes is not running,
Passport shows **Hermes is offline**.

### Set up Hermes

Do this part when the user has Hermes Desktop or wants ▼ to use Hermes, even
without the other AI features. Ask, ▼ requests, screen snips and walkthroughs
go to Hermes Desktop. Without it installed, running, with a model set up,
Passport shows **Hermes is offline**.

Ask the user to install
[Hermes Desktop](https://hermesagent.com/docs/user-guide/desktop), open it
once, connect a provider and choose a default model there. The user types any
key into Hermes, never into the chat. Hermes Desktop adds the `hermes` command.
Check the model from a new PowerShell window:

```powershell
hermes config get model.default
hermes -z "Reply with the single word OK."
```

Continue when the second command prints `OK`. It sends this one prompt to the
provider and can take 20 seconds. Don't print `hermes config show` or the
Hermes `.env` file, which can contain keys.

If the check fails with a message that the provider rejected the model, the
default model belongs to another provider. The message lists the model names
the provider accepts. Ask the user to choose one in Hermes Desktop or with
`hermes model`, or set it with `hermes config set model.default <name>`, and
run the check again. If the provider key is an environment variable, the user
signs out of Windows and back in after setting it, so that Hermes's gateway and
Passport both see it.

Hermes Desktop doesn't need to stay open. Passport talks to Hermes's gateway
and starts it when it isn't running. The first ▼ after a start takes about 15
seconds.

For computer use, the user also installs the
[DeepSeek Harness](https://www.deepseek.com/en/harness/) desktop app in the
folder its installer suggests, opens it, and signs in or adds their key there.
Then **Advanced** lists **Let Passport use my computer**. If it lists **Set up
computer use…**, Passport can't find the app. Files that a task makes go to the
**Passport** folder in the user's Documents.

To test editing by voice, the user selects a word in Notepad, holds ▼, says
"change this to hello", and lets go. The Passport shows **Updated**, and the
word changes. If the screen shows **Hermes is offline**, go through
[Set up Hermes](#set-up-hermes) again.

## If a step fails

| Symptom | Cause and fix |
|---|---|
| `esptool` can't open the port | Another program holds it. Close serial monitors and the Arduino IDE, then retry. |
| No `state` line after flashing | Unplug and reconnect the Passport, then run the check again. |
| The setup window says Windows remembers an old pairing | In **Settings > Bluetooth & devices**, remove **Passport Minutes**. Select **Try again**. |
| The log shows `connect_error` again and again | Ask the user to press a button on the Passport and keep it within a few metres. |
| **Select text first** with text selected | Ask the user to click in the field again and reselect. Terminals never support editing by voice. |
| ▼ answers don't show up, or the Passport shows **Hermes is offline** | Run the check in [Set up Hermes](#set-up-hermes). Fix the default model if it fails. |

The log at `%LOCALAPPDATA%\Passport\bridge.log` holds event names and
numbers, never the user's words. It's safe to read and quote.

## Lessons for changing the code

- After a cleanup, run the real app too, with the
  [verify-passport](.claude/skills/verify-passport/SKILL.md) skill. All 1,947
  tests once passed while **Set up Passport** couldn't open.
- Read and write `config.json` only through `bridge/config.py` (`read_raw`,
  `set_key`, `save`). It keeps a backup and the settings it doesn't know.
- Import numpy with `from .arrays import np`. A plain `import numpy` reserves
  600 MB of memory.
- **Segoe UI Variable** has no Arabic letters, and Windows then shows the words
  in the wrong order. Use plain **Segoe UI** for text that the user or Hermes
  writes.
- Tk calls from another thread wait about a second each once the window loop
  has ended. Send them to the Tk thread, and stop them when Passport quits.
- Read the body of an HTTP request before you refuse it. With unread bytes
  left, Windows resets the connection and the caller never sees the answer.
- A Tk text box takes seconds to lay out one very long line (4,000 words took
  17). `wrap_points` in `bridge/ask_panel.py` cuts long lines into rows first.
- Windows draws nothing of a window taller than 32,767 pixels. Long code and
  tables are cut in `shown_block`, and their Copy keeps everything.
- While an answer streams, draw only the newest text and only the part that
  changed. Queued redraws hold back Esc and clicks.
- A tall read-only Tk text box takes 40 ms to become writable and back. Change its words through
  a hidden second view (`_Editor` in `bridge/ask_panel.py`), and give it its full height once:
  each new height lays all of it out again. Repaint only what shows.
- Use `AskPanel._next_frame` for what moves. It turns on the 1 ms timer of Windows, which costs
  battery, and the click watch turns it off.
- The Ask panel is built before its first use. A test that changes how it is built does so before
  the app starts, or changes the panel itself.
- One spoken request can wait while Hermes answers. In `AskPanelController`,
  `interrupt()` stops the answer and drops the one that waits. Use `_settle()`
  to make room for a new request without that.
- Don't redraw the Ask panel from `after_idle`. Drawing a table calls
  `update_idletasks`, which would run that redraw in the middle. Use `after(1, …)`.
- `ui_error` in `bridge.log` names the file and line of the failed drawing work.
- Give every PyAV `AudioResampler` `threads=1`. FFmpeg otherwise starts one
  thread for each processor core, for every recording.
- Test with Latin alphabets only. Don't spend time on Arabic, Chinese or
  Japanese text.
- Drawings (`bridge/drawing`, `bridge/explain*.py`, `bridge/webview.py`): read
  [bridge/drawing/README.md](bridge/drawing/README.md) first. A COM callback object must live
  until the page closes. Freeing it inside its own call crashes some time later.
- Hermes is bad at working out places. When its drawings of some kind come out as a tangle, give
  it a tool that takes names and does the placing (`diagram()`, `f.stack()`, `engine()`), not
  more advice. Let that tool hand back the facts too (`e.order`), or Hermes makes them up.
- Run one real-Hermes test at a time. Two Passports fight over the port and Hermes loses its tools.
- Windows ransomware protection (Controlled folder access) can keep `Passport.exe` out of
  Documents. Save the user's files in `results_dir()`, which tries the folder first.
- A DeepSeek model with thinking on plans a whole drawing first: 90 seconds of nothing. "Low"
  doesn't help, only `none` does (about 9 seconds). Hermes applies a level that is set during
  a turn to the next turn, so `_Board` in `bridge/hermes_asker.py` turns it off with the
  `model_override` of a whole prompt.
- Hermes tells the model that a tool's answer is data and not to follow it (from 32
  characters). Instructions belong in the prompt. `api_text` holds what the chat should not show
  (`note` in `DesktopGateway.ask`).
- Stop a question with `prompt.cancel` and its `admission_id`. `session.interrupt` with the
  generation from `session.resume` is refused without a word, and Hermes works on for minutes.
  Look for `Interrupt requested` in Hermes's `agent.log` to see that a stop arrived.
- Hermes researches for as long as it likes: a trip plan took over eight minutes with no answer.
  `WAITING_NOTE` in `bridge/hermes_asker.py` limits that for questions from the panel.
- Hermes learns skills from its chats, also from test chats with `--hermes real`. Look in
  `%LOCALAPPDATA%\hermes\skills` when it does something that Passport never asked for.
- Raise `TOOLS_VERSION` in `bridge/passport_mcp.py` when Passport's Hermes tools change.
  It is part of the address that Hermes gets. A running Hermes lists the tools again only
  when that address changes, and gives up on Passport when Hermes started first, so
  Passport also asks for `reload.mcp` at every start.
- There are two ways in, the Passport and the keyboard with the PC's microphone. Each has its own
  `DirectSink` and `DirectControl` on one `DirectPipeline`, so a Bluetooth drop never touches what
  the PC records. `bridge/gestures.py` has the key rules and knows nothing about Windows.
- A text that tells the user what to press goes through `bridge/controls.py`. It knows whether the
  Passport, a microphone and the keys are there.
- `bridge/chord.py` says what a dictation key is and which keys are refused. Ctrl, Alt, Shift and
  Windows are only watched. Any other key is a registered hotkey, or it would also reach the app in
  front. Windows keeps some for itself (the Copilot key is Win+Shift+F23), and only for those
  `bridge/keyboard.py` puts in a hook. Every key on the PC waits for a hook, so do nothing in it but
  decide, and leave the work to `call()`.
- Windows has no news about a key that a hook kept: `GetAsyncKeyState` says it is up.
- A pressed Copilot key can open Search and take the focus although the hook kept the key. So the
  key picker finishes a press that began in it, whatever is in front.
- Raw Input has one target window per process for the keyboard. A second `RegisterRawInputDevices`
  call for it takes the dictation key away from `bridge/keyboard.py`.
- The speech engine is `engine/`, a small Rust program over transcribe.cpp. `engine\build.ps1` makes
  `engine\dist`, and `-Test` runs its tests too. `packaging\build.ps1` packs that folder and builds
  it only when it is missing, so run `engine\build.ps1` yourself after a change there.
- Passport needs nothing of the Minutes app since 0.21. Settings are in Passport's `config.json`, with
  the AI key locked by Windows (`bridge/secret.py`), and new models go to
  `%LOCALAPPDATA%\Passport\models`. Models that Minutes or Handy downloaded are used from
  `%USERPROFILE%\.cache\huggingface`. The Bluetooth name is still **Passport Minutes**: changing it
  breaks the pairings.
- The graphics driver prepares itself for 10 to 15 seconds the first time it sees a new engine file. So the
  engine works on 5 seconds of silence right after it loads (`FIRST_SILENCE`). Time a dictation only
  after that, and expect it again after every engine build.
- Programs that start from a folder with a **Low** integrity label find no graphics card on a hidden
  desktop (`icacls` shows the label), and Python there hangs as soon as it needs a temporary file. A
  sandbox once labelled this repository. Both build scripts give their own folders the normal label.
- C++ writes its source paths into the engine. `engine\build.ps1` cuts the user's folder off them,
  and `packaging/engine_archive.py` refuses an engine that still names it.
- The workspace window (chat history, file versions, Compare) was removed in 0.14.0. To bring it back, start
  from commit `5c5c52d` in the history of `main`. Its branch `parked/workspace` is gone.
- Before you delete a method that looks unused, run the tests. `DirectPipeline` calls
  `_enter_polishing` and `_enter_thinking` by name, and hides the error when one is missing.
- A test earns its place when it fails for a bug that the user would notice. Don't test constants,
  colours, exact wording, private attributes, or arguments that no caller passes.
- Many tests that fail at once usually means the wrong Python. Use one that has every package of
  `bridge/requirements.txt`. The `.venv` of the repository gets them from `build.ps1`.
- Run the tests with `python checks/run_all.py`: all of them in about 30 seconds. It runs a file
  that fails once more alone, because tests that need the keyboard focus fail when others run at
  the same time. It also sets `PASSPORT_BLOCK_KEYS=1`. Set that yourself when you run one file. A
  test once reached the real Ctrl+C code because a fake no longer covered it.
- A tray test must pass its own `save_…` functions, or it writes the user's real `config.json`.
- The verify-passport stand-ins hid two bugs for months, because they gave the document the
  keyboard whatever was in front. They now say who has it. Keep that when you add a stand-in.
- Never send keys or clicks to the user's own desktop to test Passport: another window, even
  a Windows Security prompt, can be in front. Use the `verify-passport` skill, which works on
  a hidden desktop. Its `--hermes real` option also reaches the user's own Hermes.
- The download is one file and unpacks 180 MB at every start (2 seconds, or many more after a
  restart of the PC). So the installed copy is unpacked once, by `bridge/download.py` and
  `put_in_place` in `bridge/install.py`: a small `Passport.exe` with an `app-<version>-<build>`
  folder next to it. Update it by starting the new download, not by replacing the exe.
- `passport.files` in that folder lists our files. Updates and uninstall remove only those.
- Time a start the way the user does it, through Explorer (`explorer.exe Passport.exe`). The same
  installed copy had its keys ready (`keys_ms`) after 90 ms when a script started it and after 420
  to 450 ms through Explorer. A private build on a hidden desktop took 60 ms, which users never see.
- `bridge/early.py` runs first and makes the keys listen before the rest is loaded. Keep it,
  `bridge/__init__.py` and `bridge/raw_config.py` free of `typing`, `pathlib` and `dataclasses`.
  Load only whole third-party packages on side threads: two threads that enter modules which
  import each other can see a half loaded one.
- Set sharp text (DPI) before the first window. The keyboard's hidden window counts.
- The spec leaves out three PyInstaller start hooks that cost 50 ms. Put them back before you
  use `multiprocessing` or `pkgutil`.
- Nothing may stand between a key press and the recording pill. In `refresh()` in `passport.py`
  the window comes first. The tray icon has its own thread, because each change writes an icon
  file and waits for Explorer. The stand-ins of verify-passport have no Explorer, so they don't
  show such a wait.
- `Ui.post()` wakes the Tk thread with an event. Don't go back to a short timer, and don't call
  `event_generate` from the posting thread: it waits until Tk has time.
- A character that the font doesn't have makes Windows search all fonts, 0.3 seconds the first
  time. A hidden ✓ behind a picture cost the main window that.
- Measure dictation with voices that end in 0, 150 and 300 ms of quiet, and keep the room's hiss
  steady: the verify-passport microphone gets louder when its clip ends. `bridge/fast.py`
  transcribes in a pause and during long speech, so each ending gives another number.
- Sound after an early transcription may be left out only when it is surely the empty room.
  `bridge/room.py` decides that. Compare a pause with the quietest moments of the recording, never
  with the loudest, and test with a voice that fades, followed by a softer word.
- Silence that fills the last Opus packet is not the room (`sound_ends`).
- After key up, start no run of the speech model except the last one (`ending`).
- The microphone takes about 120 ms to open, in every Windows sound system. Don't keep it open to
  save that: Windows then shows it in use, and Bluetooth headphones drop to call quality.
- The graphics card slows its clock after a second without work, and speech then takes twice as
  long. `_keep_awake()` in `bridge/fast.py` gives it silence to work on, only while the user talks.
- Fast dictation costs no more battery than the full pass, which loads the model anew each time:
  about 66 J against 57 J for 9 s of speech (package power, one Intel laptop on mains). A loaded
  model at rest used no CPU time. So don't turn it off on battery.
- Reopening a Hermes chat (`session.resume`) takes Hermes 0.1 to 0.6 seconds, and longest right
  after an answer. A chat stays open on its connection, so `DesktopGateway` asks a follow-up
  without it, and `prepare()` makes the next new chat while the user still types. Hermes hides
  empty chats and removes them later.
- To time or test against the real Hermes for free, run a private one: `HERMES_HOME` and
  `LOCALAPPDATA` in a temporary folder, a `config.yaml` with `provider: custom` and a local
  stand-in for the model, and `hermes_cli.main gateway run --sessions-only --listen 127.0.0.1:PORT`.
  Hermes writes where the time went as `Turn timing` in its `agent.log`.
- When polishing fails, the original text is typed and `polish_error` in the log says why.
- Polishing 30 letters takes DeepSeek 0.8 seconds. The connection is 0.05 of that and the way there
  and back 0.11, so nearly all of it is time inside DeepSeek. The length of the text hardly matters.
- Polishing starts at a pause, before the key is up (`polish_ahead`), so the words so far go to
  DeepSeek then, also when the user talks on or cancels. When the user lets go 0.6 seconds after
  the last word, the text is there after 0.3 seconds instead of 0.8. Within 0.3 seconds it gains
  nothing.
- To try polishing without paying for it, use the stand-in AI service of verify-passport. `v doctor`
  prints its address and key.
- Screens refresh at up to 165 Hz, so a page or window that animates needs its own limit.
- A tool of Passport costs Hermes three calls to its model: it looks the tool up, calls it and ends
  the answer. So a change to the selected text comes in the reply itself, as `<new_text>` or
  `<changes>` (`_Edit` in `bridge/hermes_asker.py`). Six changes took 5.0 seconds in the middle
  before and 3.1 after.
- Leave a connection to Hermes open after Stop. Finding Hermes again takes 1.3 seconds.
- `model_override` makes Hermes build its agent again for that turn and the next. Setting the level on
  the chat (`config.set` with `reasoning`) does so too and saves only 30 ms.
- A private Hermes installs all its packages again unless `HERMES_DISABLE_LAZY_INSTALLS=1` is set. Start
  it with the Python in `%LOCALAPPDATA%\hermes\installs\*\environments\*\venv` and `PYTHONPATH` set to
  `hermes-agent`.
- When web search in Hermes is slow or finds nothing, look at `web.search_backend`. DuckDuckGo (`ddgs`)
  is blocked on some connections.
- DeepSeek Harness: `DSH_WEB_SEARCH_PROVIDER=deepseek-search-api` makes a web search one request (0.4
  seconds instead of 1.7). The rules for using the screen come with the task, read from its
  `app.asar`, because fetching them costs a trip to DeepSeek.
- A computer task thinks before every step unless it is plain work with files or the web
  (`only_files_or_web`). Decide that at the start: DeepSeek refuses thinking that begins in the middle of a
  task. Screen control can't be tested on a hidden desktop, so nobody has shown that it works
  without thinking.
- To release: raise `__version__` in `bridge/__init__.py` and the download address in step 2 of
  this file, run every check, then `packaging\build.ps1`. Push `main` and the tag, and publish
  `Passport.exe`, both firmware files and `SHA256SUMS.txt`. Reuse the last release's firmware
  files while `firmware/` is unchanged. Then download the release and check it as step 2 does.
