# Passport Minutes v2

The device owns capture, a short retransmit window and the list of paired computers. Windows owns ordered decoding, transcription and paste. Neither side submits the text or presses Enter.

## Link

Advertise service `d9df0001-8fe2-4c23-ae2f-d0bbfb52bc30`. The name `Passport Minutes` may be in the scan response. TX notifications use `d9df0002-…`. RX writes with response use `d9df0003-…`. Require encrypted, authenticated passkey bonding. MTU >= 131. No Wi-Fi, USB audio, or text transfer from device to computer.

### Computers

The device keeps up to 3 bonded computers. Each slot holds the bond identity address, a display name (1 to 20 UTF-8 bytes, from HELLO) and a last-used counter. One slot is active. NimBLE's bond store is the source of truth: at boot, drop slots without a bond and add bonds without a slot (name `Computer N`). Persist the table in NVS by writing a temporary key and then the live key, so a reset at any point leaves a valid table.

- Only the active computer can connect. Use the filter accept list for the active computer's identity address, and also reject any other peer in the connect handler.
- Selecting another computer disconnects the current one, makes the new one active, bumps its last-used counter and advertises for it.
- Pairing window: open for 60 s when the user chooses **Pair a computer**, and always open while no computer is bonded. Opening it drops the current link, so the active computer cannot hold the device. In the window any peer can connect and pair with the passkey on the screen. A link that arrives already bonded is rejected, so a known computer cannot reconnect while the user pairs a new one. A new bond takes a free slot or replaces the least recently used slot, becomes active and closes the window. A peer that already has a slot but lost its keys may re-pair in the window, which replaces its old bond.
- Cancelling the window, or letting it run out, drops any half-paired link and lets the active computer reconnect.
- Outside the window, a pairing attempt is rejected, and the device records `pairing_refused` so the screen can explain the next step.

### Advertising data

The advertisement carries the discoverable flag and service UUID. The scan response carries the complete name and manufacturer specific data, company `0xFFFF`, 9 bytes: `FF FF`, flags `u8` (bit 0 pairing window open), then the active computer's identity address, 6 bytes, little endian as NimBLE stores it. All zeros when there is no active computer. A computer whose own Bluetooth address differs from a non-zero active address knows the device is in use elsewhere and does not try to connect. A computer that sees the pairing window open waits and scans again, and only the setup flow connects then.

## Packets

Each characteristic value is one packet. Little endian `<BHI>` header: type `u8`, session `u16` (nonzero), sequence `u32`. Only AUDIO and HELLO have a payload. Ignore stale sessions. Use a fresh session for each press. Sequence is zero unless stated.

| Direction | Type | Meaning |
|---|---|---|
| TX | 1 START | Press. Send twice. |
| TX | 2 AUDIO | Sequence starts at 0. One 60 ms Opus packet, mono 16 kHz, 960 samples, 1 to 120 bytes. |
| TX | 3 END | Sequence is the total frame count. Repeat every 250 ms until acknowledged, up to 5 s. |
| TX | 4 CANCEL | Abort and discard. |
| RX | 5 RESEND | Sequence is one missing frame. Retransmit AUDIO, or CANCEL if it left the window. |
| RX | 6 DONE | Sequence is the total frame count. Windows has all audio. |
| RX | 4 CANCEL | Abort this session. |
| RX | 7 HELLO | Session 1, sequence 2 (protocol version). Payload is the computer's display name, 1 to 20 UTF-8 bytes. Send once after each connection, before anything else. |
| RX | 8 STATUS | Session is the dictation session. Sequence is `code << 24 \| value`. See below. |
| TX | 9 EDIT_START | Voice edit press. Same as START, no payload, but tells Windows this session is an edit instruction. Send twice. |
| RX | 10 EDIT_ENABLE | Session 1, sequence 0, no payload. Send after HELLO to allow edit sessions on this connection. |

### Voice edit

The device only accepts EDIT_ENABLE after HELLO on the same connection, and resets the permission on disconnect. Before that, or without it, holding DOWN does nothing and all other controls keep their normal behavior.

When edit is enabled and the device is idle, pressing DOWN starts an edit session immediately. DOWN follows the **Talk** setting like UP: in hold mode, releasing DOWN sends the instruction; in tap mode, the next DOWN press sends it and the release does nothing. UP or OK cancels an edit, including while sending. Edit sessions use EDIT_START instead of START and otherwise have the same audio, retransmit, DONE and CANCEL rules. UP still talks and OK still opens the menu when no edit is active.

### STATUS

The computer sends STATUS after DONE so the device can show what happens to the dictation or edit. The device shows the latest STATUS of the most recent session and ignores STATUS for older sessions. A later code replaces an earlier one.

| Code | Name | Value | Sent when |
|---|---|---|---|
| 1 | TRANSCRIBING | 0 | Transcription started. |
| 2 | TYPED | characters pasted | Text was pasted at the cursor. |
| 3 | SENT | 0 | Cable mode: audio handed to another dictation app, which pastes it itself. |
| 4 | FAILED | reason | Nothing was pasted. |
| 6 | EDITING | 0 | Working on a voice edit, a question or a task request. |
| 7 | UPDATED | characters updated | Edited text replaced the selected text. |
| 8 | SELECT_TEXT_FIRST | 0 | No text was selected; nothing changed. |
| 9 | EDIT_FAILED | reason (0 if unknown) | Edit failed; the original text was kept. |
| 10 | READY_TO_COPY | 0 | Edited text is ready to copy. |
| 11 | ANSWERED | answer length | The answer is shown on the computer; the selection is unchanged. |
| 12 | TASK_WORKING | 0 | A computer task is running. |
| 13 | TASK_WAITING | 0 | The task waits for the user on the computer. |
| 14 | TASK_ENDED | ending | The task ended: 0 done, 1 partly done, 2 stopped, 3 failed. |

FAILED reasons: 1 timed out, 2 speech engine not found, 3 window changed, 4 no speech, 5 audio error, 6 paste error, 7 other. The device's texts for 1 and 2 still name Minutes, so the computer sends 7 instead until they change. After FAILED the computer keeps the audio so the dictation can be retried.

If no final STATUS arrives within 6 minutes of DONE, the device stops waiting and shows ready. The device also stops showing TASK_WORKING or TASK_WAITING 6 minutes after it arrives.

A press of the talk button while a task runs stops the task. The computer answers that press with CANCEL, then STATUS TASK_ENDED 2 on the same session.

## Rules

Retain the last 32 frames during capture and finishing. Request gaps immediately, including a missing tail at END. Ignore duplicate START, AUDIO and END. Resend DONE on a duplicate completed END. No silence timeout while frames flow. Abort stalled streams and release keys on link loss.

Examples: start `01341200000000`, audio `02341201000000aabb`, end `03341202000000`, status typed 1196 `083412ac040002` (session 0x1234, code 2, value 0x0004ac), edit start `09341200000000`, edit enable `0a010000000000`.
