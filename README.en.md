# Recap

English | [한국어](README.md)

> **A local-first meeting memory tool that turns recordings into a cited Decision Wiki.**
> _Built for Apple Silicon Macs and private, local-first meeting workflows._

[![CI](https://github.com/notadev-iamaura/meeting-transcriber/actions/workflows/ci.yml/badge.svg)](https://github.com/notadev-iamaura/meeting-transcriber/actions/workflows/ci.yml) [![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT) [![Python 3.11~3.12](https://img.shields.io/badge/python-3.11~3.12-blue.svg)](https://www.python.org/downloads/)

Recap runs a meeting workflow locally by default on Apple Silicon: recording, transcription, speaker diarization, correction, summarization, search, chat, and a Decision Wiki layer.

The core idea is simple: meetings should not end as long transcripts that nobody can find again. They should become searchable decisions, action items, and cited notes that link back to the original meeting timestamp.

The default transcription model is local and sends no meeting data to an external AI API. Selecting OpenAI as the default requires one explicit upload consent and applies to subsequent new transcriptions until the user switches back to local. Per-meeting comparisons require separate consent every time. Correction, summarization, search, chat, and the Decision Wiki remain local.

> **Apple Silicon only** - Recap uses MLX and currently targets Apple Silicon Macs (M1/M2/M3/M4). Intel Mac, Linux, and Windows are not supported for the MLX-based STT path.

![Recap Decision Wiki demo](docs/assets/launch/recap-wiki-demo.gif)

## Screenshots

| Decision Wiki overview | Wiki search |
|---|---|
| ![Decision Wiki overview](docs/assets/launch/wiki-overview-light.png) | ![Decision Wiki search detail](docs/assets/launch/wiki-search-detail-light.png) |

## Why Decision Wiki?

Plain transcripts are hard to reuse. Summaries help, but they often lose the chain of evidence. Recap keeps the original transcript and search index, then adds a Markdown-based wiki layer for decisions, action items, projects, people, and topics.

- **Keep the source**: full transcripts and meeting-level search indexes remain available.
- **Cited decisions**: wiki entries are designed to include timestamp citations such as `[meeting:{id}@HH:MM:SS]`.
- **Hybrid search**: transcript search uses ChromaDB + SQLite FTS5; wiki search combines keyword search and vector search.
- **Operational digest**: open actions, recent decisions, and project status can be collected without another LLM call.

Recap started from a Korean-heavy meeting workflow, but the broader problem is language-independent: private meetings need a durable memory layer, not just raw transcripts.

## Reviewing changes across meetings

In a completed transcript, choose **듣고 확인** to hear a flagged utterance.
Type the words you heard and choose **들은 대로 확정**, or confirm the current text with
**이대로 확인**. A regular save does not count as listening. After one confirmed correction,
Recap can flag the same expression in the next meeting.

In **Settings → Vocabulary**, approve recurring spellings as hints. With audio confirmation
in at least two distinct meetings, you can opt into exact substitution during local
correction. An optional project keyword limits this to utterances containing that keyword.
Reverting the correction after listening suspends the rule. The existing nightly job
counts reviewed changes that helped or hurt. See the [paired evaluation](docs/BENCHMARK.md#meeting-memory-eval).
In **Chat → All meetings**, a Korean topic lookup can search both spellings and link
explicit schedule changes, cancellations or changes of choice to earlier decisions. Citations keep the
original wording and timestamps. You can revoke approval at any time.
This works with Decision Wiki disabled and does not retrain the speech model.

## Features

- **Recording and transcription**: local Cohere Transcribe 2 BF16 by default on Apple Silicon. Whisper large-v3-turbo remains available under Settings → Local speech recognition. Both engines use word timestamps to split speaker turns. Older transcripts keep their segment-level alignment. External processing requires explicit consent for OpenAI `gpt-4o-transcribe-diarize`.
- **Transcription model management**: choose the default processing location and manage local STT models from the web UI.
- **One-off model choice per recording**: keep the global default local while choosing local or OpenAI when starting transcription for one recorded meeting. OpenAI requires fresh upload consent for that file and does not change the default.
- **Per-meeting alternate transcription**: for a completed meeting, create an isolated local-vs-OpenAI comparison without replacing the current transcript.
- **Speaker diarization**: pyannote-audio based speaker separation with an audio-length-aware
  execution timeout. A diarization timeout preserves the audio and transcript checkpoint so a
  retry resumes from diarization instead of transcribing again.
- **Local LLM correction and summarization**: MLX by default, Ollama optional.
- **Decision Wiki**: turn decisions and action items into cited Markdown notes.
- **Hybrid search**: transcript RAG search plus wiki search.
- **AI chat**: ask questions over meeting transcripts and wiki knowledge.
- **Zoom recording support**: detect Zoom meetings and record automatically.
- **BlackHole support**: capture system audio when BlackHole is installed.
- **macOS menubar app**: local app with live recording status.
- **Web UI**: SPA for meetings, viewer, search, wiki, chat, and settings.

## Requirements

| Item | Requirement |
|---|---|
| OS | macOS 14 Sonoma or later |
| Chip | Apple Silicon M1/M2/M3/M4 |
| RAM | 16GB recommended |
| Disk | 20GB free space recommended |
| Python | 3.11 or 3.12 |
| System dependency | ffmpeg |

Python 3.13+ is not recommended because ChromaDB native bindings may crash in this environment.

## Quick Start

```bash
git clone https://github.com/notadev-iamaura/meeting-transcriber.git
cd meeting-transcriber
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
bash scripts/install.sh
```

Run the app:

```bash
python main.py
```

Run server-only mode:

```bash
python main.py --no-menubar
```

Speaker diarization uses gated pyannote models. To enable it, you need a Hugging Face account, access approval for the pyannote models, and a read token configured as `HUGGINGFACE_TOKEN` / `HF_TOKEN`.

## Positioning

Recap is intentionally narrow:

- It is not a SaaS meeting bot.
- It is not a generic enterprise knowledge base.
- It is not claiming perfect automatic meeting memory.

It is an open-source, local-first tool for people who have many meetings, need to preserve decisions, and cannot freely send meeting data to external AI services.

## Known Limits

- Apple Silicon only for now.
- Setup is heavier than a hosted SaaS app.
- Diarization requires Hugging Face gated model access.
- Decision Wiki output should be reviewed with the original timestamp citations.
- The current workflow is strongest for local/private desktop use, not multi-user hosted deployment.

## Links

- Korean README: [README.md](README.md)
- Launch copy: [docs/MARKETING_COPY.md](docs/MARKETING_COPY.md)
- Release draft: [docs/releases/v0.1.0-beta.md](docs/releases/v0.1.0-beta.md)
