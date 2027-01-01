# Passport verification map

The maintained source for checking what users see in Passport. Read this page, then use the
matching feature file as the recipe.

## Baseline preconditions

- `.venv` is built as in [SKILL.md](../SKILL.md#launch), and each call defines the `v` function.
- `v start --run NAME` printed `ready` and only `ok` lines. Recipes write `NAME` for your run name.
- The baseline has saved settings (`Verify PC`, type directly, polish off), a connected
  handset, Hermes ready and an empty document in front.
- Never drive a run you didn't start, and never the user's own Passport.

## Driving conventions

- Start each recipe from a new run unless its preconditions say otherwise.
- Button names are literal. Copy them from `v tree`, including `…`.
- Wait for a text or a log line. Don't use a fixed sleep.
- Unscripted, Hermes answers `Stand-in Hermes got: <first line of the prompt>`.
- Stop the run when you're done, also after a failure.

## Proof and skip reporting

- Take `v shot` before and after the action, and check the pictures.
- Pair each visible result with its side effect from `v sent`, `v settings` or `v log`.
- Name the feature ID and the entry point with each piece of evidence.
- Drive every entry point the change can affect. One entry point doesn't prove another.
- If you can't reach a path, report the command, its output and the missing precondition.

## Feature entry contract

Each file has an H1, one paragraph, then four H2 sections in this order: `Sub-features`,
`How to get to it (user POV)`, `Driving it with verify.py` and `Gotchas`. Leave out how the
code works.

## Features

- [Keyboard](./keyboard.md): dictate and ask with the keys and the PC's microphone. No handset.
- [Dictation](./dictation.md): hold ▲, speak, and the words are typed. Cancel, no speech, recovery.
- [Ask panel](./ask-panel.md): typed questions, follow-ups, copy, replace, Hermes offline.
- [Drawing](./drawing.md): an answer drawn on the screen, follow-ups, save, replay, failures.
- [Voice request](./voice-request.md): hold ▼ to ask or to change selected text.
- [First-run setup](./first-run-setup.md): name, pairing code, wrong code, use without a Passport.
- [Dictation settings](./dictation-settings.md): speech model, own words, polishing with AI.
- [Main window and tray](./main-window-and-tray.md): status, reconnect, menu settings, quit.

Not mapped yet: snips, walkthroughs, computer tasks, skills, VB-Cable mode. See
[what this skill can't cover](../SKILL.md#not-covered-here).
