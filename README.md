<img src="assets/icon.svg" width="64" height="64" alt="">

# AI Passport dictation

Talk and your words are typed on your Windows computer, wherever the cursor
is. Hold a key and talk into the computer's microphone, or hold a button on a
FoloToy AI Passport, which sends the audio over Bluetooth LE. The same small
tray app does everything either way. Passport turns the audio into text on your
computer, with no other app. On computers with a graphics card that supports Vulkan, it starts
while you speak, even through long sentences. Audio stays local. Optional
AI polishing and voice editing send text to the AI service you chose.

<img src="assets/screens/ready.png" width="160" alt="The Passport ready to talk">
<img src="assets/screens/menu-pair.png" width="160" alt="The Passport menu with Pair a computer selected">

## Set it up

You need a Windows 10 or 11 x64 computer with a microphone. A FoloToy AI
Passport (ESP32-C3) is optional. It needs a USB-C data cable and a computer with
Bluetooth.

- To install from the ready-made files, follow [SETUP.md](SETUP.md). You
  don't need to build anything.
- To have an AI coding agent install it for you, point the agent at
  [AGENTS.md](AGENTS.md).
- To build everything yourself, follow [Build from source](#build-from-source).

## Build from source

You need Python 3.12,
[ESP-IDF 5.5](https://docs.espressif.com/projects/esp-idf/en/v5.5/esp32c3/get-started/),
and for the speech engine [Rust](https://rustup.rs), the Visual Studio C++ build tools and the
[Vulkan SDK](https://vulkan.lunarg.com/sdk/home#windows).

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

`build.ps1` creates `.venv`, installs the requirements and builds `dist\Passport.exe`. The
first time, it also builds the speech engine into `engine\dist`, which takes some minutes. After a
change in `engine\`, run `.\engine\build.ps1` yourself. To run from source instead, see
[Run from source](#run-from-source).

### 3. Follow the setup window

The first start opens **Set up Passport**. It asks for a name for this
computer, asks for a speech model if there is none yet, and looks for a Passport.
Without one, choose **No, use my keyboard**. With one, type the 6-digit code that
it shows. At the end, try a first
dictation in the box that the window shows.

After setup, the app copies itself to
`%LOCALAPPDATA%\Programs\Passport`, adds a Start menu shortcut and starts when
you sign in. You can turn that off in the app window.

## Use the keyboard

| Keys | What they do |
|---|---|
| Right Ctrl | Hold it and talk. Let go and your words are typed. Press it twice quickly to keep listening without holding, and once more to finish. |
| Ctrl+Alt+Space | Tap it to type a request. Hold it to say one. |
| Ctrl+Alt+/ | Ask about the selected text. With nothing selected, drag over a part of the screen. |
| Esc | Drop what you are saying, or close the panel. |

Right Ctrl still works in shortcuts. When you press another key or click with it, Passport
drops the recording.

To dictate with another key, open the app window, select **Change dictation key…** and press the
key you want. It can be a single key such as Copilot, Right Alt or F9, or several together such as
Ctrl+Shift+D. Other apps don't get that key any more, except for Ctrl, Alt, Shift and Windows. Keys
that you need for typing work only together with Ctrl, Alt or Windows. Caps Lock and Fn can't be
used. For no key at all, right-click the tray icon and choose **Advanced → Dictation key → None**.

Passport uses the microphone that Windows has as its default. It opens the microphone when you
press the key and closes it when you let go. A recording stops by itself after 5 minutes, and
also when you lock the computer.

Right Ctrl doesn't work while a program that runs as administrator is in front. Windows
keeps its keys from other apps.

When a Passport is connected, both work. Each one waits until the other has finished recording.

## Use the Passport

| Button | What it does |
|---|---|
| ▲ | Talk. Hold it while you speak and let go to send. In **press on / off** mode, press once to start and once to send. |
| ▼ | Hold while idle to ask a question or change selected text. During dictation or pairing, cancel it. |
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
keys and buttons do, and **Set up Passport…** to pair again or pair another Passport.
The icon colour shows the status at a glance.

| Colour | Status |
|---|---|
| Green | Ready. Hold Right Ctrl or ▲ and talk. |
| Amber | Turning speech into text. |
| Red | The last dictation failed. Its audio is kept. |
| Blue | The Passport is in use on another computer, or is pairing, and the keyboard is off. |
| Grey | Waiting for the Passport, and the keyboard is off. |

While the keyboard works, Passport is ready with or without a Passport nearby. The app window
says when yours isn't connected.

### See what Passport is doing

A small pill appears at the bottom of the screen that holds the active
window, so it follows you between monitors. It never takes focus.

| You do | The pill shows |
|---|---|
| Hold Right Ctrl or ▲ and talk | **Recording** and the seconds so far |
| Let go | **Transcribing**, then **Polishing** if AI polishing is on, each with its own timer. After 5 seconds of polishing, **Use original** types the transcript without waiting. |
| Hold Ctrl+Alt+Space or ▼ and say what you want | **Listening**, **Transcribing command**, then **Thinking**. While Hermes is still busy with your last request, it shows **Next in line**. |
| Finish | **Typed** or **Updated** with the total time. A failed edit says what to do next, such as **Select text first**. |

The app window keeps the times of the last dictation or edit.

Right-click the icon for the menu. **Advanced** chooses how the text reaches
the app in front:

| | Type directly (default) | Send audio to VB-Cable |
|---|---|---|
| Extra driver | None | [VB-CABLE](https://vb-audio.com/Cable/) |
| Who turns speech into text | Passport | Another dictation app of yours, which hears the Passport as a microphone |
| What to set there | Nothing | Microphone **CABLE Output**, push-to-talk shortcut **F8**, hold mode |

### Fast local dictation

Leave **Type directly** selected. On a computer with a graphics card that supports
Vulkan, the tray app works on the audio while you talk. It pastes once after release
and keeps the speech model loaded for 30 idle minutes, also on battery. Without
such a card, or if that fails, Passport uses the complete
recording. No API key is needed.

To disable this for one session, quit the tray app and run
`Passport.exe --tray --no-fast-ac`. The console bridge still requires
`--fast-ac` to enable it.

### Polish dictation with AI

Right-click the tray icon and choose **Dictation settings…**. Under **Polish with AI**, type the key
of your DeepSeek account and select **Test**. Another service works too if it speaks the OpenAI chat
format: change its address and the model. Then turn on **Polish my dictation**, or later **Polish
dictation with AI** in the tray menu. It starts off, and needs **Advanced → Type directly**. Passport
stores the key encrypted, so that only your Windows account can read it.

Passport sends the transcript and your words to that service, including when you
recover a recording. To save time, it sends the words so far when you pause, before you let go.
So they are sent even if you then cancel. Leave polishing off for private dictation. The audio
stays local either way.

While the tray says **Polishing…**, the model is asked to remove false
starts and preserve your meaning, tone and language switches. For example,
"ask cloud code to review the diff" can become "Ask Claude Code to review
the diff." In "deploy to the cloud", the word "cloud" should stay. Check
names, numbers and commands before using them.

If the provider is offline, times out or returns an empty or incomplete
response, Passport uses the original transcript. Changing windows still prevents a paste into the
wrong app.

### Edit selected text by voice

This section says ▼. On the keyboard, hold Ctrl+Alt+Space instead, or tap it and type.

Use the Passport firmware and Windows app from the
[latest release](https://github.com/Kahar90/ai-passport/releases/latest). This
needs Hermes Desktop installed, running, with a model set up (see
[Set up Hermes](#set-up-hermes)). Without Hermes, Passport shows **Hermes is
offline** and leaves your text unchanged. ▲ dictation works without Hermes.

1. In the tray menu, choose **Advanced** and **Type directly**.
2. Highlight text in an editable Windows control. Hold ▼ and say what to
   change, for example "Make this shorter and keep the deadline."
3. Release ▼ to apply the edit. Keep the selection and focus in place.
   Press ▲ or OK while recording to cancel. With **Talk** set to press mode,
   ▼ works like ▲: press ▼ once to start and again to apply.

While Hermes is still answering, you can already hold ▼ for the next request.
It waits until the first one is done. Only one request can wait. Esc in the
Ask panel stops both. Each question shows the text it is about, and the large
panel keeps the answers about the texts before it.

Spoken ▼ edits go to Hermes Desktop, which decides whether to replace the
selected text or do something else with it. Passport carries out the
replacement with its existing code. If Hermes Desktop is not running, the Ask
panel opens with what you said and **Hermes is offline**. Start Hermes, then
select **Retry**. You don't have to say it again.

Passport transcribes the instruction locally. Passport sends the selected text
and the instruction to Hermes Desktop. Avoid selecting sensitive material.
Passport never presses Enter. The replacement is plain text and can lose
formatting.

Passport reads the selection through Windows UI Automation when the app
supports it. Other apps, such as Word, classic Outlook, and some Electron
apps, don't expose their text that way. In those apps, Passport copies the
selection with Ctrl+C. Before it pastes the edit, it copies again to confirm
that the same text is still selected. Passport restores your clipboard after
each step. A clipboard that holds an image isn't restored.

Passport refuses password fields. It never sends Ctrl+C to a terminal
window. If you see **Select text first** with text highlighted, click in the
field, select the text again, and retry.

If the target changes or Passport cannot safely paste, use **Copy last edit**
in the tray. Check the document first if a paste was slow. Use the editor's
Undo command or **Copy original** to recover the previous text. Passport
keeps only the latest edit pair in memory. Closing the app clears it.

### Ask Passport

Ask needs Hermes Desktop installed, running, with a model set up (see
[Set up Hermes](#set-up-hermes)). Without Hermes, Passport shows **Hermes is
offline**. Ask works only with **Type directly**. ▲ dictation works without
Hermes.

Spoken ▼ requests go to Hermes Desktop, which decides whether to answer,
replace your selection, run a task or show a walkthrough.

Tap Ctrl+Alt+Space anywhere to type a request. Everything that a spoken request can do, a typed
one can do too: answer, change the selected text, show you where to click or carry out a task.
The panel's first line says what the request is about, for example **Excel · B4:F28** or
**Word · 126 words**. To ask about something else, press Backspace in the empty box or click
the ×.

| In the box | What it does |
|---|---|
| Enter | Sends the request. Shift+Enter starts a new line. |
| Ctrl+Enter | Uses the answer: it replaces the selected text, or goes in at the cursor when nothing was selected. If you have moved to another place, or took the name out of the first line, it is copied instead. |
| ↑ and ↓ | Bring back your recent requests. Passport forgets them when it quits. |
| Ctrl+Shift+S | Adds a part of the screen. What you typed stays. |
| Ctrl+C | Copies the answer when no text in the box is selected. |
| Esc | Closes the panel. |

You can also hold Ctrl+Alt+Space or ▼ and say the next question. Follow-ups,
spoken or typed, refer to the same selection until the panel closes.
**Replace** puts the answer into the editable selection and **Copy** copies the
answer. A click elsewhere closes it too, unless an
answer is still coming, a drawing is up or you have typed something. You can type the next
question while Hermes answers: Enter sends it when the answer is complete.

To ask about a screen area instead of text, select nothing and press
Ctrl+Alt+/. Drag a rectangle over the part of the screen you want to ask
about; press Esc or right-click to cancel. Then type or say your question.

Ask sends the selected text, or the captured screen area as an image, to
Hermes Desktop. When a request needs the screen, such as “what does this error mean?”,
Passport also sends a picture of the window that the panel names. Remove the name to keep it out. When an answer uses the web, up to three source sites appear
under the answer. Click a site to open it in your browser. Audio never leaves
the computer.

### See it drawn on your screen

Ask Passport to draw something, or to show it in 3D: “Draw how DNS finds a website”, “How
does a jet engine work? Show me in 3D”, “Compare these numbers in a chart”. Passport draws
the answer on your screen step by step, next to the Ask panel, with a caption for each
step. Hermes can also choose to draw when a picture explains better than words. The first
stroke usually takes about ten seconds.

- Turn on **Advanced → Speak Ask answers** to hear each step in a Windows voice.
- Drag a 3D model to turn it. Click one of its parts to ask what it does.
- Ask a follow-up to change the drawing or add to it, such as “make the fan red”.
- **Play again** repeats it. **Save picture** puts a PNG in **Documents\Passport**.
- Esc or a new conversation takes the drawing away. The words stay in the panel.

The drawing gets no network access and leaves your clicks to the app below it, except on
the 3D models and buttons. It is left out of screenshots and screen sharing. It needs the
Microsoft WebView2 runtime, which Windows 11 includes. Without it you get the answer in
words.

### One memory for every Ask

Spoken ▼ requests go to Hermes Desktop, which holds the memory. In
press-on/off mode, tap ▼ to start and tap again to send. In hold mode, release
▼ to send. Answers appear as Hermes writes them.
Hermes decides whether to answer, replace your selection, run a task or show a
walkthrough. Passport uses the words in a voice question to decide whether it
needs screen context.

Hermes sends your requests and relevant history to the model you chose in
Hermes and keeps its memory in Hermes Desktop. If Hermes is not running,
Passport shows **Hermes is offline**.


### Talk to Hermes Desktop

Every spoken ▼ request goes to the installed Hermes Desktop app when it is
running. There is no setting to turn on. Passport
copies its **Passport Voice** plugin into Hermes Desktop's plugins folder and
sends the transcript through Hermes's local gateway, showing the answer as it
streams. When Hermes Desktop is in front, Passport uses the focused chat.
Otherwise it uses the chat you linked from the command palette (Ctrl+K,
**Passport: Link this chat**). With no linked chat, each new Passport
conversation starts a new Hermes chat, and Hermes names it after the first
question. Follow-ups, whether spoken with ▼ or typed in the Ask panel, stay
in that conversation's chat. Hermes's memory carries across chats.

Hermes decides what to do with the request. It can answer, replace the text
you selected, run a task on your computer, or show you a walkthrough. When
you selected text, Passport sends it along and lets Hermes replace it. When
the request needs the screen, Passport sends a picture of the window. A plain
question never sends a picture. Passport carries out whatever Hermes asks for
with its existing code.

If Hermes isn't running, Passport starts it in the background. Your request waits, the
panel says **Hermes is starting**, and Esc cancels. If Hermes can't start, Passport shows
**Hermes is offline** instead of answering.

▲ dictation keeps its existing route and works without Hermes.


### Walk through a task with Passport

This needs Hermes Desktop installed, running, with a model set up (see
[Set up Hermes](#set-up-hermes)). Without Hermes, Passport shows **Hermes is
offline**. Select **Type directly** under **Advanced**. Open the app you want
help with and clear any text selection. Hold ▼ and say “Show me how to freeze
the top row in Excel.” Release ▼ to see the first step. You can also ask in
Indonesian.

A request that starts with "show me how" goes straight to the walkthrough.
Other spoken requests go to Hermes Desktop, and Hermes can start a
walkthrough too when the request is about doing something on screen.

Passport reads the names of the controls in the window from Windows
accessibility information, and DeepSeek picks the one to click. For a control
that isn't in that list, Passport looks for it with local text recognition. If
it finds one clear match, it points to it. You click the control yourself. Passport then looks at the window again and
shows the next step, including in a menu or dialog that the click opened. If
the match is unclear, use the written directions or say “I don't see it.”
On a second display that uses different scaling, follow the written
directions. Passport doesn't point there. Sometimes a “How do I” question
gets an ordinary written answer. Say “Show me how” to ask for the steps.

- If nothing is highlighted, do the step and choose **Next step**.
  **Check step** verifies the current step. Hold ▼ to ask a follow-up.
  If Passport couldn't verify a step, say “Try again.” Press Esc before
  asking about a different topic.
- Turn on **Advanced → Speak Ask answers** to hear answers in a Windows
  voice. Speech is off by default. Asking another question interrupts it.
- Choose **Hands-free…** and confirm to use the PC microphone between
  answers. Wait for **Listening on PC…** before speaking. Switching apps,
  12 seconds without speech or a two-minute session limit ends listening.
  **Stop** ends hands-free mode. Esc closes the panel.

Close or move private content before asking. DeepSeek may receive your
question, a fresh image of the screen area occupied by the app, including
anything covering it, and the names of the controls in it. Each click on a
highlighted control sends a new image and list. Audio stays on the PC.

Guidance never clicks for you. To hand the goal to computer use, type
“Do it for me” in the panel or hold ▼ and say it. Computer use gets your goal
and the controls you already clicked, so it continues from there. This requires
[computer use](#do-things-on-your-pc) and its permissions. The hands-free
microphone cannot start a task.

### Do things on your PC

Install the [DeepSeek Harness](https://www.deepseek.com/en/harness/) desktop
app, and sign in to it or add your DeepSeek key there. Passport can then carry out a task on your
computer.

Hold ▼ and say what to do, for example "open Notepad and write a shopping
list", or type it in the Ask panel. The first task asks for permission.
Press ▲ or click **Stop** to end a task. Say "in the background" to keep
working while Passport carries on.

Spoken ▼ task requests go to Hermes Desktop. Hermes decides whether to run a
task on your computer, and Passport carries it out with its existing code. If
Hermes Desktop is not running, Passport shows **Hermes is offline**.

When you ask for a comparison, a review or a report, the result appears on
the task card. Click **Copy** to keep it. To get it in a document, name the
app, for example "write the summary in Notepad". Hold ▼ while a task runs to
add to it or correct it. After 10 minutes of work the card shows what Passport
found so far.

While a task works in an app, a glow surrounds the window and a second pointer
shows each click. Your own pointer usually stays where it is. The glow does not appear
in screenshots.

When something blocks a task that is yours to handle, such as a sign-in, a
CAPTCHA or a company notice, the card says **Waiting for you**. Clear it, then
click **Continue**, or hold ▼ and say what to do instead. The task waits up to
30 minutes.

DeepSeek Harness runs every task. It can read and change files and run
commands on your computer. Passport asks for your permission once, and then
once for each app. It remembers both, so later tasks start right away. To be
asked about every app again, choose **Forget allowed apps** in the tray under
**Advanced**. DeepSeek Harness is told not to send, buy, or delete anything
you didn't ask for, but Passport does not block those clicks, so watch tasks
that involve them.

DeepSeek sees the windows a task works in, as screenshots and accessibility
text. Audio never leaves the computer. Turn computer use off in the tray under
**Advanced** with **Let Passport use my computer**.

### Office work and diagrams with skills

Passport can also work on open Excel workbooks, open PowerPoint decks, and
draw.io diagrams with scripts and your Claude skills.

Right-click the tray icon and open **Skills → Add skill…** to import a `.zip`
or `.skill` archive into `%LOCALAPPDATA%\Passport\skills`. You can invoke a
skill by name in your request or set a default skill per app under **Skills**
(PowerPoint defaults to `huawei-customer-deck` when installed).

Passport saves a backup copy of an open workbook before an Excel task.

Every file that a task makes goes to the **Passport** folder in your Documents:
workbooks, decks, diagrams, reports and notes. The finished card offers **Open**.
If Windows ransomware protection keeps Passport out of Documents, the **Passport**
folder is in your user folder instead (`%USERPROFILE%\Passport`).
Passport never overwrites a file there, and your original stays as it was.

### Remember a spelling

Select a correctly spelled word or short name (up to 60 characters) in
an editor. Right-click the Passport tray icon and choose **Remember spelling**.
Passport adds it to **Your words** in **Dictation settings…**, for dictation and optional AI polishing.
Terminals are unsupported.

## Troubleshooting

| You see | Do this |
|---|---|
| **Waiting for Passport** | Press any button on the Passport. Keep it within a few metres. To use the keyboard, right-click the tray icon, open **Advanced** and turn on **Type directly** and a **Dictation key**. |
| Right Ctrl does nothing | Your keyboard may not have the key. Select **Change dictation key…** in the app window and press another one. |
| **This PC's microphone gives no sound** | Turn the microphone on in **Settings > System > Sound**, or with the key on your keyboard. |
| **Passport can't use this PC's microphone** | Turn on **Let desktop apps access your microphone** in **Settings > Privacy & security > Microphone**. |
| Ctrl+Alt+Space does nothing | Another program may use it. Passport says so when it starts. Close that program and start Passport again. |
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
| `engine/` | The speech engine: a small Rust program that holds the speech model |
| `passport.py` | Tray app entry point |
| `packaging/` | PyInstaller build of `Passport.exe` |
| `checks/` | Tests and tools |
| `PROTOCOL.md` | The Bluetooth protocol shared by the firmware and the bridge |

Run the tests:

```powershell
python checks/contract.py
.\.venv\Scripts\python.exe checks/run_all.py
```

`contract.py` compiles and runs the firmware logic tests in C on your computer
(it needs a C compiler: `zig cc`, or `cc` set in `CC`).

`run_all.py` runs every test in about 30 seconds, several files at a time. Add words to run
only the files with those words in their name, for example `run_all.py polish keyboard`. It
sets `PASSPORT_BLOCK_KEYS`, which stops a test that has a mistake from pressing real keys in
the app that you have in front. Set it yourself when you run one test file with `unittest`.

See every Passport screen without a device:

```powershell
python checks/render_screens.py out
```

It compiles the real `firmware/main/device.c` with LVGL, presses the buttons,
checks which screen each press reaches, and writes one PNG per screen to
`out`. It also refreshes the pictures in `assets/screens` that the setup
window uses.

Film a spoken task without opening a window:

```powershell
.\.venv\Scripts\python.exe checks/render_motion.py out
```

It plays the real orb and task card on a virtual clock. It writes `flow.mp4`
and `sheet.png` to `out` and prints the largest change between two frames. Add
`--background` for a background task, or `--still` for the same flow without
motion.

Drive a real Passport from your computer over its USB cable:

```powershell
python -m pip install pyserial
python checks/drive_passport.py COM11 ok down down ok wait:5 down
```

The firmware has a USB test console. It takes button presses from the cable
and prints a line each time the screen, menu row, talk mode or connection
changes. The example opens the menu, chooses **Talk**, waits, and presses ▼.
Use the port that Device Manager shows for the Passport.

To quit a running Passport from a script (before an update, release or
rebuild), run `.\packaging\quit_passport.ps1`. It asks Passport to quit like
the tray's Quit and forces it only after 15 s.

## License

The drawings use the draw-stage engine of
[OpenClicky](https://github.com/prasanthsasikumar/openclicky) and three.js, both under the
MIT license, and Microsoft's WebView2 loader. See [bridge/drawing](bridge/drawing/README.md).

The speech engine uses [transcribe.cpp](https://crates.io/crates/transcribe-cpp) and began as part of
[Handy](https://github.com/cjpais/Handy), both under the MIT license. See `engine/LICENSE.txt`.

`firmware/` includes the FoloToy board support code under the MIT license in
`firmware/LICENSE`.
