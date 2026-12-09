"""
Measures clip picking against hand-labelled transcripts, so prompt or model changes can be
compared with numbers instead of impressions.

    python -m eval.run_eval                  # live: calls the model (needs OPENROUTER_API_KEY)
    python -m eval.run_eval --model x/y      # a specific OpenRouter model
    python -m eval.run_eval --offline        # replays each fixture's recorded answer (no network)

Per fixture it reports:
- recall: expected clips matched by a picked clip (time overlap / union >= 0.5)
- precision: picked clips that match an expected clip
- start_ok / end_ok: matched clips whose start / end is within 1.5 s of the expected boundary
- sentence_starts: picked clips that start exactly on a sentence start (should always be 1.0)
- length_ok: picked clips inside the length range

Fixtures live in eval/fixtures/*.json: "sentences" (one string each), "expected" sentence
ranges [first, last], and optionally "recorded_answer" (a model answer to replay offline).
Word timings are synthesised (0.3 s words, 0.1 s gaps, 0.8 s between sentences).
"""

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import transcript_pipeline as tp  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def synth_segments(sentences):
    words, t = [], 0.0
    for sentence in sentences:
        for token in sentence.split():
            words.append({"word": token, "start": round(t, 3), "end": round(t + 0.3, 3)})
            t += 0.4
        t += 0.7
    out, first = [], 0
    for sentence in sentences:
        n = len(sentence.split())
        chunk = words[first:first + n]
        out.append({"start": chunk[0]["start"], "end": chunk[-1]["end"], "text": sentence, "words": chunk})
        first += n
    return out


def iou(a, b):
    inter = max(0.0, min(a[1], b[1]) - max(a[0], b[0]))
    union = max(a[1], b[1]) - min(a[0], b[0])
    return inter / union if union else 0.0


def evaluate(fixture: dict, model: str, offline: bool, min_s: float, max_s: float) -> dict:
    segments = synth_segments(fixture["sentences"])
    if offline:
        answer = json.dumps(fixture["recorded_answer"])
        original = tp._complete
        tp._complete = lambda *_args: answer
        try:
            candidates, used = tp.pick_clips(segments, 5, "recorded", min_s, max_s,
                                             content_type=fixture.get("content_type", "podcast"),
                                             allow_fallback=False)
        finally:
            tp._complete = original
    else:
        candidates, used = tp.pick_clips(segments, 5, model, min_s, max_s,
                                         content_type=fixture.get("content_type", "podcast"))
    clips = tp.build_clips(candidates, segments, segments[-1]["end"] + 1, min_s, max_s, max_count=5)
    picked = [(tp.parse_ts(c["start_time"]), tp.parse_ts(c["end_time"])) for c in clips]
    expected = [(segments[a]["start"], segments[b]["end"]) for a, b in fixture["expected"]]
    sentence_starts = {round(s["start"], 2) for s in segments}

    matched_expected, matched_picked, start_ok, end_ok = 0, 0, 0, 0
    for exp in expected:
        best = max(picked, key=lambda p: iou(p, exp), default=None)
        if best and iou(best, exp) >= 0.5:
            matched_expected += 1
            start_ok += abs(best[0] + tp.LEAD_PAD - exp[0]) <= 1.5
            end_ok += abs(best[1] - tp.TAIL_PAD - exp[1]) <= 1.5
    for p in picked:
        matched_picked += any(iou(p, e) >= 0.5 for e in expected)
    starts_on_sentence = sum(round(p[0] + tp.LEAD_PAD, 2) in sentence_starts for p in picked)
    length_ok = sum(min_s <= p[1] - p[0] <= max_s for p in picked)

    def ratio(n, d):
        return round(n / d, 2) if d else None

    return {
        "fixture": fixture["name"], "model": used, "picked": len(picked), "expected": len(expected),
        "recall": ratio(matched_expected, len(expected)), "precision": ratio(matched_picked, len(picked)),
        "start_ok": ratio(start_ok, matched_expected), "end_ok": ratio(end_ok, matched_expected),
        "sentence_starts": ratio(starts_on_sentence, len(picked)), "length_ok": ratio(length_ok, len(picked)),
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--model", default="", help="OpenRouter model id (default: the server default)")
    parser.add_argument("--offline", action="store_true", help="replay recorded answers, no network")
    parser.add_argument("--min-seconds", type=float, default=10)
    parser.add_argument("--max-seconds", type=float, default=45)
    args = parser.parse_args(argv)
    if args.offline:
        import os

        os.environ.setdefault("OPENROUTER_API_KEY", "offline-replay")  # never sent anywhere
    results = []
    for path in sorted(FIXTURES.glob("*.json")):
        fixture = json.loads(path.read_text(encoding="utf-8"))
        if args.offline and "recorded_answer" not in fixture:
            continue
        results.append(evaluate(fixture, args.model, args.offline, args.min_seconds, args.max_seconds))
    cols = ["fixture", "model", "picked", "expected", "recall", "precision", "start_ok", "end_ok",
            "sentence_starts", "length_ok"]
    print("\t".join(cols))
    for r in results:
        print("\t".join(str(r[c]) for c in cols))
    print(json.dumps(results, indent=2), file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
