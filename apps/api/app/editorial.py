"""
Editorial decisions: which moments of a transcript make good standalone clips.

Kept separate from rendering. The flow for the transcript engine:

1. `sentence_index`: Whisper words -> numbered sentences (break on . ? ! and pauses > 0.7 s).
   The model picks sentence ids, never raw timestamps, so every clip starts on a real
   sentence start and ends on a real sentence end by construction.
2. `windows`: long transcripts are cut into overlapping ~12 minute windows so a prompt never
   approaches a model's context limit and every part of the video is considered.
3. `build_prompt`: one prompt per window, with rules for the content type (podcast,
   tutorial, gaming, ...), the clip length range, and a scoring rubric.
4. `to_candidate`: validates one model item. The model fills the rubric (0-10 per
   criterion); the final score is computed here from configurable weights. Clips start at
   the model's chosen hook sentence (dead lead-ins are cut). Weak spots become review flags.
5. `spread`: global ranking with a per-window cap, so picks cover the whole video instead of
   clustering where the model happened to like the first windows.

The scores are editorial heuristics for ranking clips within one video. They are not
validated predictions of views and the UI never presents them as such.
"""

import math
import os
import re
from typing import Dict, List, Optional

SENTENCE_PAUSE = 0.7
WINDOW_SECONDS = float(os.environ.get("CLIPPERX_WINDOW_SECONDS", 720))  # 12 minutes
WINDOW_OVERLAP = float(os.environ.get("CLIPPERX_WINDOW_OVERLAP", 120))
_SENTENCE_END = re.compile(r"[.?!…][\"'”’)\]]*$")

RUBRIC = ["hook", "emotion", "curiosity", "standalone", "payoff", "shareability", "visual", "ending"]
RUBRIC_LABELS = {
    "hook": "Hook strength", "emotion": "Emotional engagement", "curiosity": "Curiosity / retention",
    "standalone": "Standalone context", "payoff": "Story / payoff", "shareability": "Shareability",
    "visual": "Visual potential", "ending": "Ending quality",
}
DEFAULT_WEIGHTS = {"hook": 20, "emotion": 15, "curiosity": 15, "standalone": 15, "payoff": 15,
                   "shareability": 10, "visual": 10, "ending": 10}

CONTENT_GUIDANCE = {
    "podcast": "a podcast conversation. Look for strong opinions, surprising facts, personal stories with an "
               "outcome, and clear advice. One speaker's complete answer usually makes the best clip.",
    "interview": "an interview. Prefer a question plus its complete answer, or a self-contained answer whose "
                 "question is obvious from the answer itself. Avoid answers that depend on an earlier question.",
    "tutorial": "a tutorial. Pick one complete tip or step with its result: what to do, how, and why it matters. "
                "Skip setup, recaps and 'as I showed earlier' moments.",
    "product": "a product demo or customer testimonial. Pick a clear problem -> solution -> result moment, "
               "concrete numbers, or an honest reaction. Avoid feature lists without a benefit.",
    "gaming": "gaming with commentary. Pick reactions to big moments, funny commentary, clutch plays being "
              "narrated, and strong opinions. Commentary must make sense without seeing the earlier match.",
    "reaction": "a reaction video. Pick the strongest genuine reactions together with enough of what is "
                "being reacted to that a new viewer understands it.",
    "talking_head": "a talking-head or motivational video. Pick a single idea delivered with conviction, "
                    "ideally with a vivid example and a memorable closing line.",
}

PROMPT = """You are a senior short-form video editor. The transcript below is {content_guidance}

Each line is one sentence: "[id | start-end] text" (seconds from the start of the video).

Pick up to {max_clips} clips. A clip is a run of consecutive sentences, given by start_id and end_id.

What makes a clip publishable:
1. Length: between {min_seconds:g} and {max_seconds:g} seconds (end of the last sentence minus start of the first).
2. Standalone: a viewer who has not seen anything else understands it. Reject clips that lean on
   something unexplained ("as I said", "that thing", a "he" or "it" never introduced).
3. Structure: an opening that grabs attention, development, and a payoff. The last sentence must
   complete the thought (the answer, the result, the punchline). Never end before the conclusion.
4. hook_sentence_id: the sentence inside the clip that makes the strongest first line. Usually it
   is start_id. If the first sentences are a slow lead-in, choose the sentence where it gets
   interesting; the clip will start there, so the clip must still work from that sentence.
5. No two clips cover the same point. Spread clips across the whole transcript.
{exclude_rule}
Score every clip from 0 to 10 on each criterion. Be strict: 5 is average, 8 or more is rare.
- hook: does the first sentence stop the scroll?
- emotion: feeling, conviction, humour, tension
- curiosity: does it make people want to keep watching?
- standalone: understandable with no other context
- payoff: a satisfying answer, result or turn
- shareability: would someone send this to a friend?
- visual: likely to look good on screen (reactions, gestures, demos)
- ending: does it end cleanly on a finished thought?
confidence: 0 to 1, how sure you are that the clip works on its own.

Also write for each clip:
- title: at most 8 words
- hook_line: on-screen text for the first seconds, at most 8 words, NOT copied from the transcript
- description: one or two sentences for the post
- hashtags: 3 to 5, each starting with #
- explanation: one or two sentences on why the clip works (or what is weak)
- broll: up to 3 sentences where a photo or video would illustrate what is said:
  [{{"at_id": 14, "show": "concrete description"}}]; an empty list if nothing fits

Return ONLY JSON in this shape:
{{"clips": [{{"start_id": 12, "end_id": 19, "hook_sentence_id": 13, "title": "...", "hook_line": "...",
"description": "...", "hashtags": ["#..."], "scores": {{"hook": 7, "emotion": 6, "curiosity": 7,
"standalone": 8, "payoff": 7, "shareability": 6, "visual": 5, "ending": 8}}, "confidence": 0.7,
"explanation": "...", "broll": []}}]}}

TRANSCRIPT:
{transcript}"""


# --- Sentences ------------------------------------------------------------------------------

def ends_sentence(word: str) -> bool:
    return bool(_SENTENCE_END.search(word.strip()))


def split_sentences(words: List[dict], pause: float = SENTENCE_PAUSE) -> List[tuple]:
    """[(first_index, last_index)] of each sentence: breaks on . ? ! and on long pauses."""
    out, first = [], 0
    for i, w in enumerate(words):
        nxt = words[i + 1] if i + 1 < len(words) else None
        if nxt is None or ends_sentence(w["word"]) or nxt["start"] - w["end"] > pause:
            out.append((first, i))
            first = i + 1
    return out


def sentence_index(segments: List[dict]) -> List[dict]:
    """Numbered sentences [{id, start, end, text}] from Whisper segments."""
    words = [w for s in segments for w in s.get("words") or []]
    out = []
    for first, last in split_sentences(words) if words else []:
        span = words[first:last + 1]
        out.append({
            "id": len(out), "start": span[0]["start"], "end": span[-1]["end"],
            "text": " ".join(w["word"].strip() for w in span),
        })
    return out


def windows(sentences: List[dict], size: float = WINDOW_SECONDS, overlap: float = WINDOW_OVERLAP) -> List[List[dict]]:
    """Overlapping time windows of whole sentences; one window when the transcript is short."""
    if not sentences:
        return []
    total = sentences[-1]["end"] - sentences[0]["start"]
    if total <= size + 180:
        return [sentences]
    out, t0, step = [], sentences[0]["start"], max(60.0, size - overlap)
    while True:
        window = [s for s in sentences if s["start"] >= t0 - 1e-6 and s["end"] <= t0 + size + 1e-6]
        if window:
            out.append(window)
        if t0 + size >= sentences[-1]["end"]:
            break
        t0 += step
    return out


def build_prompt(sentences: List[dict], max_clips: int, min_seconds: float, max_seconds: float,
                 content_type: str = "podcast", exclude: Optional[List[tuple]] = None) -> str:
    guidance = CONTENT_GUIDANCE.get(content_type, CONTENT_GUIDANCE["podcast"])
    exclude_rule = ""
    if exclude:
        ranges = ", ".join(f"{a}-{b}" for a, b in exclude)
        exclude_rule = f"6. Sentences {ranges} are already used by other clips: do not reuse them.\n"
    transcript = "\n".join(f"[{s['id']} | {s['start']:.1f}-{s['end']:.1f}] {s['text']}" for s in sentences)
    return PROMPT.format(
        content_guidance=guidance, max_clips=max_clips, min_seconds=min_seconds,
        max_seconds=max_seconds, exclude_rule=exclude_rule, transcript=transcript,
    )


# --- Scores ---------------------------------------------------------------------------------

def load_weights() -> Dict[str, float]:
    """CLIPPERX_SCORE_WEIGHTS="hook=20,payoff=15,..." (criteria not listed weigh 0)."""
    raw = os.environ.get("CLIPPERX_SCORE_WEIGHTS", "").strip()
    if not raw:
        return dict(DEFAULT_WEIGHTS)
    weights = {k: 0.0 for k in RUBRIC}
    try:
        for part in raw.split(","):
            key, _, value = part.partition("=")
            key = key.strip()
            if key in weights:
                weights[key] = max(0.0, float(value))
    except ValueError:
        return dict(DEFAULT_WEIGHTS)
    return weights if sum(weights.values()) > 0 else dict(DEFAULT_WEIGHTS)


def clean_rubric(scores) -> dict:
    """0-10 per criterion from whatever the model sent; missing ones are 0 and listed."""
    from app.candidates import coerce_number

    scores = scores if isinstance(scores, dict) else {}
    out, missing = {}, []
    for key in RUBRIC:
        value = coerce_number(scores.get(key), scale=10)
        if value is None:
            missing.append(key)
            value = 0.0
        out[key] = round(max(0.0, min(10.0, value)), 1)
    out["_missing"] = missing
    return out


def final_score(rubric: dict, weights: Optional[Dict[str, float]] = None) -> float:
    """Weighted average of the rubric, 0-100."""
    weights = weights or load_weights()
    total = sum(weights.get(k, 0) for k in RUBRIC) or 1.0
    value = sum(weights.get(k, 0) * float(rubric.get(k) or 0) for k in RUBRIC) / total * 10
    return round(value, 2)


# --- Candidates -----------------------------------------------------------------------------

def _norm(text: str) -> str:
    return re.sub(r"[^\w ]", "", text.lower()).strip()


def clean_hashtags(tags) -> List[str]:
    out, seen = [], set()
    for tag in tags if isinstance(tags, list) else []:
        word = re.sub(r"[^\w]", "", str(tag))
        if word and word.lower() not in seen:
            seen.add(word.lower())
            out.append("#" + word)
    return out[:5]


def to_candidate(raw: dict, by_id: Dict[int, dict]) -> Optional[dict]:
    """One model item -> a candidate with exact sentence times, or None when it can't be used."""
    from app.candidates import coerce_number

    if not isinstance(raw, dict):
        return None
    start_id, end_id = coerce_number(raw.get("start_id")), coerce_number(raw.get("end_id"))
    if start_id is None or end_id is None:
        return None
    start_id, end_id = int(start_id), int(end_id)
    if start_id not in by_id or end_id not in by_id or end_id < start_id:
        return None
    hook_id = coerce_number(raw.get("hook_sentence_id"))
    hook_id = int(hook_id) if hook_id is not None and start_id <= int(hook_id) <= end_id else start_id
    if hook_id not in by_id:
        hook_id = start_id

    rubric = clean_rubric(raw.get("scores"))
    missing = rubric.pop("_missing")
    score = final_score(rubric)
    confidence = coerce_number(raw.get("confidence"))
    if confidence is None:
        confidence = 0.5
    elif confidence > 1:
        confidence = confidence / 100 if confidence <= 100 else 1.0
    confidence = round(max(0.0, min(1.0, confidence)), 2)

    clip_text = " ".join(by_id[i]["text"] for i in range(hook_id, end_id + 1) if i in by_id)
    hook_line = str(raw.get("hook_line") or "").strip().strip('"')
    if len(hook_line.split()) > 8 or (hook_line and _norm(hook_line) in _norm(clip_text)):
        hook_line = ""  # too long, or just a transcript copy: not useful as on-screen text

    reasons = []
    if confidence < 0.5:
        reasons.append("Low model confidence")
    if rubric["standalone"] < 5:
        reasons.append("May need missing context")
    if rubric["ending"] < 5:
        reasons.append("Weak or abrupt ending")
    if rubric["payoff"] < 4:
        reasons.append("Little payoff")
    if missing:
        reasons.append("The model skipped some scores")

    broll = []
    for idea in raw.get("broll") if isinstance(raw.get("broll"), list) else []:
        if not isinstance(idea, dict):
            continue
        at = coerce_number(idea.get("at_id"))
        show = str(idea.get("show") or "").strip()
        if at is not None and int(at) in by_id and show:
            broll.append({"at_seconds": by_id[int(at)]["start"], "show": show})

    explanation = str(raw.get("explanation") or raw.get("reasoning") or "").strip()
    return {
        "start_seconds": by_id[hook_id]["start"],
        "end_seconds": by_id[end_id]["end"],
        "start_id": hook_id, "end_id": end_id,
        "lead_in_cut": hook_id != start_id,
        "title": str(raw.get("title") or "").strip()[:120] or "Untitled clip",
        "hook_transcript": by_id[hook_id]["text"],
        "hook_line": hook_line,
        "description": str(raw.get("description") or "").strip()[:500],
        "hashtags": clean_hashtags(raw.get("hashtags")),
        "reasoning": explanation,
        "explanation": explanation,
        "rubric": rubric,
        "final_score": score,
        "virality_score": round(score),
        "confidence": confidence,
        "needs_review": bool(reasons),
        "review_reasons": reasons,
        "broll": broll,
    }


def _overlap(a: dict, b: dict) -> float:
    inter = min(a["end_seconds"], b["end_seconds"]) - max(a["start_seconds"], b["start_seconds"])
    shorter = min(a["end_seconds"] - a["start_seconds"], b["end_seconds"] - b["start_seconds"]) or 1.0
    return max(0.0, inter) / shorter


def spread(candidates: List[dict], max_clips: int, n_windows: int, extra: int = 0) -> List[dict]:
    """
    Best first, but at most ~1.25x a fair share from any one window, and never two picks
    covering mostly the same span. Returns up to max_clips + extra candidates in priority order
    (the extras are backups for when snapping drops a pick).
    """
    ranked = sorted(candidates, key=lambda c: c.get("final_score", 0), reverse=True)
    cap = max_clips if n_windows <= 1 else math.ceil(max_clips / n_windows * 1.25)
    chosen: List[dict] = []
    per_window: Dict[int, int] = {}
    want = max_clips + extra
    for relaxed in (False, True):
        for cand in ranked:
            if len(chosen) >= want:
                break
            if any(c is cand for c in chosen) or any(_overlap(cand, c) > 0.5 for c in chosen):
                continue
            window = cand.get("window", 0)
            if not relaxed and per_window.get(window, 0) >= cap:
                continue
            chosen.append(cand)
            per_window[window] = per_window.get(window, 0) + 1
    for rank, cand in enumerate(chosen):
        cand["priority"] = rank
    return chosen
