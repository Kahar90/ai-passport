# Voice request

The user holds ▼ on the Passport and says what they want. A question is answered in the Ask
panel. With text selected, a request to change it replaces the text.

## Sub-features

- `voice-ask` answers a spoken question in the Ask panel.
- `voice-edit` replaces the selected text and shows `Updated`.
- `voice-status` tells the handset how it went.
- `voice-offline` says that Hermes is offline.
- `voice-next` lets one more request wait while Hermes is still answering.

## How to get to it (user POV)

- Hold ▼ and speak, or press once to start and once to send.
- Select text in any app first to have it changed or explained.

## Driving it with verify.py

Preconditions:

- A baseline run with the handset connected.

- **Ask aloud.** With nothing selected, run `v speak "Which day is it?" --button down --run NAME` and `v wait "Stand-in Hermes got" --timeout 40 --run NAME`. The `Ask panel` shows the words that were heard, then the answer.
- **Handset hears back.** `v sent passport --run NAME` ends with `EDITING` and `ANSWERED`.
- **Hermes got it.** `v sent hermes --run NAME` has a `prompt.submit` that starts with the spoken words.
- **Change selected text.** Run `v document "helo wrld" --select --run NAME`. Script what Hermes will do: `v hermes replace_selection "hello world" --run NAME`. Then run `v speak "Fix the spelling." --button down --run NAME` and `v wait --log "event updated" --timeout 40 --run NAME`.
- **Text changed.** `v document --run NAME` reads `hello world`. `v sent passport` ends with `UPDATED`. In `v sent hermes`, the prompt contains `helo wrld`, and the `tool` line has `"isError": false`.
- **Nothing said.** Run `v speak --silence --button down --run NAME`. The panel or the pill says `No words heard`, `v sent hermes` has no new prompt and there is no `Retry`. No Windows notification repeats it (`v sent notifications`).
- **Offline.** Run `v hermes offline --run NAME`, ask aloud, and run `v wait --log "hermes_unavailable" --timeout 40 --run NAME`. The document is unchanged. The Ask panel opens with the question, `Hermes is offline…` and `Retry`. Run `v hermes online --run NAME` and `v click Retry --run NAME`: the answer arrives.
- **Ask ahead.** Run `v hotkey companion --run NAME` and `v hermes delay 2 --run NAME` (seconds between words), ask aloud, and ask aloud again before the first answer ends. The panel keeps writing the first answer and its last line says `Sends after this answer`. `v sent hermes` gets the second prompt after the first answer. A third ▼ in that time logs `press_refused`. `v key Escape --window "Ask panel"` stops both.
- **Proof.** Run `v shot asked --run NAME` or `v shot updated --run NAME` right after the wait.

## Gotchas

- `replace_selection` is Passport's real tool, called over HTTP at the address Passport registered. If the tool line shows an error, that is a finding.
- The stand-in calls a tool only when scripted. Without `v hermes replace_selection`, a request on selected text gets a normal answer.
- Windows named `untitled …` in `v tree` are drawn layers such as the orb. They have no text. Judge them from the pictures.
- Words like "this screen" make Passport look at the screen, which is blocked. Choose neutral questions.
- `do_on_computer` and `show_me_how` can be scripted too, but the run has no DeepSeek Harness and no screen, so they can't finish.
