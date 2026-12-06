#!/usr/bin/env python
"""발표 슬라이드(data/analysis/deck/index.html)가 읽는 숫자를 한 파일로 모은다.

슬라이드는 숫자를 직접 들고 있지 않다. 다시 잰 뒤 이 스크립트만 돌리면 그래프가 바뀐다.

- `data/analysis/progress.csv` — 고칠 때마다 잰 v7 27세트 정확도(마지막 줄이 현재)
- `data/analysis/deck/facts.json` — 측정 파일이 없는 수치(블라인드 홀드아웃·실시간·작업 시간)
- `--cells <채점 JSON>` — exp_score2.py가 남긴 칸별 결과(레포 밖). 주면 플레이 종류별·
  경기별·오류 유형·입력 빼기 검정을 다시 계산해 `deck/cells_summary.json`에 저장하고,
  안 주면 저장본을 쓴다.

결과: `data/analysis/deck/deck_data.js` (`window.DECK = {...}`) — file://로 열어도 읽힌다.

사용:
    python scripts/build_deck_data.py
    python scripts/build_deck_data.py \
        --cells ../clips_private/_tools/scratch/score_main_20261206.json
"""

import argparse
import csv
import json
import math
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
ANALYSIS = ROOT / "data" / "analysis"
DECK = ANALYSIS / "deck"

MODES = ("full", "no_asr", "no_pose", "sb_only")
MODE_LABELS = {"full": "전부 사용", "no_asr": "해설 빼기", "no_pose": "관절 빼기",
               "sb_only": "점수판만"}
SCORED = ("맞음", "틀림", "놓침")  # 결과가 있는 칸. '조용함'·'헛판정'은 결과 없는 칸

PLAY_LABELS = {
    "reach": "출루(안타 등)", "out": "아웃", "strikeout": "삼진", "walk": "볼넷",
    "out_any": "아웃(종류 무관)", "homerun": "홈런", "double_play": "병살", "hbp": "몸에 맞는 공",
    "walk_or_hbp": "볼넷·사구", "steal": "도루", "sac_fly": "희생플라이",
    "caught_stealing": "도루 실패",
    "runner": "주자 진루", "none": "변화 없음",
}

SERIES = {"WC": "와일드카드", "SPO": "준PO", "PO": "PO", "KS": "한국시리즈"}
# 2025 코드의 끝 '25' 앞 숫자가 차전. 끝 숫자가 없는 '25' 코드는 LOG.md에서 확인한 차전
CODE_2025_GAME = {"WC25": 2, "SPO25": 4, "KS25": 1}


def set_label(code: str) -> str:
    if code == "조정용":
        return "조정용 3편"
    if code == "투수":
        return "투수 모음 8편"
    m = re.fullmatch(r"(WC|SPO|PO|KS)(\d?)(25)?", code)
    if not m:
        return code
    series, game, y25 = m.groups()
    if y25:
        game = game or str(CODE_2025_GAME.get(code, ""))
        return f"’25 {SERIES[series]} {game}차전".replace(" 차전", "")
    return f"{SERIES[series]} {game}차전" if game else SERIES[series]


def pct(ok: int, total: int) -> float:
    return round(100 * ok / total, 2) if total else 0.0


def wilson(ok: int, total: int, z: float = 1.96) -> list[float]:
    """비율의 95% 신뢰구간(Wilson). 표본이 작아도 0~100%를 넘지 않는다."""
    if not total:
        return [0.0, 0.0]
    p = ok / total
    denom = 1 + z * z / total
    center = (p + z * z / (2 * total)) / denom
    half = z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total)) / denom
    return [round(100 * (center - half), 1), round(100 * (center + half), 1)]


def mcnemar_exact(b: int, c: int) -> float:
    """같은 칸을 두 조건으로 채점했을 때(대응 표본·예/아니오) 차이가 우연인지 — 정확 이항 검정."""
    n = b + c
    if not n:
        return 1.0
    k = min(b, c)
    tail = sum(math.comb(n, i) for i in range(k + 1)) / 2 ** n
    return min(1.0, 2 * tail)


def read_progress() -> list[dict[str, Any]]:
    rows = []
    with (ANALYSIS / "progress.csv").open(encoding="utf-8") as f:
        for r in csv.DictReader(f):
            rows.append({
                "date": r["date"], "pr": r["pr"], "summary": r["summary"],
                "total": int(r["total"]), "fp": int(r["fp"]), "tests": int(r["tests"]),
                **{m: int(r[f"{m}_ok"]) for m in MODES},
            })
    return rows


def summarize_cells(path: Path) -> dict[str, Any]:
    raw: dict[str, list] = json.loads(path.read_text(encoding="utf-8"))
    cells: dict[str, dict[str, list]] = defaultdict(dict)  # 칸 id → 조건 → [정답, 판정, 예측]
    for key, value in raw.items():
        group, mode, vid, t = key.split("|")
        cells[f"{group}|{vid}|{t}"][mode] = value
    scored = {k: v for k, v in cells.items() if v["full"][1] in SCORED}
    quiet = {k: v for k, v in cells.items() if v["full"][1] not in SCORED}

    def ok(v: dict[str, list], mode: str) -> bool:
        return v[mode][1] == "맞음"

    verdicts = Counter(v["full"][1] for v in scored.values())
    by_play: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    by_set: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    confusions: Counter = Counter()
    for k, v in scored.items():
        label = v["full"][0]
        by_play[label][1] += 1
        by_set[k.split("|")[0]][1] += 1
        if ok(v, "full"):
            by_play[label][0] += 1
            by_set[k.split("|")[0]][0] += 1
        elif v["full"][1] == "틀림":
            pred = "·".join(PLAY_LABELS.get(p, p) for p in v["full"][2]) or "판정 없음"
            confusions[(PLAY_LABELS.get(label, label), pred)] += 1

    ablation = []
    for mode in MODES[1:]:
        b = sum(1 for v in scored.values() if ok(v, "full") and not ok(v, mode))
        c = sum(1 for v in scored.values() if not ok(v, "full") and ok(v, mode))
        ablation.append({"mode": mode, "label": MODE_LABELS[mode], "only_full": b,
                         "only_other": c, "p": mcnemar_exact(b, c)})
    return {
        "source": path.name,
        "scored": len(scored), "quiet": len(quiet),
        "correct": verdicts["맞음"], "wrong": verdicts["틀림"], "missed": verdicts["놓침"],
        "false_pos": sum(1 for v in quiet.values() if v["full"][1] == "헛판정"),
        "modes": {m: sum(1 for v in scored.values() if ok(v, m)) for m in MODES},
        "by_play": sorted(([PLAY_LABELS.get(k, k), a, n] for k, (a, n) in by_play.items()),
                          key=lambda x: -x[2]),
        "by_set": [[set_label(k), k, a, n] for k, (a, n) in by_set.items()],
        "confusions": [[t, p, n] for (t, p), n in confusions.most_common(6)],
        "ablation": ablation,
    }


def build(cells: dict[str, Any], facts: dict[str, Any], progress: list[dict[str, Any]]) -> dict:
    now = progress[-1]
    total = now["total"]
    tune = next((s for s in cells["by_set"] if s[1] == "조정용"), None)
    groups = []
    if tune:
        groups.append({"label": "조정용 3편", "note": "엔진을 고칠 때 본 경기",
                       "ok": tune[2], "total": tune[3]})
    groups.append({"label": "27세트 전체", "note": "처음 본 뒤 고친 경기 포함",
                   "ok": now["full"], "total": total})
    for key in ("first_seen", "holdout"):
        f = facts[key]
        groups.append({"label": f["label"], "note": f["detail"],
                       "ok": f["ok"], "total": f["total"]})
    for g in groups:
        g["pct"] = pct(g["ok"], g["total"])
        g["ci"] = wilson(g["ok"], g["total"])

    return {
        "as_of": facts["as_of"],
        "project": facts["project"],
        "headline": {
            "ok": now["full"], "total": total, "pct": pct(now["full"], total), "fp": now["fp"],
            "tests": now["tests"], "pr": now["pr"], "date": now["date"],
        },
        "modes": [{"mode": m, "label": MODE_LABELS[m], "ok": now[m], "total": total,
                   "pct": pct(now[m], total)} for m in MODES],
        "progress": [{"date": r["date"], "pr": r["pr"], "summary": r["summary"],
                      "full": pct(r["full"], r["total"]), "no_asr": pct(r["no_asr"], r["total"]),
                      "fp": r["fp"], "tests": r["tests"]} for r in progress],
        "cells": {**cells,
                  "by_play": [{"label": a, "ok": b, "total": n, "pct": pct(b, n)}
                              for a, b, n in cells["by_play"]],
                  "by_set": sorted(({"label": a, "code": c, "ok": b, "total": n, "pct": pct(b, n)}
                                    for a, c, b, n in cells["by_set"]), key=lambda s: -s["pct"])},
        "generalization": groups,
        "facts": {k: facts[k] for k in ("realtime", "pitcher_change", "hours", "pipeline", "next",
                                        "holdout")},
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--cells", type=Path, default=None, help="exp_score2.py 칸별 채점 JSON")
    args = parser.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")  # Windows 콘솔(cp949)에서도 출력이 깨지지 않게

    summary_path = DECK / "cells_summary.json"
    if args.cells:
        cells = summarize_cells(args.cells)
        summary_path.write_text(json.dumps(cells, ensure_ascii=False, indent=1), encoding="utf-8")
    elif summary_path.exists():
        cells = json.loads(summary_path.read_text(encoding="utf-8"))
    else:
        raise SystemExit("칸별 집계가 없다 — 처음엔 --cells <채점 JSON>을 준다")

    facts = json.loads((DECK / "facts.json").read_text(encoding="utf-8"))
    deck = build(cells, facts, read_progress())
    out = DECK / "deck_data.js"
    out.write_text("// scripts/build_deck_data.py가 만든다."
                   " 손으로 고치지 말고 facts.json·progress.csv를 고친다.\n"
                   "window.DECK = " + json.dumps(deck, ensure_ascii=False, indent=1) + ";\n",
                   encoding="utf-8")
    h = deck["headline"]
    print(f"저장: {out}")
    print(f"현재 {h['pr']} {h['ok']}/{h['total']} ({h['pct']}%)"
          f" · 헛판정 {h['fp']} · 테스트 {h['tests']}")
    print(f"칸별 집계: {cells['source']} — 맞음 {cells['correct']} · 틀림 {cells['wrong']}"
          f" · 놓침 {cells['missed']} · 헛판정 {cells['false_pos']}")
    for a in cells["ablation"]:
        print(f"  {a['label']}: 전부만 맞힘 {a['only_full']}"
              f" · 빼야 맞힘 {a['only_other']} · p={a['p']:.2g}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
