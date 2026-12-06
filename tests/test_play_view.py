"""투구 뒤 화면 — 넓은 경기장(공이 맞아 나감)과 선수 클로즈업(안 맞음)을 사람 키로 가른다."""

from app.domain.contact import PeopleFrame
from app.domain.play_view import (
    IN_PLAY,
    NO_PLAY,
    VIEW_UNKNOWN,
    play_view,
    resolve_pitch_view,
    tallest,
)

H = 1080


def person(top: float, bottom: float, score: float = 0.9) -> tuple:
    """머리~발 사이에 관절 17개를 고르게 둔 사람."""
    step = (bottom - top) / 16
    return tuple((500.0, top + k * step, score) for k in range(17))


def frames(t0: float, n: int, tall: float, fps: float = 10.0) -> list[PeopleFrame]:
    return [PeopleFrame(t0 + k / fps, (person(100, 100 + tall * H),), height=H) for k in range(n)]


def test_tallest_uses_scored_joints_and_screen_height():
    f = PeopleFrame(0.0, (person(100, 316), person(0, 54, score=0.1)), height=H)
    assert abs(tallest(f) - 0.2) < 1e-6
    assert tallest(PeopleFrame(0.0, (), height=H)) is None
    assert tallest(PeopleFrame(0.0, (person(0, 500),), height=0)) is None


def test_wide_field_after_the_pitch_means_the_ball_was_put_in_play():
    assert play_view(frames(10.5, 25, tall=0.08), 10.0) == IN_PLAY


def test_close_up_after_the_pitch_means_it_was_not():
    assert play_view(frames(10.5, 8, tall=0.9), 10.0) == NO_PLAY
    # 상반신·풀샷 클로즈업(관절 키 0.35~0.59)도 넓은 화면이 없으면 안 맞음
    assert play_view(frames(10.5, 20, tall=0.4), 10.0) == NO_PLAY


def test_unclear_or_missing_views_say_nothing():
    assert play_view([], 10.0) is None  # 경기장이 아닌 화면 — 관절이 건너뜀
    assert play_view(frames(10.5, 5, tall=0.08), 10.0) is None  # 넓은 화면 0.5초뿐
    assert play_view(frames(10.5, 20, tall=0.25), 10.0) is None  # 투구 화면 수준 중간 크기
    assert play_view(frames(10.5, 20, tall=0.349), 10.0) is None  # CLOSE_TALL(0.35) 바로 아래
    assert play_view(frames(10.5, 20, tall=0.35), 10.0) == NO_PLAY  # CLOSE_TALL 정확 경계
    assert play_view(frames(10.5, 20, tall=0.08), 10.0, fps=0.0) is None  # 비정상 fps 방어
    assert play_view(frames(10.5, 20, tall=0.08), 10.0, fps=-10.0) is None  # 음수 fps 방어
    # inside는 비지 않았으나 유효 사람 관절이 없는 프레임만 있으면 모름(None)
    empty_people = [PeopleFrame(10.5 + k * 0.1, (), height=H) for k in range(10)]
    assert play_view(empty_people, 10.0) is None
    # 투구 뒤 3.5초 밖의 넓은 화면은 세지 않는다 — 그 사이가 경기장 밖 화면이면 안 맞은 것
    assert play_view(frames(20.0, 20, tall=0.08), 10.0) == NO_PLAY


def test_pitch_followed_only_by_off_field_frames_is_no_play():
    """투구 뒤 경기장 화면이 한 장도 없다(실내 클로즈업 건너뜀) — 안 맞았다. 영상 끝은 모른다."""
    later = [PeopleFrame(5.0, (), height=1080)]  # 분석이 구간 뒤까지 이어졌다
    assert play_view(later, 0.0) == NO_PLAY
    assert play_view([], 0.0) is None  # 영상·조각이 끝났다


def test_until_prevents_next_pitch_cut_from_polluting_view():
    """하이라이트 빠른 컷 편집: 다음 투구 시작(until) 이후의 넓은 화면은 앞 투구로 치지 않는다."""
    seq = frames(10.4, 10, tall=0.45) + frames(12.2, 15, tall=0.08)
    # until이 없으면 뒤쪽 15장 넓은 화면 때문에 IN_PLAY로 오탐된다
    assert play_view(seq, 10.0) == IN_PLAY
    # 다음 투구가 12.0초에 시작하면 앞쪽 클로즈업만 봐서 NO_PLAY
    assert play_view(seq, 10.0, until=12.0) == NO_PLAY
    # 다음 투구가 바로 붙거나(0초 구간) WIDE_SEC 미만으로 짧으면 클로즈업이 있어도 보류(None)
    assert play_view(frames(10.3, 1, tall=0.7), 10.0, until=10.3) is None
    assert play_view(frames(10.3, 5, tall=0.7), 10.0, until=10.8) is None
    assert play_view(frames(15.0, 5, tall=0.08), 10.0, until=10.2) is None
    # 경기장 화면이 0장이더라도 until로 짧게 잘려 관측 가능 길이가 2초 미만이면 NO_PLAY로 단정 안 함
    assert play_view(frames(15.0, 5, tall=0.08), 10.0, until=11.5) is None
    # 2초 이상 경기장 화면이 비었고 뒤로 분석이 이어졌으면 NO_PLAY (부동소수점 정확 경계 포함)
    assert play_view(frames(15.0, 5, tall=0.08), 10.0, until=12.5) == NO_PLAY
    assert play_view(frames(5.0, 5, tall=0.08), 1.1, until=3.4) == NO_PLAY


def test_early_closeup_ignores_trailing_few_wide_frames_but_preserves_in_play():
    """초반 클로즈업 뒤 끝자락 넓은 화면이 0.8초 미만이면 NO_PLAY, 이상이면 IN_PLAY."""
    # 초반 0.3~1.8초 클로즈업 + 끝자락 2.8~3.2초 넓은 화면 5장 → NO_PLAY
    seq_tail = frames(10.4, 15, tall=0.65) + frames(12.8, 5, tall=0.08)
    assert play_view(seq_tail, 10.0) == NO_PLAY
    # 초반 단발 스파이크 1장 + 후반 넓은 화면 7장은 NO_PLAY로 덮지 않고 보류(None)
    seq_spike = frames(10.35, 1, tall=0.36) + frames(11.9, 7, tall=0.08)
    assert play_view(seq_spike, 10.0) is None
    # 홈런 빠던처럼 초반 클로즈업 뒤 1.0초(10장) 이상 넓은 화면이 이어지면 IN_PLAY 유지
    seq_hr = frames(10.4, 12, tall=0.65) + frames(12.0, 12, tall=0.08)
    assert play_view(seq_hr, 10.0) == IN_PLAY
    # 반대로 초반에 넓은 화면 5장이 나왔다가 후반에 클로즈업이면(짧은 타구) NO_PLAY로 덮지 않는다
    seq_early_wide = frames(10.4, 5, tall=0.08) + frames(11.5, 15, tall=0.50)
    assert play_view(seq_early_wide, 10.0) is None


def test_views_after_passes_untils_handles_duplicates_and_window_boundary(monkeypatch, tmp_path):
    """views_after는 untils 전달·중복 시각 분리·창 경계 이어붙이기·길이 불일치 거절을 보장한다."""
    import argparse
    import sys
    from pathlib import Path

    import pytest

    scripts_dir = str(Path(__file__).resolve().parents[1] / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import contact_check

    # 창 0([0, 60]): t=10.0(클로즈업+넓은화면)과 창 경계 t=59.2(앞 0.5초 풀샷만)
    # 창 1([60, 120]): t=60.0~62.0(넓은 경기장 화면 20장 — 창 경계 투구의 실제 인플레이 타구!)
    win0 = (
        frames(10.4, 10, tall=0.45)
        + frames(12.2, 15, tall=0.08)
        + frames(59.5, 5, tall=0.45)
    )
    win1 = frames(60.0, 20, tall=0.08) + frames(80.0, 5, tall=0.08)
    calls: list[tuple[float, float]] = []

    def fake_load(_video, _args, s, e):
        calls.append((s, e))
        return (win0, H) if s < 60.0 else (win1, H)

    monkeypatch.setattr(contact_check, "load_frames", fake_load)
    args = argparse.Namespace(fps=10.0, mode="balanced")

    # 같은 t1=10.0이라도 until 유무에 따라 독립 결과를 유지, 창 경계 59.2는 다음 창을 읽어 IN_PLAY
    got = contact_check.views_after(
        tmp_path / "g.mp4", args, [10.0, 10.0, 59.2, 65.0], 0.0, 120.0, window=60.0,
        untils=[12.0, None, None, None],
    )
    assert got == [NO_PLAY, IN_PLAY, IN_PLAY, NO_PLAY]
    # 다음 창을 미리 읽은 캐시를 재사용해 창 1을 중복 로드하지 않아야 한다
    assert calls == [(0.0, 60.0), (60.0, 120.0)]

    # 기본 호출(untils=None)과 빈 times
    assert contact_check.views_after(tmp_path / "g.mp4", args, [], 0.0, 60.0) == []
    assert contact_check.views_after(
        tmp_path / "g.mp4", args, [10.0], 0.0, 60.0, window=60.0
    ) == [IN_PLAY]

    with pytest.raises(ValueError, match="untils"):
        contact_check.views_after(tmp_path / "g.mp4", args, [10.0, 20.0], 0.0, 60.0, untils=[15.0])


def test_resolve_pitch_view_uses_camera_hold_duration_physics():
    """단일 투구 샷에서 정상 와인드업 뒤 정면 카메라 유지 시간으로 NO_PLAY를 보정한다."""
    # 1. 미판정(None/VIEW_UNKNOWN): hold >= 3.0s → NO_PLAY, 2.99s는 유지
    assert resolve_pitch_view(None, 10.0, 11.5, 14.5) == NO_PLAY
    assert resolve_pitch_view(VIEW_UNKNOWN, 10.0, 11.5, 14.5) == NO_PLAY
    assert resolve_pitch_view(None, 10.0, 11.5, 14.49) is None
    assert resolve_pitch_view(VIEW_UNKNOWN, 10.0, 11.5, 14.49) == VIEW_UNKNOWN

    # 2. IN_PLAY 보정: hold >= 4.0s → NO_PLAY (다음 타석 넓은 화면 차단), 3.99s는 IN_PLAY 유지
    assert resolve_pitch_view(IN_PLAY, 512.41, 517.92, 522.22) == NO_PLAY
    assert resolve_pitch_view(IN_PLAY, 107.09, 108.31, 113.10) == NO_PLAY
    assert resolve_pitch_view(IN_PLAY, 10.0, 12.0, 16.0) == NO_PLAY
    assert resolve_pitch_view(IN_PLAY, 10.0, 12.0, 15.99) == IN_PLAY

    # 3. 반례 가드: 와인드업 < 1.0s(초반 가짜 스윙) · 멀티피치 · 결측/비정상 시각
    assert resolve_pitch_view(IN_PLAY, 542.28, 542.52, 546.53) == IN_PLAY
    assert resolve_pitch_view(None, 10.0, 10.5, 14.0) is None
    # IN_PLAY 덮어쓰기는 >10s 롱 샷 차단(2구 이상 끝 타구 보호), 미판정은 긴 와인드업(<=20s) +
    # 단일 투구 hold(3~10s)만 허용(hold > 10s 멀티피치 롱 샷 차단)
    assert resolve_pitch_view(IN_PLAY, 10.0, 12.0, 20.5) == IN_PLAY
    assert resolve_pitch_view(None, 159.9, 168.3, 171.4) == NO_PLAY
    assert resolve_pitch_view(VIEW_UNKNOWN, 10.0, 18.0, 22.7) == NO_PLAY
    assert resolve_pitch_view(None, 10.0, 20.0, 30.0) == NO_PLAY  # shot=20s, hold=10s 경계
    assert resolve_pitch_view(None, 10.0, 12.0, 30.0) is None  # hold=18s > 10s 멀티피치 차단
    assert resolve_pitch_view(None, 10.0, 20.0, 30.1) is None  # shot=20.1s > 20s 차단
    assert resolve_pitch_view(IN_PLAY, None, 12.0, 17.0) == IN_PLAY
    assert resolve_pitch_view(None, float("nan"), 12.0, 17.0) is None
    assert resolve_pitch_view(None, float("inf"), 12.0, 17.0) is None
    assert resolve_pitch_view(None, float("-inf"), 12.0, 17.0) is None
    assert resolve_pitch_view(None, 10**400, 12.0, 17.0) is None
    assert resolve_pitch_view(IN_PLAY, True, 12.0, 17.0) == IN_PLAY  # type: ignore[arg-type]
    assert resolve_pitch_view(IN_PLAY, 15.0, 12.0, 17.0) == IN_PLAY  # 역전 시각
    assert resolve_pitch_view("unexpected", 10.0, 11.5, 14.5) == "unexpected"
    assert resolve_pitch_view(NO_PLAY, 10.0, 11.5, 12.0) == NO_PLAY
    # 부동소수점 정확 경계(lead=1.0, hold=3.0, shot=10.0)
    assert resolve_pitch_view(None, 10.1, 11.1, 14.1) == NO_PLAY
    assert resolve_pitch_view(IN_PLAY, 10.1, 11.1, 20.1) == NO_PLAY
