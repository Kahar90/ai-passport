# Keyboard

Everything without a handset. Right Ctrl dictates, Ctrl+Alt+Space takes a typed or spoken
request, and Esc drops what is being said.

## Sub-features

- `keys-dictate` types what the user says while they hold Right Ctrl.
- `keys-hands-free` listens from a double tap until the next tap.
- `keys-request` asks aloud with Ctrl+Alt+Space held. A tap opens the [Ask panel](./ask-panel.md).
- `keys-cancel` drops a recording with Esc.
- `keys-shortcut` leaves no trace when Right Ctrl is part of a shortcut.
- `keys-setting` changes or turns off the dictation key.
- `keys-own` lets the user press the key they want.
- `keys-mic` says when the microphone is muted or missing.
- `keys-both` works next to a connected handset.

## How to get to it (user POV)

- Hold Right Ctrl, or hold or tap Ctrl+Alt+Space, in any app.
- Tray menu, **Advanced**, **Dictation key**.
- App window, **Change dictation key…**. Last setup step, **Use another key…**.

## Driving it with verify.py

Preconditions:

- `v start --passport off --run NAME`, except for `keys-both`.

- **Ready.** Run `v open --run NAME`. The heading is `Ready`, the detail names Right Ctrl, and nothing names ▲, ▼ or a Passport.
- **Dictate.** Run `v hold dictate "Hello from the keyboard." --run NAME` and `v wait --log "event pasted" --run NAME`. `v document` has the words. `after_ms` in `v sent paste` is the time from letting go to the paste.
- **Hands-free.** Run `v hold dictate "One two three." --hands-free --run NAME`. The words are typed after the last tap.
- **Cancel.** Run `v hold dictate "Never typed." --cancel --run NAME`. The document stays the same and there is no message.
- **Shortcut.** Run `v tap dictate --run NAME`. The log has no `event recording`.
- **Ask aloud.** Run `v document "a text" --select --run NAME` and `v hold ask "Make it formal." --run NAME`. The prompt in `v sent hermes` has the words and the text.
- **Setting.** Run `v menu Advanced "Dictation key" "Ctrl+Win" --run NAME`. The main window names Ctrl+Win, `v settings` has it, and `v hold dictate` works with it.
- **Own key.** Run `v open --run NAME` and `v click "Change dictation key…" --run NAME`. `v tap d` is refused with a reason. `v tap 91+16+134` (Copilot, which Windows has already) is saved. The main window names it and `v hold dictate` works with it. `v tap 120` is F9.
- **Microphone.** Run `v mic muted --run NAME` and `v hold dictate "x" --run NAME`. `v sent notifications` says that there is no sound. `v mic gone` gives the message with the Windows setting.
- **Both.** In a run with a handset, dictate with `v speak`, then with `v hold dictate`. Both are typed. `v sent passport` has no `STATUS` for the second one.

## Gotchas

- The first dictation in a run loads the speech model, so it takes a few seconds. Measure the second one.
- `v hold` presses keys for the app's own rules. It doesn't prove that Windows delivers the real keys.
