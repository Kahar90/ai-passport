# Main window and tray

The tray icon shows the state and holds the settings. The main window shows whether the
Passport is connected, what its buttons do and how the last dictation went.

## Sub-features

- `home-open` opens the main window.
- `home-status` follows the handset as it leaves and returns.
- `tray-settings` changes a setting and saves it.
- `tray-quit` ends the app cleanly.

## How to get to it (user POV)

- Double-click the tray icon, or choose `Open Passport` in its menu.
- Start Passport again while it runs.
- Right-click the tray icon for the menu.

## Driving it with verify.py

Preconditions:

- A baseline run.

- **Open from the tray.** Run `v menu "Open Passport" --run NAME` and `v wait "Buttons on the Passport" --run NAME`. The heading is `Ready`.
- **Open by starting again.** In a new run, run `v open --run NAME`. It prints `second start exited with 0`, and the same window opens.
- **Handset leaves.** Run `v passport off --run NAME` and `v wait "Your Passport isn't connected" --run NAME`. The title stays `Ready`, because the keyboard works. With **Ask** and the **Dictation key** off, it is `Waiting for Passport`.
- **Handset returns.** Run `v passport on --run NAME` and `v wait "Ready" --timeout 40 --run NAME`.
- **Change a setting.** Run `v menu Advanced "Speak Ask answers" --run NAME`. `v menu` shows it with `[x]`, and `v settings` has `"ask_speak": true`. Choose it again to turn it off.
- **Quit.** Run `v menu Quit --run NAME`, then `v stop --run NAME`. In `evidence\bridge.log`, the last line is `tray_exit 0`, and `evidence\run.json` has `"clean": true`.
- **Proof.** Run `v shot ready --run NAME` and `v shot waiting --run NAME`.

## Gotchas

- `v tree` right after opening can list the window without its texts. Wait for a text first.
- `Add skill…` is blocked because it writes to the user's own files. `Remember spelling` and `Dictation settings…` work, see [dictation settings](./dictation-settings.md).
- The `Skills` menu lists the user's installed skills. Leave their names out of reports.
- `Start when I sign in` is hidden when Passport runs from source.
- `Polish dictation with AI` opens **Dictation settings** while no key is saved. Only the stand-in AI service can be reached.
