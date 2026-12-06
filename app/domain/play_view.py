"""투구 뒤 화면 — 공이 맞아 나갔나(넓은 경기장) 안 맞았나(선수 클로즈업). 해설 없이 영상으로.

중계는 공이 맞아 나가면 곧바로 넓은 경기장으로 카메라를 돌려 타구와 수비를 따라가고, 안 맞으면
(볼·스트라이크·삼진·볼넷) 타자·투수·포수 클로즈업을 보여 준다. 관절로 잰 사람 키(화면 높이
비율)로 가른다.

실측(2026-11-07, 1080p 하이라이트 한화-삼성 투구 45개, 기준값을 정한 재료): 투구 화면이 끝난 뒤
0.3~3.5초에 사람이 모두 작은(키 0.15 미만) 화면이 공이 맞아 나간 투구는 15~31장, 안 맞은
투구는 0장이었고 안 맞은 투구의 가장 큰 사람 키는 0.69~1.1이었다(10장/초).

실내 구장(고척돔, 처음 본 시험 경기)은 투구 뒤 클로즈업 배경이 어두운 벽·광고라 잔디·흙 색이
없어 관절 분석이 '경기장 화면 아님'으로 건너뛰었다 — 투구 21개 중 11개가 볼 프레임 0장으로
'모름'. 공이 맞아 나가면 카메라가 경기장을 따라가므로, 투구 뒤 3초 넘게 경기장 화면이 한 장도
없으면 안 맞은 것으로 본다. 조정용 3경기 투구 139개 중 이런 투구 6개는 정답이 삼진으로 보이는
아웃 5·볼넷 1이었고 공이 맞은 투구는 없었다.
"""

import math
from collections.abc import Sequence
from typing import Optional

from app.domain.contact import MIN_SCORE, PeopleFrame

AFTER = (0.3, 3.5)  # 투구 화면이 끝난 뒤 볼 구간(초)
WIDE_TALL = 0.15  # 가장 큰 사람 키가 이보다 작으면 넓은 경기장 화면
CLOSE_TALL = 0.35  # 이보다 크면 선수 클로즈업·풀샷 (상반신 관절 기준 0.35~1.1, 투구 화면은 ~0.25)
WIDE_SEC = 0.8  # 넓은 화면이 이만큼(초) 이어지면 공이 맞아 나갔다
EARLY_CLOSE_SEC = 1.8  # 초반 이 구간이 넓은 화면 없이 클로즈업이면 끝자락 소수 넓은 화면은 무시
EARLY_MIN_SEC = 0.4  # 초반 클로즈업으로 인정할 최소 시간(초) — 단발 1프레임 스파이크 차단
EMPTY_NO_PLAY_SEC = 2.0  # 경기장 화면 0장일 때 안 맞음으로 보려면 필요한 최소 관측 길이(초)
# 방송 물리 원리: 타구가 맞으면 0.3~1.2초 안에 넓은 카메라로 컷 전환한다(40경기 551타구 98.7%).
# 정상 와인드업(>=1.0초) 뒤 투구 화면이 3.0~10.0초 유지되면 미판정은 NO_PLAY로 보정한다(와인드업
# 준비가 긴 단일 투구 샷은 총 길이 최대 20초까지 허용하되 hold는 <=10초로 제한해 2구 이상
# 멀티피치 롱 샷을 배제한다 — 40경기 타구 오보정 0건). 4.0초 이상 유지된 뒤 나온 넓은 화면
# (IN_PLAY) 덮어쓰기는 2구 이상 롱 샷 끝 타구를 보호하기 위해 총 길이 <=10초 샷만 허용한다
PITCH_HOLD_MIN_LEAD = 1.0
PITCH_HOLD_MAX_SHOT = 10.0
PITCH_HOLD_UNKNOWN_MAX_SHOT = 20.0
PITCH_HOLD_UNKNOWN_SEC = 3.0
PITCH_HOLD_OVERRIDE_SEC = 4.0
_EPS = 1e-9
MIN_JOINTS = 6
IN_PLAY, NO_PLAY = "in_play", "no_play"
VIEW_UNKNOWN = "view_unknown"  # 투구는 있었는데 화면으로 못 가름 — 앞 공의 화면을 대신 쓰지 않게


def _finite_num(v: object) -> Optional[float]:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    try:
        f = float(v)
    except OverflowError:
        return None
    return f if math.isfinite(f) else None


def resolve_pitch_view(
    view: Optional[str],
    t0: Optional[float],
    t_pitch: Optional[float],
    t1: Optional[float],
) -> Optional[str]:
    """투구 화면 유지 시간(`t1 - t_pitch`) 물리 신호로 `play_view` 결과를 보정한다.

    스냅샷 JSON의 `s["view"]`는 `play_view()` 원시 결과를 보존하고, `pose_cues()`에서 이 함수로
    보정한다(멱등). 타구가 인플레이로 맞으면 중계 카메라는 1초 안팎에 넓은 앵글로 전환한다.
    정상 투구 시점(`t_pitch - t0 >= PITCH_HOLD_MIN_LEAD`) 뒤 정면 투구 카메라가 3~10초 머문
    미판정(`None`/`VIEW_UNKNOWN`)은 총 길이 `<= PITCH_HOLD_UNKNOWN_MAX_SHOT`(20초)까지 공이
    맞지 않은 것(NO_PLAY)으로 본다(긴 와인드업은 허용, `hold > 10초` 멀티피치 롱 샷은 제외).
    4초 이상 머문 뒤 나온 넓은 화면(`IN_PLAY`) 덮어쓰기는 2구 이상 롱 샷 끝 타구를 보호하기
    위해 `<= PITCH_HOLD_MAX_SHOT`(10초) 단일 투구 샷에만 적용한다.
    """
    a, p, b = _finite_num(t0), _finite_num(t_pitch), _finite_num(t1)
    if a is None or p is None or b is None or not (a <= p <= b):
        return view
    shot = b - a
    lead = p - a
    hold = b - p
    if lead + _EPS < PITCH_HOLD_MIN_LEAD:
        return view
    if (view in (None, VIEW_UNKNOWN)
            and shot <= PITCH_HOLD_UNKNOWN_MAX_SHOT + _EPS
            and PITCH_HOLD_UNKNOWN_SEC <= hold + _EPS
            and hold <= PITCH_HOLD_MAX_SHOT + _EPS):
        return NO_PLAY
    if (view == IN_PLAY
            and shot <= PITCH_HOLD_MAX_SHOT + _EPS
            and hold + _EPS >= PITCH_HOLD_OVERRIDE_SEC):
        return NO_PLAY
    return view


def tallest(frame: PeopleFrame) -> Optional[float]:
    """화면에서 가장 큰 사람의 키(관절 범위 세로 / 화면 높이). 사람이 없거나 높이를 모르면 None."""
    if not frame.height:
        return None
    best = None
    for person in frame.people:
        ys = [p[1] for p in person if p[2] >= MIN_SCORE]
        if len(ys) >= MIN_JOINTS:
            tall = (max(ys) - min(ys)) / frame.height
            best = tall if best is None else max(best, tall)
    return best


def play_view(
    frames: Sequence[PeopleFrame],
    t: float,
    fps: float = 10.0,
    until: Optional[float] = None,
) -> Optional[str]:
    """투구 화면이 끝난 시각 `t` 뒤 — IN_PLAY · NO_PLAY · 모름(None).

    경기장이 아닌 화면(관중·그래픽·실내 클로즈업)은 관절 분석이 건너뛰어 프레임이 없다.
    관측 구간이 충분하고 구간 전체가 그랬으며 분석이 구간 뒤까지 이어졌으면 안 맞은 것으로 본다.
    `until`은 다음 투구 화면 시작 시각 — 하이라이트 빠른 컷 편집에서 다음 타석 화면 침범을 막는다.
    """
    if fps <= 0:
        return None
    lo = t + AFTER[0]
    hi = t + AFTER[1]
    if until is not None:
        hi = min(hi, until)
    # 관측 가능 길이가 WIDE_SEC 미만이면 IN_PLAY가 성립할 수 없어 성급히 단정하지 않는다
    if hi <= lo or hi - lo + _EPS < WIDE_SEC:
        return None
    inside = [f for f in frames if lo <= f.t <= hi]
    if not inside:
        if hi - lo + _EPS >= EMPTY_NO_PLAY_SEC and any(f.t > hi for f in frames):
            return NO_PLAY
        return None
    seen = [(f.t - t, m) for f in inside for m in [tallest(f)] if m is not None]
    vals = [m for _, m in seen]
    wide = sum(1 for m in vals if m < WIDE_TALL)
    if wide > 0 and wide >= WIDE_SEC * fps:
        return IN_PLAY
    if vals and wide == 0 and max(vals) >= CLOSE_TALL:
        return NO_PLAY
    # 넓은 화면이 IN_PLAY 미만이고 초반이 넓은 화면 없이 충분한 클로즈업이면 끝자락 전환은 무시
    early = [m for dt, m in seen if dt < EARLY_CLOSE_SEC]
    early_close = sum(1 for m in early if m >= CLOSE_TALL)
    if early and all(m >= WIDE_TALL for m in early) and early_close >= EARLY_MIN_SEC * fps:
        return NO_PLAY
    return None
