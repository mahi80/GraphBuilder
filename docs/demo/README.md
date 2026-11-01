# Demo assets

| File | What |
|---|---|
| `graphbuilder-walkthrough.mp4` | 5-minute narrated walkthrough (1080p, voice-over): documents, review, ontology, databases → R2RML, existing Azure AI Search / OpenSearch indexes → product graphs (Cosmos DB Gremlin) → a worked example of build and query ("How do I load IGX graphics for NX in Teamcenter 2412?") → chatbot context, graph, Q&A |
| `poster.jpg` | Play-button thumbnail used in the main README |
| `preview.gif` | Silent 20-second autoplay preview |
| `narration.json` | Scene-by-scene voice-over script |

## Getting a true inline player in the GitHub README

GitHub only renders an inline video player for videos uploaded through its web editor
(they get a `https://github.com/user-attachments/assets/…` URL). A video committed to the repo cannot play inline.

1. On GitHub, open `README.md` → ✏️ Edit.
2. Drag `graphbuilder-walkthrough.mp4` into the editor (max 10 MB; this file is about 8.9 MB).
3. GitHub inserts a `https://github.com/user-attachments/assets/…` line. Put it on its own line just below the title and commit.

That line shows as a video player with a play button, right on the repo page.

The RAG-index scenes use **sample** documentation served by a local stand-in for an Azure AI Search endpoint; the
portal screenshot in scene 16 is Microsoft's hotels sample from the Azure AI Search documentation (Microsoft Learn).
