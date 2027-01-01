# Dictation settings

In **Dictation settings** the user picks the speech model, writes the words that Passport should
spell their way, and sets up polishing with an AI service.

## Sub-features

- `settings-model` shows which model is in use, and downloads or switches to another.
- `settings-words` keeps the user's words. `Remember spelling` in the tray adds the selected one.
- `settings-polish` keeps the address, model and key of the service, and tests them.

## How to get to it (user POV)

- Choose `Dictation settings…` in the tray menu.
- Turn on `Polish dictation with AI` in the tray menu while no key is saved.

## Driving it with verify.py

Preconditions:

- `v start --run NAME`, then `v menu "Dictation settings…" --run NAME`. `v doctor --run NAME` prints the address of the stand-in AI service and its key, `good-key`.

- **Wrong key.** Run `v type ADDRESS --clear --below "Address of the service" --run NAME`, `v type bad --below "Key" --run NAME` and `v click Test --run NAME`. `v wait "refused the key" --run NAME`.
- **Right key.** Run `v type good-key --clear --below "Key" --run NAME`, `v click Test --run NAME` and `v wait "It works." --run NAME`.
- **Polish.** Run `v click "Polish my dictation" --run NAME`, `v click Done --run NAME` and `v hold dictate "Please send the report." --run NAME`. `v document` starts with `[tidy]`, and `v sent polish` shows what the service got. `v settings` has the key only encrypted.
- **Words.** Run `v document "Kahari" --select --run NAME` and `v menu "Remember spelling" --run NAME`. `v sent notifications` says `Remembered "Kahari".` and the word is in `v settings`.
- **Proof.** Run `v shot settings --run NAME`.

## Gotchas

- What the user changes is saved when they leave the window, not before.
- Only the stand-in service can be reached. With any other address, polishing fails and the original text is typed.
- The first dictation after an engine build takes up to 15 seconds, because the graphics driver prepares itself.
