#!/usr/bin/env python
"""경기 영상을 VSS 방식(청크 → VLM)으로 분석한다 — 점수판 판독 · 장면 단서 · 해설 키워드.

흐름: ffmpeg로 청크 분할(저해상도, 해설 음성 유지) → 청크마다 VLM → `data/video/{game}.json`에
청크 단위로 누적 저장(중단돼도 이어서 돈다). 판정은 build_video_feed.py가, 채점은
grade_video.py가 한다. 같은 경기 정답지(문자중계)가 있으면 채점용 영상 오프셋도 추정해 둔다.

영상과 VLM 호출은 여기서 한 번뿐이다. 서버는 결과 파일만 읽는다.

백엔드:
  cosmos  NVIDIA 호스팅 NIM VLM (기본 Nemotron 3 Nano Omni — VSS 3.2 Omni). NVIDIA_API_KEY 필요.
  vss     VSS LVS 서버 (--vss-url, --clip-base-url: VSS가 청크를 읽어 갈 주소)

점수판·해설은 클립 평가(63%)와 같은 경로로 따로 받는다 — `--scorebug`(점수판만 잘라 바뀔 때마다
한 장씩), `--asr`(Whisper). build_video_feed.py가 있으면 그것을 우선 쓴다(video_judge.observe).

사용:
    python scripts/analyze_video.py 20260920HHLG02026 game.mp4 --limit 3        # 앞 3청크만 시험
    python scripts/analyze_video.py 20260920HHLG02026 game.mp4 --scorebug --asr  # 시연 경기
"""

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Optional

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.adapters.relay.base import RelaySourceError  # noqa: E402
from app.adapters.relay.fixture import FixtureRelaySource  # noqa: E402
from app.adapters.video.base import (  # noqa: E402
    PROMPT_VERSION,
    VideoAnalyzer,
    VideoAnalyzerError,
    VideoClip,
)
from app.config import get_settings  # noqa: E402
from app.domain.video_sync import Anchor, OffsetEstimate, estimate_offset  # noqa: E402


# ── 순수 함수 (테스트 대상) ───────────────────────────────────────────────
def plan_clips(
    duration: float, clip_sec: float, start: float = 0.0, end: Optional[float] = None
) -> list[tuple[float, float]]:
    """[(청크 시작, 길이)]. 마지막 청크는 남은 길이만큼. 1초 미만 꼬리는 버린다."""
    stop = min(duration, end) if end is not None else duration
    clips, t = [], max(0.0, start)
    while stop - t >= 1.0:
        length = min(clip_sec, stop - t)
        clips.append((round(t, 3), round(length, 3)))
        t += clip_sec
    return clips


def ffmpeg_cut_cmd(
    ffmpeg: str,
    video: Path,
    start: float,
    length: float,
    out: Path,
    height: int = 360,
    audio: bool = True,
) -> list[str]:
    """분석용 청크: 저해상도·저비트레이트. VLM 토큰과 업로드 크기를 줄인다.

    음성은 기본으로 남긴다(모노 32kbps) — Omni 모델은 해설을 함께 듣는다.
    """
    sound = ["-c:a", "aac", "-b:a", "32k", "-ac", "1"] if audio else ["-an"]
    return [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
        "-ss", f"{start:.3f}", "-t", f"{length:.3f}", "-i", str(video),
        "-vf", f"scale=-2:{height}", *sound,
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "30",
        str(out),
    ]


# v1 스냅샷의 옛 이름 → v2 단서 이름
_LEGACY_KINDS = {"hit": "contact", "home_run": "ball_over_fence", "stolen_base": "slide",
                 "strikeout": "swing_miss"}


def anchors_from(events: list[dict[str, Any]]) -> list[Anchor]:
    return [Anchor(float(e["t_start"]), _LEGACY_KINDS.get(e["event_type"], e["event_type"]))
            for e in events]


# ── 실행 ────────────────────────────────────────────────────────────────
def find_tool(name: str, explicit: Optional[str]) -> str:
    candidates = [explicit, os.getenv(f"ROOKIE_{name.upper()}"), shutil.which(name)]
    for c in candidates:
        if c and Path(c).exists():
            return c
    raise SystemExit(f"{name}를 찾지 못했다 — PATH에 넣거나 --{name}로 경로를 준다")


def probe_duration(ffprobe: str, video: Path) -> float:
    out = subprocess.run(
        [ffprobe, "-v", "error", "-show_entries", "format=duration",
         "-of", "default=nw=1:nk=1", str(video)],
        capture_output=True, text=True, check=True,
    )
    return float(out.stdout.strip())


def load_snapshot(path: Path, game_id: str, analyzer: VideoAnalyzer) -> dict[str, Any]:
    if path.exists():
        snap = json.loads(path.read_text(encoding="utf-8"))
        same = (snap.get("provider"), snap.get("model"), snap.get("prompt_version")) == (
            analyzer.provider, analyzer.model, PROMPT_VERSION)
        if same:
            return snap
        print("모델·프롬프트가 바뀌어 스냅샷을 새로 만든다", file=sys.stderr)
    return {
        "_note": "영상 VLM 관찰 결과(판정 아님). scripts/analyze_video.py로 재생성한다.",
        "game_id": game_id, "provider": analyzer.provider, "model": analyzer.model,
        "prompt_version": PROMPT_VERSION, "done": [], "failed": [], "events": [],
        "scoreboard": [], "speech": [],
    }


def save(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


def run(
    game_id: str,
    video: Path,
    analyzer: VideoAnalyzer,
    clips: list[tuple[float, float]],
    cut: Any,
    out_path: Path,
) -> dict[str, Any]:
    """청크를 차례로 분석해 스냅샷에 누적한다. `cut(start, length, dest)`가 청크 파일을 만든다."""
    snap = load_snapshot(out_path, game_id, analyzer)
    snap["video"] = video.name
    done = set(snap["done"])
    with tempfile.TemporaryDirectory() as tmp:
        for i, (start, length) in enumerate(clips, 1):
            if start in done:
                continue
            dest = Path(tmp) / f"clip_{int(start):06d}.mp4"
            cut(start, length, dest)
            try:
                result = analyzer.analyze(VideoClip(dest, start, length))
            except VideoAnalyzerError as exc:
                print(f"[{i}/{len(clips)}] {start:.0f}s 실패: {exc}", file=sys.stderr)
                snap["failed"] = sorted(set(snap.get("failed", [])) | {start})
                save(out_path, snap)
                continue
            snap["events"] = sorted(
                snap["events"] + [e.model_dump() for e in result.events],
                key=lambda e: e["t_start"])
            snap["scoreboard"] = sorted(snap.get("scoreboard", []) + result.scoreboard,
                                        key=lambda r: r["t"])
            snap["speech"] = sorted(snap.get("speech", []) + result.speech,
                                    key=lambda r: r["t"])
            snap["done"] = sorted(done | {start})
            snap["failed"] = [s for s in snap.get("failed", []) if s != start]
            done.add(start)
            save(out_path, snap)
            print(f"[{i}/{len(clips)}] {start:.0f}s 장면 +{len(result.events)} "
                  f"점수판 +{len(result.scoreboard)} 해설 +{len(result.speech)}")
    return snap


def build_analyzer(args: argparse.Namespace) -> VideoAnalyzer:
    if args.backend == "cosmos":
        from app.adapters.video.cosmos import DEFAULT_BASE_URL, DEFAULT_MODEL, CosmosAnalyzer

        key = os.getenv("NVIDIA_API_KEY", "").strip()
        if not key:
            raise SystemExit("NVIDIA_API_KEY가 없다 (.env 또는 환경변수)")
        return CosmosAnalyzer(
            key, base_url=args.base_url or DEFAULT_BASE_URL,
            model=args.model or DEFAULT_MODEL, fps=args.fps,
            thinking=not getattr(args, "no_think", False),
        )
    from app.adapters.video.vss import VssAnalyzer

    if not (args.vss_url and args.clip_base_url):
        raise SystemExit("vss 백엔드는 --vss-url과 --clip-base-url이 필요하다")
    base = args.clip_base_url.rstrip("/")
    return VssAnalyzer(
        args.vss_url, url_for=lambda c: f"{base}/{c.path.name}",
        token=os.getenv("VSS_API_TOKEN") or None, model=args.model or "",
    )


def build_reader(args: argparse.Namespace) -> Any:
    from app.adapters.video.cosmos import DEFAULT_BASE_URL, DEFAULT_MODEL
    from app.adapters.video.scorebug_layout import Layout
    from app.adapters.video.scorebug_reader import (
        READ_PROMPT,
        READ_PROMPT_V2,
        READ_PROMPT_V3,
        ScorebugReader,
    )

    prompts = {"v1": READ_PROMPT, "v2": READ_PROMPT_V2, "v3": READ_PROMPT_V3}
    return ScorebugReader(
        os.getenv("NVIDIA_API_KEY", "").strip(),
        args.base_url or DEFAULT_BASE_URL,
        args.model or DEFAULT_MODEL,
        max_reads=args.max_reads,
        ffmpeg=find_tool("ffmpeg", args.ffmpeg),
        every=getattr(args, "read_every", None),  # 클립 평가는 없음(바뀔 때마다)
        layout=Layout.load(args.layout) if getattr(args, "layout", None) else None,
        prompt=prompts.get(getattr(args, "read_prompt", "v1"), READ_PROMPT),
        min_gap=getattr(args, "read_gap", 0.0),
        changes=getattr(args, "read_changes", False),
    )


def build_transcriber(args: argparse.Namespace) -> Any:
    from app.adapters.video.speech_asr import WhisperTranscriber

    return WhisperTranscriber(
        os.getenv("NVIDIA_API_KEY", "").strip(), ffmpeg=find_tool("ffmpeg", args.ffmpeg),
        piece_sec=getattr(args, "asr_piece", 30.0),
    )


def dedicated_pass(
    snap: dict[str, Any], key: str, version: str, span: tuple[float, float], read: Any
) -> bool:
    """점수판 전용 판독·Whisper 받아쓰기를 VLM이 본 구간에 한 번 — 같은 판·같은 구간이면 건너뛴다.

    `read(start, length)`가 결과 dict를 돌려준다. 실패하면 스냅샷은 그대로 두고 False.
    """
    cached = snap.get(key) or {}
    if cached.get("version") == version and cached.get("span") == list(span):
        return True
    try:
        result = read(span[0], span[1] - span[0])
    except VideoAnalyzerError as exc:
        print(f"{key} 실패: {exc}", file=sys.stderr)
        return False
    snap[key] = {**result, "version": version, "span": list(span)}
    return True


def report(estimate: Optional[OffsetEstimate]) -> None:
    if estimate is None:
        print("오프셋 추정 불가 — 중계와 짝지을 영상 관찰이 없다")
        return
    flag = "신뢰" if estimate.confident else "표 부족 — 수동 확인 필요"
    print(
        f"오프셋 {estimate.offset:+.1f}s (짝 {estimate.matched}/{estimate.anchors}, "
        f"오차 중앙값 {estimate.residual}s, {flag})"
    )


def main() -> int:
    # 한국어 윈도우에서 출력을 파일로 돌리면 cp949다 — '—' 같은 글자를 찍다 죽지 않게 한다
    # (스냅샷을 저장한 뒤 마지막 안내 줄에서 UnicodeEncodeError, 2026-11-15 실측)
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("game_id")
    parser.add_argument("video", type=Path)
    parser.add_argument("--backend", choices=("cosmos", "vss"), default="cosmos")
    parser.add_argument("--clip-sec", type=float, default=60.0)
    parser.add_argument("--start", type=float, default=0.0)
    parser.add_argument("--end", type=float, default=None)
    parser.add_argument("--limit", type=int, default=None, help="앞에서부터 N청크만 (시험용)")
    # 클립 평가(63%)와 같은 설정 — 480p, 추론 끔. 추론을 켜면 생각 글이 출력 한도를 먹어 JSON이
    # 잘렸다(리허설 2026-10-28: 청크 4개 중 1개는 생각 글만, 나머지는 503·시간 초과)
    parser.add_argument("--height", type=int, default=480)
    parser.add_argument("--fps", type=float, default=2.0)
    parser.add_argument("--think", dest="no_think", action="store_false",
                        help="VLM 추론 켜기 (느림 — 기본은 클립 평가처럼 끈다)")
    parser.add_argument("--no-think", dest="no_think", action="store_true",
                        help=argparse.SUPPRESS)  # 예전 명령 호환
    parser.add_argument("--no-audio", action="store_true", help="청크에서 음성(해설)을 뺀다")
    parser.add_argument("--no-vlm", action="store_true",
                        help="영상 조각을 VLM에 보내지 않는다 — 점수판·해설·관절만 쓴다"
                             "(호스팅 VLM이 영상 입력을 거절할 때, 2026-11-01~)")
    parser.add_argument("--model", default=None)
    parser.add_argument("--base-url", default=None, help="cosmos: 로컬 NIM이면 http://host:8000/v1")
    parser.add_argument("--vss-url", default=None)
    parser.add_argument("--clip-base-url", default=None)
    parser.add_argument("--ffmpeg", default=None)
    parser.add_argument("--ffprobe", default=None)
    parser.add_argument("--out-dir", type=Path, default=None, help="기본: ROOKIE_VIDEO_DIR")
    parser.add_argument("--pose", action="store_true",
                        help="관절로 슬라이딩·충돌을 잰다([pose] 설치, CPU면 영상 길이의 수 배)")
    parser.add_argument("--scorebug", action="store_true",
                        help="점수판만 잘라 읽는다(클립 평가와 같은 방식) — 바뀔 때마다 요청 1회")
    parser.add_argument("--read-every", type=float, default=8.0,
                        help="점수판이 보이는 동안 몇 초마다 읽나 (투구 간격 15~25초)")
    parser.add_argument("--read-gap", type=float, default=1.6,
                        help="점수판 판독 요청 사이 최소 간격(초) — 분당 한도(429)를 넘지 않게")
    parser.add_argument("--read-changes", action="store_true",
                        help="--read-every와 함께: 점수판 그림이 바뀔 때도 읽는다(하이라이트)")
    parser.add_argument("--read-prompt", choices=("v1", "v2", "v3"), default="v1",
                        help="점수판 판독 지시문 — v2는 회차만, v3는 투구 수까지 읽는다")
    parser.add_argument("--min-repeat", type=int, default=None,
                        help="같은 점수판이 몇 번 읽혀야 믿나 — 하이라이트는 1(한 상태가 한 번만 "
                             "보인다). 없으면 --read-every가 있을 때 2")
    parser.add_argument("--layout", type=Path, default=None,
                        help="중계사 점수판 위치(data/scorebug_layouts/) — 주자·아웃을 화소로")
    parser.add_argument("--max-reads", type=int, default=600,
                        help="점수판 판독 요청 상한 (무료 크레딧 보호)")
    parser.add_argument("--asr", action="store_true",
                        help="해설을 Whisper로 받아 적는다([asr] 설치) — 30초마다 요청 1회")
    parser.add_argument("--asr-piece", type=float, default=30.0,
                        help="받아쓰기 조각 길이(초) — 해설 시각이 조각 시작으로 붙는다")
    parser.add_argument("--audio", type=Path, default=None,
                        help="소리를 따로 받은 파일(화면·소리가 나뉜 다운로드) — 해설 받아쓰기용")
    args = parser.parse_args()

    if not args.video.exists():
        raise SystemExit(f"영상이 없다: {args.video}")
    if args.audio is not None and not args.audio.exists():
        raise SystemExit(f"소리 파일이 없다: {args.audio}")
    settings = get_settings()

    ffmpeg = find_tool("ffmpeg", args.ffmpeg)
    ffprobe = find_tool("ffprobe", args.ffprobe)
    analyzer = build_analyzer(args)
    clips = plan_clips(probe_duration(ffprobe, args.video), args.clip_sec, args.start, args.end)
    if args.limit:
        clips = clips[: args.limit]

    def cut(start: float, length: float, dest: Path) -> None:
        subprocess.run(
            ffmpeg_cut_cmd(ffmpeg, args.video, start, length, dest, args.height,
                           audio=not args.no_audio),
            check=True)

    out_path = (args.out_dir or settings.video_dir) / f"{args.game_id}.json"
    sent = [] if args.no_vlm else clips
    snap = run(args.game_id, args.video, analyzer, sent, cut, out_path)

    # 점수판·해설·관절을 볼 구간 = VLM이 볼 구간(--no-vlm이면 보내지 않았을 뿐 같은 구간)
    span = (clips[0][0], clips[-1][0] + clips[-1][1]) if clips else None
    if args.scorebug and span:
        from app.adapters.video.scorebug_reader import VERSION as SCOREBUG_VERSION

        reader = build_reader(args)
        read_crop = reader._read_crop()
        pitch_tag = (
            "-pc" + hashlib.sha1(repr(read_crop).encode("utf-8")).hexdigest()[:6]
            if reader.layout and reader.layout.pitch_crop is not None
            and read_crop == reader.layout.pitch_crop
            else ""
        )
        version = f"{SCOREBUG_VERSION}-every{args.read_every:g}" + (
            f"-{args.layout.stem}" if args.layout else "") + (
            f"-{args.read_prompt}" if args.read_prompt in ("v2", "v3") else "") + pitch_tag + (
            "-changes" if args.read_changes else "") + (
            "-note" + hashlib.sha1(reader.layout.prompt_note.encode("utf-8")).hexdigest()[:6]
            if reader.layout and reader.layout.prompt_note else "")
        if dedicated_pass(snap, "scorebug", version, span,
                          lambda s, n: reader.read(args.video, n, s)):
            if args.min_repeat:
                snap["scorebug"]["min_repeat"] = args.min_repeat
            save(out_path, snap)
        bug = snap.get("scorebug") or {}
        layout = reader.layout
        if layout is not None and layout.panel and bug:
            from app.adapters.video.scorebug_reader import scan_marks

            # 위치 파일의 바탕·표시 칸이나 구간이 바뀌면 다시 훑는다(이름만 같은 옛 결과 금지)
            key = repr((layout.panel, layout.mark, layout.mark_fill, layout.mark_hue,
                        layout.cover_val, layout.mark_on, layout.mark_off, layout.mark_dark,
                        span))
            if bug.get("marks_key") != key:
                try:  # 삼진 표시는 2~3초 — 판독 사이에 뜬 것을 화소로 훑어 찾는다(API 없음)
                    bug["marks"] = scan_marks(layout, args.video, *span)
                    bug["marks_key"] = key
                    save(out_path, snap)
                except Exception as exc:  # noqa: BLE001 — 훑기가 실패해도 해설·관절 단계는 간다
                    print(f"삼진 표시 훑기 실패: {exc}", file=sys.stderr)
        if reader.requests >= args.max_reads:
            print(f"점수판 판독이 상한({args.max_reads})에 걸렸다 — 빠진 구간이 있다. "
                  "--max-reads를 올려 다시 돌린다", file=sys.stderr)
    if args.asr and span:
        from app.adapters.video.speech_asr import VERSION

        ASR_VERSION = VERSION if args.asr_piece == 30 else VERSION.replace(
            "30s", f"{args.asr_piece:g}s")

        try:
            transcriber = build_transcriber(args)
        except VideoAnalyzerError as exc:  # [asr] 미설치 — VLM 받아쓰기로 간다
            print(f"해설 받아쓰기 건너뜀: {exc}", file=sys.stderr)
        else:
            if dedicated_pass(snap, "asr", ASR_VERSION, span, lambda s, n: {
                    "segments": transcriber.transcribe(args.audio or args.video, n, s)}):
                save(out_path, snap)
    if args.pose and span:  # 판정 신호: 해설·VLM 말 없이 동작을 직접 잰다(contact.py)
        from contact_check import DET_EVERY, MIN_SCALE, shared_body, summarize_long

        pose_args = argparse.Namespace(
            fps=10.0, mode="balanced", min_scale=MIN_SCALE, det_every=DET_EVERY
        )
        snap["pose"] = summarize_long(args.video, pose_args, *span)
        from app.adapters.video.pitch_view import SwingExtractor

        swings = SwingExtractor(mode=pose_args.mode, body=shared_body(pose_args.mode)).extract(
            args.video, *span
        )
        from contact_check import views_after  # 투구 뒤 화면: 공이 맞아 나갔나

        untils = [swings[i + 1]["t0"] if i + 1 < len(swings) else None for i in range(len(swings))]
        for s, view in zip(swings, views_after(args.video, pose_args, [s["t1"] for s in swings],
                                               *span, untils=untils)):
            s["view"] = view
        snap["pose"]["swings"] = swings
        save(out_path, snap)
    crop = (snap.get("scorebug") or {}).get("scoreboard") or []
    whisper = [s for s in (snap.get("asr") or {}).get("segments") or [] if s.get("text")]
    print(f"저장: {out_path} (점수판 {len(snap.get('scoreboard', []))} · "
          f"장면 {len(snap['events'])} · 해설 {len(snap.get('speech', []))}"
          f" · 관절 슬라이딩 {len((snap.get('pose') or {}).get('slides', []))}"
          f" · 투구 {len((snap.get('pose') or {}).get('swings', []))}"
          + (f" · 점수판 전용 {len(crop)}" if args.scorebug else "")
          + (f" · Whisper {len(whisper)}" if args.asr else "") + ")")
    try:  # 채점용: 같은 경기 정답지가 있으면 영상 오프셋을 추정해 둔다
        truth = FixtureRelaySource(settings.truth_dir).load(args.game_id)
    except RelaySourceError:
        print("정답지(문자중계)가 없어 오프셋 추정은 건너뛴다 — 채점 없이 판정만 가능")
        return 0
    estimate = estimate_offset(truth.events, anchors_from(snap["events"]))
    report(estimate)
    if estimate is not None:
        snap["offset"] = {
            "offset": estimate.offset, "matched": estimate.matched,
            "anchors": estimate.anchors, "residual": estimate.residual,
            "confident": estimate.confident,
        }
        save(out_path, snap)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
