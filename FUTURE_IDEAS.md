# Passport ideas for later

Revisit these after voice editing, personal vocabulary, and dictation history.

## Reduce the wait after you release the button

Direct mode starts Minutes for each recording. Explore reusing the model in the running Minutes app so short dictations avoid repeated startup costs.

Measure the time between button release and paste. Separate Bluetooth transfer, model loading, transcription, and optional AI polishing. Compare cold and repeated runs on the same recordings.

Try a warm model only if loading accounts for much of the wait. Compare idle memory, battery use, and transcript accuracy. Keep the file path available if Minutes exits.

## Adapt polishing to the app

Use the foreground app name locally to choose a writing style. Keep the current default for unknown apps. Let users override the choice or disable it.

| App | Example behavior |
| --- | --- |
| Teams or WhatsApp | Keep replies brief and conversational. |
| Outlook | Use complete sentences and a professional tone. |
| Codex or T3 Code | Preserve commands, file paths, and technical terms. |
| Word | Group related sentences into paragraphs. |
| Terminal | Skip polishing and never press Enter. |

Keep window titles, screen contents, and surrounding text out of the request. A browser can host many different apps, so prefer the default when the destination is ambiguous.

Compare each preset with ordinary polishing on the same sample messages. Count manual corrections and check names, numbers, commands, and language switches before deciding whether to ship.
