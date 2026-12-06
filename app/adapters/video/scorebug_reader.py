"""점수판 전용 판독 — 모서리 한 곳을 잘라 키워, 바뀐 순간만 VLM에 한 장씩 읽힌다.

실측(2026-10-26 하이라이트 클립): 영상 통째로 주면 점수판을 클립당 0~4번만, 그것도 자주 틀리게
읽었다. 같은 프레임도 점수판 부분만 잘라 3배로 키워 이미지 한 장으로 주면 이닝·카운트·주자를
정확히 읽었다. 여러 장을 한 요청에 묶으면 다시 틀려서 한 장씩 보낸다.

비용을 줄이려고 '언제 읽을지'는 로컬에서 정한다(ffmpeg 썸네일 비교, API 없음).
1. 모서리 고르기: 네 모서리 이미지를 한 번에 보여 주고 점수판이 있는 곳을 묻는다 (요청 1번)
2. 그 모서리를 1초마다 작은 흑백 썸네일로 뽑아, 기준 프레임과 같은 화소(=점수판 그래픽)를 찾는다
3. 점수판이 보이는 구간을 바뀐 지점마다 나눠, 구간마다 한 장만 읽는다 (요청 = 상태 변화 수)
"""

import base64
import math
import subprocess
import tempfile
import threading
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Optional, Union

from app.adapters.video.base import VideoAnalyzerError, _json_payload
from app.adapters.video.http import completion_text, post_json
from app.adapters.video.scorebug_layout import (
    Layout,
    board_shown,
    decode,
    decode_count,
    decode_half,
    decode_mark,
    rgb_sampler,
)
from app.domain.scorebug import parse_pitch_count


class FrameReadError(VideoAnalyzerError):
    """영상 특정 시각 프레임 추출 실패(짧은 꼬리 조각 EOF 등 — VLM API 오류와 구분)."""

# 모서리 후보 (x, y, w, h — 화면 비율)
CORNERS = {
    "top_left": (0.0, 0.0, 0.45, 0.32),
    "top_right": (0.55, 0.0, 0.45, 0.32),
    "bottom_left": (0.0, 0.68, 0.45, 0.32),
    "bottom_right": (0.55, 0.68, 0.45, 0.32),
}
# 스냅샷 캐시 키 — 판독 방식·지시문을 바꾸면 올린다.
# v2: 덩어리 판독 시각을 화소가 같아진 뒤로(_settled). v3: 기준 화면을 열두 곳 더 찾음(REF_MORE),
# 위치 파일 half_pair. v4: 화소 상태가 새로 이어진 구간에 판독이 없으면 한 장 더(plan_state_changes)
VERSION = "scorebug-crop-v5"
THUMB_W, THUMB_H = 96, 48
MARK_SCAN_FPS = 2.0  # 삼진 표시 훑기 — 표시가 2~3초 떠 있어 초당 2장이면 4장 이상 걸린다
MARK_GAP = 3.0  # 이보다 떨어진 표시는 다른 삼진
RGB_W, RGB_H = 1280, 720  # 주자·아웃 화소 읽기용 프레임 크기 (scorebug_layout)
PIXEL_TOL = 30  # 같은 화소로 볼 밝기 차
MASK_MIN = 0.3  # 기준과 같은 값으로 이 비율 이상 나온 화소 = 점수판 그래픽
# 위치 파일 영역: 점수판이 보이는 때(기준 화면)를 찾아볼 곳 — 구간 비율
REF_TRIES = (0.05, 0.2, 0.35, 0.5, 0.65, 0.8)
# 위 여섯이 모두 점수판 없는 장면이면(PO 3차전 하이라이트 — 판독 0장) 사이를 더 본다.
# 앞 여섯은 그대로라
# 예전에 찾은 기준 화면은 바뀌지 않는다
REF_MORE = (0.1, 0.15, 0.25, 0.3, 0.4, 0.45, 0.55, 0.6, 0.7, 0.75, 0.85, 0.9)
PICK_TRIES = (0.3, 0.6, 0.45, 0.75)  # 모서리 고르기를 해 볼 곳(1초 다음) — 구간 비율
MAYBE_VISIBLE = 0.55  # 기준 화면과 이만큼 닮으면 점수판이 보일 수 있다 (배경이 바뀌어도)
SHOT_CHANGE = 0.05  # 이웃 프레임이 이만큼 달라지면 다른 장면(또는 점수판 변화)

PICK_PROMPT = (
    "These 4 images are the top-left, top-right, bottom-left and bottom-right corners of one "
    "baseball broadcast frame (images 1-4). Which image contains the score bug (team scores, "
    'inning, ball-strike count, outs)? Answer JSON only: {"image": 1-4, or 0 if none}.'
)
READ_PROMPT = (
    "This is an enlarged corner of a baseball TV broadcast. If a score bug is visible "
    "(team scores, inning, ball-strike count, outs, base runners), read it. Answer JSON only: "
    '{"visible": true|false, "inning": int, "half": "top"|"bot", "balls": int, "strikes": int, '
    '"outs": int, "bases": [occupied bases among 1,2,3], "away": int, "home": int}. '
    "Korean broadcasts: ▲ or 초 = top, ▼ or 말 = bottom; the count is balls-strikes (e.g. 3-1); "
    "outs are filled dots; occupied bases are highlighted squares in the diamond. MLB: TOP/BOT or "
    "arrows, '1 OUT', count like 2-2. The away team is listed first. "
    'If no score bug: {"visible": false}.'
)
READ_PROMPT_V2 = (
    "This is an enlarged corner of a baseball TV broadcast. If a score bug is visible "
    "(team scores, inning, ball-strike count, outs, base runners), read it. Answer JSON only: "
    '{"visible": true|false, "inning": int, "half": "top"|"bot", "balls": int, "strikes": int, '
    '"outs": int, "bases": [occupied bases among 1,2,3], "away": int, "home": int}. '
    "How to read it: "
    "INNING is the number next to the ▲/▼ arrow (▲ or 초 = top, ▼ or 말 = bottom). Ignore other "
    "numbers such as batting order ('5. Name'), pitch counts and averages. "
    "COUNT is balls-strikes, e.g. 1-2 means 1 ball and 2 strikes. "
    "OUTS: Korean broadcasts show two small out dots near the count. Count only the FILLED "
    "(solid colored) dots: both filled = 2 outs, one = 1, none (hollow or pale) = 0. "
    "BASES: three small diamonds placed like the infield. The TOP diamond is 2nd base, the RIGHT "
    "diamond is 1st base, the LEFT diamond is 3rd base. A solid colored diamond = runner on that "
    "base; a white, hollow or dashed diamond = empty. Decide each diamond by its position. "
    "The away team is listed first. MLB: TOP/BOT or arrows, '1 OUT'. "
    'If no score bug: {"visible": false}.'
)
READ_PROMPT_V3 = (
    "This is an enlarged corner of a baseball TV broadcast. If a score bug is visible "
    "(team scores, inning, ball-strike count, outs, base runners), read it. Answer JSON only: "
    '{"visible": true|false, "inning": int, "half": "top"|"bot", "balls": int, "strikes": int, '
    '"outs": int, "bases": [occupied bases among 1,2,3], "away": int, "home": int, '
    '"pitch_count": int|null}. '
    "How to read it: "
    "INNING is the number next to the ▲/▼ arrow (▲ or 초 = top, ▼ or 말 = bottom). Ignore other "
    "numbers such as batting order ('5. Name') and batting averages when reading inning. "
    "PITCH_COUNT: if the current pitcher's pitch count is shown on the score bug (e.g. 'P 42', "
    "'투구수 42', or a small pitch count number next to the pitcher's name), report it as an "
    "integer (0-200); otherwise null. Never confuse pitch_count with inning, score, or speed. "
    "COUNT is balls-strikes, e.g. 1-2 means 1 ball and 2 strikes. "
    "OUTS: Korean broadcasts show two small out dots near the count. Count only the FILLED "
    "(solid colored) dots: both filled = 2 outs, one = 1, none (hollow or pale) = 0. "
    "BASES: three small diamonds placed like the infield. The TOP diamond is 2nd base, the RIGHT "
    "diamond is 1st base, the LEFT diamond is 3rd base. A solid colored diamond = runner on that "
    "base; a white, hollow or dashed diamond = empty. Decide each diamond by its position. "
    "The away team is listed first. MLB: TOP/BOT or arrows, '1 OUT'. "
    'If no score bug: {"visible": false}.'
)


# ── 순수 함수 (테스트 대상) ───────────────────────────────────────────────
Region = tuple[float, float, float, float]


def region_of(corner: Union[str, Region]) -> Region:
    """모서리 이름 또는 위치 파일의 crop(x, y, w, h 비율)."""
    return CORNERS[corner] if isinstance(corner, str) else corner


def crop_filter(corner: Union[str, Region], scale: float = 3.0) -> str:
    x, y, w, h = region_of(corner)
    return f"crop=iw*{w}:ih*{h}:iw*{x}:ih*{y},scale=iw*{scale}:-2:flags=lanczos"


def vlm_filter(layout: Optional[Layout], corner: Union[str, Region], scale: float) -> str:
    """VLM에 보낼 그림 — crop_filter에 위치 파일의 vlm_mask 칸(화소로 읽는 점)을 바탕색으로
    칠한다."""
    vf = crop_filter(corner, scale)
    if layout is None or layout.vlm_mask is None:
        return vf
    x, y, w, h = region_of(corner)
    x0, y0, x1, y1 = layout.vlm_mask
    rx0 = max(0.0, min(1.0, (x0 - x) / w))
    ry0 = max(0.0, min(1.0, (y0 - y) / h))
    rx1 = max(0.0, min(1.0, (x1 - x) / w))
    ry1 = max(0.0, min(1.0, (y1 - y) / h))
    rw, rh = rx1 - rx0, ry1 - ry0
    if rw <= 0.0 or rh <= 0.0:
        return vf
    color = "0x" + "".join(f"{round(c * 255):02X}" for c in layout.vlm_mask_rgb)
    return (f"{vf},drawbox=x=iw*{rx0:.4f}:y=ih*{ry0:.4f}:w=iw*{rw:.4f}:h=ih*{rh:.4f}"
            f":color={color}:t=fill")


def graphic_mask(thumbs: Sequence[bytes], ref: int) -> list[int]:
    """기준 프레임과 같은 밝기로 자주 나오는 화소 — 움직이는 화면 위에 고정된 그래픽."""
    base = thumbs[ref]
    n = len(thumbs)
    mask = []
    for i, v in enumerate(base):
        same = sum(1 for t in thumbs if abs(t[i] - v) <= PIXEL_TOL)
        if same / n >= MASK_MIN and same >= 2:
            mask.append(i)
    return mask


def _match(a: bytes, b: bytes, mask: Sequence[int]) -> float:
    if not mask:
        return 0.0
    return sum(1 for i in mask if abs(a[i] - b[i]) <= PIXEL_TOL) / len(mask)


STATE_MIN_SEC = 2  # 화소 상태가 이만큼(초) 이어져야 새 상태로 본다 — 전환 중 한 프레임은 버린다


def visible_seconds(thumbs: Sequence[bytes], ref: int) -> list[bool]:
    """썸네일마다 점수판이 보일 법한가(기준 화면과 MAYBE_VISIBLE 이상 닮음)."""
    mask = graphic_mask(thumbs, ref)
    return [bool(mask) and _match(t, thumbs[ref], mask) >= MAYBE_VISIBLE for t in thumbs]


def plan_state_changes(states: Sequence[Optional[tuple]],
                       reads: Sequence[tuple[float, tuple[int, ...], int]],
                       min_len: int = STATE_MIN_SEC,
                       limit: Optional[int] = None) -> list[tuple[int, int]]:
    """화소 상태(주자·아웃·점 볼카운트)가 새로 이어진 구간에 계획된 판독이 없으면
    (구간 첫 초, 다음 초).

    8초마다 + 그림이 바뀔 때 읽어도 몇 초만 비친 상태를 놓쳤다 — 안타 뒤 '무사 1루'(3초), 삼진 뒤
    '1사 1루'(13초 중 판독 없음)를 못 읽어 두 플레이가 한 전이로 합쳐졌다(PO 3차전 4칸, 한국시리즈
    5차전 1칸, 2026-11-11). `states[i]`는 i초의 화소 상태, 점수판이 안 보이면 None. 앞서 이어진
    상태와 같으면(가렸다 다시 보임) 다시 읽지 않는다. `reads`는 이미 얻은 판독(구간 시작 기준 초,
    주자, 아웃) — 계획에 있었어도 VLM이 '안 보임'이라 한 판독은 빠지므로 읽어 낸 것만, 그리고 그
    구간과 주자·아웃이 같은 판독만 센다(바로 앞 옛 상태 판독이 1초 여유 안에 있었다 — KS5).
    `limit`(남은 판독 예산)를 넘으면 주자·아웃이 앞 구간과 달라진 구간부터 남긴다 — 시간순으로
    자르면 볼카운트만 바뀐 앞쪽 구간이 예산을 쓰고 뒤쪽 플레이를 못 읽는다(독립 리뷰).
    읽을 초는 구간 첫 초 + 1 — i초 썸네일·화소는 영상 i+0.5초 프레임이라(판독·_settled와 같은 약속)
    둘째 초도 확인된 구간 안이다(PO 3차전 추가 판독 14장 모두 읽는 프레임이 구간 상태와 같았다).
    한 장만 읽으므로 같은 상태가 두 번 읽혀야 믿는 설정(min_repeat 2)에서는 걸러진다 — 하이라이트
    방식(every + changes)은 min_repeat 1로 돌린다.
    """
    found: list[tuple[int, bool]] = []  # (구간 첫 초, 주자·아웃이 앞 구간과 달라졌나)
    prev: Optional[tuple] = None
    i, n = 0, len(states)
    while i < n:
        s = states[i]
        if s is None or len(s) < 2:
            i += 1
            continue
        s_key = s[:3]
        j = i
        while (j + 1 < n and states[j + 1] is not None
               and len(states[j + 1]) >= 2 and states[j + 1][:3] == s_key):
            j += 1
        if j - i + 1 >= min_len:
            seen = any(i - 1 <= t <= j + 1 and (tuple(b), o) == (s_key[0], s_key[1])
                       for t, b, o in reads)
            if s_key != prev and not seen:
                found.append((i, prev is None or (s_key[0], s_key[1]) != (prev[0], prev[1])))
            prev = s_key
        i = j + 1
    if limit is not None and len(found) > limit:
        major = [f for f in found if f[1]][: max(0, limit)]
        minor = [f for f in found if not f[1]][: max(0, limit - len(major))]
        found = sorted(major + minor)
    return [(i, i + 1) for i, _major in found]


RESTAMP_MIN_SEC = 2.0  # 판독 시각을 이만큼 이상 앞당길 때만 옮긴다(1초는 화소 판독 간격 안)
# 점수판이 가려진(화소 상태 None) 구간을 이 초까지 건너 따라간다 — 삼진 뒤 다시보기로 띠가 18초
# 사라졌다가 같은 주자·아웃으로 돌아왔다(와일드카드 1차전 3K: 419초 2아웃 → 438초 첫 판독)
RESTAMP_GAP_SEC = 30
# 앞당긴 시각은 그 상태가 처음 보인 초의 '끝'(i + 1초)으로 찍는다. 1초마다 뽑은 i번째 프레임은 그
# 초의 앞이 아니라 중간 넘어서다(와일드카드 1차전: i=419 프레임에 뜬 '3K'가 419.0초 화면엔 없고
# 420.0초에 있다). 시작(i초)으로 찍으면 점수판이 투구 화면 끝 1초 안에 바뀐 판독이 그 화면 앞 칸으로
# 갔다(3K 419.0·화면 끝 419.9, 1K 705.0·705.7, 한국시리즈 4차전 898.0·898.9)
RESTAMP_SEEN_SEC = 1.0


def restamp_to_states(readings: Sequence[dict[str, Any]], states: Sequence[Optional[tuple]],
                      start: float) -> list[tuple[float, float]]:
    """판독마다, 주자·아웃이 바로 앞 판독과 달라진 판독이면 그 화소 상태가 이어 보이기 시작한 초로
    시각을 앞당긴다(제자리에서 고친다). 옮긴 (옛 시각, 새 시각) 목록을 돌려준다.

    8초마다 읽는 판독(plan_periodic)은 읽은 초에 찍힌다 — 상태가 몇 초 전에 바뀌었어도.
    준플레이오프 3차전: 김도영의 아웃이 4초 늦게(다음 타자 투구 뒤에) 찍혀 그 타자의 안타 칸에
    '아웃'이 갔고, 볼넷·안타가 한 칸씩 밀렸다(2026-11-16). 화소 상태(1초마다, `pixel_states`)를
    거꾸로 따라가 같은 주자·아웃이 보인 첫 초로 옮긴다 — 다른 상태면 멈추고, 점수판이 가려진(None)
    구간은 RESTAMP_GAP_SEC까지 건너되 그 앞도 같은 주자·아웃이고 앞 판독 뒤일 때만 넘어간다.
    바로 앞 판독보다 앞으로는 옮기지 않는다. 볼카운트·점수는 화소에 없어 그 판독의 값 그대로 둔다
    (주자·아웃이 같은 동안엔 카운트만 바뀐 판독은 옮기지 않는다).
    """
    moved: list[tuple[float, float]] = []
    prev: Optional[dict[str, Any]] = None
    for r in sorted(readings, key=lambda r: r["t"]):
        if r.get("mark"):  # 삼진 표시가 덮은 판독 — 주자·아웃 화소가 엉터리다
            continue
        key = (tuple(r["bases"]), r["outs"])
        if prev is not None and (tuple(prev["bases"]), prev["outs"]) != key:
            i = int(r["t"] - start)
            if 0 <= i < len(states) and states[i] is not None and states[i][:2] == key:
                while True:
                    while i - 1 >= 0 and states[i - 1] is not None and states[i - 1][:2] == key:
                        i -= 1
                    j = i - 1
                    while j >= 0 and states[j] is None and i - j <= RESTAMP_GAP_SEC:
                        j -= 1
                    if (j < i - 1 and j >= 0 and states[j] is not None and states[j][:2] == key
                            and start + j > prev["t"]):
                        i = j
                        continue
                    break
                new = round(start + i + RESTAMP_SEEN_SEC, 2)
                # 1초 차이는 화소를 1초마다 읽는 간격 안이다 — 늦게 찍힌 판독만
                # (RESTAMP_MIN_SEC 이상) 옮긴다. 1초를 당기면 투구 화면 끝 앞으로 넘어가 판정이
                # 앞 칸에 붙었다(PO 4차전)
                if prev["t"] < new <= r["t"] - RESTAMP_MIN_SEC:
                    moved.append((r["t"], new))
                    r["t"] = new
        prev = r
    return moved


COUNT_INTERP_OFFSET = 0.5  # 볼카운트 전용 변화(다음 공 before)는 1fps 프레임 중심 시각
INTERP_MIN_GAP = 2.0  # 인접 VLM 판독 간격이 이 이상일 때만 중간 로컬 화소 보간
# 점수 불변 인접 반 이닝 경계(n_ord - p_ord == 1)에서 허용 최대 화소 공백(초)
BOUNDARY_COUNT_MAX_GAP = 12.0
# 동일 half 이닝 점프(n_ord - p_ord >= 2)에서는 점수판이 끊기지 않은 연속 관측만 허용(최대 None 초)
BOUNDARY_JUMP_MAX_NONE = 1


def _half_index(r: dict[str, Any]) -> Optional[int]:
    """이닝·초/말을 연속 반 이닝 순번(0=1회초, 1=1회말, ...)으로 변환한다. 비정상이면 None."""
    inn, half = r.get("inning"), r.get("half")
    if isinstance(inn, bool) or not isinstance(inn, int) or inn < 1 or half not in ("top", "bot"):
        return None
    return (inn - 1) * 2 + (0 if half == "top" else 1)


def _int_in(val: Any, lo: int, hi: int) -> Optional[int]:
    if isinstance(val, bool) or not isinstance(val, int) or not (lo <= val <= hi):
        return None
    return val


def _nonneg_int(val: Any) -> Optional[int]:
    if isinstance(val, bool) or not isinstance(val, int) or val < 0:
        return None
    return val


def _boundary_gap_broken(
    states: Sequence[Optional[tuple]],
    lo_idx: int,
    hi_idx: int,
    prev_half: str,
    prev_bo: tuple[tuple[int, ...], int],
    jumped: bool,
) -> bool:
    """이닝 경계 스캔 구간 [lo_idx, hi_idx) 원시 화소에서 경계 이탈·컷 전환이 있었는지 확인한다.

    `min_len` 미만 1초짜리 다른 half·(bases, outs) 상태나, 동일 half 이닝 점프(`jumped`)에서의
    점수판 소실(연속 None > BOUNDARY_JUMP_MAX_NONE)을 감지해 다음 이닝 카운트 오부착을 차단한다.
    """
    none_run = 0
    for idx in range(max(0, lo_idx), min(len(states), hi_idx)):
        raw = states[idx]
        if raw is None:
            none_run += 1
            if jumped and none_run > BOUNDARY_JUMP_MAX_NONE:
                return True
            continue
        none_run = 0
        parsed = _state_parts(raw)
        if parsed is None:
            return True
        if parsed[3] != prev_half or (parsed[0], parsed[1]) != prev_bo:
            return True
    return False


def _norm_bases(raw: Any) -> Optional[tuple[int, ...]]:
    """베이스 목록을 중복 제거·정렬된 1..3 튜플로 정규화한다. 비정상 원소면 None."""
    if not isinstance(raw, (list, tuple, set, frozenset)):
        return None
    out: set[int] = set()
    for b in raw:
        if isinstance(b, bool) or not isinstance(b, int) or b not in (1, 2, 3):
            return None
        out.add(b)
    return tuple(sorted(out))


def _state_parts(
    state: tuple,
) -> Optional[tuple[tuple[int, ...], int, Optional[tuple[int, int]], Optional[str]]]:
    """pixel_states 원소(3-튜플 또는 half 포함 4-튜플)를 정규화한다."""
    if not isinstance(state, (list, tuple)) or len(state) < 3:
        return None
    bases = _norm_bases(state[0])
    outs = state[1]
    if bases is None or isinstance(outs, bool) or not isinstance(outs, int) or not 0 <= outs <= 2:
        return None
    raw_cnt = state[2]
    cnt: Optional[tuple[int, int]] = None
    if raw_cnt is not None:
        if not isinstance(raw_cnt, (list, tuple)) or len(raw_cnt) != 2:
            return None
        b, s = raw_cnt[0], raw_cnt[1]
        if (
            isinstance(b, bool)
            or isinstance(s, bool)
            or not isinstance(b, int)
            or not isinstance(s, int)
            or not (0 <= b <= 3 and 0 <= s <= 2)
        ):
            return None
        cnt = (b, s)
    half = str(state[3]) if len(state) >= 4 and state[3] else None
    return bases, outs, cnt, half


def synthesize_pixel_readings(
    readings: Sequence[dict[str, Any]],
    states: Sequence[Optional[tuple]],
    start: float,
    min_len: int = STATE_MIN_SEC,
) -> list[dict[str, Any]]:
    """인접 VLM 판독 사이의 로컬 화소 상태 변화를 보간한다.

    VLM 추가 호출(API 0회) 없이 1fps 화소 상태(`pixel_states`)에서 `min_len`초 이상 안정적으로
    관측된 중간 상태를 채워 8초 공백·`max_reads` 소진·503 실패로 빠진 중간 상태를 복원한다.
    - 동일 (inning, half, away, home) 구간: 볼카운트·주자·아웃 단조성과 `read_t` 경계를 검증해
      보간한다(볼카운트 전용 +0.5초, 주자·아웃 변화 +1.0초).
    - 점수 불변(away, home 동일) + 이닝 정방향 경계: `decode_half`가 `prev.half`와 일치하고
      중간 원시 화소 변화·삼진 표시(mark)·카운트 리셋이 없는 직전 타석 단조 카운트 증가만
      보간한다(인접 반 이닝은 공백 <=12초, 이닝 점프는 연속 None <=1초로 컷 전환을 차단한다).
    """
    if min_len < 1:
        raise ValueError(f"min_len은 1 이상이어야 한다: {min_len}")
    if not readings or not states:
        return list(readings)
    ordered = sorted(readings, key=lambda r: r["t"])
    clean = [r for r in ordered if not r.get("mark")]
    if len(clean) < 2:
        return ordered

    # 연속 안정 화소 상태 구간 [(r0, r1, bases, outs, cnt, half), ...] — half까지 일치해야 병합
    runs: list[tuple[int, int, tuple[int, ...], int, Optional[tuple[int, int]], Optional[str]]] = []
    i, n = 0, len(states)
    while i < n:
        raw = states[i]
        parsed = _state_parts(raw) if raw is not None else None
        if parsed is None:
            i += 1
            continue
        j = i
        while j + 1 < n and states[j + 1] is not None:
            p2 = _state_parts(states[j + 1])  # type: ignore[arg-type]
            if p2 != parsed:
                break
            j += 1
        if j - i + 1 >= min_len:
            runs.append((i, j, parsed[0], parsed[1], parsed[2], parsed[3]))
        i = j + 1
    if not runs:
        return ordered

    added: list[dict[str, Any]] = []
    mark_times = [float(r["t"]) for r in ordered if r.get("mark")]
    for prev, nxt in zip(clean, clean[1:]):
        p_t, n_t = float(prev["t"]), float(nxt["t"])
        if n_t - p_t < INTERP_MIN_GAP:
            continue
        prev_bases = _norm_bases(prev.get("bases"))
        nxt_bases = _norm_bases(nxt.get("bases"))
        prev_outs = _int_in(prev.get("outs"), 0, 2)
        nxt_outs = _int_in(nxt.get("outs"), 0, 2)
        prev_b = _int_in(prev.get("balls"), 0, 3)
        prev_s = _int_in(prev.get("strikes"), 0, 2)
        if prev_bases is None or prev_outs is None or prev_b is None or prev_s is None:
            continue
        prev_read_t = float(prev["read_t"]) if prev.get("read_t") is not None else p_t

        p_away = _nonneg_int(prev.get("away"))
        p_home = _nonneg_int(prev.get("home"))
        n_away = _nonneg_int(nxt.get("away"))
        n_home = _nonneg_int(nxt.get("home"))
        same_score = (p_away is not None and p_home is not None
                      and (p_away, p_home) == (n_away, n_home))
        same_half = (prev.get("inning"), prev.get("half")) == (nxt.get("inning"), nxt.get("half"))
        if not same_score:
            continue
        if not same_half:
            # 점수 불변 + 이닝 정방향 경계: prev 실제 판독 시각(anchor_t) 직후부터 half가
            # 명시적으로 일치하고 원시 화소 변화·삼진 표시(mark)·카운트 리셋이 없는 단조 카운트
            # 증가만 보간한다. 인접 반 이닝(delta==1)은 다음 half가 반대라 물리 분리되고,
            # 이닝 점프(delta>=2)는 점수판 소실(None > 1초) 시 즉시 중단해 다음 이닝 혼입 차단.
            p_ord, n_ord = _half_index(prev), _half_index(nxt)
            if p_ord is None or n_ord is None or n_ord <= p_ord:
                continue
            jumped = n_ord - p_ord >= 2
            prev_bo = (prev_bases, prev_outs)
            anchor_t = max(p_t, prev_read_t)
            first_mark = next((mt for mt in mark_times if p_t < mt < n_t), None)
            upper_t = min(n_t - 0.1, first_mark) if first_mark is not None else n_t - 0.1
            if anchor_t >= upper_t:
                continue
            cur_b, cur_s = prev_b, prev_s
            last_t = p_t
            last_seen_end = anchor_t
            scan_idx = max(0, math.floor(anchor_t - start - COUNT_INTERP_OFFSET) + 1)
            for r0, r1, bases, outs, cnt, half in runs:
                t_syn = round(start + r0 + COUNT_INTERP_OFFSET, 2)
                t_end = round(start + r1 + COUNT_INTERP_OFFSET, 2)
                if t_end <= anchor_t:
                    continue
                if t_syn >= upper_t:
                    break
                if _boundary_gap_broken(states, scan_idx, r0, prev["half"], prev_bo, jumped):
                    break
                if half != prev["half"] or (bases, outs) != prev_bo:
                    break
                if t_syn - last_seen_end > BOUNDARY_COUNT_MAX_GAP:
                    break
                scan_idx = r1 + 1
                last_seen_end = t_end
                if cnt is None:
                    continue
                b, st_c = cnt
                if b < cur_b or st_c < cur_s:
                    break  # 카운트 리셋 — 새 타석·이닝 전환 가능성으로 즉시 중단
                if t_syn < prev_read_t - 0.5 or (b, st_c) == (cur_b, cur_s):
                    continue
                t_use = max(round(last_t + 0.5, 2), t_syn)
                if not (last_t < t_use < upper_t):
                    continue
                cur_b, cur_s = b, st_c
                last_t = t_use
                added.append({
                    "t": t_use,
                    "inning": prev["inning"],
                    "half": prev["half"],
                    "balls": b,
                    "strikes": st_c,
                    "outs": prev_outs,
                    "bases": list(prev_bases),
                    "away": prev["away"],
                    "home": prev["home"],
                    "pixel_interp": True,
                })
            continue

        nxt_b = _int_in(nxt.get("balls"), 0, 3)
        nxt_s = _int_in(nxt.get("strikes"), 0, 2)
        if nxt_bases is None or nxt_outs is None or nxt_b is None or nxt_s is None:
            continue
        prev_bo = (prev_bases, prev_outs)
        nxt_bo = (nxt_bases, nxt_outs)
        nxt_read_t = float(nxt["read_t"]) if nxt.get("read_t") is not None else n_t
        nxt_full = (nxt_bases, nxt_outs, nxt_b, nxt_s)
        nxt_mass = len(nxt_bases) + nxt_outs

        # 구간 내 직전 발행 상태를 추적해 다중 run 간 단조성·시각 순서를 보장한다
        cur_bases, cur_outs = prev_bases, prev_outs
        cur_b, cur_s = prev_b, prev_s
        last_t = p_t
        for r0, r1, bases, outs, cnt, half in runs:
            if half and half != prev["half"]:
                continue
            # 아웃 단조성 및 동일 점수(득점 0) 구간 주자+아웃 누적 비감소 검증
            if not (cur_outs <= outs <= nxt_outs):
                continue
            mass = len(bases) + outs
            if not (len(cur_bases) + cur_outs <= mass <= nxt_mass):
                continue
            is_count_only = (bases, outs) == (cur_bases, cur_outs)
            offset = COUNT_INTERP_OFFSET if is_count_only else RESTAMP_SEEN_SEC
            t_syn = round(start + r0 + offset, 2)
            t_end = round(start + r1 + offset, 2)
            # restamp로 앞당겨진 prev의 read_t보다 앞선 과거 카운트는 뒤로 역전 삽입하지 않는다
            if is_count_only and (bases, outs) == prev_bo and t_syn < prev_read_t - 0.5:
                continue
            if t_end <= last_t or t_syn >= n_t or t_syn < p_t - 1.0:
                continue
            t_use = max(round(last_t + 0.5, 2), t_syn)
            if not (last_t < t_use < n_t - 0.1):
                continue
            if cnt is not None:
                b, st_c = cnt
                cur_full = (bases, outs, b, st_c)
                if cur_full == (cur_bases, cur_outs, cur_b, cur_s) or cur_full == nxt_full:
                    continue
                # 같은 (bases, outs) 내 카운트 역행 차단
                if is_count_only and (b < cur_b or st_c < cur_s):
                    continue
                if (
                    (bases, outs) == nxt_bo
                    and nxt_read_t - n_t <= INTERP_MIN_GAP
                    and (b > nxt_b or st_c > nxt_s)
                ):
                    continue
            else:
                if (bases, outs) == (cur_bases, cur_outs) or (bases, outs) == nxt_bo:
                    continue
                # 동일 점수 구간: 아웃·주자 수 증가는 새 타석(0-0), 그 외(도루 등)는 카운트 유지
                new_pa = (outs > cur_outs) or (len(bases) > len(cur_bases))
                b, st_c = (0, 0) if new_pa else (cur_b, cur_s)
            cur_bases, cur_outs, cur_b, cur_s = bases, outs, b, st_c
            last_t = t_use
            added.append({
                "t": t_use,
                "inning": prev["inning"],
                "half": prev["half"],
                "balls": b,
                "strikes": st_c,
                "outs": outs,
                "bases": list(bases),
                "away": prev["away"],
                "home": prev["home"],
                "pixel_interp": True,
            })
    if not added:
        return ordered
    return sorted(ordered + added, key=lambda r: r["t"])


def plan_reads(thumbs: Sequence[bytes], ref: int, max_reads: int = 10) -> list[tuple[int, int]]:
    """점수판이 보일 법한 순간들 → [(시작 프레임, 읽을 프레임)].

    하이라이트에서는 점수판이 1~2초만 비치고 사라지는 일이 많다(실측: 78초 중 9초).
    기준 화면과 닮은(MAYBE_VISIBLE 이상) 프레임을 이어진 덩어리로 묶고, 덩어리 안에서도
    크게 바뀌면 나눈다. 덩어리마다 가장 닮은 프레임 한 장을 읽는다. 상한을 넘으면
    더 닮은 덩어리를 남기되 시간순을 지킨다.
    """
    mask = graphic_mask(thumbs, ref)
    if not mask:
        return []
    vis = [_match(t, thumbs[ref], mask) for t in thumbs]
    runs: list[list[int]] = []
    for i, v in enumerate(vis):
        if v < MAYBE_VISIBLE:
            continue
        if (
            runs
            and runs[-1][-1] == i - 1
            and 1 - _match(thumbs[i - 1], thumbs[i], mask) < SHOT_CHANGE
        ):
            runs[-1].append(i)
        else:
            runs.append([i])
    picks = [(run[0], max(run, key=lambda i: vis[i]), max(vis[i] for i in run)) for run in runs]
    if len(picks) > max_reads:
        keep = sorted(picks, key=lambda p: -p[2])[:max_reads]
        picks = sorted(keep)
    return [(start, at) for start, at, _ in picks]


def plan_periodic(
    thumbs: Sequence[bytes], ref: int, every: float, max_reads: int = 600
) -> list[tuple[int, int]]:
    """긴 경기 영상 — 점수판이 보이는 동안 `every`초마다 한 장, 가렸다 다시 나타나면 바로 한 장.

    리허설 실측(2026-10-28, 3분 중계): 모서리 배경(관중석)이 대부분 기준 화면과 같아 '점수판
    그래픽' 마스크가 모서리의 94%가 됐다. 카메라가 움직일 때마다 바뀜으로 잡혀 1초마다 읽었다
    (3분에 87번 — 경기 1시간이면 1,600번). 상태는 투구마다(15~25초) 바뀌니 일정 간격으로 읽고,
    같은 상태가 두 번 읽혀야 믿는다(안정화 2 — 한 장 오독을 반복으로 거른다).
    """
    mask = graphic_mask(thumbs, ref)
    if not mask:
        return []
    vis = [_match(t, thumbs[ref], mask) for t in thumbs]
    picks: list[tuple[int, int]] = []
    last, hidden = -1, 2
    for i, v in enumerate(vis):
        if v < MAYBE_VISIBLE:
            hidden += 1
            continue
        if hidden >= 2 or i - last >= every:  # 2초 넘게 가려졌다 나타남 = 새 장면
            picks.append((i, i))
            last = i
        hidden = 0
    if len(picks) > max_reads:  # 상한이면 고르게 솎는다(시간순 유지)
        step = len(picks) / max_reads
        picks = [picks[int(k * step)] for k in range(max_reads)]
    return picks


def plan_both(
    thumbs: Sequence[bytes], ref: int, every: float, max_reads: int = 600
) -> list[tuple[int, int]]:
    """하이라이트 — 일정 간격(plan_periodic) + 점수판 그림이 바뀔 때(plan_reads)를 합친다.

    실측(2026-11-07, 1080p 하이라이트 3편): 바뀔 때만 읽으면 아래 띠 점수판은 숫자 변화가
    작은 썸네일에 묻혀 놓치고(36칸 중 10), 8초마다만 읽으면 짧게 비친 상태를 놓쳤다(36칸 중 21).
    """
    picks = {at: (start, at) for start, at in plan_periodic(thumbs, ref, every, max_reads)}
    for start, at in plan_reads(thumbs, ref, max_reads):
        picks.setdefault(at, (start, at))
    out = sorted(picks.values(), key=lambda p: p[1])
    if len(out) > max_reads:
        step = len(out) / max_reads
        out = [out[int(k * step)] for k in range(max_reads)]
    return out


def normalize_reading(raw: Any, t: float) -> Optional[dict[str, Any]]:
    if not isinstance(raw, dict) or not raw.get("visible", True):
        return None
    half = str(raw.get("half", "")).lower()
    half = (
        "top"
        if half.startswith(("top", "초", "t"))
        else "bot"
        if half.startswith(("bot", "말", "b"))
        else ""
    )
    try:
        reading = {
            "t": round(t, 2),
            "inning": int(raw["inning"]),
            "half": half,
            "balls": int(raw["balls"]),
            "strikes": int(raw["strikes"]),
            "outs": int(raw["outs"]),
            "bases": sorted({int(b) for b in raw.get("bases") or [] if int(b) in (1, 2, 3)}),
            "away": int(raw["away"]),
            "home": int(raw["home"]),
        }
    except (KeyError, TypeError, ValueError):
        return None
    pitch_count = parse_pitch_count(raw.get("pitch_count"))
    if pitch_count is not None:
        reading["pitch_count"] = pitch_count
    return reading if half and reading["inning"] >= 1 else None


# ── 실행 ────────────────────────────────────────────────────────────────
class ScorebugReader:
    def __init__(
        self,
        api_key: str,
        base_url: str,
        model: str,
        max_reads: int = 10,
        ffmpeg: str = "ffmpeg",
        every: Optional[float] = None,
        layout: Optional[Layout] = None,
        prompt: str = READ_PROMPT,
        min_gap: float = 0.0,
        changes: bool = False,
    ) -> None:
        """`every`: 경기 영상이면 그 간격(초)마다 읽는다(plan_periodic). 없으면 하이라이트 방식.
        `layout`: 중계사 점수판 위치 — 있으면 주자·아웃은 화소 색으로 읽는다(VLM이 못 읽었다).
        """
        self.api_key, self.model, self.max_reads, self.ffmpeg = api_key, model, max_reads, ffmpeg
        self.base_url = base_url.rstrip("/")
        self.every, self.layout = every, layout
        self._wants_pitch_count = '"pitch_count"' in prompt
        self.prompt = prompt  # READ_PROMPT_V2: 회차는 ▲/▼ 옆 숫자만(타순·투구 수를 회차로 읽음)
        if layout is not None and layout.prompt_note:  # 이 점수판만의 안내를 덧붙인다
            self.prompt = f"{prompt} {layout.prompt_note}"
        # 요청 사이 최소 간격(초) — 호스팅 API는 분당 한도를 넘으면 429로 막는다. 한 줄로 이어
        # 보내도 장당 1.3초라 한도를 넘었다(2026-11-07). 다시 보내지 않고 미리 천천히 보낸다
        self.min_gap, self._last = min_gap, -1e9
        self._pace = threading.Lock()  # 실시간은 조각을 여러 줄로 읽는다 — 간격 확인을 한 줄로
        self.changes = changes  # every와 함께: 일정 간격 + 점수판 그림이 바뀔 때도 읽는다
        self.requests = 0

    def _ask(self, images: Sequence[bytes], text: str, max_tokens: int) -> Any:
        content: list[dict[str, Any]] = [
            {
                "type": "image_url",
                "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(b).decode()},
            }
            for b in images
        ]
        content.append({"type": "text", "text": text})
        body = {
            "model": self.model,
            "messages": [{"role": "user", "content": content}],
            "max_tokens": max_tokens,
            "temperature": 0.0,
            "chat_template_kwargs": {"enable_thinking": False},
        }
        with self._pace:  # 보내기까지 잠금 안에서 — 잠금을 푼 뒤 밀리면 두 요청이 붙어 나간다
            wait = self._last + self.min_gap - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self._last = time.monotonic()
            self.requests += 1
            response = post_json(f"{self.base_url}/chat/completions", body, token=self.api_key)
        return _json_payload(completion_text(response))

    def _frame(self, video: Path, t: float, vf: str) -> bytes:
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "f.jpg"
            subprocess.run(
                [
                    self.ffmpeg,
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-y",
                    "-ss",
                    f"{t:.2f}",
                    "-i",
                    str(video),
                    "-frames:v",
                    "1",
                    "-vf",
                    vf,
                    "-q:v",
                    "2",
                    str(out),
                ],
                check=True,
            )
            return out.read_bytes()

    def _rgb(self, video: Path, t: float) -> bytes:
        """원본 프레임을 RGB_W×RGB_H rgb24로 — 위치는 비율이라 크기를 고정해도 된다."""
        return subprocess.run(
            [
                self.ffmpeg,
                "-hide_banner",
                "-loglevel",
                "error",
                "-ss",
                f"{t:.2f}",
                "-i",
                str(video),
                "-frames:v",
                "1",
                "-vf",
                f"scale={RGB_W}:{RGB_H}",
                "-f",
                "rawvideo",
                "-pix_fmt",
                "rgb24",
                "-",
            ],
            capture_output=True,
            check=True,
        ).stdout

    def pixel_states(self, video: Path, start: float, duration: float,
                     thumbs: Sequence[bytes], ref: int) -> list[Optional[tuple]]:
        """[start, start+duration)를 1초마다(썸네일과 같은 fps=1) 화소로 읽은
        (주자, 아웃, 점 볼카운트[, 초/말]). `decode_half`가 판독되면 4-튜플, 아니면 3-튜플.

        점수판이 안 보일 법한 초(visible이 거짓)·바탕 색이 안 맞는 초는 None.
        ffmpeg 한 번으로 흘려 읽는다.
        """
        assert self.layout is not None
        visible = visible_seconds(thumbs, ref)
        if not any(visible):  # 점수판이 보일 법한 초가 없으면 영상을 흘려 읽지 않는다
            return [None] * len(visible)
        size = RGB_W * RGB_H * 3
        proc = subprocess.Popen(
            [self.ffmpeg, "-hide_banner", "-loglevel", "error", "-ss", f"{start:.2f}", "-t",
             f"{duration:.2f}", "-i", str(video), "-vf", f"fps=1,scale={RGB_W}:{RGB_H}",
             "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        states: list[Optional[tuple]] = []
        try:
            assert proc.stdout is not None
            while len(states) < len(visible):
                px = proc.stdout.read(size)
                if len(px) < size:
                    break
                i = len(states)
                # 삼진 표시가 주자·아웃 칸을 덮은 초는 화소가 엉터리다 — 상태로 치지 않는다
                # (독립 리뷰). 표시가 그 칸을 안 덮는 판(mark_hides_state false)은 그대로 읽는다
                if not visible[i] or not _board_whole(self.layout, px) or (
                        self.layout.mark_hides_state
                        and decode_mark(self.layout, px, RGB_W, RGB_H)):
                    states.append(None)
                    continue
                sample = rgb_sampler(px, RGB_W, RGB_H)
                bases, outs = decode(self.layout, sample)
                cnt = decode_count(self.layout, sample)
                half = decode_half(self.layout, px, RGB_W, RGB_H)
                states.append((tuple(bases), outs, cnt, half) if half is not None
                              else (tuple(bases), outs, cnt))
        finally:
            if proc.stdout is not None:
                proc.stdout.close()
            proc.wait()
        return states + [None] * (len(visible) - len(states))

    def _thumbs(
        self, video: Path, corner: Union[str, Region], start: float, duration: float
    ) -> list[bytes]:
        """[start, start+duration) 구간을 1초마다 — i번째 썸네일은 영상 start+i초."""
        x, y, w, h = region_of(corner)
        vf = f"fps=1,crop=iw*{w}:ih*{h}:iw*{x}:ih*{y},scale={THUMB_W}:{THUMB_H},format=gray"
        raw = subprocess.run(
            [
                self.ffmpeg,
                "-hide_banner",
                "-loglevel",
                "error",
                "-ss",
                f"{start:.2f}",
                "-t",
                f"{duration:.2f}",
                "-i",
                str(video),
                "-vf",
                vf,
                "-f",
                "rawvideo",
                "-pix_fmt",
                "gray",
                "-",
            ],
            capture_output=True,
            check=True,
        ).stdout
        size = THUMB_W * THUMB_H
        return [raw[i : i + size] for i in range(0, len(raw) - size + 1, size)]

    def pick_corner(
        self, video: Path, duration: float, start: float = 0.0
    ) -> tuple[Optional[str], float]:
        for t in (1.0, *(duration * part for part in PICK_TRIES)):
            t = start + min(max(0.0, t), max(0.0, duration - 0.5))
            images = [self._frame(video, t, crop_filter(c, 2.0)) for c in CORNERS]
            answer = self._ask(images, PICK_PROMPT, 64) or {}
            try:
                k = int(answer.get("image", 0))
            except (TypeError, ValueError):
                k = 0
            if 1 <= k <= len(CORNERS):
                # 고른 자리에서 실제로 읽히는지 본다 — 영상 첫 장면의 팀 소개 그래픽을 점수판으로
                # 고르면 그 뒤 판독이 전부 빈 곳을 읽는다(2026-11-07 하이라이트 실측: 109회 0건)
                corner = list(CORNERS)[k - 1]
                seen = self._ask([self._frame(video, t, crop_filter(corner))], self.prompt, 256)
                if normalize_reading(seen, t):
                    return corner, t
        return None, 0.0

    def _settled(self, video: Path, start: float, first: int, at: int,
                 state: tuple[list[int], int]) -> float:
        """덩어리(first..at초)에서 주자·아웃 화소가 읽은 프레임(at)과 같아진 첫 초.

        plan_reads는 덩어리 시작(first)을 판독 시각으로 찍는다 — 상태가 덩어리 내내 같다고 보고.
        점수판이 장면이 바뀌어도 이어 보이는 중계(MBC 포스트시즌 상자)는 덩어리가 수십 초라
        그 안에서
        상태가 바뀌었다: 한국시리즈 5차전 판독 108장 중 10장이 앞 판독보다 이른 시각(최대 43초)으로
        찍혀 플레이가 엉뚱한 칸에 붙었다(2026-11-10). 읽은 프레임에서 거꾸로 1초씩 되짚어 화소가
        처음 달라지는 곳 바로 뒤를 쓴다. 끝까지 같으면 예전처럼 덩어리 시작.
        """
        assert self.layout is not None
        for i in range(at - 1, first - 1, -1):
            try:  # 되짚다 프레임 하나를 못 읽어도 판독 전체를 버리지 않는다(독립 리뷰)
                px = self._rgb(video, start + i + 0.5)
            except (subprocess.CalledProcessError, OSError, VideoAnalyzerError):
                return float(i + 1)
            if len(px) < RGB_W * RGB_H * 3:
                return float(i + 1)
            bases, outs = decode(self.layout, rgb_sampler(px, RGB_W, RGB_H))
            if (bases, outs) != (list(state[0]), state[1]):
                return float(i + 1)
        return float(first)

    def _read_crop(self) -> Optional[Region]:
        """VLM에 보낼 점수판 영역 — v3 투구 수 판독이고 pitch_crop이 있으면 투수 줄까지 포함한다."""
        if self.layout is None:
            return None
        if self._wants_pitch_count and self.layout.pitch_crop is not None:
            return self.layout.pitch_crop
        return self.layout.crop

    def read_frame(self, video: Path, t: float) -> Optional[dict[str, Any]]:
        """한 장만 읽는다(실시간 조각) — 위치 파일의 영역(crop)으로 자르고, 주자·아웃·초말은 화소로.

        점수판이 안 보이면 None. 실시간은 조각마다 한 장(5초 조각이면 분당 12회 — 요청 한도 안).
        """
        crop = self._read_crop()
        if self.layout is None or crop is None:
            raise VideoAnalyzerError("한 장 판독은 점수판 영역(crop)이 있는 위치 파일이 필요하다")
        try:
            frame = self._frame(video, t, vlm_filter(self.layout, crop, self.layout.scale))
        except (subprocess.CalledProcessError, OSError) as exc:
            raise FrameReadError(f"점수판 프레임 추출 실패: {exc}") from exc
        r = normalize_reading(self._ask([frame], self.prompt, 256), t)
        if r:
            try:
                px = self._rgb(video, t)
            except (subprocess.CalledProcessError, OSError) as exc:
                raise FrameReadError(f"점수판 화소 추출 실패: {exc}") from exc
            if len(px) < RGB_W * RGB_H * 3:  # 조각 끝을 넘긴 시각(짧은 마지막 조각)
                raise FrameReadError(f"프레임을 못 읽음: {video} {t:.1f}s")
            r["bases"], r["outs"] = decode(self.layout, rgb_sampler(px, RGB_W, RGB_H))
            count = decode_count(self.layout, rgb_sampler(px, RGB_W, RGB_H))
            if count:  # 점으로 그린 볼·스트라이크
                r["balls"], r["strikes"] = count
            half = decode_half(self.layout, px, RGB_W, RGB_H)
            if half:
                r["half"] = half
            if not _board_whole(self.layout, px, reading=True):  # 전환·사라지는 중
                return None
            mark = decode_mark(self.layout, px, RGB_W, RGB_H)
            if mark:  # 주자·아웃 칸이 덮였다 — 상태 판독에서 빠지고 단서가 된다
                r["mark"] = mark
        return r

    def find_in_layout(
        self, video: Path, duration: float, start: float = 0.0
    ) -> tuple[Optional[Region], float]:
        """위치 파일에 점수판 영역이 있으면 고를 필요 없이, 보이는 때(기준 화면)만 찾는다."""
        crop = self._read_crop()
        assert self.layout is not None and crop is not None
        for part in REF_TRIES + REF_MORE:
            t = start + min(max(0.0, duration * part), max(0.0, duration - 0.5))
            frame = self._frame(video, t, vlm_filter(self.layout, crop, self.layout.scale))
            if normalize_reading(self._ask([frame], self.prompt, 256), t):
                return crop, t
        return None, 0.0

    def read(self, video: Path, duration: float, start: float = 0.0) -> dict[str, Any]:
        """영상의 [start, start+duration) → {"corner", "scoreboard": [판독…], "requests"}.

        시각은 영상 시작 기준 초. 경기 영상은 VLM이 본 구간(--start·--end·--limit)만 읽는다.
        """
        try:
            fixed = self.layout is not None and self._read_crop() is not None
            corner: Union[str, Region, None]
            if fixed:
                corner, t_ref = self.find_in_layout(video, duration, start)
            else:
                corner, t_ref = self.pick_corner(video, duration, start)
            scale = self.layout.scale if fixed and self.layout else 3.0
            if corner is None:
                return {"corner": None, "scoreboard": [], "requests": self.requests}
            # 썸네일(가시성·변화 검출)은 투수 줄 변동 영향을 피하려 고정 본체(layout.crop) 유지
            thumb_corner: Union[str, Region] = (
                self.layout.crop
                if fixed and self.layout is not None and self.layout.crop is not None
                else corner
            )
            thumbs = self._thumbs(video, thumb_corner, start, duration)
            if not thumbs:
                return {"corner": "layout" if fixed else corner, "scoreboard": [],
                        "requests": self.requests}
            ref = min(int(t_ref - start), len(thumbs) - 1)
            if self.every and self.changes:
                plan = plan_both(thumbs, ref, self.every, self.max_reads)
            elif self.every:
                plan = plan_periodic(thumbs, ref, self.every, self.max_reads)
            else:
                plan = plan_reads(thumbs, ref, self.max_reads)
            readings, failed, dropped = self._read_plan(video, start, plan, corner, scale)
            more_ok = self.every and self.changes and self.layout is not None
            if more_ok:
                states = self.pixel_states(video, start, duration, thumbs, ref)
                if len(plan) < self.max_reads:
                    # 읽어 낸 판독이 없는 화소 상태 구간을 한 장씩 더 읽는다(plan_state_changes)
                    extra = plan_state_changes(
                        states, [(r["t"] - start, tuple(r["bases"]), r["outs"]) for r in readings],
                        limit=self.max_reads - len(plan))
                    more, f2, d2 = self._read_plan(video, start, extra, corner, scale)
                    readings = sorted(readings + more, key=lambda r: r["t"])
                    failed, dropped = failed + f2, dropped + d2
                # 판독 시각을 그 주자·아웃이 처음 보인 초로(restamp_to_states)
                restamp_to_states(readings, states, start)
                readings.sort(key=lambda r: r["t"])
                # VLM 호출 0회: 동일 이닝·점수 구간 및 점수 불변 이닝 경계 로컬 화소 상태 보간
                readings = synthesize_pixel_readings(readings, states, start)
        except (subprocess.CalledProcessError, VideoAnalyzerError) as exc:
            raise VideoAnalyzerError(f"점수판 판독 실패: {exc}") from exc
        return {
            "corner": "layout" if fixed else corner,
            "scoreboard": readings,
            "requests": self.requests,
            "failed_reads": failed,
            "dropped_reads": dropped,  # 바탕 색(panel)이 안 맞아 버린 판독
            "every": self.every,  # 있으면 같은 상태를 여러 번 읽었다 → 안정화 2 (observe)
            "layout": self.layout.name if self.layout else None,
        }

    def _read_plan(self, video: Path, start: float, plan: Sequence[tuple[int, int]],
                   corner: Union[str, Region], scale: float,
                   ) -> tuple[list[dict[str, Any]], int, int]:
        """계획(덩어리 시작, 읽을 초)마다 한 장씩 읽는다 → (판독들, 실패 수, 버린 수)."""
        readings: list[dict[str, Any]] = []
        failed = dropped = 0
        for first, at in plan:
            try:  # 한 장 실패(503 등)로 클립 전체를 버리지 않는다
                answer = self._ask(
                    [self._frame(video, start + at + 0.5, vlm_filter(self.layout, corner, scale))],
                    self.prompt,
                    256,
                )
            except VideoAnalyzerError:
                failed += 1
                continue
            r = normalize_reading(answer, start + first)
            if r:  # 실제로 읽은 화면의 시각 — 판독 시각(t)을 앞당겨도 볼카운트는 이 화면 값이다
                r["read_t"] = round(start + at + 0.5, 2)
            if r and self.layout is not None:
                px = self._rgb(video, start + at + 0.5)
                r["bases"], r["outs"] = decode(self.layout, rgb_sampler(px, RGB_W, RGB_H))
                count = decode_count(self.layout, rgb_sampler(px, RGB_W, RGB_H))
                if count:  # 점으로 그린 볼·스트라이크도 화소가 VLM보다 낫다
                    r["balls"], r["strikes"] = count
                half = decode_half(self.layout, px, RGB_W, RGB_H)
                if half:  # 초·말도 화살표 화소가 VLM보다 믿을 만하다
                    r["half"] = half
                mark = decode_mark(self.layout, px, RGB_W, RGB_H)
                # 전환·사라지는 중 — 표시도 버린다
                if not _board_whole(self.layout, px, reading=True):
                    r, dropped = None, dropped + 1
                elif mark:  # 주자·아웃 칸이 삼진 표시로 덮였다 — 상태 판독에서 빠진다
                    r["mark"] = mark
                if r and at > first:  # 덩어리 안에서 주자·아웃이 바뀌었으면 바뀐 뒤로 찍는다
                    settled = self._settled(video, start, first, at, (r["bases"], r["outs"]))
                    r["t"] = round(start + settled, 2)
            if r:
                readings.append(r)
        return readings, failed, dropped


def _board_whole(layout: Layout, px: bytes, reading: bool = False) -> bool:
    """점수판이 온전히 보이나 — 바탕 고정 색(panel)이 없으면 늘 참(예전과 같다).

    전환 효과·사라지는 중인 프레임은 VLM이 숫자를 읽어도 주자·아웃 화소가 엉터리였다
    (만루·3스트라이크 같은 값, panel 있는 8편 판독 671장 중 8장). 바탕 색이 안 맞으면 그 판독을
    버린다 — 조정용 98 → 99/118, 시험용 58/61 그대로(2026-11-08). 판독(`reading`)은 위치 파일이
    panel_drops false면 버리지 않는다(MBC 포스트시즌 상자 — 2026-11-17).
    """
    if reading and not layout.panel_drops:
        return True
    return not layout.panel or board_shown(layout, rgb_sampler(px, RGB_W, RGB_H))


def scan_marks(layout: Optional[Layout], video: Path, start: float = 0.0,
               end: Optional[float] = None, fps: float = MARK_SCAN_FPS) -> list[float]:
    """VLM 없이 화소로 [start, end)를 훑어 삼진 표시가 뜬 시각들(표시마다 처음 본 때).

    위치 파일에 panel(바탕 색)과 mark(표시 칸)가 있을 때만 — 점수판이 보이는 장면만 센다.
    """
    if layout is None or not layout.panel or layout.mark is None:
        return []
    import cv2

    from app.adapters.video.frames import open_frames

    found: list[float] = []
    last: Optional[float] = None
    for t, img in open_frames(video, start, end, target_fps=fps, size=(RGB_W, RGB_H)).frames:
        px = cv2.cvtColor(img, cv2.COLOR_BGR2RGB).tobytes()
        if board_shown(layout, rgb_sampler(px, RGB_W, RGB_H)) and decode_mark(
                layout, px, RGB_W, RGB_H):
            if last is None or t - last > MARK_GAP:
                found.append(round(float(t), 2))
            last = t
    return found
