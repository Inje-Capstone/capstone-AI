"""발표 슬라이드 숫자 생성기 — 통계 계산과 세트 이름."""

import importlib.util
from pathlib import Path

SPEC = importlib.util.spec_from_file_location(
    "build_deck_data", Path(__file__).resolve().parents[1] / "scripts" / "build_deck_data.py")
deck = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(deck)


def test_wilson_interval_stays_inside_0_100_and_contains_rate():
    lo, hi = deck.wilson(161, 189)
    assert 0 <= lo < 161 / 189 * 100 < hi <= 100
    assert (lo, hi) == (79.4, 89.5)
    assert deck.wilson(17, 17)[1] == 100.0
    assert deck.wilson(0, 0) == [0.0, 0.0]


def test_mcnemar_exact_matches_binomial_tail():
    assert deck.mcnemar_exact(0, 0) == 1.0
    assert deck.mcnemar_exact(5, 5) == 1.0
    # b=6, c=0 → 2 × (1/2)^6
    assert abs(deck.mcnemar_exact(6, 0) - 2 / 64) < 1e-12
    assert deck.mcnemar_exact(89, 0) < 1e-20


def test_set_labels_are_readable():
    assert deck.set_label("PO425") == "’25 PO 4차전"
    assert deck.set_label("WC25") == "’25 와일드카드 2차전"
    assert deck.set_label("KS4") == "한국시리즈 4차전"
    assert deck.set_label("조정용") == "조정용 3편"


def test_summarize_cells_counts_scored_and_quiet_cells(tmp_path):
    import json
    raw = {}
    for mode in deck.MODES:
        verdict = "맞음" if mode != "no_pose" else "틀림"
        raw[f"A|{mode}|v|1.0"] = ["strikeout", verdict, ["strikeout"]]
        raw[f"A|{mode}|v|2.0"] = ["none", "헛판정" if mode == "full" else "조용함", []]
    path = tmp_path / "cells.json"
    path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
    s = deck.summarize_cells(path)
    assert (s["scored"], s["quiet"], s["correct"], s["false_pos"]) == (1, 1, 1, 1)
    pose = next(a for a in s["ablation"] if a["mode"] == "no_pose")
    assert (pose["only_full"], pose["only_other"]) == (1, 0)
