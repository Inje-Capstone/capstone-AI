#!/usr/bin/env python
"""실시간 영상 분석기 — 영상을 짧은 청크로 잘라 흘리며 분석하고, 결과를 서버로 밀어 넣는다.

ffmpeg가 입력(녹화 파일은 `-re`로 실제 속도 재생, 또는 스트림 URL)을 `--seg-sec`초 조각으로
쓰고, 조각이 완성되는 대로 VLM 분석기에 보내 결과를 `POST /api/live/{id}/ingest`로 보낸다.
VLM 한 번에 15~20초가 걸려 조각 길이보다 길므로 여러 조각을 동시에 분석한다(`--workers`).
서버는 들어온 결과 전체로 다시 판정하므로 순서가 섞여도 괜찮다.

화면은 실제 장면보다 대략 (조각 길이 + VLM 응답 시간)만큼 늦다. 기본은 5초 조각 + 추론 끔:
2026-10-02 실측 VLM 응답 1.5~2.2초 → 약 5~10초 지연 (추론 켜면 3.6~65초로 들쭉날쭉).
NVIDIA 무료 API는 약관상 운영에 못 쓴다. 시연·테스트용이고, 실제 운영은 GPU NIM(`--base-url`)으로.

사용:
    ROOKIE_LIVE_TOKEN=... python scripts/live_video.py LIVE1 game.mp4 --away 한화 --home LG
    python scripts/live_video.py LIVE1 rtmp://... --server http://localhost:8000 --no-realtime
"""

import argparse
import http.client
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, Optional

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.adapters.relay.naver import (  # noqa: E402
    NaverRelayError,
    convert_game,
    fetch_game,
    fetch_preview,
)
from app.adapters.video.base import VideoAnalyzerError, VideoClip  # noqa: E402

_here = Path(__file__).resolve().parent
sys.path.insert(0, str(_here))
from analyze_video import build_analyzer, find_tool  # noqa: E402


def segment_cmd(ffmpeg: str, source: str, out_dir: Path, seg_sec: float, height: int,
                realtime: bool, crf: int = 30) -> list[str]:
    """입력 → seg_%05d.mp4 조각. 녹화 파일이면 -re로 실제 속도(시연용 '가짜 실시간')."""
    return [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
        *(["-re"] if realtime else []), "-i", source,
        "-vf", f"scale=-2:{height}", "-c:a", "aac", "-b:a", "32k", "-ac", "1",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf),
        # 조각은 키프레임에서만 잘린다 — 키프레임을 조각 길이마다 강제해야 n번째 조각 = n×길이초
        "-force_key_frames", f"expr:gte(t,n_forced*{seg_sec})",
        "-f", "segment", "-segment_time", f"{seg_sec}", "-reset_timestamps", "1",
        str(out_dir / "seg_%05d.mp4"),
    ]


def ready_segments(out_dir: Path, done: set, producer_alive: bool) -> list[Path]:
    """완성된 조각. ffmpeg가 다음 조각을 쓰기 시작해야 앞 조각이 끝난 것이다(마지막은 종료 후)."""
    segs = sorted(out_dir.glob("seg_*.mp4"))
    complete = segs if not producer_alive else segs[:-1]
    return [s for s in complete if s.name not in done]


def seg_index(path: Path) -> int:
    return int(path.stem.split("_")[1])


class Server:
    def __init__(self, base: str, token: str) -> None:
        self.base = base.rstrip("/")
        self.token = token

    def post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        req = urllib.request.Request(
            f"{self.base}{path}", data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-Live-Token": self.token},
            method="POST")
        with urllib.request.urlopen(req, timeout=30) as res:  # noqa: S310
            return json.loads(res.read().decode("utf-8"))


def data_payload(game_id: str, fetch=fetch_game, preview=fetch_preview) -> dict[str, Any]:
    """네이버 중계 현재분 → /data 본문. 매번 전체를 받는다(이닝 수만큼 요청)."""
    info, innings = fetch(game_id)
    fx = convert_game(info, innings, preview=preview(game_id))
    return {"events": fx["events"], "context": fx["game"].get("context") or {}}


class DataPoller(threading.Thread):
    """경기 중 네이버 중계를 `every`초마다 받아 서버로. 실패해도 영상 분석은 계속된다."""

    def __init__(self, naver_id: str, server: Any, game_id: str, every: float,
                 log: Callable[[str], None] = print, payload=data_payload) -> None:
        super().__init__(daemon=True)
        self.naver_id, self.server, self.game_id = naver_id, server, game_id
        self.every, self.log, self.payload = every, log, payload
        self.stop = threading.Event()
        self.sent = 0

    def poll_once(self) -> None:
        try:
            body = self.payload(self.naver_id)
        except (NaverRelayError, OSError, ValueError) as exc:
            self.log(f"데이터 받기 실패(다음에 다시): {exc}")
            return
        res = self.server.post(f"/api/live/{self.game_id}/data", body)
        self.sent += 1
        off = res.get("offset")
        self.log(f"데이터 {len(body['events'])}건 → 서버"
                 + (f" (영상↔데이터 {off:+.0f}s)" if off is not None else " (시간 맞추는 중)"))

    def run(self) -> None:
        while not self.stop.is_set():
            self.poll_once()
            self.stop.wait(self.every)


class ScorebugSegments:
    """VLM 영상 입력 없이 — 조각 가운데 한 장의 점수판만 읽는다(VLM이 영상을 422로 거절할 때).

    결과 모양은 VLM 분석기와 같다(scoreboard·speech·events). 서버는 점수판 판독만으로 판정한다
    (영상 우선 판정). 판독 시각은 경기 영상 기준(조각 시작 + 조각 안 시각).
    """

    def __init__(self, reader: Any, transcriber: Any = None) -> None:
        self.reader, self.transcriber = reader, transcriber

    def analyze(self, clip: VideoClip) -> Any:
        from types import SimpleNamespace

        from app.adapters.video.scorebug_reader import FrameReadError, scan_marks

        t_read = clip.duration / 2
        try:
            r = self.reader.read_frame(clip.path, t_read)
        except FrameReadError:
            # 짧은 꼬리 조각(< duration/2)은 가운데 탐색이 EOF로 실패 — 0초로 1회 폴백
            # (VLM HTTP 503 등 API 오류는 VideoAnalyzerError라 불필요한 중복 호출 없이 전파)
            if t_read <= 0:
                raise
            t_read = 0.0
            r = self.reader.read_frame(clip.path, t_read)
        if r:
            r["t"] = round(clip.start + t_read, 2)
        # 가운데 한 장은 2~3초짜리 삼진 표시를 놓친다 — 조각을 화소로 훑는다(API 없음).
        # 훑기가 실패해도(조각을 못 엶) 판독·받아쓰기는 그대로 낸다
        try:
            found = scan_marks(getattr(self.reader, "layout", None), clip.path)
        except (VideoAnalyzerError, OSError) as exc:
            print(f"삼진 표시 훑기 실패({clip.path.name}): {exc}", file=sys.stderr)
            found = []
        marks = [{"t": round(clip.start + t, 2), "mark": "strikeout"} for t in found]
        speech = []
        if self.transcriber is not None:  # 조각 소리 받아쓰기 — 홈런·삼진 말로 판정을 확인·보완
            speech = self._speech(clip)
        return SimpleNamespace(scoreboard=([r] if r else []) + marks, speech=speech, events=[])

    def _speech(self, clip: VideoClip) -> list[dict[str, Any]]:
        """홀수 번째 조각에서 앞 조각과 소리를 이어 10초 창으로 받아 적는다. 5초 조각만으로는
        문맥이 짧아 '투런 홈런'을 '트롯 후보'로 적었다(2026-11-07 실측). 요청도 절반이다."""
        try:
            k = seg_index(clip.path)
            prev = clip.path.with_name(f"seg_{k - 1:05d}{clip.path.suffix}")
            if k % 2 == 0 or not prev.exists():
                return []
            with tempfile.TemporaryDirectory() as tmp:
                joined = Path(tmp) / "pair.m4a"
                subprocess.run([self.transcriber.ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
                                "-i", str(prev), "-i", str(clip.path), "-filter_complex",
                                "[0:a][1:a]concat=n=2:v=0:a=1[a]", "-map", "[a]", str(joined)],
                               check=True, timeout=30)
                start = clip.start - clip.duration
                pieces = self.transcriber.transcribe(joined, clip.duration * 2, 0.0)
            out: list[dict[str, Any]] = []
            for s in pieces:
                if s.get("error"):
                    print(f"해설 받아쓰기 경고({clip.path.name}): {s['error']}", file=sys.stderr)
                if s.get("text"):
                    out.append({"t": round(start + float(s["t"]), 2), "text": s["text"]})
            return out
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired,
                VideoAnalyzerError, OSError, ValueError, IndexError, KeyError, TypeError) as exc:
            # 무오디오·일시적 Whisper 오류로 이미 성공한 점수판 판독과 분석기를 잃지 않는다
            print(f"해설 받아쓰기 실패({clip.path.name}): {exc}", file=sys.stderr)
            return []


def analyze_segment(analyzer: Any, path: Path, start: float, length: float) -> dict[str, Any]:
    result = analyzer.analyze(VideoClip(path, start, length))
    return {"scoreboard": result.scoreboard, "speech": result.speech,
            "events": [e.model_dump() for e in result.events]}


def run(
    game_id: str, analyzer: Any, server: Server, out_dir: Path, seg_sec: float,
    producer: Optional[subprocess.Popen], workers: int = 3,
    log: Callable[[str], None] = print,
) -> int:
    """조각이 생기는 대로 분석 → 서버로. 생산자(ffmpeg)가 끝나고 남은 조각까지 처리하면 종료."""
    done: set = set()
    pending: dict[Future, Path] = {}
    sent = 0
    pool = ThreadPoolExecutor(max_workers=workers)
    try:
        while True:
            alive = producer is not None and producer.poll() is None
            for seg in ready_segments(out_dir, done, alive):
                done.add(seg.name)
                start = seg_index(seg) * seg_sec
                pending[pool.submit(analyze_segment, analyzer, seg, start, seg_sec)] = seg
            for fut in [f for f in pending if f.done()]:
                seg = pending.pop(fut)
                try:
                    body = fut.result()
                except (VideoAnalyzerError, subprocess.CalledProcessError, OSError) as exc:
                    log(f"{seg.name} 분석 실패: {exc}")
                    continue
                try:
                    res = server.post(f"/api/live/{game_id}/ingest", body)
                except urllib.error.HTTPError as exc:
                    # 4xx(408·429 제외)는 인증·종료·스키마 오류 — 즉시 중단하고 미실행 작업 취소
                    if 400 <= exc.code < 500 and exc.code not in (408, 429):
                        raise
                    log(f"{seg.name} 전송 실패(HTTP {exc.code}): {exc}")
                    exc.close()
                    continue
                except (urllib.error.URLError, http.client.HTTPException,
                        json.JSONDecodeError, TimeoutError, OSError) as exc:
                    log(f"{seg.name} 전송 실패: {exc}")
                    continue
                sent += 1
                new = res.get("new_situations") or []
                tail = f" | 새 상황: {', '.join(new)}" if new else ""
                log(f"{seg.name} → 점수판 {len(body['scoreboard'])} 장면 {len(body['events'])}"
                    f" 해설 {len(body['speech'])}{tail}")
            if not alive and not pending and not ready_segments(out_dir, done, False):
                break
            time.sleep(0.5)
    finally:
        # 치명 오류 탈출 시 대기 중 future를 즉시 취소하고 실행 중인 작업만 안전 정리
        pool.shutdown(wait=True, cancel_futures=True)
    return sent


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("game_id")
    parser.add_argument("source", help="영상 파일 경로 또는 스트림 URL")
    parser.add_argument("--away", required=True)
    parser.add_argument("--home", required=True)
    parser.add_argument("--date", default="")
    parser.add_argument("--stadium", default="")
    parser.add_argument("--server", default="http://localhost:8000")
    parser.add_argument("--seg-sec", type=float, default=5.0)
    parser.add_argument("--workers", type=int, default=3)
    parser.add_argument("--height", type=int, default=None,
                        help="청크 세로 해상도 (기본: --scorebug-layout이면 1080, 그 외 360)")
    parser.add_argument("--no-realtime", action="store_true",
                        help="파일을 실제 속도가 아니라 최대 속도로")
    parser.add_argument("--naver-id", default=None,
                        help="네이버 경기 ID — 주면 선수·구종·기록을 데이터로 붙인다")
    parser.add_argument("--data-sec", type=float, default=20.0, help="데이터 갱신 주기(초)")
    parser.add_argument("--backend", choices=("cosmos", "vss"), default="cosmos")
    parser.add_argument("--fps", type=float, default=2.0)
    parser.add_argument("--think", dest="no_think", action="store_false",
                        help="VLM 추론 켜기 (느림 — 기본은 꺼서 지연을 줄인다)")
    parser.add_argument("--model", default=None)
    parser.add_argument("--base-url", default=None)
    parser.add_argument("--vss-url", default=None)
    parser.add_argument("--clip-base-url", default=None)
    parser.add_argument("--ffmpeg", default=None)
    parser.add_argument("--scorebug-layout", type=Path, default=None,
                        help="VLM 영상 대신 조각마다 점수판 한 장만 읽는다(crop 있는 위치 파일). "
                             "기본 1080p·crf 24 사용")
    parser.add_argument("--asr", action="store_true",
                        help="--scorebug-layout과 함께: 조각마다 해설을 Whisper로 받아 적는다")
    parser.add_argument("--read-prompt", choices=("v1", "v2", "v3"), default="v2",
                        help="점수판 판독 지시문 — v3는 투구 수(pitch_count)까지 읽는다")
    args = parser.parse_args()

    token = os.getenv("ROOKIE_LIVE_TOKEN", "").strip()
    if not token:
        raise SystemExit("ROOKIE_LIVE_TOKEN이 없다 — 서버와 같은 값을 준다")
    server = Server(args.server, token)
    server.post(f"/api/live/{args.game_id}", {"away_team": args.away, "home_team": args.home,
                                               "date": args.date, "stadium": args.stadium})
    ffmpeg = find_tool("ffmpeg", args.ffmpeg)
    if args.scorebug_layout:
        from analyze_video import build_reader

        reader_args = argparse.Namespace(**{**vars(args), "layout": args.scorebug_layout,
                                            "read_every": None, "max_reads": 10,
                                            "read_prompt": args.read_prompt, "read_gap": 1.6,
                                            "read_changes": False})
        transcriber = None
        if args.asr:
            from analyze_video import build_transcriber

            transcriber = build_transcriber(argparse.Namespace(**{**vars(args),
                                                                 "asr_piece": args.seg_sec * 2}))
        analyzer: Any = ScorebugSegments(build_reader(reader_args), transcriber)
    else:
        analyzer = build_analyzer(args)
    height = args.height if args.height is not None else (1080 if args.scorebug_layout else 360)
    crf = 24 if args.scorebug_layout else 30
    with tempfile.TemporaryDirectory() as tmp:
        out_dir = Path(tmp)
        producer = subprocess.Popen(segment_cmd(
            ffmpeg, args.source, out_dir, args.seg_sec, height, not args.no_realtime, crf=crf))
        print(f"실시간 분석 시작: {args.game_id} ({args.seg_sec:.0f}초 조각, 동시 {args.workers})")
        poller = None
        if args.naver_id:
            poller = DataPoller(args.naver_id, server, args.game_id, args.data_sec)
            poller.start()
        try:
            sent = run(args.game_id, analyzer, server, out_dir, args.seg_sec, producer,
                       args.workers)
        finally:
            if producer.poll() is None:
                producer.terminate()
                try:
                    producer.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    producer.kill()
                    producer.wait(timeout=5)
            if poller is not None:
                poller.stop.set()
                try:
                    poller.poll_once()  # 마지막 상태로 한 번 더
                except Exception as exc:  # noqa: BLE001 — 원래 예외를 덮지 않는다
                    print(f"종료 데이터 갱신 실패: {exc}", file=sys.stderr)
    server.post(f"/api/live/{args.game_id}/end", {})
    print(f"종료: 조각 {sent}개 전송")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
