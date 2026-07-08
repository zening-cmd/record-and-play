#!/usr/bin/env python3
"""Component 3: deterministic pre-processor for DesktopRecorder output.

Reads a recording folder (meta.json + steps.jsonl + screenshots/) and produces
a compact timeline, noise CANDIDATES, a signal path, key frames, and parameter
candidates for a downstream LLM agent to reason about intent. This script does
not decide final intent -- it only flags candidates and extracts structure.
"""

import argparse
import json
import math
import os
import sys

PASTE_KEYS = ("Ctrl+V", "Ctrl+Shift+V")
UNDO_KEY = "Ctrl+Z"
COPY_KEY = "Ctrl+C"
GAP_STEP_TYPES = ("click", "double_click")
MAX_GAP = 1
CLICK_TYPES = ("click", "double_click")
REDUNDANT_CLICK_PX = 8
MENU_ITEM_HINT = "menuitem"
KNOWN_MENU_ACTIONS = {
    "copy", "paste", "paste special", "cut", "delete", "rename",
    "insert row", "insert column", "delete row", "delete column",
    "undo", "redo", "paste values only", "paste format only",
}
KEY_FRAME_CAP = 12
ELEMENT_NAME_TRUNC = 60
TEXT_TRUNC = 40


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------

def find_latest_folder(recordings_root):
    subfolders = [
        os.path.join(recordings_root, name)
        for name in os.listdir(recordings_root)
        if os.path.isdir(os.path.join(recordings_root, name))
    ]
    if not subfolders:
        raise SystemExit(f"No recording subfolders found under: {recordings_root}")
    subfolders.sort(key=os.path.getmtime, reverse=True)
    return subfolders[0]


def load_recording(folder):
    meta_path = os.path.join(folder, "meta.json")
    steps_path = os.path.join(folder, "steps.jsonl")
    if not os.path.isfile(meta_path):
        raise SystemExit(f"meta.json not found in: {folder}")
    if not os.path.isfile(steps_path):
        raise SystemExit(f"steps.jsonl not found in: {folder}")

    with open(meta_path, "r", encoding="utf-8") as f:
        meta = json.load(f)

    steps = []
    with open(steps_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                steps.append(json.loads(line))
    steps.sort(key=lambda s: s.get("seq", 0))
    return meta, steps


# ---------------------------------------------------------------------------
# Formatting helpers
# ---------------------------------------------------------------------------

def truncate(text, n):
    if text is None:
        return ""
    text = str(text).replace("\n", " ").strip()
    if len(text) <= n:
        return text
    return text[: n - 3] + "..."


def format_element(element):
    if not element:
        return ""
    name = truncate(element.get("name"), ELEMENT_NAME_TRUNC)
    control = element.get("control") or ""
    if not name and not control:
        return ""
    return "{%s|%s}" % (name, control)


def format_detail(step):
    t = step.get("type")
    if t in ("click", "double_click"):
        return "@%s,%s %s" % (step.get("x"), step.get("y"), step.get("button") or "")
    if t == "scroll":
        return "@%s,%s dx=%s dy=%s" % (step.get("x"), step.get("y"), step.get("dx"), step.get("dy"))
    if t == "type":
        return '"%s"' % truncate(step.get("text"), TEXT_TRUNC)
    if t == "key":
        return step.get("key") or ""
    return ""


def compact_line(step, seq_width):
    seq_str = str(step.get("seq")).rjust(seq_width)
    line = "[%s] %-11s %-22s" % (seq_str, step.get("type"), format_detail(step))
    elem = format_element(step.get("element"))
    if elem:
        line += " " + elem
    window = step.get("window") or ""
    line += "  | %s" % window
    return line


# ---------------------------------------------------------------------------
# Shared grouping helper
# ---------------------------------------------------------------------------

def group_contiguous_indices(idxs):
    """Group a sorted list of step-list indices into runs of consecutive ints."""
    runs = []
    cur = []
    for idx in idxs:
        if cur and idx == cur[-1] + 1:
            cur.append(idx)
        else:
            if cur:
                runs.append(cur)
            cur = [idx]
    if cur:
        runs.append(cur)
    return runs


# ---------------------------------------------------------------------------
# Noise-candidate heuristics
# ---------------------------------------------------------------------------

def detect_recorder_artifact(steps):
    idxs = [
        i for i, s in enumerate(steps)
        if s.get("window") and "Desktop Action Recorder" in s["window"]
    ]
    entries = []
    for run in group_contiguous_indices(idxs):
        entries.append({
            "seqs": [steps[i]["seq"] for i in run],
            "category": "recorder_artifact",
            "reason": "click on the recorder's own Start/Stop control UI, not part of the recorded task",
        })
    return entries


def detect_text_edit_churn(steps):
    def is_churn_step(s):
        return s.get("type") == "type" or (s.get("type") == "key" and s.get("key") == "Backspace")

    entries = []
    n = len(steps)
    i = 0
    while i < n:
        if is_churn_step(steps[i]):
            j = i
            while j < n and is_churn_step(steps[j]):
                j += 1
            run = steps[i:j]
            has_backspace = any(s.get("type") == "key" for s in run)
            if has_backspace:
                net_text = ""
                for s in run:
                    if s.get("type") == "type":
                        net_text += s.get("text") or ""
                    elif s.get("type") == "key" and s.get("key") == "Backspace":
                        net_text = net_text[:-1]
                entries.append({
                    "seqs": [s["seq"] for s in run],
                    "category": "text_edit_churn",
                    "reason": "typing interleaved with backspace corrections; net_text is the settled result",
                    "net_text": net_text,
                })
            i = j
        else:
            i += 1
    return entries


def detect_paste_format_churn(steps):
    entries = []
    n = len(steps)
    i = 0
    while i < n:
        step = steps[i]
        if step.get("type") == "key" and step.get("key") in PASTE_KEYS:
            episode_window = step.get("window")
            episode_idx = [i]
            last_match_idx = i
            gap_count = 0
            j = i + 1
            while j < n:
                s = steps[j]
                if s.get("window") != episode_window:
                    break
                if s.get("type") == "key" and s.get("key") in PASTE_KEYS + (UNDO_KEY,):
                    episode_idx.append(j)
                    last_match_idx = j
                    gap_count = 0
                    j += 1
                    continue
                if s.get("type") in GAP_STEP_TYPES and gap_count < MAX_GAP:
                    episode_idx.append(j)
                    gap_count += 1
                    j += 1
                    continue
                break
            # drop trailing tentative gap steps that came after the last real match
            while episode_idx and episode_idx[-1] > last_match_idx:
                episode_idx.pop()

            has_undo = any(
                steps[k].get("type") == "key" and steps[k].get("key") == UNDO_KEY
                for k in episode_idx
            )
            if has_undo and len(episode_idx) >= 2:
                net_paste = None
                for k in episode_idx:
                    s = steps[k]
                    if s.get("type") == "key" and s.get("key") in PASTE_KEYS:
                        followed_by_undo = any(
                            steps[k2].get("type") == "key" and steps[k2].get("key") == UNDO_KEY
                            for k2 in episode_idx if k2 > k
                        )
                        if not followed_by_undo:
                            net_paste = s.get("key")
                entries.append({
                    "seqs": [steps[k]["seq"] for k in episode_idx],
                    "category": "paste_format_churn",
                    "reason": "paste followed by undo (and re-paste) while settling on a formatting variant",
                    "net_paste": net_paste or "(fully reverted)",
                })
                i = last_match_idx + 1
                continue
        i += 1
    return entries


def detect_abandoned_menu(steps):
    def looks_like_menu_item(el):
        if not el:
            return False
        control = (el.get("control") or "").lower()
        name = (el.get("name") or "").strip().lower()
        if MENU_ITEM_HINT in control:
            return True
        if name in KNOWN_MENU_ACTIONS:
            return True
        return False

    n = len(steps)
    flagged = []
    for i, s in enumerate(steps):
        if s.get("button") != "right":
            continue
        followed_by_menu_item = any(
            looks_like_menu_item(steps[k].get("element"))
            for k in range(i + 1, min(i + 3, n))
        )
        if not followed_by_menu_item:
            flagged.append(i)

    entries = []
    for run in group_contiguous_indices(flagged):
        entries.append({
            "seqs": [steps[i]["seq"] for i in run],
            "category": "abandoned_menu",
            "reason": "right-click context menu opened but no menu item was selected afterward",
        })
    return entries


def detect_exploratory_scroll(steps):
    idxs = [i for i, s in enumerate(steps) if s.get("type") == "scroll"]
    entries = []
    for run in group_contiguous_indices(idxs):
        if len(run) >= 2:
            entries.append({
                "seqs": [steps[i]["seq"] for i in run],
                "category": "exploratory_scroll",
                "reason": "scrolling to locate content",
            })
    return entries


def detect_redundant_click(steps):
    n = len(steps)
    close_idx = set()
    for i in range(1, n):
        a, b = steps[i - 1], steps[i]
        if a.get("type") not in CLICK_TYPES or b.get("type") not in CLICK_TYPES:
            continue
        ax, ay, bx, by = a.get("x"), a.get("y"), b.get("x"), b.get("y")
        if None in (ax, ay, bx, by):
            continue
        if math.hypot(bx - ax, by - ay) <= REDUNDANT_CLICK_PX:
            close_idx.add(i - 1)
            close_idx.add(i)

    entries = []
    for run in group_contiguous_indices(sorted(close_idx)):
        if len(run) >= 2:
            entries.append({
                "seqs": [steps[i]["seq"] for i in run],
                "category": "redundant_click",
                "reason": "consecutive clicks at nearly the same location -- possible selection fumbling",
            })
    return entries


def detect_noise(steps):
    noise = []
    noise += detect_recorder_artifact(steps)
    noise += detect_text_edit_churn(steps)
    noise += detect_paste_format_churn(steps)
    noise += detect_abandoned_menu(steps)
    noise += detect_exploratory_scroll(steps)
    noise += detect_redundant_click(steps)
    noise.sort(key=lambda e: e["seqs"][0])
    return noise


# ---------------------------------------------------------------------------
# Signal path, key frames, parameter candidates
# ---------------------------------------------------------------------------

def compute_signal_seqs(steps, noise_entries):
    noisy = set()
    for e in noise_entries:
        noisy.update(e["seqs"])
    return [s["seq"] for s in steps if s["seq"] not in noisy]


def compute_key_frames(steps, signal_seqs, cap=KEY_FRAME_CAP):
    by_seq = {s["seq"]: s for s in steps}
    candidates = set()

    if signal_seqs:
        candidates.add(signal_seqs[0])
        candidates.add(signal_seqs[-1])

    prev_window = None
    for s in steps:
        window = s.get("window")
        if prev_window is not None and window != prev_window:
            candidates.add(s["seq"])
        prev_window = window

    n = len(steps)
    for i, s in enumerate(steps):
        if s.get("type") == "key" and s.get("key") == COPY_KEY and i + 1 < n:
            candidates.add(steps[i + 1]["seq"])
        if s.get("type") == "key" and s.get("key") in PASTE_KEYS and i + 1 < n:
            candidates.add(steps[i + 1]["seq"])

    sorted_candidates = sorted(candidates)
    if len(sorted_candidates) > cap:
        count = len(sorted_candidates)
        picked = sorted({round(i * (count - 1) / (cap - 1)) for i in range(cap)})
        sorted_candidates = [sorted_candidates[i] for i in picked]

    frames = []
    for seq in sorted_candidates:
        step = by_seq.get(seq)
        if step and step.get("screenshot"):
            frames.append(step["screenshot"])
    return frames


def compute_param_candidates(steps, text_churn_entries):
    candidates = []

    for e in text_churn_entries:
        net = e.get("net_text")
        if net:
            candidates.append({
                "value": net,
                "source_seqs": e["seqs"],
                "guessed_role": "typed_text",
            })

    n = len(steps)
    for i, s in enumerate(steps):
        if s.get("type") == "key" and s.get("key") == COPY_KEY:
            name = None
            src_seqs = [s["seq"]]
            for back in range(i - 1, max(i - 4, -1), -1):
                el = steps[back].get("element")
                if el and el.get("name"):
                    name = el["name"]
                    src_seqs.append(steps[back]["seq"])
                    break
            if name:
                role = "copied_title" if len(name) <= TEXT_TRUNC else "copied_description"
                candidates.append({
                    "value": name,
                    "source_seqs": sorted(src_seqs),
                    "guessed_role": role,
                })

    return candidates


# ---------------------------------------------------------------------------
# Report assembly & printing
# ---------------------------------------------------------------------------

def build_report(folder, meta, steps):
    seq_width = len(str(len(steps)))
    timeline = [compact_line(s, seq_width) for s in steps]

    noise = detect_noise(steps)
    text_churn = [e for e in noise if e["category"] == "text_edit_churn"]
    signal_seqs = compute_signal_seqs(steps, noise)
    key_frames = compute_key_frames(steps, signal_seqs)
    param_candidates = compute_param_candidates(steps, text_churn)

    return {
        "folder": folder,
        "meta": meta,
        "step_count": len(steps),
        "timeline": timeline,
        "signal_seqs": signal_seqs,
        "noise": noise,
        "key_frames": key_frames,
        "param_candidates": param_candidates,
    }


def print_report(report, steps):
    by_seq = {s["seq"]: s for s in steps}
    seq_width = len(str(report["step_count"]))

    print("=" * 78)
    print("Component 3 analysis: %s" % report["folder"])
    print("=" * 78)
    print("steps: %d" % report["step_count"])
    m = report["meta"]
    print("os: %s | screen: %sx%s | started: %s | stopped: %s" % (
        m.get("os"), m.get("screen_width"), m.get("screen_height"),
        m.get("started_at"), m.get("stopped_at"),
    ))

    print("\n--- Timeline (%d steps) ---" % len(report["timeline"]))
    for line in report["timeline"]:
        print(line)

    print("\n--- Noise candidates (%d groups) ---" % len(report["noise"]))
    if not report["noise"]:
        print("(none detected)")
    for entry in report["noise"]:
        extra = ""
        if "net_text" in entry:
            extra = ' net_text=%r' % entry["net_text"]
        elif "net_paste" in entry:
            extra = ' net_paste=%r' % entry["net_paste"]
        print("[%s] seqs=%s%s" % (entry["category"], entry["seqs"], extra))
        print("    reason: %s" % entry["reason"])

    print("\n--- Signal path (%d/%d steps) ---" % (len(report["signal_seqs"]), report["step_count"]))
    for seq in report["signal_seqs"]:
        print(compact_line(by_seq[seq], seq_width))

    print("\n--- Key frames (%d) ---" % len(report["key_frames"]))
    for path in report["key_frames"]:
        print(path)

    print("\n--- Parameter candidates (%d) ---" % len(report["param_candidates"]))
    for p in report["param_candidates"]:
        print("- [%s] %r  (seqs=%s)" % (p["guessed_role"], p["value"], p["source_seqs"]))

    print("=" * 78)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    script_dir = os.path.dirname(os.path.abspath(__file__))
    default_root = os.path.join(script_dir, "..", "recorder", "dist", "recordings")

    parser = argparse.ArgumentParser(description="Analyze a DesktopRecorder recording folder.")
    parser.add_argument("--folder", help="Path to a specific recording folder to analyze.")
    parser.add_argument("--recordings-root", default=default_root,
                         help="Root folder containing recording subfolders (default: %(default)s).")
    parser.add_argument("--out", help="Path to write the full structured JSON report.")
    args = parser.parse_args()

    if args.folder:
        folder = args.folder
        if not os.path.isdir(folder):
            raise SystemExit(f"--folder does not exist: {folder}")
    else:
        recordings_root = os.path.abspath(args.recordings_root)
        if not os.path.isdir(recordings_root):
            raise SystemExit(
                "Recordings root not found: %s\n"
                "Pass --folder <recording dir> or --recordings-root <dir> explicitly." % recordings_root
            )
        folder = find_latest_folder(recordings_root)

    meta, steps = load_recording(folder)
    report = build_report(folder, meta, steps)
    print_report(report, steps)

    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump(report, f, indent=2)
        print("\nWrote JSON report to: %s" % args.out)


if __name__ == "__main__":
    main()
