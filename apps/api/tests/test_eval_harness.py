"""The eval harness must keep working: replay recorded answers and score them."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def test_offline_eval_scores_recorded_answers(capsys, monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    from eval import run_eval

    assert run_eval.main(["--offline"]) == 0
    results = json.loads(capsys.readouterr().err)
    assert {r["fixture"] for r in results} >= {"podcast_money", "tutorial_shortcuts"}
    for r in results:
        assert r["recall"] == 1.0 and r["sentence_starts"] == 1.0 and r["length_ok"] == 1.0
