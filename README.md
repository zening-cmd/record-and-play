# record-and-play

Capture a task once by **demonstrating** it — then let an AI agent understand and finish it, instead of writing a detailed prompt.

`record-and-play` is the **capture + de-noise layer** for demonstration-driven automation on **Windows**. It records what you do (steps + screenshots + on-screen UI context), then cleans that recording down to the *signal* — the actions that actually matter — so an agent can reconstruct your intent and complete the task.

> Inspired by demonstration-based automation like OpenAI Codex's Record & Replay (macOS-only at launch). This is an open, Windows-first take on the recording + analysis pieces. I drove the "understand → confirm → execute" loop with [Sai](https://sai.work); no Sai-internal code is included here.

## What's in this repo

| Component | Folder | What it does |
|---|---|---|
| **Recorder** | [`recorder/`](recorder/) | A desktop action recorder with a simple GUI. Captures clicks, typing, scrolling, and keys across the whole desktop — each step tagged with the app/window, the semantic UI element (via Windows UI Automation), and a screenshot. |
| **Analyzer** | [`analyzer/`](analyzer/) | A deterministic pre-processor that reads a recording and flags redundant / random / exploratory actions, computes the **signal path**, selects key frames, and extracts **parameter candidates** (values you might want to change on replay). |

## Why demonstrate instead of prompt?

- **Show, don't spell it out.** Doing a task once is often faster than writing a precise prompt for it.
- **Humans are noisy.** People backspace, open the wrong menu, scroll around, copy-paste-undo. The analyzer keeps the signal and drops the noise.
- **Intent over clicks.** The goal is to recover *what you were trying to do*, so an agent can do it the smartest available way — not blindly replay coordinates.
- **Generalize.** Extracted parameters let one demonstration stand in for many runs (record for account A, run for B and C).

## Recording format

Each session is a self-contained folder:

```
recordings/<session>/
├── meta.json        # app/session metadata
├── steps.jsonl      # one JSON action per line (type, coords, text, key, app, window, element, screenshot)
└── screenshots/     # per-step PNGs
```

## Quickstart

### 1. Record a task
```bash
cd recorder
pip install -r requirements.txt
python recorder.py
```
Click **Start**, do your task, click **Stop**. See [`recorder/README.md`](recorder/README.md) for details (and building a standalone `.exe`).

### 2. Analyze the recording
```bash
cd analyzer
python analyze_recording.py path/to/recordings/<session>
```
Outputs a de-noised analysis (signal path, key frames, parameters). See [`analyzer/README.md`](analyzer/README.md).

### 3. Execute
Feed the cleaned analysis to an agent that has **browser use** (e.g. Playwright), **computer use** (e.g. SimuLang), and a **vision-language model**. It reconstructs your intent, confirms it, and completes the task — using a better method than manual replay when one exists.

## License

[MIT](LICENSE)
