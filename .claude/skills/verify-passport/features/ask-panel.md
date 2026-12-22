# Ask panel

A small panel where the user types a question and Hermes answers. It works without a
Passport. With text selected, the answer can replace the selection.

## Sub-features

- `ask-open` opens an empty panel from the keyboard.
- `ask-selection` opens it on the selected text.
- `ask-answer` shows the answer as Hermes writes it.
- `ask-follow-up` keeps the conversation in the same Hermes chat.
- `ask-copy` copies the answer.
- `ask-replace` puts the answer in place of the selection.
- `ask-offline` says that Hermes is offline and offers `Retry`.
- `ask-close` closes with Esc, the close icon or a click elsewhere.

## How to get to it (user POV)

- Press Ctrl+Alt+Space anywhere.
- Select text and press Ctrl+Alt+/.
- Hold ▼ on the Passport: see [Voice request](./voice-request.md).

## Driving it with verify.py

Preconditions:

- A baseline run. Repeat with `v start --passport off --run NAME` to prove it works without a handset.

- **Open.** Press Ctrl+Alt+Space. Run `v hotkey companion --run NAME` and `v wait "Ask Passport" --run NAME`. A window `Ask panel` has one focused text box.
- **Ask.** Run `v type "What is a tide?" --run NAME`, then `v key Return --run NAME` and `v wait "Stand-in Hermes got: What is a tide?" --run NAME`. The question and the answer are both in the panel.
- **Hermes got it.** Run `v sent hermes --run NAME`. There is one `session.create` and one `prompt.submit` with the exact question.
- **Follow up.** Type a second question the same way. `v sent hermes` now shows another `prompt.submit` with the same `chat` as before. Between them there is no `session.resume`: the chat is still open. A `session.create` that nothing follows is the chat for the next conversation, made ahead when Ask opens.
- **Ask ahead.** With `v hermes delay 0.4`, ask, then type and press Return again before the answer is complete. The panel's last line says `Sends after this answer`. The second question goes to Hermes when the first answer is in. After an error it stays in the box.
- **Copy.** Run `v click Copy --run NAME` and `v wait "Copied" --run NAME`. `v sent clipboard` holds the answer.
- **Close.** Run `v hotkey escape --run NAME` and `v wait "Ask Passport" --gone --run NAME`.
- **What it's about.** Run `v document "Some words here" --select`, `v tap ask` and `v tree`. The first line says `Notepad · 3 words`. `v key BackSpace` in the empty box takes it away, and the next prompt in `v sent hermes` has no `Selected text:`.
- **Use the answer.** Ask, then `v key Control-Return`. With a selection, `v document` has the answer in its place. Without one, it is in at the cursor, and the panel closes.
- **Recent requests.** After an answer, `v key Up` brings the question back and `v key Down` the empty box.
- **Hermes starts.** Run `v hermes starting 6`, ask, and `v wait "Hermes is starting"`. The answer arrives by itself. In a second try, `v key Escape` closes the panel at once.
- **Click elsewhere.** Run `v click-away --run NAME`. The panel closes after an answer. It stays while Hermes is answering, and while the box holds a draft.
- **Window follows.** With the handset connected, run `v open --run NAME`. The main window's heading is `Answered`. If you press Esc before the answer is complete, it goes back to `Ready` after `event cancelled` is logged.
- **Ask about a selection.** Run `v document "Ask me" --select --run NAME`, `v hotkey ask --run NAME` and `v wait "Notepad · 2 words" --run NAME`. Ask `Shorten it`. The prompt in `v sent hermes` has the question and `Selected text:` with `Ask me`.
- **Replace.** Run `v click "Replace selection" --run NAME` and `v wait "Replaced the selection" --run NAME`. `v document` holds the answer.
- **Offline.** Run `v hermes offline --run NAME` and ask. `v wait "Hermes is offline. Start Hermes Desktop, then try again." --run NAME` succeeds. Run `v hermes online --run NAME` and `v click Retry --run NAME`. The answer arrives.
- **Long questions.** Shift+Enter adds a line, and the box grows to six lines. Paste a big text with `v type "..." --paste --window "Ask panel" --run NAME`. The box shows a marker such as `[Pasted text, 401 lines]`, and `v sent hermes` has the whole text.
- **Dictate meanwhile.** Run `v hermes delay 0.4 --run NAME`, ask, and run `v speak "Typed meanwhile." --run NAME`. The words are typed and the answer still arrives.
- **Stopped in Hermes.** Run `v hermes fail stopped --after 2 --run NAME` and ask. The panel says `This answer was stopped.` and `Retry` works.
- **Very long answers.** Script one with `v hermes reply`, ask, run `v click "icon:expand" --run NAME` and `v scroll 2000 --run NAME`. `v shot` shows the end of the answer. Long code and tables end with `… more lines. Copy has them all.`
- **Broken messages.** `v hermes raw '<text>' --run NAME` sends that text to Passport as it is, before the next answer. `{session}` stands for the chat. The answer still arrives.
- **Steps.** Send a `tool.start` event the same way: `{"jsonrpc":"2.0","method":"event","params":{"type":"tool.start","session_id":"{session}","payload":{"name":"web_search","args":{"query":"night trains"}}}}`, with `v hermes delay 1.5` so that it stays up. The panel says `Searching the web: night trains` and keeps its height from step to step.
- **Hermes needs permission.** Run `v hermes fail approval --run NAME` and ask. `v wait "Hermes needs your OK. Open Hermes Desktop to answer." --run NAME` succeeds. Run `v hermes approve --run NAME`. The answer arrives.
- **Not installed.** In a run started with `--hermes absent`, ask. The panel says `Hermes is offline. Install Hermes Desktop, then try again.`
- **Proof.** Run `v shot asked --run NAME` before Return and `v shot answered --run NAME` after.

## Gotchas

- Without a selection, Ctrl+Alt+/ starts a screen snip. Snips are blocked here, so nothing opens. Use `--select` first.
- The placeholder (`Ask anything…`, then `Ask a follow-up…`) shows up as a button in `v tree`. It isn't typed text.
- `v hotkey escape` works only while the panel is open, as Esc does for the user. `v key Escape` presses it inside the panel.
- `Copied` shows for 1.2 seconds. With many runs at once, `v wait` can miss it. `v sent clipboard` is the proof.
- `shutdown_slow ask_controller` in the log after `stop` is an app bug: something touched a window from another thread while quitting.
- `v hermes reply "..."` sets only the next answer. Use it for tables, code blocks and long answers.
