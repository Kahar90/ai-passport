# Dictation

The user holds ▲ on the Passport, speaks and lets go. The words are typed at the cursor in
the app in front. A small pill shows the progress, and a failed recording is kept.

## Sub-features

- `dictate-type` types the spoken words at the cursor.
- `dictate-pill` shows `Recording`, then `Typed`.
- `dictate-cancel` types nothing when the user cancels while speaking.
- `dictate-no-speech` reports silence and keeps the recording.
- `dictate-recover` offers `Recover last dictation` in the window and the tray menu.

## How to get to it (user POV)

- Hold ▲ on the Passport while speaking, or press it once to start and once to send.
- Press ▼ while recording to cancel.
- Choose `Recover last dictation` in the main window or the tray menu after a failure.

## Driving it with verify.py

Preconditions:

- A baseline run. `v doctor --run NAME` says `connected: True`.

- **Place the cursor.** Put text in the document. Run `v document "Note: " --run NAME`. It prints the text back.
- **Speak.** Hold ▲ and talk. Run `v speak "The meeting starts at nine tomorrow morning." --run NAME`. It returns after the speech, about 3 seconds, with `sent N audio frames`.
- **Words are typed.** Run `v wait --log "event pasted" --timeout 40 --run NAME`, then `v document --run NAME`. The document reads `Note: The meeting starts at nine tomorrow morning.`
- **Handset hears back.** Run `v sent passport --run NAME`. The last lines are `DONE`, `TRANSCRIBING` and `TYPED`, and the `TYPED` value is the number of characters.
- **Window shows it.** Run `v open --run NAME` and `v wait "Last dictation" --run NAME`. The heading is `Typed N characters`.
- **Cancel.** In a new run, run `v speak "Do not type this." --cancel --run NAME`. `v document` stays empty, and `v log` ends with `recording_stopped` and has no `transcribing` line.
- **No speech.** Run `v speak --silence --run NAME`, then `v wait --log "event empty_text" --timeout 30 --run NAME`. `v sent passport` ends with `FAILED` and value 4. `v sent notifications` says `Passport heard no words. If you did talk, choose Recover last dictation.` The main window and `v menu` both offer `Recover last dictation`.
- **Two in a row.** Dictate twice without touching anything. `v document` has a space between the two. After `v document "Typed: "` or a click, the next one gets no extra space.
- **Talk ahead.** Run `v speak` twice without waiting. Both texts arrive, in order. Up to four can wait. A fifth press is refused with the notification `Passport is still working on your last request.`
- **Link lost while talking.** Run `v speak "Some words" --cut 20 --run NAME`, then `v passport on --run NAME`. `v log` shows `recording_lost`, and a second `event connected`.
- **Proof.** Run `v shot typed --run NAME` and `v sent paste --run NAME`. The document picture shows the sentence.

## Gotchas

- The voice is the Windows default voice and the model is real. Compare the meaning or use a plain sentence. Names and numbers can come out differently. Pass `--wav FILE` for an exact recording.
- `pasted` means the text reached the stand-in document. It doesn't prove Ctrl+V in another app.
- To see `Recording`, run `v shot` from a second call while `speak` is still running. The `Typed` pill hides after a moment.
- `event fast_segments` means the fast path ran, which needs mains power and a supported GPU. Without it, the result is the same but slower. Neither is a failure.
- The first dictation after a restart loads the model and takes longer.
