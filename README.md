<img src="assets/icon.svg" width="64" height="64" alt="">

# AI Passport dictation for Minutes

Talk into a FoloToy AI Passport and your words are typed on your Windows
computer, wherever the cursor is. The Passport records and sends the audio
over Bluetooth LE. A small tray app receives it, and
[Minutes](https://github.com/Kahar90/minutes) turns it into text on your
computer. Audio stays on your computer. If you turn on AI polishing,
Minutes sends the transcript to your configured AI provider.

<img src="assets/screens/ready.png" width="160" alt="The Passport ready to talk">
<img src="assets/screens/menu-pair.png" width="160" alt="The Passport menu with Pair a computer selected">

## What you need

- A FoloToy AI Passport (ESP32-C3) and a USB-C data cable.
- A Windows 10 or 11 computer with Bluetooth.
- [Minutes](https://github.com/Kahar90/minutes), installed on that computer.
- To build: Python 3.12 and [ESP-IDF 5.5](https://docs.espressif.com/projects/esp-idf/en/v5.5/esp32c3/get-started/).

## Set it up

### 1. Flash the firmware

Connect the Passport with the USB-C cable. Find its port in Device Manager
under **Ports (COM & LPT)**, for example `COM5`. In an ESP-IDF terminal, run:

```powershell
cd firmware
idf.py build
idf.py -p COM5 flash
```

The Passport restarts and shows **Welcome**. It is now waiting for a computer.

### 2. Build and start the Windows app

```powershell
.\packaging\build.ps1
.\dist\Passport.exe
```

`build.ps1` creates `.venv`, installs the requirements and builds
`dist\Passport.exe`. To run from source instead, see
[Run from source](#run-from-source).

### 3. Follow the setup window

The first start opens **Set up Passport**. It asks for a name for this
computer, checks that Minutes is installed, and finds the Passport. When the
Passport shows a 6-digit code, type it in the window. At the end, try a first
dictation in the box that the window shows.

After setup, the app copies itself to
`%LOCALAPPDATA%\Programs\Passport`, adds a Start menu shortcut and starts when
you sign in. You can turn that off in the app window.

## Use the Passport

| Button | What it does |
|---|---|
| ▲ | Talk. Hold it while you speak and let go to send. In **press on / off** mode, press once to start and once to send. |
| ▼ | Hold while idle to edit selected text when voice editing is enabled. During dictation or pairing, cancel it. |
| OK | Open the menu. |
| Any button while the screen is off | Wake the Passport. This press does nothing else. |

In the menu, ▲ and ▼ move and OK chooses:

- **A computer name**: switch to that computer. A check mark shows the one in use.
- **+ Pair a computer**: add another computer. The Passport lets go of the
  current computer for 60 seconds so that the new one can pair.
- **Talk: hold button** or **Talk: press on / off**: choose how ▲ records. The
  Passport remembers your choice.
- **Close**: leave the menu. It also closes by itself after 15 seconds.

The Passport remembers up to 3 computers. A recording stops by itself after 5
minutes. If a dictation fails, the computer keeps the audio. Choose
**Recover last dictation** in the tray app to try it again.

## Use the tray app

Click the tray icon to open the app window. It shows the status, what the
buttons do, and **Set up Passport…** to pair again or pair another Passport.
The icon colour shows the status at a glance.

| Colour | Status |
|---|---|
| Green | Ready. Hold ▲ and talk. |
| Amber | Turning speech into text. |
| Red | The last dictation failed. Its audio is kept. |
| Blue | The Passport is in use on another computer, or is pairing. |
| Grey | Waiting for the Passport. Press any button on it to wake it. |

Right-click the icon for the menu. **Advanced** chooses how the text reaches
Minutes:

| | Type directly (default) | Send audio to VB-Cable |
|---|---|---|
| Extra driver | None | [VB-CABLE](https://vb-audio.com/Cable/) |
| How Minutes gets audio | A finished recording file | A live virtual microphone |
| Delay after you let go | Higher: Minutes loads its model for each recording | Lower: the running Minutes app already has its model loaded |
| Minutes settings | No changes | Microphone **CABLE Output**, push-to-talk shortcut **F8**, hold mode |

Start with **Type directly**. If the delay bothers you, install VB-CABLE and
switch.

### Polish dictation with AI

In Minutes, enable post-processing and configure a provider, model and API
key. Use a build of Minutes that supports `--post-process --json`. In
Passport, select **Advanced** and **Type directly**. Then right-click the
tray icon and check **Polish dictation with AI**. It starts off and takes
effect on the next dictation without reconnecting Bluetooth.

Minutes sends the transcript to your chosen provider, including when you
recover a recording. Leave polishing off for private dictation. The audio
stays local either way.

While the tray says **Polishing…**, Minutes asks the model to remove false
starts and preserve your meaning, tone and language switches. For example,
"ask cloud code to review the diff" can become "Ask Claude Code to review
the diff." In "deploy to the cloud", the word "cloud" should stay. Check
names, numbers and commands before using them.

If the provider is offline, times out or returns an empty or incomplete
response, Passport uses the original transcript. Older Minutes builds also
give you the original. Changing windows still prevents a paste into the
wrong app.

### Edit selected text by voice

Use the matching Passport firmware and Windows app. In Minutes, choose the
official DeepSeek provider with an OpenAI-compatible endpoint, model, and API
key. The Minutes executable must support `--edit-selection --json`. If your
installed Minutes is older, launch Passport with the matching engine.

```powershell
.\dist\Passport.exe --tray --minutes-exe "$PWD\dist\DictationEngine\minutes.exe"
```

1. In the tray menu, choose **Advanced** and **Type directly**. Enable
   **Edit selected text by voice**. Voice editing is separate from polishing.
2. Highlight text in an editable Windows control. Hold ▼ and say what to
   change, for example "Make this shorter and keep the deadline."
3. Release ▼ to apply the edit. Keep the selection and focus in place.
   Press ▲ or OK while recording to cancel. Editing always uses hold mode.

Minutes transcribes the instruction locally. It sends the selected text and
the instruction to DeepSeek. Avoid selecting sensitive material. Passport
never presses Enter. The replacement is plain text and can lose formatting.

Passport needs Windows UI Automation to identify a single editable selection.
Password fields and controls that do not expose the required selection and
read-only information are unsupported. If you see **Select text first** with
text highlighted, try a different editor.

If the target changes or Passport cannot safely paste, use **Copy last edit**
in the tray. Check the document first if a paste was slow. Use the editor's
Undo command or **Copy original** to recover the previous text. Passport
keeps only the latest edit pair in memory. Closing the app clears it.

## Troubleshooting

| You see | Do this |
|---|---|
| **Waiting for Passport** | Press any button on the Passport. Keep it within a few metres. |
| **In use on another computer** | On the Passport, press OK and choose this computer. |
| **Not set up with this computer** | In the app window, choose **Set up Passport…**. |
| Setup says Windows still remembers an old pairing | Open **Settings > Bluetooth & devices**, remove **Passport Minutes**, and choose **Try again**. |
| The Passport says **That computer isn't paired** | Press OK, choose **+ Pair a computer**, and run setup on that computer. |

The app writes a log to `%LOCALAPPDATA%\Passport\bridge.log`. It holds event
names and numbers, never your words.

## Run from source

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r bridge\requirements.txt
.\.venv\Scripts\python.exe -m bridge --self-test
.\.venv\Scripts\pythonw.exe passport.py
```

`python -m bridge --help` lists the options for running the receiver in a
terminal, for example `--list` and `--diagnose`.

## Develop

| Folder | Contents |
|---|---|
| `firmware/` | ESP32-C3 firmware: recording, Opus encoding, BLE, the screens and the menu |
| `bridge/` | Windows receiver, setup flow and app windows |
| `passport.py` | Tray app entry point |
| `packaging/` | PyInstaller build of `Passport.exe` |
| `checks/` | Tests and tools |
| `PROTOCOL.md` | The Bluetooth protocol shared by the firmware and the bridge |

Run the tests:

```powershell
python checks/contract.py
.\.venv\Scripts\python.exe -m unittest discover -s bridge/tests
.\.venv\Scripts\python.exe -m unittest checks.test_launcher
```

`contract.py` compiles and runs the firmware logic tests in C on your computer
(it needs a C compiler: `zig cc`, or `cc` set in `CC`) and runs the bridge
tests.

See every Passport screen without a device:

```powershell
python checks/render_screens.py out
```

It compiles the real `firmware/main/device.c` with LVGL, presses the buttons,
checks which screen each press reaches, and writes one PNG per screen to
`out`. It also refreshes the pictures in `assets/screens` that the setup
window uses.

Drive a real Passport from your computer over its USB cable:

```powershell
python -m pip install pyserial
python checks/drive_passport.py COM11 ok down down ok wait:5 down
```

The firmware has a USB test console. It takes button presses from the cable
and prints a line each time the screen, menu row, talk mode or connection
changes. The example opens the menu, chooses **Talk**, waits, and presses ▼.
Use the port that Device Manager shows for the Passport.

## License

`firmware/` includes the FoloToy board support code under the MIT license in
`firmware/LICENSE`.
