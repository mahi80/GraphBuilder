# Demo assets

| File | What |
|---|---|
| `graphbuilder-walkthrough.mp4` | 5:55 narrated walkthrough (1080p, voice-over, 9.5 MB); chapters below |
| `poster.jpg` | Play-button thumbnail (fallback if the inline player is removed) |
| `preview.gif` | Silent 20-second autoplay preview: review, AI Search tab, query, chatbot context, OKF export, big-graph views, cited answer |
| `narration.json` | Scene-by-scene voice-over script |

## Chapters

| Time | Scene |
|---|---|
| 0:10 | Documents → reviewed facts (upload, extraction, hallucination check, approval) |
| 1:08 | Ontology: versions, OWL/SHACL, FIBO import |
| 1:26 | Databases → ontology + W3C R2RML |
| 2:03 | Existing RAG indexes (Azure AI Search) → product graphs in Cosmos DB |
| 3:01 | AI Search tab: live sync, size & cost, build |
| 3:32 | Worked example: build and query "load IGX graphics for NX" |
| 4:18 | Chatbot context: verified facts + fused chunks |
| 4:30 | OKF bundle export |
| 4:54 | Graph: explore, class overview, 50k-node large view |
| 5:32 | Ask questions, citations, audit |

## Inline player in the GitHub README

The main README plays this video inline from a GitHub attachment URL
(`https://github.com/user-attachments/assets/…`). When the video changes, upload the new file the same way:

GitHub only renders an inline video player for videos uploaded through its web editor; a video committed to the
repo cannot play inline.

1. On GitHub, open `README.md` → ✏️ Edit.
2. Drag `graphbuilder-walkthrough.mp4` into the editor (max 10 MB; this file is about 9.5 MB).
3. GitHub inserts a `https://github.com/user-attachments/assets/…` line. Replace the old attachment line near the top with it and commit.

That line shows as a video player with a play button, right on the repo page.

The RAG-index scenes use **sample** documentation served by a local stand-in for an Azure AI Search endpoint; the
portal screenshot in scene 16 is Microsoft's hotels sample from the Azure AI Search documentation (Microsoft Learn).

The large-graph scenes (class overview, 50,000-node WebGL view) use a **generated** test graph, so the node names
are synthetic ("Component 0", "Task 12"); they show what the views can handle, not real product data.
