# Demo assets

| File | What |
|---|---|
| `ontologybuilder-pharma-reel.mp4` | 2-minute pharma reel (live app recording, synthetic voice-over and captions, fictional data): GMP deviation, SOPs and a pharmacovigilance case → reviewed facts → graph → cited answers. Sample ontology and documents are in `pharma/` |
| `graphbuilder-reel.mp4` | 90-second reel (1:32, live recording, voice-over and generated music): one ontology for an Azure AI Search index, a database and documents |
| `tour.html` | Interactive tour: both videos, clickable chapters, a step-by-step tour with on-screen markers, keyboard shortcuts. Open it from a local checkout (it plays the two mp4 files next to it) |
| `graphbuilder-walkthrough.mp4` | 6:36 narrated walkthrough (1080p, voice-over, 9.6 MB); chapters below |
| `poster.jpg` | Play-button thumbnail (fallback if the inline player is removed) |
| `preview.gif` | Silent 20-second autoplay preview: review, AI Search tab, query, chatbot context, OKF export, big-graph views, cited answer |
| `narration.json` | Scene-by-scene voice-over script |

## Reel chapters

| Time | Scene |
|---|---|
| 0:00 | Intro |
| 0:09 | Index & metadata |
| 0:25 | Ontology |
| 0:35 | Structured data |
| 0:49 | Unstructured data |
| 1:05 | One graph |
| 1:17 | Ask |
| 1:25 | Outro |

The reel uses a sample Acme PLM index, a sample preferences database and scripted model output; the
content is illustrative, not real product documentation.

## Full walkthrough chapters

| Time | Scene |
|---|---|
| 0:10 | Documents → reviewed facts (upload, extraction, hallucination check, approval) |
| 1:08 | Ontology: versions, OWL/SHACL, FIBO import |
| 1:26 | Databases → ontology + W3C R2RML |
| 2:03 | Existing RAG indexes (Azure AI Search) → product graphs in Cosmos DB |
| 3:01 | AI Search tab: live sync, size & cost, build |
| 3:32 | Index metadata → graph, no LLM (application, command, topic) |
| 4:13 | Worked example: build and query "load 3D graphics for Acme CAD" |
| 4:59 | Chatbot context: verified facts + fused chunks |
| 5:11 | OKF bundle export |
| 5:35 | Graph: explore, class overview, 50k-node large view |
| 6:14 | Ask questions, citations, audit |

## Inline player in the GitHub README

The main README plays this video inline from a GitHub attachment URL
(`https://github.com/user-attachments/assets/…`). When the video changes, upload the new file the same way:

GitHub only renders an inline video player for videos uploaded through its web editor; a video committed to the
repo cannot play inline.

1. On GitHub, open `README.md` → ✏️ Edit.
2. Drag `graphbuilder-walkthrough.mp4` into the editor (max 10 MB; this file is about 9.6 MB).
3. GitHub inserts a `https://github.com/user-attachments/assets/…` line. Replace the old attachment line near the top with it and commit.

That line shows as a video player with a play button, right on the repo page.

The RAG-index scenes use **sample** documentation served by a local stand-in for an Azure AI Search endpoint; the
portal screenshot in scene 16 is Microsoft's hotels sample from the Azure AI Search documentation (Microsoft Learn).

The large-graph scenes (class overview, 50,000-node WebGL view) use a **generated** test graph, so the node names
are synthetic ("Component 0", "Task 12"); they show what the views can handle, not real product data.
