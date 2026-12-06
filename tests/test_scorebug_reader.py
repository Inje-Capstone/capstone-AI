"""점수판 전용 판독 — 읽을 순간 고르기(로컬)와 응답 정리. API·영상 없이."""
import pytest

from app.adapters.video.scorebug_reader import (
    THUMB_H,
    THUMB_W,
    crop_filter,
    normalize_reading,
    plan_reads,
)

SIZE = THUMB_W * THUMB_H


def _thumb(graphic: int, background: int, digit: int = 0) -> bytes:
    """왼쪽 절반 = 점수판 그래픽(고정), 오른쪽 절반 = 배경. digit = 숫자 변화."""
    px = bytearray(SIZE)
    for i in range(SIZE):
        px[i] = graphic if (i % THUMB_W) < THUMB_W // 2 else background
    for i in range(digit * 200):  # 그래픽 안 일부 화소가 바뀜 (카운트 숫자)
        px[(i // (THUMB_W // 2)) * THUMB_W + i % (THUMB_W // 2)] = 255 - graphic
    return bytes(px)


def test_reads_only_moments_with_score_bug_and_splits_on_change():
    live = [_thumb(50, 120)] * 4  # 점수판 보임
    replay = [_thumb(200, 30)] * 5  # 느린 화면 — 점수판 없음, 화면 전체가 다름
    after = [_thumb(50, 120, digit=1)] * 3  # 점수판 다시, 숫자 바뀜
    plan = plan_reads(live + replay + after, ref=1)
    assert [start for start, _ in plan] == [0, 9]


def test_plan_respects_max_reads_keeping_time_order():
    frames = []
    for k in range(6):  # 점수판이 6번 나타났다 사라짐
        frames += [_thumb(50, 120, digit=k)] * 2 + [_thumb(200, 30)] * 2
    plan = plan_reads(frames, ref=0, max_reads=3)
    assert len(plan) == 3 and plan == sorted(plan)


def test_normalize_reading_accepts_korean_halves_and_drops_invisible():
    raw = {"visible": True, "inning": "6", "half": "bottom", "balls": 3, "strikes": 1,
           "outs": 0, "bases": [3, 1, 2, 4], "away": 1, "home": 2}
    r = normalize_reading(raw, 3.0)
    assert r is not None and (r["half"], r["bases"], r["inning"]) == ("bot", [1, 2, 3], 6)
    assert normalize_reading({"visible": False}, 1.0) is None
    assert normalize_reading({"inning": 1, "half": "??"}, 1.0) is None


def test_crop_filter_scales_corner():
    assert crop_filter("top_left").startswith("crop=iw*0.45:ih*0.32:iw*0.0:ih*0.0,scale=iw*3")


def test_vlm_filter_paints_over_pixel_read_dots():
    """2025 SBS 상자 — 볼·스트라이크 점이 같이 켜지면 VLM이 '점수판 없음'으로 답해 그 칸을
    바탕색으로 칠해 보낸다. 칸은 화면 비율로 적고 잘린 그림 안의 비율로 바꾼다. 없으면 그대로."""
    from app.adapters.video.scorebug_layout import Layout
    from app.adapters.video.scorebug_reader import vlm_filter

    crop = (0.1, 0.2, 0.4, 0.2)
    masked = Layout("t", {}, (), crop=crop, scale=2.0, vlm_mask=(0.2, 0.25, 0.3, 0.35),
                    vlm_mask_rgb=(1.0, 0.5, 0.0))
    vf = vlm_filter(masked, crop, 2.0)
    assert vf.startswith(crop_filter(crop, 2.0) + ",drawbox=")
    assert "x=iw*0.2500:y=ih*0.2500:w=iw*0.2500:h=ih*0.5000:color=0xFF8000:t=fill" in vf
    assert vlm_filter(Layout("t", {}, (), crop=crop), crop, 2.0) == crop_filter(crop, 2.0)
    assert vlm_filter(None, "top_left", 3.0) == crop_filter("top_left", 3.0)


def test_read_span_reports_video_time():
    """경기 영상은 VLM이 본 구간만 읽는다 — 판독 시각·프레임 시각은 구간 시작만큼 밀린다."""
    from app.adapters.video.scorebug_reader import ScorebugReader

    reader = ScorebugReader("K", "http://x", "m")
    asked = {}
    reader.pick_corner = lambda video, duration, start: ("top_left", start + 1.0)

    def thumbs(video, corner, start, duration):
        asked["thumbs"] = (start, duration)
        return [_thumb(50, 120)] * 3

    frames = []
    reader._thumbs = thumbs
    reader._frame = lambda video, t, vf: frames.append(t) or b"jpg"
    reader._ask = lambda images, text, max_tokens: {
        "visible": True, "inning": 2, "half": "top", "balls": 0, "strikes": 1,
        "outs": 1, "bases": [], "away": 0, "home": 0}
    out = reader.read("g.mp4", 30.0, start=600.0)
    assert asked["thumbs"] == (600.0, 30.0)
    assert [r["t"] for r in out["scoreboard"]] == [600.0]
    assert frames == [600.5]


def test_periodic_plan_reads_every_n_seconds_and_on_reappearance():
    """경기 영상: 보이는 동안 N초마다, 2초 넘게 가렸다 다시 보이면 바로 — 1초마다 읽지 않는다."""
    from app.adapters.video.scorebug_reader import plan_periodic

    live = [_thumb(50, 120)] * 20  # 20초 동안 보임
    replay = [_thumb(200, 30)] * 3  # 3초 가림 (느린 화면)
    blink = [_thumb(200, 30)]  # 1초 깜빡임은 새 장면이 아니다
    frames = live + replay + live[:10] + blink + live[:10]
    plan = plan_periodic(frames, ref=0, every=8)
    assert [s for s, _ in plan] == [0, 8, 16, 23, 31, 39]
    assert len(plan_periodic(frames, ref=0, every=8, max_reads=3)) == 3


def test_pick_corner_skips_a_corner_that_does_not_read_as_a_score_bug():
    """영상 첫 장면(팀 소개 그래픽)에서 고른 모서리가 점수판이 아니면 다음 시각에서 다시 고른다."""
    from app.adapters.video.scorebug_reader import ScorebugReader

    reader = ScorebugReader("K", "http://x", "m")
    reader._frame = lambda video, t, vf: f"{t:.0f}".encode()
    answers = iter([{"image": 3}, {"visible": False},  # 1초: 왼쪽 아래를 골랐지만 안 읽힘
                    {"image": 1}, {"visible": True, "inning": 1, "half": "top", "balls": 0,
                                   "strikes": 0, "outs": 0, "bases": [], "away": 0,
                                   "home": 0}])
    reader._ask = lambda images, text, max_tokens: next(answers)
    corner, t = reader.pick_corner("g.mp4", 100.0)
    assert corner == "top_left" and t == 30.0


def test_combined_plan_keeps_both_periodic_and_change_reads():
    from app.adapters.video.scorebug_reader import plan_both, plan_periodic

    # 점수판이 1초만 가렸다 다시 보임 — 간격 읽기는 2초 넘게 가려져야 다시 읽는다
    frames = [_thumb(50, 120)] * 5 + [_thumb(200, 30)] + [_thumb(50, 120, digit=1)] * 4
    periodic = plan_periodic(frames, ref=0, every=8)
    both = plan_both(frames, ref=0, every=8)
    assert set(periodic) <= set(both) and len(both) > len(periodic)
    assert [at for _s, at in both] == sorted(at for _s, at in both)


def test_requests_keep_a_minimum_gap(monkeypatch):
    """분당 한도(429)를 넘지 않게 미리 천천히 보낸다 — 다시 보내지 않는다."""
    from app.adapters.video import scorebug_reader as sr

    clock = [100.0]
    slept = []
    monkeypatch.setattr(sr.time, "monotonic", lambda: clock[0])
    def sleep(sec):
        slept.append(sec)
        clock[0] += sec

    monkeypatch.setattr(sr.time, "sleep", sleep)
    monkeypatch.setattr(sr, "post_json",
                        lambda *a, **k: {"choices": [{"message": {"content": "{}"}}]})
    reader = sr.ScorebugReader("K", "http://x", "m", min_gap=1.6)
    reader._ask([b"a"], "p", 8)
    clock[0] += 0.5
    reader._ask([b"a"], "p", 8)
    assert slept == [pytest.approx(1.1)] and reader.requests == 2


def test_request_gap_holds_across_threads(monkeypatch):
    """실시간은 조각을 여러 줄로 읽는다 — 동시에 들어와도 간격을 지킨다(독립 리뷰 재현)."""
    import threading

    from app.adapters.video import scorebug_reader as sr

    sent = []
    monkeypatch.setattr(sr, "post_json", lambda *a, **k: sent.append(sr.time.monotonic()) or {
        "choices": [{"message": {"content": "{}"}}]})
    reader = sr.ScorebugReader("K", "http://x", "m", min_gap=0.2)
    threads = [threading.Thread(target=reader._ask, args=([b"a"], "p", 8)) for _ in range(3)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    gaps = [b - a for a, b in zip(sorted(sent), sorted(sent)[1:])]
    assert len(sent) == 3 and min(gaps) >= 0.17  # 윈도우 시계 해상도(약 15ms)만큼 여유


def test_single_frame_past_the_end_of_a_short_segment_is_a_read_error(tmp_path):
    from app.adapters.video import scorebug_reader as sr
    from app.adapters.video.base import VideoAnalyzerError
    from app.adapters.video.scorebug_layout import Layout

    path = tmp_path / "bar.json"
    path.write_text('{"name": "b", "crop": [0.2, 0.9, 0.3, 0.06], "bases": {"1": [0.5, 0.5]},'
                    ' "outs": []}', encoding="utf-8")
    reader = sr.ScorebugReader("K", "http://x", "m", layout=Layout.load(path))

    def missing(*_args):
        raise FileNotFoundError("f.jpg")

    reader._frame = missing
    with pytest.raises(VideoAnalyzerError):
        reader.read_frame("seg.mp4", 2.5)
    reader._frame = lambda video, t, vf: b"jpg"
    reader._ask = lambda images, text, max_tokens: {
        "visible": True, "inning": 1, "half": "top", "balls": 0, "strikes": 0, "outs": 0,
        "bases": [], "away": 0, "home": 0}
    reader._rgb = lambda video, t: b""
    with pytest.raises(VideoAnalyzerError):
        reader.read_frame("seg.mp4", 2.5)


def _bar_layout(tmp_path, extra=""):
    from app.adapters.video.scorebug_layout import Layout

    path = tmp_path / "box.json"
    path.write_text('{"name": "box", "crop": [0.04, 0.07, 0.14, 0.09], "bases": {"1": [0.5, 0.5]},'
                    ' "outs": [[0.6, 0.6]]' + extra + '}', encoding="utf-8")
    return Layout.load(path)


def _token_pixels(monkeypatch, sr, states):
    """_rgb가 시각마다 글자 하나를 주고, 그 글자를 (주자, 아웃)으로 읽게 바꾼다 — 실제 화소 없이."""
    size = sr.RGB_W * sr.RGB_H * 3
    monkeypatch.setattr(sr, "rgb_sampler", lambda px, w, h: px[:1])
    monkeypatch.setattr(sr, "decode", lambda layout, s: states[s])
    return lambda token: token * size


def test_layout_prompt_note_is_added_to_the_read_prompt(tmp_path):
    """볼카운트를 'X-Y'로 그리는 판(MBC 상자)은 VLM이 그것을 점수로도 읽었다 —
    그 판만 안내를 덧붙인다."""
    from app.adapters.video.scorebug_reader import READ_PROMPT_V2, ScorebugReader

    plain = ScorebugReader("K", "http://x", "m", layout=_bar_layout(tmp_path),
                           prompt=READ_PROMPT_V2)
    assert plain.prompt == READ_PROMPT_V2
    noted = ScorebugReader("K", "http://x", "m", prompt=READ_PROMPT_V2, layout=_bar_layout(
        tmp_path, ', "prompt_note": "  The middle X-Y is the count.  "'))
    assert noted.prompt == READ_PROMPT_V2 + " The middle X-Y is the count."


def test_settled_moves_a_run_read_to_when_its_pixels_first_match(tmp_path, monkeypatch):
    """덩어리 시작(10초)으로 찍던 판독 — 주자 화소가 15초에 바뀌었으면 15초. 끝까지 같으면 10초."""
    import app.adapters.video.scorebug_reader as sr

    px = _token_pixels(monkeypatch, sr, {b"A": ([], 0), b"B": ([1], 0)})
    reader = sr.ScorebugReader("K", "http://x", "m", layout=_bar_layout(tmp_path))
    reader._rgb = lambda video, t: px(b"A" if t < 15 else b"B")
    assert reader._settled("g.mp4", 0.0, 10, 20, ([1], 0)) == 15.0
    reader._rgb = lambda video, t: px(b"B")
    assert reader._settled("g.mp4", 0.0, 10, 20, ([1], 0)) == 10.0
    reader._rgb = lambda video, t: b"" if t < 17 else px(b"B")  # 프레임을 못 읽으면 거기서 멈춘다
    assert reader._settled("g.mp4", 0.0, 10, 20, ([1], 0)) == 17.0


def test_change_read_is_stamped_after_the_state_settles(tmp_path, monkeypatch):
    """한국시리즈 5차전: 220초부터 이어 보인 점수판을 247초 뒤에 읽고 220초로 찍었다(1·2루)
    — 247초로."""
    import app.adapters.video.scorebug_reader as sr

    px = _token_pixels(monkeypatch, sr, {b"A": ([1], 0), b"B": ([1, 2], 0)})
    reader = sr.ScorebugReader("K", "http://x", "m", every=8, changes=True,
                               layout=_bar_layout(tmp_path))
    reader.find_in_layout = lambda video, duration, start: (reader.layout.crop, 0.0)
    reader._thumbs = lambda video, corner, start, duration: [b"t"] * 40
    monkeypatch.setattr(sr, "plan_both", lambda thumbs, ref, every, max_reads: [(20, 20), (20, 30)])
    reader.pixel_states = lambda video, start, duration, thumbs, ref: []  # 다른 시험에서 본다
    reader._frame = lambda video, t, vf: b"jpg"
    reader._ask = lambda images, text, max_tokens: {
        "visible": True, "inning": 3, "half": "top", "balls": 0, "strikes": 0, "outs": 0,
        "bases": [], "away": 0, "home": 0}
    reader._rgb = lambda video, t: px(b"A" if t < 227 else b"B")
    out = reader.read("g.mp4", 40.0, start=200.0)
    assert [(r["t"], r["bases"]) for r in out["scoreboard"]] == [(220.0, [1]), (227.0, [1, 2])]


def test_prompt_note_null_and_unreadable_frame_while_settling(tmp_path, monkeypatch):
    """독립 리뷰 — prompt_note: null은 'None'을 붙이지 않고, 되짚다 프레임을 못 읽으면
    거기서 멈춘다."""
    import subprocess

    import app.adapters.video.scorebug_reader as sr

    assert _bar_layout(tmp_path, ', "prompt_note": null').prompt_note == ""
    px = _token_pixels(monkeypatch, sr, {b"B": ([1], 0)})
    reader = sr.ScorebugReader("K", "http://x", "m", layout=_bar_layout(tmp_path))

    def rgb(video, t):
        if t < 16:
            raise subprocess.CalledProcessError(1, "ffmpeg")
        return px(b"B")

    reader._rgb = rgb
    assert reader._settled("g.mp4", 0.0, 10, 20, ([1], 0)) == 16.0


def test_layout_reference_tries_more_moments_when_the_first_six_show_no_board(tmp_path):
    """PO 3차전 — 5·20·35·50·65·80% 여섯 장면이 모두 점수판 없는 장면이라 판독을 아예 못 했다.
    여섯이 안 되면 사이 장면을 더 본다(앞 여섯은 그대로라 예전 기준 화면은 안 바뀐다)."""
    import app.adapters.video.scorebug_reader as sr

    reader = sr.ScorebugReader("K", "http://x", "m", layout=_bar_layout(tmp_path))
    asked = []
    reader._frame = lambda video, t, vf: asked.append(t) or b"jpg"

    def ask(images, text, max_tokens):
        if len(asked) < 8:
            return {"visible": False}
        return {"visible": True, "inning": 1, "half": "top", "balls": 0, "strikes": 0, "outs": 0,
                "bases": [], "away": 0, "home": 0}

    reader._ask = ask
    corner, t = reader.find_in_layout("g.mp4", 100.0)
    assert corner == reader.layout.crop and t == 15.0  # 여섯 실패 → 10%, 15%
    assert asked[:6] == [5.0, 20.0, 35.0, 50.0, 65.0, 80.0]


def test_state_segments_without_a_read_get_one_more_read():
    """PO 3차전 — 안타 뒤 '무사 1루'(3초)·삼진 뒤 '1사 1루'를 8초 간격 판독이 못 읽어 두 플레이가
    한 전이로 합쳐졌다. 화소 상태가 2초 넘게 이어진 새 구간에 읽어 낸 판독이 없으면 한 장 더."""
    from app.adapters.video.scorebug_reader import plan_state_changes

    a, b, c = ((), 0, (1, 1)), ((1,), 0, (0, 0)), ((1,), 1, (3, 2))
    states = [a] * 5 + [None] * 2 + [b] * 3 + [None] + [c] * 4 + [a]  # 마지막 a는 1초뿐
    assert plan_state_changes(states, [(0.0, (), 0)]) == [(7, 8), (11, 12)]
    assert plan_state_changes(states, [(0.0, (), 0), (8.0, (1,), 0), (13.0, (1,), 1)]) == []
    # 바로 앞 옛 상태 판독은 새 구간을 읽은 것이 아니다(KS5)
    assert plan_state_changes(states, [(0.0, (), 0), (6.5, (), 0)]) == [(7, 8), (11, 12)]
    # 가렸다 다시 보인 같은 상태는 다시 읽지 않는다
    assert plan_state_changes([a] * 3 + [None] * 3 + [a] * 3, [(1.0, (), 0)]) == []


def test_reader_reads_state_segments_it_missed(tmp_path, monkeypatch):
    """판독기 — 계획대로 읽은 뒤 읽어 낸 판독이 없는 화소 상태 구간을 한 장씩 더 읽는다."""
    import app.adapters.video.scorebug_reader as sr

    reader = sr.ScorebugReader("K", "http://x", "m", every=8, changes=True,
                               layout=_bar_layout(tmp_path))
    reader.find_in_layout = lambda video, duration, start: (reader.layout.crop, 0.0)
    reader._thumbs = lambda video, corner, start, duration: [b"t"] * 20
    monkeypatch.setattr(sr, "plan_both", lambda thumbs, ref, every, max_reads: [(0, 0)])
    one = ((), 0, None)
    two = ((1,), 0, None)
    reader.pixel_states = lambda video, start, duration, thumbs, ref: [one] * 10 + [two] * 10
    asked = []
    reader._frame = lambda video, t, vf: asked.append(t) or b"jpg"
    reader._ask = lambda images, text, max_tokens: {
        "visible": True, "inning": 1, "half": "top", "balls": 0, "strikes": 0, "outs": 0,
        "bases": [], "away": 0, "home": 0}
    px = _token_pixels(monkeypatch, sr, {b"A": ([], 0), b"B": ([1], 0)})
    reader._rgb = lambda video, t: px(b"A" if t < 10 else b"B")
    out = reader.read("g.mp4", 20.0)
    assert asked == [0.5, 11.5]
    assert [(r["t"], r["bases"]) for r in out["scoreboard"]] == [(0.0, []), (10.0, [1])]


def test_state_reads_keep_runner_and_out_changes_when_the_budget_is_short():
    """독립 리뷰 — 예산이 모자라면 볼카운트만 바뀐 구간보다 주자·아웃이 바뀐 구간을 먼저 읽는다."""
    from app.adapters.video.scorebug_reader import plan_state_changes

    count1, count2 = ((), 0, (1, 0)), ((), 0, (2, 0))
    runner, out = ((1,), 0, (0, 0)), ((1,), 1, (0, 0))
    states = [((), 0, (0, 0))] * 3 + [count1] * 3 + [count2] * 3 + [runner] * 3 + [out] * 3
    reads = [(0.0, (), 0), (4.0, (), 0), (7.0, (), 0)]  # 볼카운트만 바뀐 두 구간은 읽었다
    assert plan_state_changes(states, reads) == [(9, 10), (12, 13)]
    hidden = [((), 0, (0, 0))] * 3 + [None] * 2 + [count1] * 3 + [None] * 2 + [runner] * 3 + [
        None] * 2 + [out] * 3
    assert plan_state_changes(hidden, []) == [(0, 1), (5, 6), (10, 11), (15, 16)]
    assert plan_state_changes(hidden, [], limit=2) == [(0, 1), (10, 11)]
    assert plan_state_changes(hidden, [], limit=3) == [(0, 1), (10, 11), (15, 16)]


def test_pixel_states_skip_hidden_seconds_and_pad_a_short_stream(tmp_path, monkeypatch):
    """화소 상태 — 점수판이 안 보일 법한 초는 None, 스트림이 일찍 끝나면 나머지도 None."""
    import io

    import app.adapters.video.scorebug_reader as sr

    px = _token_pixels(monkeypatch, sr, {b"A": ([], 0), b"B": ([1], 1)})
    stream = px(b"A") + px(b"A") + px(b"B")  # 3초만 나오는 스트림

    class FakeProc:
        def __init__(self, *args, **kwargs):
            self.stdout = io.BytesIO(stream)

        def wait(self):
            return 0

    monkeypatch.setattr(sr.subprocess, "Popen", FakeProc)
    reader = sr.ScorebugReader("K", "http://x", "m", layout=_bar_layout(tmp_path))
    shown, hidden = _thumb(50, 120), _thumb(200, 30)
    states = reader.pixel_states("g.mp4", 0.0, 4.0, [shown, hidden, shown, shown], 0)
    assert states == [((), 0, None), None, ((1,), 1, None), None]

    def no_stream(*args, **kwargs):  # 점수판이 보일 법한 초가 없으면 영상을 열지 않는다
        raise AssertionError("영상을 흘려 읽으면 안 된다")

    monkeypatch.setattr(sr.subprocess, "Popen", no_stream)
    assert reader.pixel_states("g.mp4", 0.0, 2.0, [shown, hidden], 0) == [None, None]


def test_reads_are_stamped_where_their_runners_and_outs_first_showed():
    """판독기 v5 — 8초마다 읽은 판독은 읽은 초에 찍힌다. 주자·아웃이 앞 판독과 달라진 판독은 그 화소
    상태가 끊기지 않고 보이기 시작한 초로 앞당긴다(준플레이오프 3차전: 아웃이 4초 늦게 찍혀 다음
    타자의 안타 칸으로 갔다). 점수판이 가려진 초(None)에서 멈추고, 앞 판독보다 앞으로는 안 간다.
    시각은 그 상태가 처음 보인 초의 끝(i + 1초)이다."""
    from app.adapters.video.scorebug_reader import restamp_to_states

    empty, one_out = ((), 0, None), ((), 1, None)
    states = [empty] * 10 + [one_out] * 8 + [None] * 3 + [((1,), 1, None)] * 5
    reads = [{"t": 100.0, "bases": [], "outs": 0},
             {"t": 116.0, "bases": [], "outs": 1, "balls": 2, "strikes": 1},
             # 같은 주자·아웃 — 그대로
             {"t": 117.0, "bases": [], "outs": 1, "balls": 2, "strikes": 2},
             {"t": 125.0, "bases": [1], "outs": 1}]
    moved = restamp_to_states(reads, states, 100.0)
    assert [r["t"] for r in reads] == [100.0, 111.0, 117.0, 122.0]
    assert moved == [(116.0, 111.0), (125.0, 122.0)]
    # 그 초의 화소가 판독과 다르면(오독·전환) 옮기지 않는다. 삼진 표시가 덮은 판독은 건너뛴다
    # 1초 차이는 화소를 1초마다 읽는 간격 안이라 옮기지 않는다(PO 4차전: 투구 화면 끝 앞으로 넘어감)
    near = [{"t": 100.0, "bases": [], "outs": 0}, {"t": 111.0, "bases": [], "outs": 1}]
    assert restamp_to_states(near, states, 100.0) == [] and near[1]["t"] == 111.0
    odd = [{"t": 100.0, "bases": [], "outs": 0}, {"t": 112.0, "bases": [2], "outs": 1}]
    assert restamp_to_states(odd, states, 100.0) == [] and odd[1]["t"] == 112.0
    marked = [{"t": 100.0, "bases": [], "outs": 0},
              {"t": 113.0, "bases": [], "outs": 0, "mark": "strikeout"},
              {"t": 115.0, "bases": [], "outs": 1}]
    restamp_to_states(marked, states, 100.0)
    assert [r["t"] for r in marked] == [100.0, 113.0, 111.0]


def test_board_check_keeps_reads_when_the_layout_says_so():
    """panel_drops false인 판(MBC 포스트시즌 상자)은 바탕 색이 안 맞아도 판독을 버리지 않는다 —
    화소 상태·표시 훑기에서는 여전히 점수판이 없는 장면을 거른다."""
    from app.adapters.video.scorebug_layout import Layout
    from app.adapters.video.scorebug_reader import RGB_H, RGB_W, _board_whole

    px = bytes((10, 10, 10)) * (RGB_W * RGB_H)  # 바탕 지점이 흰색이 아님 — 점수판 없음
    panel = ((0.5, 0.5, 1.0, 1.0, 1.0),)
    drops = Layout("t", {}, (), panel=panel)
    keeps = Layout("t", {}, (), panel=panel, panel_drops=False)
    assert not _board_whole(drops, px, reading=True)
    assert _board_whole(keeps, px, reading=True)
    assert not _board_whole(keeps, px)  # 화소 상태는 그대로 거른다


def test_restamp_crosses_a_hidden_stretch_back_to_the_same_runners_and_outs():
    """와일드카드 1차전 3K — 419초에 2아웃·'3K'가 뜨고 다시보기로 띠가 18초 사라졌다가 438초에 같은
    주자·아웃으로 돌아왔다. 가려진(None) 구간을 RESTAMP_GAP_SEC까지 건너 419초로 옮긴다. 가려진 구간
    앞이 다른 상태거나, 앞 판독 전이거나, 구간이 너무 길면 건너지 않는다."""
    from app.adapters.video.scorebug_reader import RESTAMP_GAP_SEC, restamp_to_states

    one, two = ((1, 2, 3), 1, None), ((1, 2, 3), 2, None)
    states = [one] * 19 + [two] + [None] * 18 + [two] * 3

    def at(t, outs):
        return {"t": t, "bases": [1, 2, 3], "outs": outs}

    reads = [at(115.0, 1), at(138.0, 2)]
    assert restamp_to_states(reads, states, 100.0) == [(138.0, 120.0)]
    # 앞 판독이 가려진 구간 뒤면 그 앞으로는 안 간다
    late = [at(125.0, 1), at(138.0, 2)]
    assert restamp_to_states(late, states, 100.0) == []
    # 가려진 구간 앞이 다른 상태면 멈춘다
    other = [one] * 20 + [None] * 18 + [two] * 3
    reads = [at(115.0, 1), at(138.0, 2)]
    assert restamp_to_states(reads, other, 100.0) == [] and reads[1]["t"] == 138.0
    # 너무 긴 구간은 건너지 않는다
    long_gap = [one] * 2 + [two] + [None] * (RESTAMP_GAP_SEC + 2) + [two] * 3
    t_after = 100.0 + 3 + RESTAMP_GAP_SEC + 2
    reads = [at(100.0, 1), at(t_after, 2)]
    assert restamp_to_states(reads, long_gap, 100.0) == [] and reads[1]["t"] == t_after


def test_pixel_states_keep_the_state_under_a_mark_that_leaves_it_visible(tmp_path, monkeypatch):
    """삼진 표시가 뜬 초 — 표시가 주자·아웃 칸을 덮는 판은 상태를 버리고, 회차 칸만 덮는 판(TVING,
    mark_hides_state false)은 그대로 읽는다(아웃 점이 표시와 같은 초에 바뀐다)."""
    import io
    from dataclasses import replace

    import app.adapters.video.scorebug_reader as sr

    px = _token_pixels(monkeypatch, sr, {b"A": ([1], 2)})
    stream = px(b"A") * 3

    class FakeProc:
        def __init__(self, *args, **kwargs):
            self.stdout = io.BytesIO(stream)

        def wait(self):
            return 0

    monkeypatch.setattr(sr.subprocess, "Popen", FakeProc)
    monkeypatch.setattr(sr, "decode_mark", lambda *a: "strikeout")
    hides = _bar_layout(tmp_path)
    thumbs = [_thumb(50, 120), _thumb(200, 30), _thumb(50, 120)]
    reader = sr.ScorebugReader("K", "http://x", "m", layout=hides)
    assert reader.pixel_states("g.mp4", 0.0, 3.0, thumbs, 0) == [None, None, None]
    reader = sr.ScorebugReader("K", "http://x", "m", layout=replace(hides, mark_hides_state=False))
    state = ((1,), 2, None)
    assert reader.pixel_states("g.mp4", 0.0, 3.0, thumbs, 0) == [state, None, state]


def test_normalize_reading_parses_optional_pitch_count_and_v3_prompt():
    """pitch_count는 0~200 정수·'P 42' 문자열만 싣고, bool·음수·타율(312) 등은 생략한다."""
    from app.adapters.video.scorebug_reader import READ_PROMPT_V3

    base = {"visible": True, "inning": 5, "half": "top", "balls": 1, "strikes": 2,
            "outs": 1, "bases": [], "away": 2, "home": 1}
    assert "pitch_count" not in normalize_reading(base, 10.0)
    assert normalize_reading({**base, "pitch_count": 72}, 10.0)["pitch_count"] == 72
    assert normalize_reading({**base, "pitch_count": "P 0"}, 10.0)["pitch_count"] == 0
    assert normalize_reading({**base, "pitch_count": "P: 42"}, 10.0)["pitch_count"] == 42
    assert normalize_reading({**base, "pitch_count": "투구수 45"}, 10.0)["pitch_count"] == 45
    assert normalize_reading({**base, "pitch_count": "45"}, 10.0)["pitch_count"] == 45
    for bad in (None, True, False, -1, 201, 312, "abc", 12.5, "²", "1²", "P²", "P-5", "+5"):
        assert "pitch_count" not in normalize_reading({**base, "pitch_count": bad}, 10.0), bad
    assert '"pitch_count"' in READ_PROMPT_V3


def test_synthesize_pixel_readings_fills_count_and_base_gaps_without_vlm():
    """VLM 호출 없이 인접 동일 이닝·점수 사이 빠진 화소 볼카운트·주자·아웃 상태를 보간한다."""
    import pytest

    from app.adapters.video.scorebug_reader import synthesize_pixel_readings

    def r(t, inning=5, half="top", away=2, home=1, outs=0, bases=(), b=0, s=0, **kw):
        return {
            "t": t, "inning": inning, "half": half, "away": away, "home": home,
            "outs": outs, "bases": list(bases), "balls": b, "strikes": s, **kw,
        }

    # 1) PO3 @536·645 유형: 0사 1루 0-0 → (2초 이상 0-2 카운트, 1사 1루 3-2) → 1사 1·2루 0-0
    reads = [r(100.0, outs=0, bases=[1], b=0, s=0), r(120.0, outs=1, bases=[1, 2], b=0, s=0)]
    states = (
        [((1,), 0, (0, 0))] * 4
        + [((1,), 0, (0, 2))] * 3      # i=4..6 → count_only → t=104.5
        + [None] * 2
        + [((1,), 1, (3, 2))] * 4      # i=9..12 → bases/outs 변화 → t=110.0
        + [((1, 2), 1, (0, 0))] * 8
    )
    out = synthesize_pixel_readings(reads, states, 100.0)
    interps = [x for x in out if x.get("pixel_interp")]
    assert [(x["t"], x["outs"], x["bases"], x["balls"], x["strikes"]) for x in interps] == [
        (104.5, 0, [1], 0, 2),
        (110.0, 1, [1], 3, 2),
    ]

    # 2) 이닝이나 점수가 달라진 구간은 보간하지 않는다(단조성 미보장)
    scored = [r(100.0, away=2, home=1), r(120.0, away=3, home=1)]
    assert synthesize_pixel_readings(scored, states, 100.0) == scored

    # 3) 아웃 단조성 위반·범위 밖 카운트·bool·half 불일치는 건너뛴다
    bad_states = (
        [((), 2, (1, 1), "top")] * 3      # outs=2 > nxt.outs=1 → 스킵
        + [((), 0, (4, 1), "top")] * 3    # balls=4 범위 밖 → 스킵
        + [((), 0, (1, 2), "bot")] * 3    # half 불일치 → 스킵
        + [((), 0, (True, 1), "top")] * 3  # bool → 스킵
        + [((), 0, (2, 2), "top")] * 3    # 정상 → 채택 (i=12 → t=112.5)
    )
    out_bad = synthesize_pixel_readings([r(100.0, outs=0), r(125.0, outs=1)], bad_states, 100.0)
    assert [(x["t"], x["balls"], x["strikes"]) for x in out_bad if x.get("pixel_interp")] == [
        (112.5, 2, 2)
    ]

    # 4) 점 볼카운트 없는 레이아웃(cnt=None): 새 타석은 0-0, 주자만 이동(도루)은 직전 카운트 유지
    no_cnt_states = (
        [((1,), 0, None)] * 3
        + [((2,), 0, None)] * 3        # i=3..5: 1루→2루 도루(직전 1-2 카운트 유지)
        + [((2,), 1, None)] * 3        # i=6..8: 아웃 증가(새 타석 → 0-0)
        + [((1, 2), 1, None)] * 5
    )
    out_nc = synthesize_pixel_readings(
        [r(100.0, outs=0, bases=[1], b=1, s=2), r(115.0, outs=1, bases=[1, 2], b=0, s=0)],
        no_cnt_states,
        100.0,
    )
    assert [(x["t"], x["outs"], x["bases"], x["balls"], x["strikes"])
            for x in out_nc if x.get("pixel_interp")] == [
        (104.0, 0, [2], 1, 2),
        (107.0, 1, [2], 0, 0),
    ]

    with pytest.raises(ValueError, match="min_len"):
        synthesize_pixel_readings(reads, states, 100.0, min_len=0)


def test_reader_interpolates_pixel_states_even_when_max_reads_reached(tmp_path, monkeypatch):
    """ScorebugReader.read()는 max_reads 소진 뒤에도 로컬 화소로 중간 카운트를 보간한다."""
    import app.adapters.video.scorebug_reader as sr

    reader = sr.ScorebugReader("K", "http://x", "m", max_reads=2, every=8, changes=True,
                               layout=_bar_layout(tmp_path))
    reader.find_in_layout = lambda video, duration, start: (reader.layout.crop, 0.0)
    reader._thumbs = lambda video, corner, start, duration: [b"t"] * 20
    monkeypatch.setattr(sr, "plan_both", lambda thumbs, ref, every, max_reads: [(0, 0), (16, 16)])
    states = [((), 0, (0, 0))] * 4 + [((), 0, (0, 2))] * 4 + [((), 1, (0, 0))] * 12
    reader.pixel_states = lambda video, start, duration, thumbs, ref: states
    asked = []
    reader._frame = lambda video, t, vf: asked.append(t) or b"jpg"
    reader._ask = lambda images, text, max_tokens: {
        "visible": True, "inning": 1, "half": "top", "balls": 0, "strikes": 0, "outs": 0,
        "bases": [], "away": 0, "home": 0}
    px = _token_pixels(monkeypatch, sr, {b"A": ([], 0), b"B": ([], 1)})
    reader._rgb = lambda video, t: px(b"A" if t < 8 else b"B")
    out = reader.read("g.mp4", 20.0)
    # VLM은 2번만 호출(추가 호출 0회)했는데 restamp(9.0) + 중간 0-2 보간(4.5)이 모두 잡힌다
    assert len(asked) == 2
    assert [(r["t"], r["outs"], r["balls"], r["strikes"]) for r in out["scoreboard"]] == [
        (0.0, 0, 0, 0),
        (4.5, 0, 0, 2),
        (9.0, 1, 0, 0),
    ]


def test_synthesize_pixel_readings_p0_and_p1_regressions():
    """적대적 리뷰 P0·P1 회귀 테스트: restamp 역전·cnt=None 출루·단조성·오염 입력·시각 충돌."""
    from app.adapters.video.scorebug_reader import synthesize_pixel_readings
    from app.domain.scorebug import stabilize, transitions
    from app.domain.video_judge import observe

    def r(t, inning=5, half="top", away=2, home=1, outs=0, bases=(), b=0, s=0, **kw):
        return {
            "t": t, "inning": inning, "half": half, "away": away, "home": home,
            "outs": outs, "bases": list(bases), "balls": b, "strikes": s, **kw,
        }

    # P0-1: restamp로 앞당겨진 prev(t=111.0, read_t=115.5, 0-2) 뒤에 과거 0-0/0-1 역전 삽입 금지
    restamped = [
        r(111.0, outs=0, bases=[1], b=0, s=2, read_t=115.5),
        r(125.0, outs=1, bases=[1], b=0, s=0, read_t=125.5),
    ]
    st_p0 = (
        [None] * 10
        + [((1,), 0, (0, 0))] * 2      # i=10..11 (과거)
        + [((1,), 0, (0, 1))] * 2      # i=12..13 (과거)
        + [((1,), 0, (0, 2))] * 4      # i=14..17
        + [((1,), 0, (1, 2))] * 2      # i=18..19 (read_t 이후 새 카운트 → 채택!)
        + [((1,), 1, (0, 0))] * 6
    )
    out_p0 = synthesize_pixel_readings(restamped, st_p0, 100.0)
    assert [(x["t"], x["balls"], x["strikes"]) for x in out_p0 if x.get("pixel_interp")] == [
        (118.5, 1, 2)
    ]

    # P0-2: cnt=None에서 (1,)→(1,2) / ()→(2,) / () 2-2→(1,)→(2,) 새 타석 0-0 유지(2-2 부활 금지)
    st_pa = (
        [((), 0, None)] * 2
        + [((1,), 0, None)] * 2        # 1루 출루 → 0-0
        + [((2,), 0, None)] * 2        # 2루 도루 → 직전 0-0 유지(2-2 부활 금지!)
        + [((1, 2), 0, None)] * 2      # 1·2루 추가 출루 → 0-0
        + [((1, 2), 1, None)] * 4
    )
    out_pa = synthesize_pixel_readings(
        [r(100.0, outs=0, bases=[], b=2, s=2), r(112.0, outs=1, bases=[1, 2], b=0, s=0)],
        st_pa,
        100.0,
    )
    assert [(x["bases"], x["balls"], x["strikes"]) for x in out_pa if x.get("pixel_interp")] == [
        ([1], 0, 0), ([2], 0, 0), ([1, 2], 0, 0),
    ]

    # P1-1 & P1-2: half 변화 1+1초 미병합, 아웃 역행(1→0)·주자+아웃 감소·카운트 역행 차단
    st_mono = (
        [((1, 2), 0, (1, 2), "top")] * 2
        + [((1,), 0, (1, 2), "top")] * 2   # 주자 소실(mass 2→1) → 차단
        + [((1, 2), 0, (0, 1), "top")] * 2  # 카운트 역행(1-2→0-1) → 차단
        + [((1, 2), 1, (0, 0), "top")] * 2  # 정상 1사 1·2루 → 채택 (t=107.0)
        + [((1, 2), 0, (0, 0), "top")] * 2  # 아웃 역행(1→0) → 차단
        + [((1, 2), 1, (2, 1), "top")]      # half 다름 1+1초 → 2초 run 미성립
        + [((1, 2), 1, (2, 1), "bot")]
        + [((1, 2), 2, (0, 0), "top")] * 4
    )
    out_mono = synthesize_pixel_readings(
        [r(100.0, outs=0, bases=[1, 2], b=1, s=2), r(115.0, outs=2, bases=[1, 2], b=0, s=0)],
        st_mono,
        100.0,
    )
    assert [(x["t"], x["outs"], x["bases"]) for x in out_mono if x.get("pixel_interp")] == [
        (107.0, 1, [1, 2])
    ]

    # P1-3 & P1-4: 오염 입력(비정렬/중복/범위밖 bases, outs=3/True) 차단 + 시각 충돌 방지
    st_dirty = (
        [([0, 4], 0, (1, 0))] * 2      # 범위 밖 베이스 → 차단
        + [([True], 0, (1, 0))] * 2    # bool 베이스 → 차단
        + [((), 3, (0, 0))] * 2        # outs=3 → 차단
        + [((), True, (0, 0))] * 2     # bool outs → 차단
        + [([2, 1, 1], 0, (1, 1))] * 2  # 비정렬·중복 → 정규화 [1, 2]
    )
    out_d = synthesize_pixel_readings(
        [r(100.0, outs=0, bases=[2, 1], b=0, s=0), r(115.0, outs=0, bases=[1, 2], b=2, s=2)],
        st_dirty,
        100.0,
    )
    assert [(x["bases"], x["balls"], x["strikes"]) for x in out_d if x.get("pixel_interp")] == [
        ([1, 2], 1, 1)
    ]

    # 반올림 경계(p_t=111.999)에서 연속 두 run이 동일 t_use로 충돌하지 않고 엄격 증가
    st_col = [None] * 10 + [((1,), 0, (0, 0))] * 2 + [((1,), 0, (1, 0))] * 2
    out_col = synthesize_pixel_readings(
        [r(111.999, outs=0, bases=[], b=0, s=0), r(120.0, outs=1, bases=[1], b=0, s=0)],
        st_col,
        100.0,
    )
    ts = [x["t"] for x in out_col]
    assert ts == sorted(set(ts)) and len(ts) == 4

    # 하류 observe() → stabilize(min_repeat=1) → transitions() 호환성 확인
    snap = {"scorebug": {"scoreboard": out_p0, "min_repeat": 1}, "events": [], "speech": []}
    readings, _cues, repeat = observe(snap)
    trs = transitions(stabilize(readings, min_repeat=repeat))
    assert any(tr.before.balls == 1 and tr.before.strikes == 2 for tr in trs)


def test_synthesize_pixel_readings_boundary_count_interp_and_guards():
    """점수 불변 + 이닝 정방향 경계에서만 동일 (half, bases, outs) 단조 카운트 증가를 보간한다."""
    from app.adapters.video.scorebug_reader import synthesize_pixel_readings

    def r(t, inning=1, half="bot", outs=2, bases=(), b=0, s=0, away=0, home=0, read_t=None):
        row = {"t": t, "inning": inning, "half": half, "balls": b, "strikes": s,
               "outs": outs, "bases": list(bases), "away": away, "home": home}
        if read_t is not None:
            row["read_t"] = read_t
        return row

    # 1. 정상 승격: 1회말 2사 1루 0-0 → 2-2 화소 관측 → 2회말 0사 빈루 1-0(점수 불변)
    st_ok = (
        [((1,), 2, (0, 0), "bot")] * 2
        + [((1,), 2, (1, 1), "bot")] * 2
        + [((1,), 2, (2, 2), "bot")] * 2
        + [None] * 6
        + [((), 0, (1, 0), "bot")] * 3
    )
    out = synthesize_pixel_readings(
        [r(100.0, inning=1, half="bot", outs=2, bases=[1], b=0, s=0),
         r(115.0, inning=2, half="bot", outs=0, bases=[], b=1, s=0)],
        st_ok, 100.0,
    )
    added = [(x["t"], x["inning"], x["half"], x["balls"], x["strikes"])
             for x in out if x.get("pixel_interp")]
    assert added == [(102.5, 1, "bot", 1, 1), (104.5, 1, "bot", 2, 2)]

    # 2. 반례: 득점 변화 구간(away/home 불일치)은 적시타 후 동일 주자 모양 가능 → 차단
    out_scored = synthesize_pixel_readings(
        [r(100.0, inning=6, half="bot", outs=2, bases=[1, 2], b=0, s=2, away=2, home=7),
         r(115.0, inning=7, half="top", outs=0, bases=[], b=0, s=0, away=2, home=8)],
        [((1, 2), 2, (1, 2), "bot")] * 4, 100.0,
    )
    assert not any(x.get("pixel_interp") for x in out_scored)

    # 3. 반례: 이닝 역행 VLM 오독(5t → 2t) 차단
    out_back = synthesize_pixel_readings(
        [r(100.0, inning=5, half="top", outs=2, bases=[1], b=1, s=1),
         r(110.0, inning=2, half="top", outs=2, bases=[1], b=2, s=1)],
        [((1,), 2, (2, 1), "top")] * 4, 100.0,
    )
    assert not any(x.get("pixel_interp") for x in out_back)

    # 4. 반례: half=None(3-튜플 포함), 이닝 점프(delta>=2) 공백(>1초), 1초 원시 상태 이탈,
    #    중간 mark, 카운트 리셋, 인접 반 이닝 긴 공백(>12s)이면 즉시 차단
    # (a) half=None 우회 차단 (3-튜플/미확정 half)
    st_no_half = [((), 0, (1, 2))] * 3
    assert not any(x.get("pixel_interp") for x in synthesize_pixel_readings(
        [r(100.0, inning=1, half="top", outs=0, bases=[]),
         r(115.0, inning=1, half="bot", outs=1, bases=[])], st_no_half, 100.0))

    # (b) 이닝 점프(1회말 → 2회말, delta=2)에서 연속 None > 1초(컷 전환)는 차단
    st_jump_gap = [((1,), 2, (0, 0), "bot")] * 2 + [None] * 3 + [((1,), 2, (2, 2), "bot")] * 2
    assert not any(x.get("pixel_interp") for x in synthesize_pixel_readings(
        [r(100.0, inning=1, half="bot", outs=2, bases=[1]),
         r(115.0, inning=2, half="bot", outs=0, bases=[])], st_jump_gap, 100.0))
    # 반대로 인접 반 이닝(1회말 → 2회초, delta=1)은 half가 반대라 3초 공백 뒤에도 안전 보간
    out_adj = synthesize_pixel_readings(
        [r(100.0, inning=1, half="bot", outs=2, bases=[1]),
         r(115.0, inning=2, half="top", outs=0, bases=[])], st_jump_gap, 100.0)
    assert [(x["t"], x["balls"], x["strikes"]) for x in out_adj if x.get("pixel_interp")] == [
        (105.5, 2, 2)
    ]

    # (c) min_len 미만 1초짜리 원시 상태 변화(다른 half·다른 bases/outs) 감지 시 즉시 차단
    st_1s_half = (
        [((1,), 2, (0, 0), "bot")] * 2
        + [((), 0, (0, 0), "top")]  # 1초만 다른 half
        + [((1,), 2, (2, 2), "bot")] * 2
    )
    assert not any(x.get("pixel_interp") for x in synthesize_pixel_readings(
        [r(100.0, inning=1, half="bot", outs=2, bases=[1]),
         r(115.0, inning=2, half="top", outs=0, bases=[])], st_1s_half, 100.0))

    st_1s_bo = (
        [((1,), 2, (0, 0), "bot")] * 2
        + [((1, 2), 2, (0, 0), "bot")]  # 1초만 다른 주자
        + [((1,), 2, (2, 2), "bot")] * 2
    )
    assert not any(x.get("pixel_interp") for x in synthesize_pixel_readings(
        [r(100.0, inning=1, half="bot", outs=2, bases=[1]),
         r(115.0, inning=2, half="top", outs=0, bases=[])], st_1s_bo, 100.0))

    # (d) 중간 mark(삼진 표시) 판독 이후 보간 차단
    st_after_mark = [((1,), 2, (0, 0), "bot")] * 2 + [None] * 2 + [((1,), 2, (2, 2), "bot")] * 2
    marked_seq = [
        r(100.0, inning=1, half="bot", outs=2, bases=[1]),
        {**r(103.0, inning=1, half="bot", outs=2, bases=[1]), "mark": "strikeout"},
        r(115.0, inning=2, half="top", outs=0, bases=[]),
    ]
    assert not any(x.get("pixel_interp") for x in synthesize_pixel_readings(
        marked_seq, st_after_mark, 100.0))

    # (e) 카운트 리셋(restamp 걸침 포함) 차단 및 restamp 이후 유효 카운트 정상 보간
    st_reset = ([((1,), 2, (1, 1), "bot")] * 2 + [((1,), 2, (0, 0), "bot")] * 2
                + [((1,), 2, (2, 2), "bot")] * 2)
    assert not any(x.get("pixel_interp") for x in synthesize_pixel_readings(
        [r(100.0, inning=1, half="bot", outs=2, bases=[1], b=1, s=1),
         r(112.0, inning=2, half="top", outs=0, bases=[])], st_reset, 100.0))
    # restamp로 앞당겨진 read_t(103.5)에 걸친 리셋 run(102.5..104.5 0-0)도 리셋으로 즉시 중단
    st_reset_span = ([((1,), 2, (1, 1), "bot")] * 2 + [((1,), 2, (0, 0), "bot")] * 3
                     + [((1,), 2, (2, 2), "bot")] * 2)
    assert not any(x.get("pixel_interp") for x in synthesize_pixel_readings(
        [r(100.0, inning=1, half="bot", outs=2, bases=[1], b=1, s=1, read_t=103.5),
         r(112.0, inning=2, half="top", outs=0, bases=[])], st_reset_span, 100.0))

    st_restamp_ok = (
        [((1,), 2, (0, 0), "bot")] * 2 + [None] * 14
        + [((1,), 2, (0, 0), "bot")] * 2 + [((1,), 2, (2, 2), "bot")] * 2
    )
    out_rs_ok = synthesize_pixel_readings(
        [r(100.0, inning=1, half="bot", outs=2, bases=[1], b=0, s=0, read_t=116.5),
         r(125.0, inning=2, half="top", outs=0, bases=[])], st_restamp_ok, 100.0)
    assert [(x["t"], x["balls"], x["strikes"]) for x in out_rs_ok if x.get("pixel_interp")] == [
        (118.5, 2, 2)
    ]

    # (f) 인접 반 이닝이라도 BOUNDARY_COUNT_MAX_GAP(>12s) 공백 차단
    st_gap = [None] * 14 + [((1,), 2, (2, 2), "bot")] * 2
    assert not any(x.get("pixel_interp") for x in synthesize_pixel_readings(
        [r(100.0, inning=1, half="bot", outs=2, bases=[1]),
         r(120.0, inning=2, half="top", outs=0, bases=[])], st_gap, 100.0))

    # 5. 반례: away/home 결측(None)·음수 차단
    bad_score = [
        {**r(100.0, inning=1, half="bot", outs=2, bases=[1]), "away": None, "home": None},
        {**r(115.0, inning=2, half="top", outs=0, bases=[]), "away": None, "home": None},
    ]
    assert not any(x.get("pixel_interp") for x in synthesize_pixel_readings(
        bad_score, st_ok, 100.0))


def test_pixel_states_emits_half_when_decoded_and_plan_state_changes_compat(tmp_path, monkeypatch):
    """pixel_states는 decode_half 판독 시 4-튜플을 싣고 plan_state_changes는 3/4-튜플을 호환한다."""
    import io

    import app.adapters.video.scorebug_reader as sr
    from app.adapters.video.scorebug_reader import plan_state_changes

    px = _token_pixels(monkeypatch, sr, {b"A": ([1], 1)})
    stream = px(b"A") * 2

    class FakeProc:
        def __init__(self, *args, **kwargs):
            self.stdout = io.BytesIO(stream)

        def wait(self):
            return 0

    monkeypatch.setattr(sr.subprocess, "Popen", FakeProc)
    monkeypatch.setattr(sr, "decode_half", lambda *a: "top")
    reader = sr.ScorebugReader("K", "http://x", "m", layout=_bar_layout(tmp_path))
    thumbs = [_thumb(50, 120), _thumb(50, 120)]
    assert reader.pixel_states("g.mp4", 0.0, 2.0, thumbs, 0) == [
        ((1,), 1, None, "top"), ((1,), 1, None, "top")
    ]
    # 3-튜플과 4-튜플이 섞여도 plan_state_changes가 동일 (bases, outs, cnt)로 병합하고
    # 1-튜플 비정상 원소는 안전하게 건너뛴다
    mixed = [((1,), 1, None, "top"), ((1,), 1, None), ((1,), 1, None, "top"), ((),)]
    assert plan_state_changes(mixed, []) == [(0, 1)]


def test_layout_pitch_crop_used_only_for_v3(tmp_path):
    """Layout.pitch_crop 검증 및 READ_PROMPT_V3에서만 확장 크롭 사용(v2는 기존 crop 불변)."""
    import json

    from app.adapters.video.scorebug_layout import Layout
    from app.adapters.video.scorebug_reader import READ_PROMPT_V2, READ_PROMPT_V3, ScorebugReader

    base = {
        "name": "test_sb",
        "crop": [0.05, 0.07, 0.16, 0.08],
        "pitch_crop": [0.05, 0.07, 0.16, 0.12],
        "scale": 2.0,
        "prompt_note": "테스트 안내",
        "bases": {"1": [0.2, 0.1], "2": [0.18, 0.09], "3": [0.16, 0.1]},
        "outs": [[0.14, 0.13], [0.15, 0.13]],
    }
    p_ok = tmp_path / "ok.json"
    p_ok.write_text(json.dumps(base), encoding="utf-8")
    lay = Layout.load(p_ok)
    assert lay.crop == (0.05, 0.07, 0.16, 0.08)
    assert lay.pitch_crop == (0.05, 0.07, 0.16, 0.12)

    # 잘못된 길이·0 이하 크기·화면 초과·None 원소·crop 없이 pitch_crop 단독 검증
    for bad in ([0.05, 0.07, 0.16], [0.05, 0.07, 0.0, 0.12], [0.9, 0.07, 0.2, 0.12],
                [0.05, None, 0.16, 0.12]):
        p_bad = tmp_path / "bad.json"
        p_bad.write_text(json.dumps({**base, "pitch_crop": bad}), encoding="utf-8")
        with pytest.raises(ValueError):
            Layout.load(p_bad)
    p_no_crop = tmp_path / "no_crop.json"
    p_no_crop.write_text(json.dumps({k: v for k, v in base.items() if k != "crop"}),
                         encoding="utf-8")
    with pytest.raises(ValueError):
        Layout.load(p_no_crop)

    r_v2 = ScorebugReader(api_key="k", base_url="http://x", model="m", layout=lay,
                          prompt=READ_PROMPT_V2)
    r_v3 = ScorebugReader(api_key="k", base_url="http://x", model="m", layout=lay,
                          prompt=READ_PROMPT_V3)
    r_custom = ScorebugReader(api_key="k", base_url="http://x", model="m", layout=lay,
                              prompt=READ_PROMPT_V3 + " Extra instruction.")
    assert r_v2._read_crop() == lay.crop
    assert r_v3._read_crop() == lay.pitch_crop
    assert r_custom._read_crop() == lay.pitch_crop
    # prompt_note가 덧붙어 self.prompt != READ_PROMPT_V3여도 _wants_pitch_count 유지
    assert r_v3.prompt != READ_PROMPT_V3 and r_v3._read_crop() == lay.pitch_crop

    # pitch_crop이 없으면 v3에서도 기존 crop으로 폴백
    p_no = tmp_path / "no_pitch.json"
    no_pc = {k: v for k, v in base.items() if k != "pitch_crop"}
    p_no.write_text(json.dumps(no_pc), encoding="utf-8")
    lay_no = Layout.load(p_no)
    assert ScorebugReader(
        api_key="k", base_url="http://x", model="m", layout=lay_no, prompt=READ_PROMPT_V3
    )._read_crop() == lay_no.crop

    # find_in_layout과 read_frame이 v2는 crop, v3는 pitch_crop으로 vlm_filter 호출,
    # read()의 _thumbs는 투수 줄 변동 영향을 피하려 고정 본체 crop 유지
    seen_filters: list[str] = []
    seen_thumbs: list[object] = []

    def fake_frame(self, video, t, vf):
        seen_filters.append(vf)
        return b"jpg"

    def fake_ask(self, frames, prompt, max_tokens):
        return {
            "visible": True, "inning": 5, "half": "bot", "balls": 1, "strikes": 2,
            "outs": 1, "bases": [1], "away": 1, "home": 0, "pitch_count": 42,
        }

    def fake_rgb(self, video, t):
        from app.adapters.video.scorebug_reader import RGB_H, RGB_W
        return bytes(RGB_W * RGB_H * 3)

    def fake_thumbs(self, video, corner, start, duration):
        seen_thumbs.append(corner)
        return []

    r_v2._frame = fake_frame.__get__(r_v2, ScorebugReader)
    r_v2._ask = fake_ask.__get__(r_v2, ScorebugReader)
    r_v2._rgb = fake_rgb.__get__(r_v2, ScorebugReader)
    r_v3._frame = fake_frame.__get__(r_v3, ScorebugReader)
    r_v3._ask = fake_ask.__get__(r_v3, ScorebugReader)
    r_v3._rgb = fake_rgb.__get__(r_v3, ScorebugReader)
    r_v3._thumbs = fake_thumbs.__get__(r_v3, ScorebugReader)
    c2, _ = r_v2.find_in_layout(tmp_path / "v.mp4", 60.0)
    c3, _ = r_v3.find_in_layout(tmp_path / "v.mp4", 60.0)
    assert c2 == lay.crop and "ih*0.08" in seen_filters[0]
    assert c3 == lay.pitch_crop and "ih*0.12" in seen_filters[1]
    seen_filters.clear()
    r_v3.read_frame(tmp_path / "v.mp4", 10.0)
    assert seen_filters and "ih*0.12" in seen_filters[0]
    r_v3.read(tmp_path / "v.mp4", 60.0)
    assert seen_thumbs == [lay.crop]

    # vlm_filter: vlm_mask + pitch_crop 조합 정상 상대좌표 + 영역 밖 mask 생략(음수 drawbox 금지)
    from app.adapters.video.scorebug_reader import vlm_filter
    p_mask = tmp_path / "mask.json"
    p_mask.write_text(json.dumps({**base, "vlm_mask": [0.13, 0.08, 0.17, 0.14]}), encoding="utf-8")
    lay_mask = Layout.load(p_mask)
    vf_in = vlm_filter(lay_mask, lay_mask.pitch_crop, 2.0)
    assert "drawbox=x=iw*0.5000:y=ih*0.0833:w=iw*0.2500:h=ih*0.5000" in vf_in
    vf_out = vlm_filter(lay_mask, (0.5, 0.5, 0.2, 0.2), 2.0)
    assert "drawbox=" not in vf_out


def test_builtin_broadcast_layouts_have_valid_pitch_crops():
    """7개 주요 KBO 중계 레이아웃이 crop을 포함하는 유효한 pitch_crop을 정의한다."""
    from pathlib import Path

    from app.adapters.video.scorebug_layout import Layout

    root = Path(__file__).resolve().parents[1] / "data" / "scorebug_layouts"
    required = (
        "sbs_postseason_2025.json",
        "kbs_postseason_box.json",
        "mbc_postseason_box.json",
        "tving_postseason.json",
        "mbc_sports_plus.json",
        "sbs_postseason_box.json",
        "kbo_topleft_box.json",
    )
    for name in required:
        lay = Layout.load(root / name)
        assert lay.pitch_crop is not None, f"{name} pitch_crop 누락"
        px, py, pw, ph = lay.pitch_crop
        cx, cy, cw, ch = lay.crop
        assert 0.0 <= px < 1.0 and 0.0 <= py < 1.0 and pw > 0.0 and ph > 0.0
        assert px + pw <= 1.0001 and py + ph <= 1.0001
        # pitch_crop은 본체 점수판(crop)을 포함하거나(동일/확장) 충분히 겹쳐야 한다
        assert px <= cx + 1e-4 and py <= cy + 1e-4
        assert px + pw >= cx + cw - 1e-4 and py + ph >= cy + ch - 1e-4
        assert (pw * ph) > (cw * ch), f"{name} pitch_crop이 crop보다 확장되지 않음"
