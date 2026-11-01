# Demo assets

| File | What |
|---|---|
| `graphbuilder-walkthrough.mp4` | 2½-minute narrated walkthrough (1080p, voice-over): documents, review, ontology, databases → R2RML, graph, Q&A |
| `poster.jpg` | Play-button thumbnail used in the main README |
| `preview.gif` | Silent 20-second autoplay preview |
| `narration.json` | Scene-by-scene voice-over script |

## Getting a true inline player in the GitHub README

GitHub only renders an inline video player for videos uploaded through its web editor
(they get a `https://github.com/user-attachments/assets/…` URL). A video committed to the repo cannot play inline.

1. On GitHub, open `README.md` → ✏️ Edit.
2. Drag `graphbuilder-walkthrough.mp4` into the editor (max 10 MB; this file is about 7.3 MB).
3. GitHub inserts a `https://github.com/user-attachments/assets/…` line. Put it on its own line just below the title and commit.

That line shows as a video player with a play button, right on the repo page.
