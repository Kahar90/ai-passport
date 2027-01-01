# First-run setup

On the first start, Passport opens **Set up Passport**. The user names the computer, pairs
the handset with a 6-digit code and tries a dictation. They can also go on without a Passport.

## Sub-features

- `setup-name` saves the computer name.
- `setup-model` downloads a speech model when there is none.
- `setup-pair` pairs with the code on the handset.
- `setup-wrong-code` explains a wrong code and offers `Try again`.
- `setup-skip` finishes with the keyboard, without a Passport.
- `setup-again` opens the same window later.

## How to get to it (user POV)

- Start Passport for the first time.
- Choose `Set up Passport…` in the main window or the tray menu.

## Driving it with verify.py

Preconditions:

- `v start --first-run --run NAME`. The handset is off and nothing is saved: `v settings` says `no settings saved`.

- **Name.** The box is filled with `VERIFY-PC`. Run `v type "Den PC" --clear --run NAME` and `v click Continue --run NAME`. `v settings` has the name `Den PC`.
- **Speech model.** In a new run with `--first-run --no-model`, choose `Continue`, then run `v click Download --below "Qwen3-ASR 0.6B" --run NAME`. `v tree` shows the progress and `Stop`. After `Stop`, `Download` goes on where it stopped. At the end, `v log` has `speech_model downloaded` and setup continues by itself.
- **Find.** Run `v wait "Do you have a FoloToy Passport?" --run NAME`, then `v passport pairing --run NAME` and `v wait "Type the code" --run NAME`. `v sent passport` shows the code on the handset.
- **Pair.** Run `v type 482913 --run NAME`, `v click Pair --run NAME`, `v wait "all set" --run NAME` and `v wait "Ready" --run NAME`. `v log` has `event connected`.
- **Finish.** Run `v click Finish --run NAME`. The window closes and the app keeps running.
- **Wrong code.** In a new first run, type `000000` and choose `Pair`. `v wait "Try again" --run NAME` shows `The code did not match, or it ran out of time.`
- **Without a Passport.** In a new first run, choose `Continue`, then run `v click "No, use my keyboard" --run NAME`. `v wait "Hold Right Ctrl"` shows the try-it page. `v hold dictate "Hello." --run NAME` is typed into the stand-in document, and the window says `Typed`. `v click Finish` closes it.
- **Again later.** In a baseline run, run `v menu "Set up Passport…" --run NAME` and `v wait "The name of this computer" --run NAME`.
- **Proof.** Run `v shot` at the name, code and `all set` steps, and `v settings --run NAME`.

## Gotchas

- The stand-in handset always shows `482913`.
- `v click Pair` can say that there is more than one match if the texts change. The exact text wins.
- Without `--no-model` the run uses the user's own model, and setup skips `Choose a speech model`.
- The try-it box takes real dictation only for a user. Here, `v speak` types into the document.
- Installing to Programs, the Start menu entry and start at sign-in happen only in the packaged app.
