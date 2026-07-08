# Component 3 — Recording Analyzer

`analyze_recording.py` is a **deterministic** pre-processor for a `DesktopRecorder`
output folder. It flags noise **candidates** and extracts structure (timeline,
signal path, key frames, parameter candidates) so a downstream LLM agent can
reason about intent using screenshots. It does **not** decide final intent
itself — every noise flag is a candidate for the agent to confirm or reject.

Pure standard library (`json`, `os`, `argparse`, `glob`, `re`, `sys`, `math`) —
no third-party dependencies.

## CLI

```
python analyze_recording.py [--folder <path>] [--recordings-root <path>] [--out <json path>]
```

- `--folder <path>` — analyze this specific recording folder.
- `--recordings-root <path>` — root folder containing recording subfolders;
  the most-recently-modified subfolder is picked automatically. Defaults to
  `../recorder/dist/recordings` resolved relative to this script. Errors out
  with a clear message if that default doesn't exist and no `--folder` was given.
- `--out <path>` — also write the full structured JSON report to this path.

The script always prints a human-readable report to stdout.

## Input contract

A recording folder containing:
- `meta.json` — recorder session metadata.
- `steps.jsonl` — one JSON action per line:
  `{seq, ts, type, x, y, button, dx, dy, text, key, app, window, element:{name,control}, screenshot}`
  (`type` is one of `click`, `double_click`, `scroll`, `type`, `key`; unused
  fields are `null`).
- `screenshots/NNNN.png` — one screenshot per step.

## Output JSON shape

```json
{
  "folder": "...",
  "meta": { "...": "..." },
  "step_count": 121,
  "timeline": ["[  1] click ... | window title", "..."],
  "signal_seqs": [1, 14, 15, "..."],
  "noise": [
    {"seqs": [2,3,4], "category": "exploratory_scroll", "reason": "..."},
    {"seqs": [52,53,54], "category": "paste_format_churn", "reason": "...", "net_paste": "Ctrl+Shift+V"},
    {"seqs": [2,3], "category": "text_edit_churn", "reason": "...", "net_text": "settled text"}
  ],
  "key_frames": ["screenshots/0001.png", "..."],
  "param_candidates": [
    {"value": "some literal", "source_seqs": [62, 63], "guessed_role": "copied_description"}
  ]
}
```

Every step in the recording appears in `timeline`. A step's `seq` appears in
`signal_seqs` unless it was claimed by at least one entry in `noise` (a step
can be claimed by more than one noise category — the categories are
independent heuristics, not a partition).

## Noise heuristics

- **`recorder_artifact`** — any step whose `window` contains
  `"Desktop Action Recorder"`. Always noise (the user clicking the recorder's
  own Start/Stop UI). Contiguous matching steps are grouped into one entry.

- **`text_edit_churn`** — a maximal contiguous run of `type` steps and
  `Backspace` `key` steps (no other action type breaks the run). The run is
  only flagged if it contains at least one `Backspace` (pure typing with no
  correction is left as signal). `net_text` simulates the result: concatenate
  each `type` step's text in order, and for each `Backspace` drop one
  trailing character.

- **`paste_format_churn`** — episodes of `Ctrl+V` / `Ctrl+Shift+V` paste keys
  interleaved with `Ctrl+Z` undos, i.e. "paste, doesn't look right, undo,
  paste a different way". An episode starts at a paste key and extends
  through subsequent paste/undo key events in the *same window*, tolerating
  up to one intervening `click`/`double_click` (e.g. reselecting a cell)
  between matches. It ends at the last paste/undo match before a longer gap,
  a window change, or an unrelated step type. Only emitted if the episode
  contains at least one undo (an isolated paste with no undo is left as
  signal). `net_paste` is the last paste key in the episode that is **not**
  followed by a later undo in that episode (i.e. the variant that "stuck"),
  or `"(fully reverted)"` if every paste in the episode was undone.

- **`abandoned_menu`** — a `button == "right"` click not followed, within the
  next 1–2 steps, by a click on an element that looks like a menu item
  (`element.control` containing `"MenuItem"`, or `element.name` matching a
  short list of known menu-action labels such as "copy"/"paste"/"delete").
  Consecutive abandoned right-clicks are grouped into one entry.

- **`exploratory_scroll`** — a contiguous run of 2+ `scroll` steps, collapsed
  into one entry with reason "scrolling to locate content".

- **`redundant_click`** — a contiguous run of `click`/`double_click` steps
  where each consecutive pair lands within ~8px of the previous one
  (covers both plain re-clicking in place and a `double_click` immediately
  followed by a `click` on the same spot). Reason: "possible selection
  fumbling".

Steps not claimed by any of the above are implicitly signal.

## Key frames

Up to 12 screenshots (relative paths) are chosen, chronologically, from:
- the first and last **signal** step,
- every step whose `window` differs from the previous step's `window`
  (navigation / tab switch),
- the step immediately after any `Ctrl+C` (shows what was copied),
- the step immediately after any `Ctrl+V` / `Ctrl+Shift+V` (shows the paste
  result).

If more than 12 candidates are found, they're down-sampled evenly across the
sorted candidate list (not truncated) so the subset still spans the whole
recording.

## Parameter candidates

Heuristic list of literal values that likely vary between runs of the same
task:
- `net_text` from each `text_edit_churn` entry (`guessed_role: "typed_text"`).
- For each `Ctrl+C`, the nearest preceding step (within 3 steps) that has a
  non-null `element.name` is used as an approximation of what was copied
  (`guessed_role: "copied_title"` if short, `"copied_description"` if long).

This is intentionally simple — the agent is expected to confirm/refine these
using the screenshots.

## Testing

Run against the real 121-step Codex-use-cases → Google Sheets recording:

```
python analyze_recording.py
```

(no args — it auto-finds the most recent folder under
`../recorder/dist/recordings`). Confirmed:
- `paste_format_churn` catches all three Ctrl+V/Ctrl+Shift+V → Ctrl+Z loops
  in the recording (seqs `[52,53,54]`, `[66,67,68]`, `[79,80,81,82,83,84,85]`).
- `recorder_artifact` flags the final Stop-button click (seq `121`).
- `key_frames` returns 12 real screenshot paths spanning the whole session.

The real recording contains no `type`/`Backspace` events, so `text_edit_churn`
naturally reports zero runs against it. That heuristic was verified instead
against a small synthetic fixture (`type: "pyton tutoral"` → 5 backspaces →
`type: "tutorial"`), where it correctly isolates the run and computes
`net_text`.
