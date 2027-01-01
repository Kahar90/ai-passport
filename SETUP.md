# Set up AI Passport on Windows

This guide takes a Windows computer to your first dictation, with or without a
FoloToy AI Passport. Plan for about 5 minutes without one and 20 with one. You
don't need to build anything.

If you'd rather have an AI coding agent do the install, give it this
repository and ask it to follow [AGENTS.md](AGENTS.md). You still type the
pairing code yourself.

## What you need

- A Windows 10 or 11 x64 computer with a microphone.
- Optional: a FoloToy AI Passport (ESP32-C3), and for it a USB-C data cable,
  Bluetooth, and Chrome or Edge to flash it from the browser. A charge-only
  cable doesn't work.
- Optional: a [DeepSeek API key](https://platform.deepseek.com/api_keys), for
  AI polishing, editing by voice, questions and computer use.
- Optional: the [DeepSeek Harness](https://www.deepseek.com/en/harness/)
  desktop app, for computer use.
- Optional: [Hermes Desktop](https://hermesagent.com/docs/user-guide/desktop)
  with a working default model, so ▼ requests go to Hermes and its memory.
  See [Set up Hermes](#set-up-hermes).

**No FoloToy Passport?** Download only `Passport.exe` in step 1 and skip step 3.

**Adding a second computer?** Follow [Add another computer](#add-another-computer)
instead of steps 1 to 4.

## 1. Download the files

From the [latest release](https://github.com/Kahar90/ai-passport/releases/latest),
download these two files:

| File | What it is |
|---|---|
| `Passport.exe` | The Windows app. It turns your speech into text on your computer |
| `ai-passport-firmware.bin` | The Passport firmware |

The app is unsigned. Before opening it, compare the SHA-256 hashes
with `SHA256SUMS.txt` from the same release. In PowerShell, run
`Get-FileHash .\Passport.exe, .\ai-passport-firmware.bin`
in the download folder. Stop if a hash differs.

## 2. Know which speech model you want

Passport turns speech into text on your computer. It needs a speech model for that, and the setup
window in step 4 offers two:

- **Qwen3-ASR 1.7B** (1.5 GB) is the best choice for most computers.
- **Qwen3-ASR 0.6B** (0.9 GB) is for a computer with little memory.

If you already have one of them from the Minutes or Handy app, Passport uses it and downloads
nothing. To change the model later, right-click the Passport tray icon and choose
**Dictation settings…**.

Leave Passport on **Advanced → Type directly**. On a computer with a graphics card that supports
Vulkan, Passport works on your speech as you talk and keeps the speech model loaded for 30 idle
minutes, also on battery. Integrated Intel graphics can work. On other computers, it transcribes
after release. Both are local and need no API key.

**Already have Passport?** Quit it in the tray and start the new download. It updates the
installed copy by itself. Keep your existing pairing and skip steps 3 and 4. Up to 0.20, Passport
used the settings of the Minutes app. The first start of a newer one copies the speech model
choice, your words and the AI key from there. After that Passport needs nothing of Minutes except
a speech model that Minutes downloaded, in `%USERPROFILE%\.cache\huggingface`.

To update the firmware of a Passport that runs 0.2.0 or later without
losing its paired computers, download `ai-passport-firmware-update.bin`
from the release and write it at `0x10000` instead of `0x0`. Use the
Passport's port from Device Manager, for example `COM5`:

```powershell
py -m pip install esptool
py -m esptool --chip esp32c3 --port COM5 write_flash 0x10000 ai-passport-firmware-update.bin
```

## 3. Flash the Passport

**Flashing erases remembered computers.** Only continue if you are ready to
pair again.

1. Connect the Passport to the computer with the USB-C cable.
2. In Chrome or Edge, open the
   [Espressif web flasher](https://espressif.github.io/esptool-js/).
3. Set **Baudrate** to `460800` and select **Connect**.
4. Choose the Passport's port, for example **USB JTAG/serial debug unit**, and
   select **Connect**.
5. In the file row, set **Flash Address** to `0x0` and choose
   `ai-passport-firmware.bin`.
6. Select **Program** and wait until the log says the flash finished.
7. Unplug the Passport, plug it back in, or press its reset button.

The Passport restarts and shows **Welcome**. It's now waiting for a computer.

Flashing this file erases the computers that the Passport remembers. After a
reflash, pair each computer again.

To flash from a terminal instead, install `esptool` and run it with the
Passport's port from Device Manager, for example `COM5`:

```powershell
py -m pip install esptool
py -m esptool --chip esp32c3 --port COM5 write_flash 0x0 ai-passport-firmware.bin
```

## 4. Set up the computer

1. Run `Passport.exe`. The **Set up Passport** window opens.
2. Type a name for this computer, up to 20 characters. The Passport shows it
   in its menu.
3. If the window asks for a speech model, select **Download** next to one and wait.
   Setup continues by itself.
4. **Without a Passport**, choose **No, use my keyboard**. **With one**, wait until
   the window finds it. The Passport then shows a 6-digit code. Type that code in
   the window.
5. Try the first dictation in the box that the window shows. Hold Right Ctrl, or
   ▲ on the Passport, talk, and let go.

If your keyboard has no Right Ctrl key, select **Use another key…** in that window and
press the key you want, for example Copilot or Right Alt. To change it later, select
**Change dictation key…** in the app window. You can pair a Passport at any time later
with **Set up Passport…**.

After setup, the app copies itself to `%LOCALAPPDATA%\Programs\Passport`,
adds a Start menu shortcut, and starts when you sign in. You can turn off the
sign-in start in the app window. Quit the downloaded app from the tray and
open Passport from Start. Once it reconnects, delete the downloaded copy.

### Add another computer

A Passport that already works with one computer needs no flashing. Flashing it
would erase the first computer.

1. On the new computer, download `Passport.exe` from the
   [latest release](https://github.com/Kahar90/ai-passport/releases/latest) and
   run it.
2. Type a name for this computer and choose a speech model, as above.
3. When the window asks for pairing mode, press **OK** on the Passport and
   choose **Pair a computer**.
4. Type the 6-digit code in the window.
5. For questions and computer use, do step 5 and
   [Do things on your PC](#do-things-on-your-pc) on this computer too. Keys,
   skills, allowed apps and custom words don't move between computers.

To switch computers later, press **OK** on the Passport and pick one.

## 5. Optional: turn on the AI features

AI polishing cleans up each dictation. It sends the text and your saved words to
DeepSeek with the settings below. Audio stays local. Leave polishing off to
keep dictation local.

Ask, ▼ requests, screen snips and walkthroughs need Hermes Desktop installed,
running, with a model set up (see [Set up Hermes](#set-up-hermes)). Without
Hermes, Passport shows **Hermes is offline**. ▲ dictation works without Hermes.

1. Right-click the Passport tray icon and choose **Dictation settings…**.
2. Under **Polish with AI**, paste your DeepSeek API key into **Key**. The address and the model
   are filled in. Passport stores the key encrypted, so that only your Windows account can read it.
3. Select **Test** and wait for **It works.**
4. Turn on **Polish my dictation** and select **Done**.

Polishing needs **Advanced → Type directly**. To turn it off and on later, use **Polish dictation
with AI** in the tray menu.

On the keyboard, tap Ctrl+Alt+Space to type a request or hold it to say one. It
does everything that ▼ does. Ctrl+Alt+/ asks about the selected text, or about a
part of the screen when nothing is selected.

Questions spoken with ▼ and typed with Ctrl+Alt+Space share Hermes
memory. In press-on/off mode, tap ▼ to start and tap again to send. In
hold mode, release ▼ to send. Answers appear as Hermes writes them.
▲ dictation, selected text, screenshots, walkthroughs and computer tasks
keep their existing routes. Passport uses the words in a voice question
to decide whether it needs screen context.

### Set up Hermes

Ask, ▼ requests, screen snips and walkthroughs go to Hermes Desktop. Without
Hermes Desktop installed, running, with a model set up, Passport shows
**Hermes is offline**.

1. Install [Hermes Desktop](https://hermesagent.com/docs/user-guide/desktop)
   and open it.
2. Connect a provider, such as DeepSeek, and choose a default model.
3. Open a new PowerShell window and run:

   ```powershell
   hermes -z "Reply with the single word OK."
   ```

   Hermes answers `OK` within about 20 seconds.

If Hermes says the provider rejected the model, choose one of the model names
it lists, in Hermes Desktop or with `hermes model`, and run the check again. If
you keep your key in an environment variable, sign out of Windows and back in
after you set it.

You can close Hermes Desktop afterwards. Passport starts Hermes in the
background when it needs it. The first ▼ after that takes about 15 seconds.

## Let Passport walk you through a task

Passport can show you where to click in Excel, PowerPoint, Word, draw.io or a
cloud console, one step at a time. This needs Hermes Desktop installed,
running, with a model set up (see [Set up Hermes](#set-up-hermes)). Without
Hermes, Passport shows **Hermes is offline**. Finish step 5 with **Type
directly** selected. You can leave polishing off. No firmware update is
needed.

Move private content away from the app first. Passport may send DeepSeek
your question and an image of that part of your desktop, including windows
on top of the app.

1. Open Excel, clear any text selection, hold ▼ and say “Show me how to
   freeze the top row.” Release ▼.
2. Click the highlighted control yourself. Passport sends a new image and
   shows the next step. If it doesn't continue, choose **Next step**. If you
   can't find the control, hold ▼ and say “I don't see it.”
3. Press Esc to close the guide.

For spoken answers, turn on **Advanced → Speak Ask answers**. To ask
follow-ups using your PC microphone, choose **Hands-free…** in the guide
and confirm. Choose **Stop** to end listening. See the
[walkthrough controls](README.md#walk-through-a-task-with-passport).

## Do things on your PC

Passport can carry out a task on your computer, such as opening Notepad and
writing a shopping list. To set it up on a computer:

1. Set up Hermes as in step 5. It understands what you ask for.
2. Install the desktop app from
   [DeepSeek Harness](https://www.deepseek.com/en/harness/). Keep the folder
   that its installer suggests.
3. Open it once and sign in, or add your DeepSeek API key there. You can then
   close it.
4. Right-click the Passport tray icon and open **Advanced**. **Let Passport use
   my computer** is now in the list. If you see **Set up computer use…**
   instead, Passport can't find the app.

Hold ▼ and say what to do, or type it in the Ask panel. The first task asks
for permission. Press ▲ or click **Stop** to end a task. Say "in the
background" to keep working while Passport carries on. A report or comparison
appears on the task card, where **Copy** keeps it. A task can also read and
change files and run commands. Passport asks for permission once, then once for
each app, and remembers it. **Forget allowed apps** in the tray under
**Advanced** resets the apps. Files that a task makes go to the **Passport**
folder in your Documents. If the card says **Waiting for you**, clear what
it describes and click **Continue**. DeepSeek sees the windows a task works in, as
screenshots and accessibility text; audio never leaves the computer.
You can turn computer use off in the tray under **Advanced** with **Let
Passport use my computer**.

## Use it

On the keyboard:

| Keys | What they do |
|---|---|
| Right Ctrl | Hold, talk, and let go. Your words appear at the cursor. Press it twice to keep listening, and once more to finish. |
| Ctrl+Alt+Space | Tap to type a request, or hold to say one. Select text first to ask about it or change it. |
| Esc | Drop what you are saying. |

On the Passport:

| Button | What it does |
|---|---|
| ▲ | Hold, talk, and let go. Your words appear where the cursor is. |
| ▼ | Select text, hold ▼, say how to change it, and let go. Passport replaces the selected text. In press mode, press ▼ to start and again to finish, like ▲. |
| OK | Open the menu. Use it to switch computers or pair another computer. |

To save a spelling, select the correct word or name in an editor, then
right-click the tray icon and choose **Remember spelling**. It is then under **Your
words** in **Dictation settings…**. To undo a voice edit, use the editor's **Undo** command.
For everything else,
see the [README](README.md#use-the-passport).

## If something doesn't work

| You see | Do this |
|---|---|
| The web flasher lists no port | Use a data cable. Try another USB port. |
| **Download Passport again** in the setup window | Your Passport.exe was built without the speech engine. Download it from the release page. |
| **Hermes is offline** on the Passport | Install and open Hermes Desktop, set a default model, and run the check in [Set up Hermes](#set-up-hermes). |
| **Sign in to DeepSeek Harness first** | Open the DeepSeek Harness app, sign in or add your API key, and ask again. |
| **Waiting for Passport** | Press any button on the Passport. Keep it within a few metres. |
| Right Ctrl does nothing | Select **Change dictation key…** in the app window and press another key. For a message about the microphone, see the [README](README.md#troubleshooting). |
| Setup says Windows still remembers an old pairing | Open **Settings > Bluetooth & devices**, remove **Passport Minutes**, and select **Try again**. |
| **Select text first** with text selected | Click in the text field again, select the text, and retry. In a terminal, voice editing is off on purpose. |
| ▼ answers don't show up, or the Passport shows **Hermes is offline** | Run the check in [Set up Hermes](#set-up-hermes) and fix the default model. |
| Dictation text doesn't appear | Check that there is a speech model. Right-click the tray icon, choose **Dictation settings…** and look under **Speech model**. |
| Long sentences still take a while | Dictate for 20 seconds and look for `fast_segments` in the log. `fast_fallback` means Passport used the complete recording. Talking and transcribing at the same time needs a graphics card that supports Vulkan, so update its driver. |

The app writes a log to `%LOCALAPPDATA%\Passport\bridge.log`. The log holds
event names and numbers, never your words.
