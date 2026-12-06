#!/usr/bin/env python
"""영상 분석 스냅샷 + 경기 데이터 → 서비스용 경기 데이터. 서비스 화면은 이 파일로 돈다.

- **영상**(`data/video/{id}.json`): 플레이 판정 — video_judge (보크·도루·주루·아웃·득점)
- **데이터**(`data/relay_truth/naver_{id}.json`, 있으면): 선수 이름·라인업·구종·구속·기록·
  팀 맥락 — enrich. 데이터의 플레이 결과는 쓰지 않는다(그건 grade_video.py 채점용)

결과는 `data/fixtures/video_{id}.json`. 시각은 영상 기준(오프셋 0). 데이터를 붙이려면
영상↔데이터 오프셋이 필요하다(analyze_video.py가 추정해 스냅샷에 저장, 또는 `--offset`).

사용:
    python scripts/build_video_feed.py 20260920HHLG02026
    python scripts/build_video_feed.py G1 --away 한화 --home LG --date 2026-09-20 --stadium 잠실
"""

import argparse
import json
import sys
from collections import Counter
from pathlib import Path
from typing import Any, Optional

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.adapters.relay.base import RelaySourceError  # noqa: E402
from app.adapters.relay.fixture import FixtureRelaySource  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.domain.enrich import enrich  # noqa: E402
from app.domain.models import GameFeed  # noqa: E402
from app.domain.scorebug import stabilize  # noqa: E402
from app.domain.video_judge import (  # noqa: E402
    CHECK_CONFLICT,
    GENERIC_CODES,
    MIN_CONFIDENCE,
    drop_stale_states,
    judge_checked,
    merge_states,
    observe,
    state_events,
    to_relay_events,
)


def load_data(game_id: str) -> Optional[GameFeed]:
    try:
        return FixtureRelaySource(get_settings().truth_dir).load(game_id)
    except RelaySourceError:
        return None


def data_meta(data: Optional[GameFeed]) -> dict[str, Any]:
    if data is None:
        return {}
    m = data.meta
    return {"away_team": m.away_team, "home_team": m.home_team, "date": m.date,
            "stadium": m.stadium, "context": m.context}


def build(
    game_id: str, snap: dict[str, Any], meta: dict[str, Any],
    min_confidence: float = MIN_CONFIDENCE,
    data: Optional[GameFeed] = None, offset: Optional[float] = None,
) -> dict[str, Any]:
    # 점수판 전용 판독·Whisper 해설이 있으면 그걸로 — 클립 평가(eval_clips)와 같은 입력
    readings, cues, min_repeat = observe(snap)
    judgments = judge_checked(readings, cues, min_repeat=min_repeat, finished=True)  # 녹화본
    events = to_relay_events(judgments, min_confidence, use_play_time=True)  # 녹화본 — 공 뒤 화면에
    stable = stabilize(readings, min_repeat)
    enriched = data is not None and offset is not None
    if enriched:
        events = enrich(events, data.events, offset, stable)
    states = drop_stale_states(state_events(stable), judgments)
    events = merge_states(events, states)  # 화면 스코어보드 = 중계 점수판
    last = max((r.t for r in readings), default=0)
    return {
        "_note": ("플레이 판정은 영상(점수판 판독 × 장면·해설 단서)" +
                  (", 선수·구종·기록은 경기 데이터(네이버)" if enriched else "") +
                  ". scripts/build_video_feed.py로 재생성한다."),
        "source": "video",
        "analysis": {"provider": snap.get("provider"), "model": snap.get("model"),
                     "prompt_version": snap.get("prompt_version"),
                     "scoreboard_source": (
                         "crop" if (snap.get("scorebug") or {}).get("scoreboard") else "frame"),
                     "min_repeat": min_repeat,
                     "speech_source": "whisper" if any(
                         s.get("text") for s in (snap.get("asr") or {}).get("segments") or []
                     ) else "vlm",
                     "readings": len(readings), "cues": len(cues),
                     "judgments": dict(Counter(j.code for j in judgments)),
                     "min_confidence": min_confidence,
                     "data": {"source": "naver", "offset": offset} if enriched else None},
        "game": {
            "id": game_id, "date": meta.get("date", ""), "stadium": meta.get("stadium", ""),
            "away_team": meta["away_team"], "home_team": meta["home_team"],
            "has_video": True, "video_duration_sec": int(last), "relay_video_offset_sec": 0,
            "context": meta.get("context") or {},
            **({"video_url": meta["video_url"]} if meta.get("video_url") else {}),
        },
        "events": [e.model_dump() for e in events],
    }


def demo_moments(feed: dict[str, Any], min_confidence: float = MIN_CONFIDENCE) -> list[str]:
    """카드가 뜰 장면 — 프론트에 넘길 '대표 시점' 후보. 'mm:ss 판정 (확신도)' 시간순.

    아웃·출루처럼 종류를 못 가린 판정은 카드가 없어 뺀다.
    """
    out = []
    for e in feed["events"]:
        d = e.get("detail") or {}
        code = d.get("result") or d.get("call")
        if e.get("kind") == "steal":
            code = "caught_stealing" if d.get("caught") else "steal"
        if d.get("source") != "video" or not code or code in GENERIC_CODES:
            continue
        if d.get("confidence", 0) < min_confidence or d.get("check") == CHECK_CONFLICT:
            continue
        t = int(e["t"])
        out.append(f"{t // 60:02d}:{t % 60:02d} {code} ({d['confidence']:.2f})")
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("game_id")
    parser.add_argument("--snapshot", type=Path, default=None)
    parser.add_argument("--away")
    parser.add_argument("--home")
    parser.add_argument("--date", default="")
    parser.add_argument("--stadium", default="")
    parser.add_argument("--min-confidence", type=float, default=MIN_CONFIDENCE)
    parser.add_argument("--offset", type=float, default=None,
                        help="영상 t − 데이터 t (초). 생략하면 스냅샷의 추정값")
    parser.add_argument("--no-data", action="store_true", help="경기 데이터를 붙이지 않는다")
    parser.add_argument("--out-dir", type=Path, default=None)
    parser.add_argument("--video-url", default="",
                        help="시청 화면이 재생할 원본 영상 주소(공식 채널 유튜브 등)"
                             " — 영상 파일은 올리지 않는다")
    parser.add_argument("--duration", type=int, default=0,
                        help="영상 길이(초). 생략하면 마지막 점수판 판독 시각")
    args = parser.parse_args()

    settings = get_settings()
    snap_path = args.snapshot or settings.video_dir / f"{args.game_id}.json"
    if not snap_path.exists():
        raise SystemExit(f"영상 분석 스냅샷이 없다: {snap_path} — analyze_video.py부터")
    snap = json.loads(snap_path.read_text(encoding="utf-8"))
    if not (snap.get("scoreboard") or (snap.get("scorebug") or {}).get("scoreboard")):
        raise SystemExit("점수판 판독이 없다 — analyze_video.py --scorebug로 다시 분석한다")

    data = None if args.no_data else load_data(args.game_id)
    meta = data_meta(data)
    for key in ("away", "home"):
        if getattr(args, key):
            meta[f"{key}_team"] = getattr(args, key)
    meta.setdefault("date", args.date)
    meta.setdefault("stadium", args.stadium)
    if args.video_url:
        meta["video_url"] = args.video_url
    if not meta.get("away_team") or not meta.get("home_team"):
        raise SystemExit("팀 이름을 모른다 — --away/--home을 준다")

    offset = args.offset
    saved = snap.get("offset") or {}
    if offset is None and saved.get("confident"):
        offset = float(saved["offset"])
    if data is not None and offset is None:
        print("데이터는 있지만 영상↔데이터 오프셋을 모른다 — 선수·구종 없이 만든다 (--offset)")
    feed = build(args.game_id, snap, meta, args.min_confidence, data, offset)
    if args.duration:
        feed["game"]["video_duration_sec"] = args.duration
    out =(args.out_dir or settings.fixture_dir) / f"video_{args.game_id}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(feed, ensure_ascii=False, indent=1), encoding="utf-8")
    a = feed["analysis"]
    print(f"저장: {out}")
    print(f"판독 {a['readings']} · 단서 {a['cues']} · 이벤트 {len(feed['events'])}")
    print("판정:", ", ".join(f"{k} {v}" for k, v in sorted(a["judgments"].items())))
    print("데이터:", f"네이버 (오프셋 {offset:+.1f}s)" if a["data"] else "없음 — 영상 판정만")
    print(f"점수판 {a['scoreboard_source']} · 해설 {a['speech_source']}")
    moments = demo_moments(feed, args.min_confidence)
    print(f"카드가 뜰 장면 {len(moments)}개 (프론트 대표 시점 후보):")
    for line in moments:
        print("  " + line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
