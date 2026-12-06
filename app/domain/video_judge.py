"""영상만으로 플레이 판정. 순수 로직(I/O 없음).

"VLM이 보고, 규칙 엔진이 판정한다." 입력은 두 가지다.
- 점수판 전이(scorebug.transitions): 아웃·주자·점수·카운트가 어떻게 바뀌었나 — 상태의 뼈대
- 장면 단서(Cue): VLM이 본 동작(슬라이딩·포수 놓침·담장 넘김…)과 들은 해설 키워드("보크")

전이의 모양으로 후보를 좁히고, 단서로 종류를 가른다. 단서가 없으면 확신도를 낮추고,
모양만으로 정해지는 것(병살·볼넷)은 단서 없이도 판정한다. 결과는 문자중계와 같은
RelayEvent 형식이라 GameSim·detectors·카드가 그대로 받는다.

순서는 영상 먼저, 해설은 검사다(`judge_checked`): 해설 없이 판정한 뒤 해설과 맞는지 본다.

공식 결과는 심판 판정이다(점수판이 뼈대). 영상에서 본 동작이 그 판정과 갈려도 판정을 뒤집지 않고
`detail["observed"]`에 남긴다 — 관절 신호에도 오차가 있고 중계 각도로는 접촉 순간을 다 못 본다.

판정 규칙표는 docs/exec-plans의 07-video-judge 계획과 1:1이다.
"""

import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from typing import Optional

from app.domain.balk_judge import BALK_WORDS, TYPE_LABELS, speech_type
from app.domain.models import KIND_STATE, RelayEvent
from app.domain.play_view import IN_PLAY, NO_PLAY, VIEW_UNKNOWN, resolve_pitch_view
from app.domain.scorebug import (
    MAX_PITCH_COUNT,
    Reading,
    Transition,
    advanced_all_one_base,
    fold_cleared,
    forced_to_first,
    is_count_only,
    parse_pitch_count,
    runner_removed,
    single_runner_advance,
    stabilize,
    transitions,
)

# 점수판은 플레이보다 늦게 바뀐다. 전이 시각 기준 앞 BEFORE초 ~ 뒤 AFTER초의 단서를 본다.
CUE_BEFORE = 20.0
CUE_AFTER = 6.0
MIN_CONFIDENCE = 0.5
SUB_LOOKAHEAD = 10.0
# 보크가 '어떤 동작'이었는지는 해설이 다시보기 때 설명한다 — 판정 뒤로 더 길게(balk_judge와 같은 폭)
BALK_TALK = (20.0, 30.0)

# 해설에서 들어야 할 말 (Omni 모델은 음성을 같이 듣는다) — VLM 지시문(adapters/video/base)이 쓴다
SPEECH_KEYWORDS = (
    "보크", "도루", "견제", "폭투", "포일", "낫아웃", "인필드플라이", "희생플라이", "홈런",
    "볼넷", "몸에 맞는 공", "삼진", "병살", "삼중살", "투수 교체",
)

# 볼넷(5.05(b)(1)) — '고의사구'는 고의4구(四球), 그냥 '사구'는 몸에 맞는 공(死球)
# 홈런을 부르는 말 — 해설은 '홈런' 대신 솔로포·투런·스리런·만루포로 많이 말한다(하이라이트 실측)
HR_WORDS = ("홈런", "솔로포", "투런", "투 런", "스리런", "쓰리런", "스리 런", "만루포",
            "그랜드슬램", "담장을 넘", "담장 넘")
# 희생플라이 — 해설은 '희생플라이'보다 뜬공 모양으로 말한다("가볍게 걷어 올렸습니다, 중견수")
SF_WORDS = ("희생플라이", "희생 플라이", "뜬공", "걷어 올", "띄워", "띄웠")
# 희생플라이를 직접 말하는 낱말 — 득점이 늦게 반영된 합친 전이는 새 상태가 보일 때까지 이 말만
SF_STRONG = ("희생플라이", "희생 플라이", "태그업")
WALK_WORDS = (
    "볼넷", "포볼", "밀어내기", "고의사구", "고의 사구", "고의4구", "고의 4구", "자동 고의",
)
# 파울팁(정의: 배트에 스친 공을 포수가 바로 잡음) — Whisper가 '파울TV'로 받아 적는다(실측)
FOUL_TIP_WORDS = ("파울팁", "파울 팁", "파울tv", "파울 tv")
TRIPLE_WORDS = ("삼중살", "트리플 플레이", "트리플플레이")
HBP_WORDS = ("몸에 맞", "사구", "데드볼", "헤드샷")  # 5.05(b)(2)
# 몸 어디에 맞았다는 말 — 해설은 '사구' 대신 "팔에 맞았습니다"라고 한다(준플레이오프 2차전).
# 타구가 야수 몸에 맞았다는 말과 겹쳐, 공이 안 맞아 나간 화면일 때만 쓴다
HIT_BODY = re.compile(
    r"(팔꿈치|팔|손목|손등|손가락|손|어깨|옆구리|허리|엉덩이|허벅지|무릎|종아리|다리"
    r"|발등|발가락|발|등|머리|헬멧)에 맞(았|고|은|아|습)"
)
# 주자가 베이스 위에서 잡혔다는 말 — '견제'·'도루'만으로는 견제구·도루 성공도 된다
CAUGHT_WORDS = ("견제 아웃", "견제아웃", "견제사", "도루 실패", "도루 저지", "도루자", "주루사")
ASR_LEAD = 10.0  # 받아쓰기 조각의 시작 시각은 그 말보다 이만큼까지 앞선다(조각 10초)
CAUGHT_SEC = 30.0  # 직전 상태가 보인 뒤 이 안의 말만 — 반 이닝을 건너뛴 전이는 뒤가 길다
CAUGHT_TAG_LEAD = 3.0  # 태그·슬라이딩은 직전 상태가 보이기 이만큼 전부터(실측 0.1초 전)
# 그 아웃으로 반 이닝이 끝났다는 말 — 태그 단서가 없을 때(관절 없음) 견제사 말과 같이 있어야 한다
INNING_OVER_WORDS = ("마지막 아웃", "쓰리 아웃", "쓰리아웃", "스리 아웃", "스리아웃", "이닝 종료",
                     "이닝이 끝", "이닝 끝", "공수 교대")
# 몸에 맞았다는 말이 사구가 아닌 경우 — 타구가 몸에 맞음, 몸에 맞고 파울
NOT_HBP_WORDS = ("파울", "타구", "굴절", "튕")

# 관절로 잰 동작 단서의 설명 머리말 — 카드 '영상 근거'에 그대로 나간다
POSE_TAG = "[관절] "
POSE_TEXT = {"slide_tag": "미끄러져 들어온 주자에게 수비 손이 닿음(태그)",
             "collision": "두 선수가 빠르게 부딪혀 한 명이 넘어짐",
             "swing": "타자가 배트를 휘두름",
             "dive": "수비가 잔디 위로 몸을 던짐",
             "no_swing": "타자가 공을 그냥 보냄",
             IN_PLAY: "투구 뒤 넓은 경기장 화면 — 공이 맞아 나감",
             NO_PLAY: "투구 뒤 선수 클로즈업 — 공이 안 맞음",
             VIEW_UNKNOWN: "투구 뒤 화면으로 공이 맞았는지 못 가름"}
PITCH_SEEN = "pitch_seen"  # 관절로 잰 투구 순간 — 그 투구 화면이 끝난 때(투구 뒤 화면 단서)와 짝
POSE_TEXT[PITCH_SEEN] = "투구 순간"
VIEW_START = "shot_start"  # 관절로 본 투구 화면이 시작된 때
# 투구 하나짜리 화면의 길이 — 경기 17편 투구 화면 1064개 중 95%가 10초 안(중앙값 3.8초)
ONE_PITCH_SHOT = 10.0
# 투구 화면이 시작되고 공이 던져지기까지 최소 시간(관절이 잰 투구 순간은 화면 시작 2~7초 뒤)
PITCH_WINDUP = 1.5
# 직전 상태가 보이고 이 안에 시작한 투구 화면은 그 다음 공의 화면이다(실측 0.3~1.1초 — 투구
# 간격은 10초 넘게 걸린다)
VIEW_GAP = 3.0
POSE_TEXT[VIEW_START] = "투구 화면 시작"
# 영상 관측이 공식 판정과 갈린 장면 — 판정은 그대로 두고 기록만 한다(오심 검토 후보)
OBSERVED_TAG_ON_SAFE = "tag_on_safe_runner"
OBSERVED_SWING_ON_BALL_FOUR = "swing_on_ball_four"
# 몸 아래 잔디 비율 — 넘으면 수비 다이빙. 실측(2026-11-03): 호수비 모음 다이빙 35건 중
# 28건이 70% 이상, KBO 정답 클립 주자 슬라이딩 24건은 최대 52%
DIVE_GRASS = 0.7
DIVE_RESULT = {"dive_out": "out", "dive_hit": "reach"}  # 다이빙 판정 뒤 타석 결과(일반)
SWING_GAP = 8.0  # 투구 간격보다 짧다 — 이 안의 스윙은 같은 공(다시보기·이어진 화면)이다
LAST_PITCH_SEC = 12.0  # 점수판 전이보다 이만큼 앞선 공은 그 플레이의 공으로 보지 않는다

# 단서 종류 (VLM 프롬프트 v2와 같은 어휘)
CUE_KINDS = (
    "pitch", "swing_miss", "contact", "slide", "pickoff_throw", "pitcher_stops",
    "catcher_miss", "infield_popup", "deep_fly", "ball_over_fence", "hit_by_pitch",
    "pitching_change", "mound_visit", "replay_review", "celebration", "crowd_cheer",
    "strikeout", "ball_four", "out_at_base", "runner_scores", "fielder_drops_ball",
    "umpire_signal",
    "swing", "no_swing",  # 관절로 잰 타자 손 움직임(domain/swing.py)
    "dive",  # 관절로 찾은 슬라이딩 중 몸 아래가 잔디 — 주자가 아니라 수비
    PITCH_SEEN,  # 관절로 잰 투구 순간 — 판정이 어느 투구의 결과인지(_in_progress_view)
    VIEW_START,  # 관절로 본 투구 화면이 시작된 때(_in_progress_view)
    "speech",  # 해설 키워드 — text에 "보크", "도루" 등
)


@dataclass(frozen=True)
class Cue:
    t: float
    kind: str
    text: str = ""


@dataclass
class Judgment:
    t: float
    kind: str  # result | call | steal | sub
    code: str  # walk, balk, steal …
    confidence: float
    evidence: list[str] = field(default_factory=list)
    transition: Optional[Transition] = None
    detail: dict = field(default_factory=dict)


def _near(cues: Sequence[Cue], t: float, before: float = CUE_BEFORE,
          after: float = CUE_AFTER) -> list[Cue]:
    return [c for c in cues if t - before <= c.t <= t + after]


def _has(cues: Sequence[Cue], kind: str, words: Sequence[str] = ()) -> Optional[Cue]:
    for c in cues:
        if c.kind == kind:
            return c
        if words and c.kind == "speech" and any(w in c.text for w in words):
            return c
    return None


# 해설이 영어(MLB 중계)이거나 VLM이 영어로 적을 때 — 한국어 키워드마다 같은 뜻의 영어.
# "walk"는 "walk-off"와 겹쳐 쓰지 않는다.
_EN_WORDS = {
    "보크": ("balk",), "도루": ("steal", "stole"), "폭투": ("wild pitch",),
    "포일": ("passed ball",), "삼진": ("strikeout", "struck out", "strike three"),
    "병살": ("double play",), "삼중살": ("triple play",), "홈런": ("home run", "homer"),
    "희생플라이": ("sacrifice fly", "sac fly"), "인필드": ("infield fly",),
    "몸에 맞": ("hit by pitch", "hit by a pitch", "plunk"),
    "볼넷": ("ball four", "base on balls", "draws a walk", "drew a walk"),
    "낫아웃": ("dropped third", "dropped strike"), "견제": ("pickoff", "picked off"),
}


# 삼진 콜 — '루킹 스트라이크 아웃', '스윙 스트라이크 아웃'(2025 한국시리즈 1차전:
# 받아쓰기 '로킹 스트라이크아웃'·'킹 스트라이크 아웃'). 앞말 없는 '스트라이크 아웃'은
# 안 받는다 — '땅볼을 유도했지만 스트라이크 아웃을 잡은 거나 진배없어요'(플레이오프
# 4차전)는 땅볼 아웃 이야기다
STRIKEOUT_CALLS = tuple(f"{a} {b}" for a in ("킹", "스윙")
                        for b in ("스트라이크 아웃", "스트라이크아웃"))
# 받아쓰기가 '스윙 삼진'을 적은 다른 표기 — 앞말('스윙'·'스프링')이 붙은 꼴만(낱말 '선진'은
# 보통 말이다). 2025 와일드카드 1·2차전 '스윙 선진!', 플레이오프 1차전 '스프링 섬지!'·'스프링
# 선든'. 준플레이오프 1차전 '스윙. 선정.'은 넣으면 관절 없이 앞 칸 뜬공이 '삼진'이 돼 뺐다
SWING_K_SPELLINGS = ("스윙 선진", "스프링 섬지", "스프링 선든",
                     # '6번째 탈삼.'(조각 끝에서 잘린 '탈삼진', 준플레이오프 1차전) — '통산 탈삼'
                     # 같은 기록 말과 안 겹치게 'n번째'를 붙인 꼴만(독립 리뷰)
                     "번째 탈삼",
                     # '신삼진'(스윙 삼진)을 '신성진!'·'신상진.'으로(2025 플레이오프 2차전
                     # 3회말 손아섭,
                     # 5회초 류지혁) — 받아쓰기 전체에서 이 두 말은 삼진 콜에만 나왔다
                     "신성진", "신상진",
                     # 'n구 삼진'을 'n구 선진'으로, '스윙 삼진'을 '스윙 3집'으로(2025 플레이오프
                     # 4차전 4회초 하주석 '3구 선진!', 4회말 박병호 '스윙 3집') — 받아쓰기 전체
                     # (2026-11-25)에서 '선진' 7번은 모두 삼진 콜이었다. 숫자를 붙인 꼴만 — '야구
                     # 선진국'의 '구 선진'은 안 받는다
                     *(f"{n}구 선진" for n in range(10)), "스윙 3집",
                     # '삼진으로'를 '삼제도로'·'3제도로'로(받아쓰기 전체 2026-11-26: 3건 모두 삼진)
                     "삼제도로", "3제도로")
# 받아쓰기(Whisper)가 숫자로 적는 말 — '삼진'을 '3진'으로(2026-11-07 하이라이트 실측: "4타자 연속
# 3진"). '3진루' 같은 말은 해설에 없다. '스윙 섬진', '바라보며 섭진'(4경기 5건 전부 실제 삼진),
# '고의사고를 해 주는 거죠'(준플레이오프 2차전)
_ASR_WORDS = {"삼진": ("3진", "섬진", "섭진", *STRIKEOUT_CALLS, *SWING_K_SPELLINGS),
              "고의사구": ("고의사고",), "태그업": ("탭업", "택업"),
              # '낫아웃'을 '랏아웃'·'넛 아웃'으로(2025 PO 4차전 노시환, 2025 PO 1차전 7회초)
              "낫아웃": ("랏아웃", "넛 아웃", "넛아웃"),
              # '몸에 맞는 공/볼' → '못 맞는 공/볼'(WC1·KS3·4 40건), '몸을 맞는 공'(PO2)
              "몸에 맞": ("못 맞는 공", "못 맞는 볼", "몸을 맞는 공", "몸 맞는 볼"),
              "투런": ("투럼",),
              # '기습 도루'를 '기습 토루'로(2025 와일드카드 2차전 8회말 3루 도루)
              "도루": ("토루",),
              # '볼넷 출루'를 '본래 출루'로(2025 한국시리즈 1차전 1회말 홍창기 — 3-2 파울과 볼넷이
              # 한 투구 화면으로 이어져 관절이 '휘두름'을 봤다), '리즈 역시 볼넷'을 '리즈 역은
              # 본래.'로(조정용 경기). 문장 끝·'출루' 앞만 — '본래'는 보통 말이다
              "볼넷": ("본래 출루", "본래.",
                       # '볼렛'·'볼렌'·'골렛'·'골넷'·'골레시'·'콜렉시'·'스트레이트 몰래'
                       # (전수 받아쓰기 실측 — 모두 볼넷에만 출현)
                       "볼렛", "볼렌", "골렛", "골넷", "골레시", "콜렉시",
                       "스트레이트 몰래"),
              # '담장 넘어갑니다'를 '당장'·'탐작'·'탑자'·'탐정'으로(받아쓰기 전체 2026-11-25: 11번
              # 모두 홈런 — 2025 플레이오프 3차전 5회초 노시환 재역전 투런 '탑자 넘어갑니다. 최역전
              # 수렴'이 '출루'였다). '담장 쪽(으로) 넘어갑니다'도 같은 말. '넘어가·넘습' 꼴만 —
              # '담장 쪽으로 넘어지면서 잡아냅니다'는 포구다(독립 리뷰)
              "담장 넘": tuple(f"{w} {end}"
                              for w in ("당장", "탐작", "탑자", "탐정", "탐정.", "탐장",
                                        "담장 쪽", "담장 쪽으로")
                              for end in ("넘어가", "넘어갑", "넘어갔", "넘습")),
              # '한꺼번에 아웃카운트 2개'를 '한꺼번에 아웃파트 2개'로(2025 한국시리즈 3차전 병살)
              "한꺼번에 아웃카운트 2": ("한꺼번에 아웃파트 2", "한꺼번에 아웃 파트 2")}


# 스트레이트 볼넷('볼 4개 연거푸', 받아쓰기 '골 4개') — 0스트라이크 타석에서만 유효
STRAIGHT_WALK_WORDS = ("볼 4개", "골 4개")
# 투수 제구 난조 요약('볼넷과 몸에 맞는 공/못 맞는 볼'·'볼넷 2개, 몸에 맞는 공') 제외
HBP_SUMMARY_RE = re.compile(
    r"(?:볼넷|볼렛|볼렌)(?:과|,?\s*그리고|,|\s*\d+개,?\s*)\s*"
    r"(?:몸에\s*맞|몸을\s*맞는|몸\s*맞는|못\s*맞는|사구|데드볼)"
)
# 무득점 전이(runs=0)에서 다음 타석 '밀어내기 사구/몸 맞는 볼' 구문만 제거(앞 사구 보존)
HBP_FORCED_RUN_RE = re.compile(
    r"밀어내기\s*(?:몸에\s*맞|몸을\s*맞는|몸\s*맞는|못\s*맞는|사구|데드볼)"
)
WALK_WORDS_NO_RUN = tuple(w for w in WALK_WORDS if w != "밀어내기")


def _hbp_speech(cues: Sequence[Cue], runs: int) -> Optional[Cue]:
    """사구 해설 — 누적 요약('볼넷과 못 맞는 볼')과 무득점 전이의 '밀어내기 사구' 구문 제외."""
    for c in cues:
        if c.kind != "speech":
            continue
        txt = HBP_SUMMARY_RE.sub("", c.text)
        if runs == 0:
            txt = HBP_FORCED_RUN_RE.sub("", txt)
        if _speech([Cue(c.t, c.kind, txt)], *HBP_WORDS) is not None:
            return c
    return None


def _walk_speech(cues: Sequence[Cue], runs: int, strikes: Optional[int]) -> Optional[Cue]:
    """볼넷 해설 — 무득점 전이 '밀어내기' 배제, 스트레이트 볼넷('골 4개')은 0스트라이크만."""
    words = WALK_WORDS if runs > 0 else WALK_WORDS_NO_RUN
    hit = _speech(cues, *words)
    if hit is not None:
        return hit
    if strikes is None or strikes == 0:
        return _speech(cues, *STRAIGHT_WALK_WORDS)
    return None


# 같은 글자의 다른 말 — '사구(死球)'는 몸에 맞는 공인데 '고의사구(四球)'는 고의4구다.
# 낱말을 품은 다른 말(복합어)을 지우고 찾는다
_HOMONYMS = {
    "사구": ("고의사구", "고의 사구"),
    "홈런": ("홈런스타", "홈런더비", "홈런 더비", "홈런왕"),  # 광고·행사 자막(실측 '크보 홈런스타')
    "안타": ("안타깝", "안타까", "무안타"),  # '안타깝게 놓쳤네요'는 안타가 아니다(독립 리뷰)
    "섬진": ("섬진강",),  # 받아쓰기의 '삼진'(_ASR_WORDS) — 강 이름은 아니다
    "섭진": ("섭진루", "섭진입", "섭진출"),  # '-섭' 선수명(손아섭) + 진루/진출 무공백 방지
    "도루 저지": ("도루 저지율",), "도루 실패": ("도루 실패율",),  # 통계 이야기(독립 리뷰)
}
# 체크스윙을 스윙으로 판정했다는 말 — 2스트라이크면 삼진이다(2025 준PO 4차전 2회초 3-2 비디오
# 판독 '-스윙.-스윙이군요. 스윙입니다'가 '아웃'으로). 말 첫머리의 '스윙'만 — '풀스윙입니다'·
# '좋은 스윙입니다'는 판정이 아니다. 같은 조각에 반대 판정('노스윙', 받아쓰기 '너스윙')이나
# '아닙니다'가 있으면 안 받는다(독립 리뷰)
SWING_CALL = re.compile(r"(?:^|[.\-!?]\s*|결과,?\s*)스윙\s*"
                        r"(?:입니다|이군요|이에요|판정\s*(?:입니다|이에요|이 났|났))")
NOT_SWING_CALL = ("노스윙", "노 스윙", "너스윙", "논스윙", "아닙니다")


def _without_homonyms(text: str, word: str) -> str:
    for other in _HOMONYMS.get(word, ()):
        text = text.replace(other, "")
    return text


def _says(text: str, word: str) -> bool:
    return word in _without_homonyms(text, word)


def _speech(cues: Sequence[Cue], *words: str) -> Optional[Cue]:
    wanted = [w.lower() for w in words]
    for w in words:
        wanted += [e for k, en in _EN_WORDS.items() if k in w for e in en]
        wanted += [e for k, alt in _ASR_WORDS.items() if k in w for e in alt]
    for c in cues:
        if c.kind == "speech" and any(_says(c.text.lower(), w) for w in wanted):
            return c
    return None


# 외야수 — 받아쓰기가 '우익수'를 '오익수', '중견수'를 '준견수'로 적는다(준플레이오프 1차전·
# 한국시리즈 2차전 실측). 실제로 본 변형만 받는다 — 'X익수' 전체는 '김익수' 같은 이름에도 맞는다
# (독립 리뷰)
OUTFIELDER = re.compile(r"[좌우오]익수|[중준]견수")
SCORED_WORDS = ("득점", "홈으로", "홈인", "플레이트", "태그업")  # 주자가 들어왔다는 말
CATCH_WORDS = ("잡았", "잡아냅", "잡아 냅", "잡습니다", "잡고", "잡아내")


def _outfield_catch(cues: Sequence[Cue]) -> Optional[Cue]:
    """외야수가 공을 잡았다는 한 마디 — '중견수 뒷걸음질 잡았고 3루 주자 홈으로'(한국시리즈 5차전).

    아웃 하나에 득점이 났는데 외야수가 잡았으면 뜬공이다(땅볼 아웃은 내야수가 잡는다).
    잡은 말이 외야수 뒤에 와야 하고, '안타'가 섞이면 아니다 — '우익수 앞 안타, 잡아서 2루 송구
    아웃'은 안타 + 주자 아웃이다(독립 리뷰).
    """
    for c in cues:
        # 안타·2루타·3루타가 섞였거나 '못 잡았'이면 포구가 아니다(독립 리뷰)
        if c.kind != "speech" or any(w in c.text for w in ("안타", "루타", "못 잡")):
            continue
        who = OUTFIELDER.search(c.text)
        if who and any(w in c.text[who.start():] for w in CATCH_WORDS):
            return c
    return None


def _ev(c: Cue) -> str:
    if c.kind == "speech":
        return f"해설 '{c.text}' ({c.t:.0f}s)"
    if c.text.startswith((POSE_TAG, "[점수판]")):  # 관절로 잰 동작·점수판 표시 — 본 것 그대로
        return f"{c.text} ({c.t:.0f}s)"
    return f"장면 {c.kind} ({c.t:.0f}s)"


def _confidence(base: float, supports: Sequence[Optional[Cue]]) -> tuple[float, list[str]]:
    found = [c for c in supports if c is not None]
    return min(1.0, base + 0.25 * len(found)), [_ev(c) for c in found]


def _late_board_slide(tr: Transition, cues: Sequence[Cue]) -> Optional[Cue]:
    """점수판이 늦게 고쳐진 진루(비디오 판독) — 앞 판독 직후의 슬라이딩.

    처음 본 시험 경기(문동주, 2026-11-08): 3루 도루를 처음엔 '아웃'으로 띄웠다가 비디오 판독 뒤
    2분이 지나서야 '1사 3루'로 고쳤다. 안정화가 판독 전 '아웃' 장면을 버려 전이가 915→1035초가
    됐고, 915초 슬라이딩이 판정 범위(전이 앞 20초) 밖으로 밀려 보크 모양이 됐다. 전이가 길고 그
    사이에 투구 화면이 없으면 진루는 앞 판독 무렵에 일어났다 — 그때의 슬라이딩을 본다.
    """
    if tr.t - tr.before.t <= CUE_BEFORE:
        return None
    views = [c for c in cues if c.kind in (IN_PLAY, NO_PLAY, VIEW_UNKNOWN)]
    # 투구 화면 단서가 아예 없으면 '사이에 투구가 없었다'를 알 수 없다(독립 리뷰)
    if not views or any(tr.before.t < c.t <= tr.t for c in views):
        return None
    late = [c for c in cues if tr.before.t < c.t <= tr.before.t + CUE_BEFORE]
    # 앞 판독 전의 슬라이딩은 앞 판독이 이미 담은 플레이다. 그 무렵 '폭투·포일'이면 도루가 아니다
    if _speech(late, "폭투", "포일"):
        return None
    return next((c for c in late if c.kind == "slide"), None)


def _piece_sec(cues: Sequence[Cue]) -> float:
    """받아쓰기 조각 길이 — 조각 시작 시각의 가장 짧은 간격(10초보다 짧게는 안 본다)."""
    starts = sorted({c.t for c in cues if c.kind == "speech"})
    gaps = [b - a for a, b in zip(starts, starts[1:])]
    return max(ASR_LEAD, min(gaps)) if gaps else ASR_LEAD


def judge_transition(
    tr: Transition, cues: Sequence[Cue], window: tuple[float, float] = (CUE_BEFORE, CUE_AFTER)
) -> Optional[Judgment]:
    """점수판 전이 하나를 판정한다. 플레이가 아니면(투구 하나) None."""
    if is_count_only(tr):
        return None
    near = _near(cues, tr.t, *window)
    # 직전 상태가 처음 보이기 전에 끝난 받아쓰기 조각은 앞 플레이 말이다 — 이 플레이는 직전 상태가
    # 보인 뒤에 일어났다(준플레이오프 1차전 3회초: 480초 '골렛입니다'(앞 타자 볼넷) 조각이 491초에
    # 보인 상태 뒤의 사구를 '볼넷'으로)
    # 조각 길이는 받아쓰기 설정마다 다르다(10초·30초) — 조각 시작 간격으로 잰다(독립 리뷰)
    piece = _piece_sec(cues)
    near = [c for c in near if c.kind != "speech" or c.t + piece > tr.before.t]
    if tr.half_change:
        # 새 반 이닝이 보인 뒤에 시작해 새 반 이닝의 투구 순간을 덮는 받아쓰기 조각은 그 투구 말이다
        # — 2025 와일드카드 1차전 7회초 2사 만루 2루 포스아웃(3아웃)이 7회말 투구의 '스윙 삼진'으로
        # '삼진'이었다. 새 투구 전의 조각은 앞 플레이 다시보기 말일 수 있어 그대로 둔다(병살 해설)
        new_pitch = [c.t for c in cues if c.kind == PITCH_SEEN and c.t > tr.t]
        near = [c for c in near if c.kind != "speech" or c.t <= tr.t
                or not any(c.t <= p <= c.t + ASR_LEAD for p in new_pitch)]
    b, a = tr.before.bases, tr.after.bases
    def bits(bases: tuple) -> str:
        return "".join("1" if x else "0" for x in bases)

    shape = f"점수판 아웃+{tr.outs_made} 득점+{tr.runs} 주자 {bits(b)}→{bits(a)}"

    def make(kind: str, code: str, prior: float, supports=(), **detail) -> Judgment:
        conf, ev = _confidence(prior, supports)
        return Judgment(tr.t, kind, code, conf, [shape] + ev, tr, detail)

    # 끝내기: 경기가 끝나면 점수판이 주자를 지우거나 그대로 멈춰 주자 모양을 믿을 수 없다.
    # 결승점이 들어왔다는 사실만 믿고 종류는 단서로 가른다 (2026-10-25 하이라이트 클립 실측).
    if is_walk_off(tr):
        found = _walk_off_kind(near)
        if found:
            code, cue = found
            kind = "result" if code in ("homerun", "walk", "hbp", "sac_fly") else "call"
            return make(kind, code, 0.5, [cue], walk_off=True)

    # 타자가 홈을 밟았다 — 득점이 직전 주자 + 1이고 베이스가 비었다. 타자가 홈을 밟는 병살은 없다.
    # 하이라이트는 홈런 뒤 아웃까지 한 전이로 합쳐진다(실측: 3점 홈런 + 2아웃이 병살로) → 아웃·병살·
    # '한 플레이' 검사보다 먼저 본다. 이닝이 바뀌면 새 이닝은 늘 빈 베이스라 모양이 근거가 못 된다 —
    # 그때는 해설·장면 단서가 있을 때만
    view = _pitch_view(cues, tr)
    in_play = view if view is not None and view.kind == IN_PLAY else None
    no_play = view if view is not None and view.kind == NO_PLAY else None
    # 직전 상태가 보인 때부터 새 상태가 보인 때까지 한 말도 본다 — 하이라이트는 홈런 뒤 다시보기가
    # 길어 새 점수판이 30초 넘게 뒤에 보인다(실측: '솔로포'가 판정 시각 20초 창 밖)
    between = [c for c in cues if tr.before.t <= c.t <= tr.t + CUE_AFTER]
    hr_word = (_has(near, "ball_over_fence") or _speech(near, *HR_WORDS)
               or _speech(between, *HR_WORDS))
    batter_home = tr.runs >= 1 and tr.runs == tr.runners_before + 1 and not any(a)
    if batter_home and not hr_word and not in_play:
        # 홈런은 새 점수판 뒤 다시보기 동안에도 말한다(PO 2차전 '최고령 홈런' — 새 점수판 9~19초
        # 뒤). 다른 증거가 없을 때만 — 있으면 다음 홈런의 말을 가져간다(독립 리뷰)
        replay = [c for c in cues if tr.t < c.t <= max(tr.t, tr.after.t) + HR_TALK_SEC]
        hr_word = _speech(replay, *HR_WORDS)
    # 이 전이에 투구 화면 단서(관절)가 없으면 — 관절을 안 돌리는 실시간, 관절이 그 투구를 못 본
    # 녹화본(KS1: 투구 뒤 화면 단서가 빠진 2점 홈런이 '출루') — 아웃 없이 타자까지 홈을 밟은
    # 모양이면 홈런으로 본다
    unseen = not any(c.kind in (IN_PLAY, NO_PLAY, VIEW_UNKNOWN) and tr.before.t < c.t <= tr.t
                     for c in cues) and _in_progress_view(tr, cues) is None
    shape_only = unseen and not tr.half_change and not tr.outs_made and one_play(tr)
    if batter_home and (hr_word or (not tr.half_change and in_play) or shape_only):
        # 홈런은 아웃을 만들지 않는다 — 아웃이 섞였으면 다른 플레이가 합쳐진 전이다
        merged = tr.outs_made > 0 or not one_play(tr)
        return make("result", "homerun", 0.5, [hr_word, in_play], merged=merged)

    # 2아웃에서 점수가 났는데 반 이닝이 끝났다 — 세 번째 아웃 플레이로는 점수가 안 난다(5.08(a)).
    # 점수를 낸 건 그 앞의 아웃이 아닌 플레이(적시타 등)이고 3아웃은 하이라이트가 건너뛴 것이다
    # (실측: 적시타 + 못 본 3아웃이 '아웃'으로 — 조정용·PO 1차전). 상태는 그대로, 카드는 안 뜬다.
    # 바로 다음 반 이닝일 때, 앞 반 이닝 공격 팀의 점수만 — 반 이닝을 여럿 건너뛰면(투수 모음) 상대
    # 팀 점수가 섞인다
    if tr.half_change and tr.before.outs == 2 and _scored_before_third_out(tr):
        return make("result", "reach", 0.5, merged=True)
    # 반 이닝을 건너뛰었어도 — 앞 공격 팀만 점수가 났고 보인 투구가 맞아 나갔고 해설이 안타라면
    # 그 점수는 3아웃 전 안타다(한국시리즈 2차전 4회말 2사 3루 '좌익수 앞에 떨어지는 안타' 뒤 6회초)
    # 새 반 이닝 첫 판독에 주자가 없고, 직전 상태 뒤 첫 투구 화면이 맞아 나간 것일 때만 — 새 반
    # 이닝의 안타·투구를 앞 반 이닝 득점의 근거로 쓰지 않게(독립 리뷰). 말도 직전 상태 뒤의 것만
    # 직전 상태를 만든 공(투구 순간이 직전 상태보다 앞)의 화면은 빼고 — 그 화면이 직전 상태가 보인
    # 0.3초 뒤에 끝나 첫 화면으로 잡혀 다음 공의 주자 일소 2루타를 못 봤다(2025 한국시리즈 2차전
    # 4회말: 2사 만루 볼넷 화면 뒤 문보경 2루타, 점수판은 5회말 1사에야)
    first = min((c for c in cues if c.kind in (IN_PLAY, NO_PLAY, VIEW_UNKNOWN)
                 and tr.before.t < c.t <= tr.t), key=lambda c: c.t, default=None)
    # 공이 안 맞은 그 화면만 빼고(맞아 나간 화면은 점수판을 늦게 읽어도 결정타일 수 있다), 대신
    # 들어온 화면의 공은 직전 상태가 아직 점수판에 있을 때 던진 것이어야 한다 — 다음 반 이닝의
    # 안타가 들어오지 않게(독립 리뷰)
    if first is not None and first.kind != IN_PLAY and _view_of_earlier_pitch(
            cues, first, tr.before.t):
        later = min((c for c in cues if c.kind in (IN_PLAY, NO_PLAY, VIEW_UNKNOWN)
                     and first.t < c.t <= tr.t), key=lambda c: c.t, default=None)
        on_board = max(tr.before.t, tr.before_seen if tr.before_seen is not None
                       else tr.before.t)
        pitch = (max((c.t for c in cues if c.kind == PITCH_SEEN and c.t <= later.t),
                     default=None) if later is not None else None)
        if later is not None and pitch is not None and tr.before.t < pitch <= on_board:
            first = later
    # 직전 상태 뒤 투구 화면이 하나도 없으면(안타를 다시보기로만 보여 줌) 해설만 — 새 반 이닝의
    # 투구가 아직 없으니 그 말은 앞 반 이닝 것이다(2025 플레이오프 1차전 3회초 2사 2루 '김영웅의
    # 적시타… 동점타' 뒤 3회말을 건너뛰고 4회초)
    if (tr.half_change and tr.before.outs == 2 and not any(a)
            and (first is None or first.kind == IN_PLAY)
            and _scored_before_third_out(tr, skipped=True)):
        told = [c for c in near if c.t > tr.before.t]
        if first is None:
            # 화면 단서가 없으면 말만 — 새 상태가 보이기 전의 말만, 폭투·포일·실책 득점이면 아니다
            # (독립 리뷰)
            told = [c for c in told if c.t <= tr.t]
            # 반 이닝을 건너뛰어 새 상태가 한참 뒤에 보이면 판정 시각 근처 창에는 그 플레이 말이
            # 없다
            # — 직전 상태가 마지막으로 보인 뒤 CAUGHT_SEC 안의 말도 본다(2025 플레이오프 2차전 4회초
            # 2사 1·3루 디아즈 적시 2루타 '안타요'·'2루타' 400~430초, 새 상태 457초)
            last_seen = max(tr.before.t, tr.before_seen if tr.before_seen is not None
                            else tr.before.t)
            told += [c for c in cues if c.kind == "speech" and c not in told
                     and last_seen < c.t <= min(tr.t, last_seen + CAUGHT_SEC)]
            if _speech(told, "폭투", "포일", "실책"):
                told = []
        hit = _hit_said(told)
        if hit:
            return make("result", "reach", 0.5, [hit, first], merged=True)
    # 1사에서 점수가 나고 반 이닝이 끝났다(아웃 둘) — 직전 상태 뒤 첫 투구 화면이 맞아 나갔고
    # 그 뒤 해설이 안타라면 그 투구가 적시타, 아웃 둘은 하이라이트가 건너뛴 것이다(2025 한국시리즈
    # 3차전 2회말 '좌익수 앞에 안타… 타점' 뒤 병살, 준플레이오프 1차전 4회초 '김지찬의 적시타' 뒤
    # 아웃 둘). 희생플라이·땅볼 타점일 수 있어 해설이 안타일 때만, 첫 화면이 맞아 나간 것일 때만
    # 첫 투구 화면은 직전 상태가 마지막으로 다시 읽힌 뒤부터 — 그 전 화면은 앞 타석 것이다
    # (준플레이오프 1차전: 613초 삼진 뒤 같은 상태가 623초에 다시 읽히고 623.6초 적시타)
    seen = max(tr.before.t, tr.before_seen if tr.before_seen is not None else tr.before.t)
    first_seen = min((c for c in cues if c.kind in (IN_PLAY, NO_PLAY, VIEW_UNKNOWN)
                      and seen < c.t <= tr.t), key=lambda c: c.t, default=None)
    talk_from = seen
    if first_seen is None:
        # 점수판이 늦게 바뀌어(주자가 홈을 밟을 때까지) 타구 뒤에도 직전 상태가 다시 읽혔다 — 직전
        # 상태가 보인 동안의 마지막 투구가 맞아 나갔고 그 뒤 새 상태까지 다른 투구가 없으면 그
        # 투구다(2025 플레이오프 2차전 3회초 1사 2·3루 김영웅 2타점 적시타 뒤 아웃 둘).
        # 직전 상태가 타석 도중 카운트(0-0 아님)라면 타구 직후(BOARD_LAG_SEC 안)에 처음 읽힌
        # 경우도 같은 타구다(2025 준PO 6회말 무사 1·2루 디아즈 적시타 — 0-0 새 타석은 제외).
        # 말은 그 투구를 덮는 조각부터
        mid_count = (tr.before.balls, tr.before.strikes) != (0, 0)
        lo = tr.before.t - BOARD_LAG_SEC if mid_count else tr.before.t
        last = max((c for c in cues if c.kind in (IN_PLAY, NO_PLAY, VIEW_UNKNOWN)
                    and lo < c.t <= seen), key=lambda c: c.t, default=None)
        # 그 뒤 다른 투구 순간이 있으면(파울 뒤 결정구의 화면 단서만 빠짐) 아니다(독립 리뷰)
        if (last is not None and last.kind == IN_PLAY and seen - last.t <= BOARD_LAG_SEC
                and not any(c.kind == PITCH_SEEN and last.t < c.t <= tr.t for c in cues)):
            first_seen, talk_from = last, last.t - ASR_LEAD
    next_view = (min((c.t for c in cues if c.kind in (IN_PLAY, NO_PLAY, VIEW_UNKNOWN)
                      and first_seen.t < c.t <= tr.t), default=tr.t)
                 if first_seen is not None else tr.t)
    if (tr.half_change and tr.before.outs in (0, 1) and first_seen is not None
            and first_seen.kind == IN_PLAY and _scored_before_third_out(tr, skipped=True)):
        # 직전 상태가 보인 때부터 다음 투구 화면(또는 새 상태)까지의 말 — 이닝 사이 화면이 길어
        # 판정 시각 근처 창 밖일 수 있다(준플레이오프 1차전: 적시타 해설 630초, 새 상태 652초).
        # 새 반 이닝에 주자가 이미 출루(any(a))했으면 새 반 이닝 말 유입을 막기 위해 CAUGHT_SEC로
        # 상한을 닫고, not_hit은 타구 시점을 덮는 조각까지 확인한다(독립 리뷰)
        told_end = (min(tr.t, next_view, first_seen.t + CAUGHT_SEC) if any(a)
                    else min(tr.t, next_view))
        told = [c for c in cues if talk_from < c.t <= told_end]
        not_hit_told = [c for c in cues if c.kind == "speech"
                        and c.t + piece > seen and c.t <= told_end]
        not_hit = (_speech(not_hit_told, *SF_WORDS) or _speech(not_hit_told, *NOT_HIT_WORDS)
                   or _dp_said(not_hit_told) or _outfield_catch(not_hit_told))
        hit = None if not_hit else _hit_said(told)
        if hit:
            return make("result", "reach", 0.5, [hit, first_seen], merged=True)

    # 한 플레이로 설명이 안 되면(여러 플레이가 한 전이로 합쳐짐) 종류를 말하지 않는다
    if not one_play(tr):
        # 같은 반 이닝에서 1·2루 주자만 있고 3루 주자 없이 득점이 나고 아웃 하나가 합쳐졌다
        # (적시타 + 못 본 아웃) — 3루 주자가 없어 희생플라이·내야 땅볼 1아웃 득점은 불가능하다.
        # 첫 타석 뒤 다음 투구 화면(next_view) 이전 말만 본다(PO 4차전 7회말 적시타, 독립 리뷰)
        if (not tr.half_change and tr.outs_made == 1 and tr.runs >= 1 and any(b) and not b[2]
                and first_seen is not None and first_seen.kind == IN_PLAY):
            told = [c for c in cues if talk_from < c.t <= next_view]
            not_hit_told = [c for c in cues if c.kind == "speech"
                            and c.t + piece > seen and c.t <= next_view]
            not_hit = (_speech(not_hit_told, *SF_WORDS) or _speech(not_hit_told, *NOT_HIT_WORDS)
                       or _dp_said(not_hit_told) or _outfield_catch(not_hit_told))
            hit = None if not_hit else _hit_said(told)
            if hit:
                return make("result", "reach", 0.5, [hit, first_seen], merged=True)
        # 삼진 + 못 본 아웃(한국시리즈 5차전 1회초 '무사 2-2 → 2사', 다음 타자도 2-2) — 보인 투구가
        # 2스트라이크에서 공이 안 맞았고 해설·장면이 삼진이면 그 타석은 삼진이다. 합쳐짐은 그대로
        # 주자가 움직였거나 점수가 났으면 출루가 섞였다 — 그 출루가 보인 투구일 수 있다(독립 리뷰)
        if tr.outs_made and tr.before.strikes == 2 and no_play and not tr.runs and b == a:
            k = _has(near, "swing_miss") or _has(near, "strikeout") or _speech(near, "삼진")
            # 해설이 말이 없어도 그 공을 휘둘렀으면 삼진이다 — 2스트라이크에서 휘두른 공이 안 맞아
            # 나갔는데 아웃이 늘었다(준플레이오프 2차전 2회초 '무사 0-2 → 2사', 헛스윙 다시보기)
            k = k or _swung_last_pitch(cues, no_play.t, tr.before.t)
            if k:
                return make("result", "strikeout", 0.5, [k, no_play], merged=True)
        # 출루·득점이 섞인 합쳐진 전이라도 구간 내 타구 화면(IN_PLAY)이 없고 관측된 투구가
        # 헛스윙(swung) + 공이 안 맞음(no_play) + 그 투구 범위 삼진 해설이면 관측된 플레이는
        # 삼진이다(2025 KS 3차전 6회초 삼진+출루, KS 4차전 5회초 밀어내기+삼진 실측).
        # no_play.t 기준 상한(CUE_AFTER)으로 뒤쪽 무관 멘트를 막고 낫아웃은 제외한다(독립 리뷰)
        if tr.outs_made == 1 and no_play and not any(
                c.kind == IN_PLAY and tr.before.t < c.t <= tr.t for c in cues):
            swung = _swung_last_pitch(cues, no_play.t, tr.before.t)
            k_scope = [c for c in near
                       if tr.before.t <= c.t <= min(tr.t, no_play.t + CUE_AFTER)
                       and c.t + piece > no_play.t]
            k_said = _speech(k_scope, "삼진")
            dts_in_scope = _speech(k_scope, "낫아웃", "낫 아웃") or _strike_three_miss(near)
            if swung and k_said and not dts_in_scope and not _has(near, "contact"):
                return make("result", "strikeout", 0.5, [k_said, swung, no_play], merged=True)
        return make("result", "out" if tr.outs_made else "reach", 0.5, merged=True)

    # 같은 타석 안의 주자 움직임 (카운트 유지 — 0-0 카운트면 리셋처럼 보여도 단서로 가른다)
    # 3루 주자보다 많이 들어온 득점은 투구 하나의 진루(보크·폭투·도루)로 안 난다 — 공이 맞아 나갔다
    # (한국시리즈 5차전: 1·2루 → 2·3루 + 1점 적시 2루타를 보크로 봤다)
    mid_pa = not tr.half_change and (
        not tr.count_reset or (tr.before.balls, tr.before.strikes) == (0, 0)
    ) and not _has(near, "contact") and (
        tr.runs <= int(b[2]) or bool(_speech(near, "폭투", "포일")))
    if mid_pa and tr.outs_made == 0 and b != a:
        # 보크(6.02(a))는 투구 없이 모든 주자가 한 베이스씩 — 볼카운트가 그대로다.
        # 폭투·포일·더블스틸도 같은 진루 모양이지만 투구가 있어 카운트가 바뀐다.
        same_count = (tr.before.balls, tr.before.strikes) == (tr.after.balls, tr.after.strikes)
        balk_cue = _speech(near, "보크") or _has(near, "pitcher_stops")
        if advanced_all_one_base(b, a) and balk_cue and (same_count or _speech(near, "보크")):
            return make("call", "balk", 0.5, [balk_cue, _speech(near, "보크")])
        steal_cue = _has(near, "slide") or _speech(near, "도루") or _late_board_slide(tr, cues)
        # '도루' 없이 뛴 말은 주자 하나가 간 전이에서만, 견제·악송구·실책 말이 없을 때 —
        # '1루 주자가 스타트가 좋은 선수라 견제를… 견제 악송구'는 도루가 아니다(독립 리뷰).
        # 카운트가 바뀌었는지는 안 본다 — 점수판이 카운트를 먼저 바꾸고 주자는 8초 뒤에
        # 옮겼다(2025 PO 3차전 4회초)
        if (steal_cue is None and single_runner_advance(b, a)
                and not _speech(near, *NOT_STEAL_RUN)):
            steal_cue = _steal_said(near)
        if single_runner_advance(b, a) and steal_cue and not _speech(near, "폭투", "포일"):
            # 세이프인데 태그가 닿아 보였다 — 베이스가 먼저였을 수도 있다. 관측만 남긴다
            seen = {"observed": OBSERVED_TAG_ON_SAFE} if _has(near, "slide_tag") else {}
            return make("steal", "steal", 0.5, [steal_cue, _speech(near, "도루")],
                        base=single_runner_advance(b, a), **seen)
        # 더블스틸 — 점수판이 카운트를 먼저 바꾸고 주자를 뒤에 옮겨 same_count일 때도
        # 이 전이 범위의 슬라이딩 또는 실제 도루 해설(예고·비명시 폭투 제외)이 있으면 더블스틸이다
        double = advanced_all_one_base(b, a) and sum(b) >= 2
        if double and not _speech(near, "폭투", "포일"):
            if not same_count:
                ds_cue = steal_cue
            elif any(w in c.text for c in near if c.kind == "speech"
                     for w in ("뒤로 빠", "공이 빠")):
                ds_cue = None
            else:
                ds_slide = next((c for c in near if c.kind == "slide" and c.t > tr.before.t), None)
                ds_said = next(
                    (c for c in near if c.kind == "speech" and _speech([c], "도루") is not None
                     and not any(w in c.text for w in NOT_STEAL_CALL)),
                    None,
                )
                ds_cue = ds_slide or ds_said or _late_board_slide(tr, cues)
            if ds_cue is not None:
                ds_word = next(
                    (c for c in near if c.kind == "speech" and _speech([c], "도루") is not None
                     and not any(w in c.text for w in NOT_STEAL_CALL)),
                    None,
                )
                extra = {"same_count_double": True} if same_count else {}
                return make("steal", "steal", 0.5, [ds_cue, ds_word], double=True, **extra)
        # 폭투·포일(9.13)은 투구가 있었다 — 카운트가 그대로면(점수판이 늦게 바뀐 경우) 확신을 낮춘다
        prior = 0.4 if same_count else 0.5
        wp = _speech(near, "폭투")
        if wp:
            return make("call", "wild_pitch", prior, [wp])
        pb = _speech(near, "포일")
        if pb:
            return make("call", "passed_ball", prior, [pb])
        if advanced_all_one_base(b, a) and same_count:  # 모양은 보크인데 단서가 없다
            return make("call", "balk", 0.3)
        if not tr.count_reset:
            return make("call", "runner", 0.4)
    if mid_pa and tr.outs_made == 1 and runner_removed(b, a):
        caught = _has(near, "slide") or _speech(near, "도루", "견제")
        if caught:
            return make("steal", "caught_stealing", 0.5, [caught], caught=True)

    # 2사에서 주자가 견제·도루로 잡혀 반 이닝이 끝났다 — 반 이닝이 바뀐 전이엔 새 주자 모양이 없어
    # 위 규칙(주자가 사라짐)을 못 쓴다. 직전 상태 무렵 해설이 견제사·도루 실패를 말했고, 그 뒤에
    # 공이 맞아 나간 화면도 삼진 단서도 없을 때만(준플레이오프 2차전 3회초 '1루 견제 아웃 …
    # 마지막 아웃 카운트'). 그 말은 앞의 둘째 아웃(견제사) 이야기일 수도 있다 — 직전 상태 무렵의
    # 태그·슬라이딩이 보였거나 같은 말이 반 이닝이 끝났다고 할 때만(독립 리뷰)
    if tr.half_change and tr.before.outs == 2 and tr.outs_made == 1 and any(b):
        around = [c for c in cues
                  if tr.before.t - ASR_LEAD <= c.t <= min(tr.t, tr.before.t + CAUGHT_SEC)]
        said = _speech(around, *CAUGHT_WORDS)
        # '도루 실패' 낱말 없이 '주자가 뜁니다… 2루에서 아웃'(받아쓰기 '1호 1호에서 아우')이라도
        # 미끄러진 주자에게 태그가 보였으면 같은 말이다(2025 준PO 2차전 7회초 3아웃)
        # 그 태그가 직전 상태를 만든 도루 성공일 수도 있다 — 뛴 말로 낼 때는 직전 상태 뒤에 공이
        # 맞아 나간 화면이 아예 없고(3아웃이 타구가 아님) '세이프' 말이 없을 때만(독립 리뷰)
        touched = next((c for c in around if c.kind == "slide_tag"
                        and c.t >= tr.before.t - CAUGHT_TAG_LEAD), None)
        if said is None and touched is not None and not any(
                c.kind == IN_PLAY and tr.before.t < c.t <= tr.t for c in cues):
            go = next((c for c in around if c.kind == "speech" and RUNNER_GO.search(c.text)
                       and "세이프" not in c.text and "세잎" not in c.text), None)
            said = go
        batted = any(c.kind == IN_PLAY and c.t > tr.before.t for c in around)
        # 2스트라이크에서 공이 안 맞아 나갔거나 헛스윙이 보였으면 삼진이 먼저다(아래 타석 결과)
        k_seen = (_speech(around, "삼진") or _has(around, "swing_miss")
                  or _has(around, "strikeout") or (tr.before.strikes == 2 and no_play))
        tag = next((c for c in around if c.kind in ("slide_tag", "slide", "pickoff_throw")
                    and c.t >= tr.before.t - CAUGHT_TAG_LEAD), None)
        over = said is not None and any(w in said.text for w in INNING_OVER_WORDS)
        if said and not batted and not k_seen and (tag or over):
            return make("steal", "caught_stealing", 0.5, [said, tag], caught=True)

    # 타석 결과
    if tr.outs_made == 2:
        k = _speech(near, "삼진") or _has(near, "swing_miss") or _has(near, "strikeout")
        if tr.before.strikes == 2 and k and not _dp_said(near):
            # 삼진 + 도루 실패(스트라이크 아웃 스로 아웃) — 병살타 카드를 띄우면 틀린 설명이 된다
            return make("result", "strikeout", 0.5, [k])
        # 판정 시각 근처 말만 — 플레이 전의 '병살 노려야죠'를 병살로 받지 않는다(독립 리뷰)
        dp = _dp_said(near)
        if tr.half_change and not dp:
            # 반 이닝이 바뀐 전이는 새 상태가 이닝 사이 화면 뒤에야 보여 병살 해설이 창 끝에
            # 걸린다 — 창과 겹치는 받아쓰기 조각까지 본다(조각 시각은 시작이라 말은 ASR_LEAD까지
            # 뒤에 있다. 2025 플레이오프 1차전 4회말 1사 1·3루 병살타: 조각 660초, 창 661초부터).
            # 창보다 앞선 플레이 전의 '병살 노려야죠'는 그대로 안 본다. 직전 상태보다 ASR_LEAD 넘게
            # 앞선 조각도 — 직전 상태가 보이기 전의 말은 앞 플레이 것이다(독립 리뷰)
            lo = max(tr.t - window[0], tr.before.t) - ASR_LEAD
            dp = _dp_said([c for c in cues if lo < c.t <= tr.t])
        if tr.half_change and not dp and not tr.lost_runner:
            # 바로 다음 반 이닝이 0사 빈 베이스·무득점으로 시작했고, 직전 상태가 1사 1루 포함
            # (포스 병살 상황)이며 그 사이 투구 화면이 단 하나의 인플레이 타구뿐이면 한 타석
            # 병살이다(2025 PO 1·3·4차전·WC 1차전·조정용 실측 — 병살 송구 0.3~3.4초 동안 직전
            # 점수판이 유지되므로 seen - views[0].t < BOARD_LAG_SEC까지 허용, 그보다 긴 파울
            # 재판독·1사 3루 단독·2사 견제사/도루실패·무득점 안타·선행/후속 투구·K마크는 제외)
            nxt = ((tr.before.inning, "bot") if tr.before.half == "top"
                   else (tr.before.inning + 1, "top"))
            views = [c for c in cues if c.kind in (IN_PLAY, NO_PLAY, VIEW_UNKNOWN)
                     and tr.before.t < c.t <= tr.after.t
                     and not _thrown_before(cues, c.t, tr.before.t)]
            unique_t = {c.t for c in views}
            interval = [c for c in cues if tr.before.t < c.t <= tr.after.t]
            caught_or_k = (
                any(c.kind in ("pickoff_throw", K_MARK) for c in interval)
                or _speech(interval, *CAUGHT_WORDS) is not None
                or _hit_said(interval) is not None
            )
            end_state = (
                ((tr.after.inning, tr.after.half) == nxt and tr.after.outs == 0)
                or (tr.after.inning == tr.before.inning and tr.after.half == tr.before.half
                    and tr.after.outs == 3)
            )
            single_in_play = (
                tr.runs == 0 and tr.before.outs == 1 and b[0]
                and end_state and not any(a)
                and len(unique_t) == 1
                and all(c.kind == IN_PLAY for c in views)
                and seen - views[0].t < BOARD_LAG_SEC
                and not caught_or_k
                and sum(1 for c in interval if c.kind == PITCH_SEEN and c.t <= views[0].t) <= 1
                and not any(c.kind == PITCH_SEEN and views[0].t < c.t <= tr.after.t
                            for c in cues)
                and not any(c.kind == VIEW_START and views[0].t < c.t <= tr.after.t - VIEW_GAP
                            for c in cues)
            )
            if single_in_play:
                return make("result", "double_play", 0.5, [views[0]])
            # 이닝이 바뀐 전이의 아웃 둘은 하이라이트에선 대개 여러 플레이가 합쳐진 것이다
            return make("result", "out", 0.5, merged=True)
        return make("result", "double_play", 0.8, [dp])
    if tr.outs_made == 3:  # 판독 누락으로도 생긴다 — 해설이 있을 때만 삼중살
        tp = _speech(near, *TRIPLE_WORDS)
        if tp:
            return make("result", "triple_play", 0.6, [tp])
        # 무사에서 삼중살 없이 이닝이 바뀐 전이(득점 0·새 이닝 빈 베이스)인데 관절 단서가 있는
        # 영상에서 그 사이 투구·화면 시작·삼진 표시가 전혀 없고 _merge_split 병합이 아니면
        # 하이라이트 편집 점프다 — 가짜 아웃을 내지 않는다(PO 4차전 3건·준PO 3차전·2025 KS 2차전)
        has_pose = any(c.kind in (IN_PLAY, NO_PLAY, VIEW_UNKNOWN, PITCH_SEEN) for c in cues)
        if (tr.half_change and tr.runs == 0 and tr.after.outs <= 1 and not any(a)
                and tr.t == tr.after.t and has_pose
                and not any(c.kind in (IN_PLAY, NO_PLAY, VIEW_UNKNOWN, PITCH_SEEN, K_MARK)
                            and tr.before.t < c.t <= tr.after.t for c in cues)
                and not any(c.kind == VIEW_START
                            and tr.before.t < c.t <= tr.after.t - VIEW_GAP for c in cues)):
            return None
    if tr.outs_made == 1 and tr.runs >= 1 and tr.before.outs <= 1:  # 9.08(d) 2아웃 전
        # 직전 상태가 보인 뒤 ~ 새 상태가 보인 뒤 6초의 강한 말(희생플라이·태그업) — 늦게 반영된
        # 득점을 합친 전이는 새 상태가 아웃보다 뒤에 보였다(PO 2차전). 앞 플레이 '태그업'은 안 본다.
        # 점수판이 타구 직후(BOARD_LAG_SEC) 직전 카운트를 재판독(_lag_in_play, view 없음)한 경우에
        # 한해, 그 지연 타구와 직전 상태를 함께 덮는 고정 ASR_LEAD(10초) 조각만 허용한다(독립 리뷰)
        lag_play = None if view is not None else _lag_in_play(cues, tr)
        sf_play = in_play or lag_play
        told = [c for c in cues if c.t <= max(tr.t, tr.after.t) + CUE_AFTER
                and (c.t > tr.before.t
                     or (lag_play is not None and c.t <= lag_play.t < c.t + ASR_LEAD
                         and c.t + ASR_LEAD > tr.before.t))]
        sf = (_has(near, "deep_fly") or _speech(near, *SF_WORDS) or _speech(between, *SF_WORDS)
              or _speech(told, *SF_STRONG)
              or (b[2] and (_outfield_catch(near) or _outfield_catch(told))))
        if sf:
            return make("result", "sac_fly", 0.5, [sf])
        # 만루에서 3루 주자만 들어오고 1·2루 주자가 그대로 — 땅볼이면 주자 모두 포스로 뛴다(타자가
        # 1루에서 아웃이면 '주자 셋 진루' 011, 2루 포스아웃이면 101). 공이 잡혔고 3루 주자가
        # 태그업했다. 1·3루는 '2루 포스아웃 + 타자 1루 + 득점'(야수선택)과 모양이 같아 안 본다
        held = b == (True, True, True) and a == (True, True, False) and tr.runs == 1
        if held and sf_play and not tr.half_change and one_play(tr):
            return make("result", "sac_fly", 0.4, [sf_play], shape=True)
    if tr.outs_made == 1 and b == a and not tr.half_change:
        iff = _speech(near, "인필드플라이", "인필드 플라이") or _has(near, "infield_popup")
        if iff and b[0] and b[1] and tr.before.outs <= 1:  # 5.09(a)(5) 무사·1사 1·2루/만루
            return make("call", "infield_fly", 0.4, [iff, _speech(near, "인필드")])
    if tr.outs_made == 0 and tr.count_reset and a[0]:
        # 볼넷·사구는 밀려난 주자만 간다 — 모양이 안 맞으면 공이 맞아 나간 출루다(낫아웃은 예외)
        forced = forced_to_first(b, a, tr.runs)
        # 공이 맞아 나갔으면(넓은 경기장 화면) 볼넷이 아니다 — 해설의 '볼넷'은 다른 타석 말이다.
        # 점수판이 타구 뒤에야 직전 상태로 처음 읽혔어도 같다(_lag_in_play). 마지막 공을 그냥
        # 보냈으면(관절) 넓은 화면은 타구가 아니다 — 볼넷 뒤 밀려 가는 주자를 비춘다(2025 준PO
        # 2차전 5회말 2사 1루 최정 3-2 볼넷이 '출루')
        took = _took_last_pitch(near, tr.t, tr.before.t)
        # 같은 공일 때만 — '그냥 보냄'이 넓은 화면보다 앞이고 사이에 다른 투구가 없어야 한다(느린
        # 다시보기의 '안 침'·앞 공의 '안 침'이 안타를 볼넷으로 바꾸지 않게, 독립 리뷰)
        same_pitch = (took is not None and in_play is not None and took.t <= in_play.t
                      and not any(c.kind == PITCH_SEEN and took.t < c.t < in_play.t
                                  for c in cues))
        swung = _swung_last_pitch(near, tr.t, tr.before.t)
        hbp_cue = _has(near, "hit_by_pitch") if forced else None
        hbp_speech = _hbp_speech(near, tr.runs) if forced else None
        # 3볼에서 1루 주자가 밀려 가는 장면이 점수판 갱신 도중 넓은 화면(in_play.t > tr.t,
        # _in_progress_view)으로 잡혔고, 배트를 휘두르지 않았으며(not swung, not contact)
        # 사구 단서가 없고 현재 투구 순간(pitch_t)을 덮는 이 타석 해설(tr.before.t 이후,
        # tr.t 뒤 조각은 다음 타석 투구 전만)이 타구·안타 말 없이 볼넷을 명시했으면 볼넷이다
        wide_walk = None
        if (in_play is not None and in_play.t > tr.t and not same_pitch
                and forced and b[0] and tr.before.balls == 3
                and not swung and not _has(near, "contact") and not _lag_in_play(cues, tr)
                and hbp_cue is None and hbp_speech is None):
            pitch_t = max(
                (p.t for p in cues if p.kind == PITCH_SEEN and tr.before.t < p.t <= in_play.t),
                default=tr.before.t,
            )
            strict_pa = [
                c for c in near if c.kind == "speech"
                and tr.before.t <= c.t <= tr.t + CUE_AFTER
                and c.t + piece > pitch_t
                and not (c.t > tr.t and any(
                    p.kind in (PITCH_SEEN, VIEW_START) and tr.t < p.t < c.t + piece
                    for p in cues
                ))
            ]
            cand_w = _walk_speech(strict_pa, tr.runs, tr.before.strikes)
            if (cand_w is not None
                    and not any(w in cand_w.text for w in NOT_WALK_CALL)
                    and _hit_said(strict_pa) is None
                    and not any(HIT_BODY.search(c.text) for c in strict_pa)
                    and not any(w in c.text for c in strict_pa for w in NOT_WALK_PLAY)):
                wide_walk = cand_w
        played = None if (same_pitch or wide_walk is not None) else in_play
        walk_speech = None if played or _lag_in_play(cues, tr) or not forced else (
            wide_walk or _walk_speech(near, tr.runs, tr.before.strikes) or _has(near, "ball_four"))
        batted = _has(near, "contact") or swung or played
        # 연속 4사구(볼넷 직후 다음 타자 사구)·이닝 요약('볼넷 2개, 몸에 맞는 공 1')에서
        # 서로 다른 조각에 이 타석 범위의 볼넷 말이 사구 말보다 먼저 나오고, 사구 말이 새 상태
        # 이후이거나 다음 타석 투구를 덮는 조각이면 3볼 볼넷이 우선한다 — 앞 타자 볼넷이 뒤 타자
        # 사구 말을 소비해 연쇄 오판되는 것도 막는다. 동일 조각·투구 전 사구 말은 사구 유지
        # (독립 리뷰: 먼저 타석 범위로 거른 뒤 매칭, 경고·가정 표현과 투구 내 실제 3볼 사구 보호)
        pa_near = [c for c in near if c.t >= tr.before.t - ASR_LEAD]
        walk_in_pa = None if played or _lag_in_play(cues, tr) or not forced else (
            wide_walk or _walk_speech(pa_near, tr.runs, tr.before.strikes)
            or _has(near, "ball_four"))
        next_pa_hbp = hbp_speech is not None and (
            hbp_speech.t >= tr.t
            or any(c.kind in (PITCH_SEEN, VIEW_START)
                   and tr.t < c.t < hbp_speech.t + piece for c in cues))
        walk_first = (tr.before.balls == 3 and not batted and walk_in_pa is not None
                      and not any(w in walk_in_pa.text for w in NOT_WALK_CALL)
                      and next_pa_hbp and walk_in_pa.t < hbp_speech.t)
        hbp = hbp_cue or (None if walk_first else hbp_speech)
        if hbp:
            return make("result", "hbp", 0.5, [hbp])
        dts = _strike_three_miss(near) or _speech(near, "낫아웃", "낫 아웃")
        # 낫아웃은 1루가 비었거나 2아웃일 때만(5.09(a)(3)). 2스트라이크가 보였으면 확신도를 더 준다
        if dts and dts_possible(tr.before):
            prior = 0.5 if tr.before.strikes == 2 else 0.3
            return make("call", "dropped_third_strike", prior,
                        [dts, _speech(near, "낫아웃", "낫 아웃")])
        if forced and tr.before.balls == 3 and not batted:
            return make("result", "walk", 0.6,
                        [walk_in_pa or walk_speech, took, no_play])
        # 3볼에서 휘둘렀는데 1루 — 안타거나, 심판이 체크스윙을 '안 돌았다'로 본 볼넷이다
        seen = {"observed": OBSERVED_SWING_ON_BALL_FOUR} if tr.before.balls == 3 and swung else {}
        if walk_speech:
            return make("result", "walk", 0.5, [walk_speech], **seen)
        if seen:
            # 휘둘렀는데 투구 뒤 클로즈업(공이 안 맞음)이면 안타가 아니다 — 체크스윙을 '안 돌았다'로
            # 본 볼넷이다(KS1 3-0 볼넷이 '출루'로, 2026-11-09)
            if forced and no_play:
                return make("result", "walk", 0.5, [no_play], **seen)
            return make("result", "reach", 0.5, [swung], **seen)
        # 볼 셋 전이라도 직전 상태가 마지막으로 보인 뒤(before_seen) 끝난 투구 화면이 모두
        # 공이 안 맞았고(IN_PLAY·스윙 0회) 그 투구 수만으로 볼 넷을 채울 수 있으면(2-2 뒤
        # 안 맞은 투구 둘 — 2025 PO 3차전 8회말) 볼넷으로 추정한다(inferred=True — 해설이
        # 사구·몸 맞음을 말하면 해설 쪽이 우선한다, 독립 리뷰)
        seen_t = max(tr.before.t, tr.before_seen if tr.before_seen is not None else tr.before.t)
        any_in_play = any(c.kind == IN_PLAY and tr.before.t < c.t <= tr.t for c in cues)
        thrown = max(sum(1 for c in cues if c.kind in kinds and tr.before.t < c.t <= tr.t)
                     for kinds in ((IN_PLAY, NO_PLAY, VIEW_UNKNOWN), (PITCH_SEEN,)))
        # '발에 맞고 파울'·'타구가 다리에 맞고'는 사구가 아니다(독립 리뷰). 직전 상태 전에
        # 끝난 앞 타석 조각은 piece 기준으로 걸러낸다
        body = next((c for c in cues if c.kind == "speech" and HIT_BODY.search(c.text)
                     and not any(w in c.text for w in NOT_HBP_WORDS)
                     and c.t + piece > tr.before.t and c.t <= tr.t + CUE_AFTER), None)
        if forced and no_play and not any_in_play and tr.before.balls < 3 and body is None:
            end_t = max(tr.t, no_play.t)
            pa_views = [c for c in cues if c.kind in (IN_PLAY, NO_PLAY, VIEW_UNKNOWN)
                        and seen_t < c.t <= end_t and not _thrown_before(cues, c.t, seen_t)]
            pa_swing = any(c.kind == "swing" and seen_t < c.t <= end_t for c in cues)
            if (not pa_swing and pa_views and all(c.kind == NO_PLAY for c in pa_views)
                    and tr.before.balls + len({c.t for c in pa_views}) >= 4):
                return make("result", "walk", 0.4, [no_play], inferred=True)
        # 볼 셋 전·스트라이크 둘 전에 공이 안 맞았는데 1루 — 몸에 맞는 공으로 추정한다(낫아웃은
        # 2스트라이크; 카운트 누락 볼넷일 수 있어 inferred=True — 해설이 볼넷이면 정제 허용)
        if forced and no_play and tr.before.balls < 3 and tr.before.strikes < 2:
            return make("result", "hbp", 0.5, [no_play], inferred=True)
        # 2스트라이크면 낫아웃일 수도 있다 — 해설이 몸 어디에 맞았다고 했고 그 공을 휘두르지 않았을
        # 때만(준플레이오프 2차전 4회말 2-2 '지금 팔에 맞았습니다'). 직전 상태 뒤에 던진 공으로
        # 볼 넷을 채울 수 있으면(2-2 뒤 투구 화면 둘 — PO 3차전 8회말 볼넷) 말하지 않는다
        if (forced and no_play and tr.before.strikes == 2 and not swung
                and body is not None and tr.before.balls + thrown <= 3):
            return make("result", "hbp", 0.5, [body, no_play])
    if tr.outs_made == 1 and tr.before.strikes == 2:
        miss = _strike_three_miss(near)
        dts = _speech(near, "낫아웃", "낫 아웃")
        if tr.half_change and not dts and not _has(near, "contact"):
            # 반 이닝이 바뀐 전이는 이닝 사이 화면이 길어 낫아웃 해설이 near 창(20초) 앞일 수 있다
            # — 직전 상태를 덮는 조각부터 CAUGHT_SEC/next_view 안까지만 본다(건너뛴 이닝 누수 차단,
            # 독립 리뷰). 낫아웃 1루 송구는 넓은 화면(IN_PLAY)이 정상이므로 IN_PLAY는 빼지 않는다
            dts_end = min(tr.t, next_view, seen + CAUGHT_SEC)
            dts = _speech(
                [c for c in cues if c.kind == "speech" and c.t + piece > tr.before.t
                 and c.t <= dts_end], "낫아웃", "낫 아웃")
        if (miss or dts) and dts_possible(tr.before):  # 낫아웃 상황이었지만 1루에서 아웃
            return make("call", "dropped_third_strike", 0.5, [miss, dts], out=True)
        # 공이 맞아 나갔으면 삼진이 아니다 — 해설의 '삼진'은 앞 타자 말일 수 있다
        # 점수판 삼진 표시가 이 전이 안에 떴으면 그것을 먼저 근거로 — 해설의 '삼진' 한 마디는 삼진
        # 하나만 설명해(_judge_spending_words) 표시로 충분한 삼진이 말을 쓰면 다음 삼진이 말을 못
        # 쓴다(2025 준PO 2차전 1회초: 이재현 삼진이 김성윤의 '루킹 스트라이크 아웃'을, 김성윤 삼진이
        # 구자욱의 '스윙! 삼진!'을 써 구자욱 삼진 3아웃이 '아웃')
        # 직전 상태가 보이고 K_MARK_LAG 안에 뜬 표시는 앞 전이(그 상태를 만든 삼진)의 것이다 —
        # 아웃을 먼저 올리고 1초 뒤 표시를 띄우는 판(2025 와일드카드 2차전 2회말: 김헌곤 삼진 표시가
        # 다음 이재현 뜬공을 삼진으로)
        mark = next((c for c in near if c.kind == K_MARK
                     and tr.before.t + K_MARK_LAG < _mark_start(cues, c) <= tr.t + K_MARK_LAG),
                    None)
        k = None if in_play else (
            _has(near, "swing_miss") or _has(near, "strikeout") or mark or _speech(near, "삼진")
            or next((c for c in near if c.kind == "speech" and c.t > tr.before.t - ASR_LEAD
                     and SWING_CALL.search(c.text)
                     and not any(w in c.text for w in NOT_SWING_CALL)), None))
        if k:
            return make("result", "strikeout", 0.5, [k])
        took = _took_last_pitch(near, tr.t, tr.before.t)
        # 안 쳤는데 아웃 — 3스트라이크뿐이다. 주자가 움직였으면 다른 플레이가 섞였다(홈스틸 실측)
        # 3아웃이면 점수판이 주자를 지운다 — 이닝이 바뀌었으면 주자 모양은 보지 않는다.
        # 주자가 그대로이고 무득점에 1아웃이면 타자 아웃이 확정이므로 다음 타자 카운트(1-2 등)로
        # count_reset이 False여도 삼진이다(준PO 3차전 0-2→1-2, PO 5차전 1-2→1-2 실측).
        # 단, count_reset이 False일 때는 다음 타자 투구가 섞였을 수 있어 전이 구간에 타구(IN_PLAY)가
        # 없고 투구·화면이 1개 이하일 때만 허용한다(독립 리뷰)
        same_bases = b == a or tr.half_change
        views_in = [c for c in cues if c.kind in (IN_PLAY, NO_PLAY, VIEW_UNKNOWN)
                    and tr.before.t < c.t <= tr.t]
        pitches_in = [c for c in cues if c.kind == PITCH_SEEN
                      and tr.before.t < c.t <= tr.t]
        single_unbatted = (not any(c.kind == IN_PLAY for c in views_in)
                           and len(views_in) <= 1 and len(pitches_in) <= 1)
        can_infer_k = tr.count_reset or tr.half_change or single_unbatted
        if took and not in_play and same_bases and not tr.runs and can_infer_k:
            return make("result", "strikeout", 0.5, [took], looking=True)
        # 2스트라이크에서 공이 안 맞았는데 아웃 — 삼진이다(휘둘렀는지는 모른다)
        if no_play and same_bases and not tr.runs and can_infer_k:
            return make("result", "strikeout", 0.5, [no_play])
    any_in_play = any(c.kind == IN_PLAY and tr.before.t < c.t <= tr.t for c in cues)
    if (tr.outs_made == 1 and tr.before.strikes < 2 and not in_play and not any_in_play
            and not tr.runs and (b == a or tr.half_change)):
        # 직전 판독이 타석 시작(0-0)이라 2스트라이크를 못 봤다 — 보인 투구가 휘둘렀는데
        # 공이 안 맞았고(또는 못 가름이고 in_play가 아님)
        # 해설이 삼진이면 삼진이다(한국시리즈 5차전 2회말 '탈삼진'이 '아웃'으로). 둘 다 있어야 한다.
        # 주자가 그대로인데 아웃이 늘었고 공이 안 맞았으니 타자 아웃이다 — 새 판독은 다음 타자의
        # 카운트(0-1)라 '카운트가 0-0으로'는 따지지 않는다
        last_view = max((c for c in cues if c.kind in (IN_PLAY, NO_PLAY, VIEW_UNKNOWN)
                         and tr.before.t < c.t <= tr.t), key=lambda c: c.t, default=None)
        view_t = no_play.t if no_play is not None else (
            last_view.t if last_view is not None else tr.t)
        swung = _swung_last_pitch(cues, view_t, tr.before.t)
        # 스윙 직후 짝 화면이 IN_PLAY이면(tr.t 직후 화면 등) 타구 아웃이므로 삼진 제외(독립 리뷰)
        if swung is not None:
            own_view = min((c for c in cues if c.kind in (IN_PLAY, NO_PLAY, VIEW_UNKNOWN)
                            and c.t >= swung.t), key=lambda c: c.t, default=None)
            if own_view is not None and own_view.kind == IN_PLAY and not any(
                    c.kind == PITCH_SEEN and swung.t < c.t < own_view.t for c in cues):
                swung = None
        # 직전 상태 전의 '삼진'은 앞 타자 말이다. 공이 맞은 단서가 있으면 아니다(독립 리뷰).
        # 받아쓰기는 조각(10초) 시작 시각에 찍힌다 — 직전 상태가 보인 순간을 품은 조각은 이
        # 타석의 말도 담는다(준플레이오프 3차전: 상태 471초 '2-1', '여섯 번째 탈삼진' 조각 470초).
        # 직전 상태가 이미 타석 중간(카운트가 0-0 아님)이고 no_play가 확인됐을 때만 역추적 허용
        # (VIEW_UNKNOWN 완화 경로에서는 앞 타석 미소비 삼진 해설 누수 차단 — 독립 리뷰)
        mid_pa = tr.before.strikes >= 1  # 회상('삼진 여섯 개째')을 덜 받게 — 독립 리뷰
        # 직전 상태가 보인 순간에 시작한 조각은 그 뒤의 말이다(2025 플레이오프 2차전 5회초: 상태
        # 500.0초 0-0, '신상진' 조각 500.0초 — 하이라이트가 카운트를 건너뛰고 2-2 삼진).
        # VIEW_UNKNOWN 완화 경로(no_play 없음)에서는 새 상태(tr.t) 뒤의 다음 타자·이닝 말도
        # 받지 않는다(KS1 594.8초: 3아웃 뒤 다음 이닝 선두 타자 삼진 말 유입 방지)
        in_window = [c for c in near
                     if (tr.before.t <= c.t <= tr.t if no_play is None
                         else c.t >= tr.before.t or (mid_pa and tr.before.t - c.t < ASR_LEAD))]
        # 해설이 낫아웃이라 했다 — 3스트라이크를 포수가 놓쳐 태그·1루 송구로 아웃이다(2025
        # 플레이오프 4차전 8회초 노시환 '낫아웃 상태로 태그하면서', 직전 판독이 1-1이라
        # 2스트라이크를 못 봄). '삼진'과 같은 조각에 함께 나오므로 삼진보다 먼저 본다.
        # 스윙이나 포수 놓침 단서가 함께 있어야 — 앞 타자 해설 누수·회상 멘트를 막는다(독립 리뷰).
        # 1루가 비었거나 2아웃일 때만(5.09(a)(3))
        miss = _strike_three_miss(near)
        dts = _speech(in_window, "낫아웃", "낫 아웃")
        if no_play and dts and (swung or miss) and dts_possible(tr.before) and not _has(
                near, "contact"):
            return make("call", "dropped_third_strike", 0.5, [dts, swung, miss], out=True)
        k = _speech(in_window, "삼진")
        if swung and k and not _has(near, "contact"):
            return make("result", "strikeout", 0.5, [k, swung])
        # 말이 없어도 — 휘둘렀는데 공이 안 맞은(투구 뒤 클로즈업) 공 뒤에 주자 그대로 타자만
        # 아웃이면 3스트라이크다. 점수판은 하이라이트가 건너뛴 공 때문에 2스트라이크를 못 보였을
        # 뿐이다. 그 스윙이 다음 타자 공일 수 있어 — 휘두른 공은 그 타자에게 스트라이크를 남기므로 —
        # 새 상태가 0스트라이크(다음 타자가 휘두른 적 없음)이거나 반 이닝이 바뀐 때만 본다.
        # 전이 안에 본 투구가 그 하나뿐이어야 한다(앞 공 스윙에 뒤 공 타구가 섞이지 않게).
        # 클로즈업은 투구 QUICK_CLOSE_SEC 안에 와야 한다 — 늦은 클로즈업은 공을 따라간 투구 화면 뒤
        # 수비수 얼굴일 수 있다(2025 PO 4차전 6회초 중견수 뜬공 3.1초). 그 공과 다음 조각 해설이
        # 타구·번트를 말하면 공이 맞은 것이다(한국시리즈 2차전 3회말 번트 2루 포스아웃 — 번트는
        # 스윙·클로즈업으로 잡힌다).
        # (2025 준PO 4차전 8회초 한유섬·2025 준PO 1차전 6회말 에레디아·PO 3차전 5회초 — 해설에
        # '삼진'이 안 잡힘)
        # 그 스윙 투구 화면은 직전 상태를 마지막으로 읽은 뒤에 시작했어야 한다 — 같은 화면 안에서
        # 읽은 카운트(1스트라이크 등)는 그 공 직전 카운트라 그 공이 3스트라이크일 수 없다(건너뛴
        # 공이 없다). 주자가 미끄러져 들어오거나 태그됐으면 반 이닝을 끝낸 아웃이 도루 실패·견제사일
        # 수 있다(독립 리뷰)
        pitches_in = [c for c in cues if c.kind == PITCH_SEEN and tr.before.t < c.t <= tr.t]
        last_read = max(tr.before.t,
                        tr.before_seen if tr.before_seen is not None else tr.before.t)
        new_shot = swung is not None and any(
            c.kind == VIEW_START and last_read < c.t < swung.t for c in cues)
        runner_play = any(c.kind in ("slide", "slide_tag", "pickoff_throw")
                          and tr.before.t < c.t <= tr.t for c in cues)
        if (swung and no_play is not None and no_play.t - swung.t <= QUICK_CLOSE_SEC
                and len(pitches_in) <= 1 and new_shot and not runner_play
                and (tr.half_change or tr.after.strikes == 0)
                and not _has(near, "contact")
                and not _speech([c for c in cues if c.kind == "speech"
                                 and swung.t - piece < c.t <= swung.t + piece], *BATTED_WORDS)):
            return make("result", "strikeout", 0.5, [swung, no_play], inferred=True)
    # 직전 상태가 보이기 전의 다이빙은 앞 플레이(다시보기)다 — 외야 다이빙 캐치 다시보기가 다음
    # 타석 땅볼·안타를 '몸을 던진 수비'로 만들었다(삼성-LG, 2026-11-08)
    dive = _has([c for c in near if c.t > tr.before.t], "dive")
    if dive and not tr.runs and not b[0]:
        # 1루가 비어 있어야 아웃이 타자의 것이다 — 1루 주자가 있으면 '주자 포스아웃 + 타자 1루'와
        # '타자 아웃 + 주자 그대로'가 점수판에서 같은 모양이다
        # 이닝이 바뀌었는데 새 이닝에 주자가 있으면 새 이닝 플레이까지 합쳐진 전이다(하이라이트)
        batter_out = (b == a and not tr.half_change) or (
            tr.half_change and not any(b) and not any(a))
        if tr.outs_made == 1 and batter_out:  # 몸을 던져 타자를 잡았다
            return make("call", "dive_out", 0.5, [dive])
        reached = a[0] and tr.runners_after == tr.runners_before + 1
        if tr.outs_made == 0 and reached and not tr.half_change:  # 몸을 던졌는데 타자가 살았다
            return make("call", "dive_hit", 0.5, [dive])
    # 나머지 타석 결과는 종류를 모른다 — 상태는 반영하되 카드는 띄우지 않는다
    if tr.count_reset or tr.half_change or tr.outs_made or tr.runs:
        return make("result", "out" if tr.outs_made else "reach", 0.5)
    return None


GAME_END_SEC = 120.0  # 마지막 점수판 뒤 이 안의 투구만 마지막 타석으로 본다
SPLIT_SEC = 25.0  # 점수판이 아웃과 득점을 나눠 반영하는 간격(하이라이트 실측 11·21초)
HR_TALK_SEC = 20.0  # 홈런 말을 새 점수판 뒤 이만큼까지 듣는다(다시보기)
NEW_HALF_LEAD = 3.0  # 새 반 이닝 첫 투구의 스윙이 그 투구 화면 단서보다 앞서는 시간(실측 약 1초)
OUTS_SPLIT_SEC = 8.0  # 병살 아웃을 하나씩 올리는 간격(실측 4초) — 다음 투구까지는 15초 넘게 걸린다
HIT_WORDS = ("안타", "적시타", "2루타", "3루타", "투베이스", "쓰리베이스")
# '내야를 관통합니다'·'1·2간을 꿰뚫습니다' — 받아쓰기 전체(2026-11-23)에서 7번 모두 안타 묘사였다.
# '노림수를 꿰뚫은'·'시리즈를 관통하는' 같은 보통 말과 안 겹치게 내야·n·n간 말이 앞에 올 때만
# (받아쓰기 변형 '내안'·'내열'·'1, 2강'). '다리 사이를 관통·빠져나가'는 실책이라 안 받는다
# (독립 리뷰). '우중간을 완벽하게 갈라놨습니다'도 안타 묘사다(2025 플레이오프 4차전 1회초 적시타·
# 6회말 3루타, 받아쓰기 '5중간·오중간') — '승패를 갈라놓습니다'·'5강을 갈라놓는'·'갈라놓나 싶었는데
# 잡았습니다'는 야구 갭 표현과 실현 어미로 거른다(독립 리뷰)
HIT_THROUGH = re.compile(
    r"(?:간|강|내야|내안|내열)[을를]?\s*(?:(?:완벽하게|완전히)\s*)?(?:관통|꿰뚫)"
    r"|(?:(?:[좌우오5]중|중|[123유][,·\s]*[23유])[간강]|내야|내안|내열)[을를]?\s*"
    r"(?:(?:완벽하게|완전히)\s*)?갈라(?:놓[았습]|놨|냅|냈|집|졌|지[고며])"
)
# 내야·외야 사이를 빠져나가는 타구 및 외야수 앞에 떨어지는 안타 묘사 —
# 범용 '[123]루' 대신 타구 통과 위치만 허용하고 실책·포구·파울 문맥을 문장 단위로 배제한다
HIT_PASS_THROUGH = re.compile(
    r"(?:센터|중견|좌익|우익|[좌우오5]중간|유격수?|내야|내안|내열"
    r"|[123유][,·\s]*[23유]간|[123]루간|일리간|[123]루수?\s*(?:옆|사이))"
    r"[^.!?]{0,10}빠져나(?:가|갑|갔)"
)
HIT_DROP_FRONT = re.compile(
    r"(?:[좌우오]익수|[중준]견수)\s*앞에?\s*떨어(?:집|졌|지는)"
)
NOT_HIT_PASS = (
    "글러브", "다리", "가랑이", "미트", "발 밑", "발밑", "발 사이", "발에 맞",
    "송구", "견제", "위기", "파울", "실책", "에러", "악송구", "실수",
)
NOT_HIT_DROP = (*CATCH_WORDS, "캐치", "파울", "줄 알", "듯", "뻔")


# 주자가 뛰었다는 말 — '도루' 낱말 없이 도루를 전한다(2025 플레이오프 3차전 4회초 '달리고. 던지지
# 못했습니다. 주자 2루로', 7회말 '1루주자(받아쓰기 1루지자) 스타트 2루까지'). 공이 안 맞았는데
# 주자 하나만 간 전이에서만 쓴다 — '주자 스타트… 때렸습니다'(치고 달리기)·'퀄리티 스타트'와 겹친다
STEAL_RUN = re.compile(r"(?:주자|[123]루\s*[주지]자)[는가]?\s*스타트"
                       r"|스타트[!.]?\s*[23]루|달리고[.,]?\s*던지지\s*못")
# 주자가 뛰었다는 말 넓게 — 반 이닝이 끝난 도루 실패(태그가 보일 때)에만 쓴다. '주자가 뜁니다'는
# 공이 빠진 진루에도 쓰여(독립 리뷰) 도루 성공 규칙에는 안 넣는다. 받아쓰기는 '뜹니다'로도 적었다
RUNNER_GO = re.compile(STEAL_RUN.pattern + r"|주자[가는]?\s*[뜁뜹]니다")


# 뛴 말이 있어도 도루가 아닌 말 — 견제 악송구·실책으로 간 진루(독립 리뷰). 거르는 데만 쓰는
# 낱말이라 _speech 호출에 바로 적지 않는다 — 규칙 카탈로그(scripts/build_rules_catalog.py)가
# '알아듣는 말'로 센다
NOT_STEAL_RUN = ("견제", "악송구", "실책", "뒤로 빠", "공이 빠")
# same_count 더블스틸에서 '도루 조심/경계' 같은 예고·가정 멘트 제외
NOT_STEAL_CALL = ("조심", "경계", "주의", "견제", "가능성", "시도할")
# 무사·1사 득점 적시타 분기에서 안타가 아닌 득점 말을 거르는 낱말 — 규칙 카탈로그 오염 방지
NOT_HIT_WORDS = ("폭투", "포일", "실책", "태그업", "번트", "스퀴즈", "악송구", "에러")
# 3볼 사구에서 투구 전 볼넷 경고·가정 멘트를 볼넷 콜로 보지 않기 위한 제외 낱말(독립 리뷰)
NOT_WALK_CALL = ("주면", "위기", "조심", "피해")
# 3볼 주자 이동 넓은 화면 볼넷 보완 시 실제 타구/번트/내야 플레이 묘사가 섞인 조각 제외
NOT_WALK_PLAY = (
    "타구", "땅볼", "뜬공", "라인드라이브", "내야", "외야",
    "번트", "쳤", "때렸", "송구", "세이프", "실책", "에러",
)
# 공이 맞은 플레이를 묘사하는 말 — '말 없는 스윙 삼진' 추정을 접는 데만 쓴다(거부권이라 틀려도 예전
# 판정 '아웃'으로 돌아갈 뿐이다). 다른 말에 섞이는 낱말은 뺀다: '쳤'(놓쳤), '내야'(내야 합니다),
# '송구'(삼진 뒤 도루 저지 송구). '잡아냅'은 삼진에도 써서(삼진을 잡아냅니다) 넣지 않는다(독립 리뷰)
BATTED_WORDS = ("타구", "땅볼", "뜬공", "뜬 공", "플라이", "라인드라이브", "직선타", "외야", "번트",
                "때렸")
# 삼진 뒤 클로즈업 컷은 대개 투구 2.5초 안이다 — v7 27세트 실측: 삼진 뒤 클로즈업 163건 중 113건이
# 2.5초 안, 클로즈업으로 잡힌 타구(아웃·출루·병살·홈런) 10건 중 6건은 2.5초 뒤
QUICK_CLOSE_SEC = 2.5


def _steal_said(cues: Sequence[Cue]) -> Optional[Cue]:
    return next((c for c in cues if c.kind == "speech" and STEAL_RUN.search(c.text)), None)


def _sentence_bounds(text: str, pos: int) -> tuple[int, int]:
    """`pos`가 속한 문장(마침표·느낌표·물음표 경계)의 `(lo, hi)` 인덱스."""
    lo = max(text.rfind(sep, 0, pos) for sep in (".", "!", "?")) + 1
    ends = [idx for sep in (".", "!", "?") for idx in (text.find(sep, pos),) if idx != -1]
    hi = min(ends) if ends else len(text)
    return lo, hi


def _hit_said(cues: Sequence[Cue]) -> Optional[Cue]:
    """해설이 안타라고 했나 — 안타 낱말 또는 관통·빠져나감·외야수 앞 떨어짐 묘사."""
    found = _speech(cues, *HIT_WORDS)
    if found is not None:
        return found
    for c in cues:
        if c.kind != "speech":
            continue
        if HIT_THROUGH.search(c.text):
            return c
        for m_pass in HIT_PASS_THROUGH.finditer(c.text):
            lo, hi = _sentence_bounds(c.text, m_pass.start())
            if not any(w in c.text[lo:hi] for w in NOT_HIT_PASS):
                return c
        for m_drop in HIT_DROP_FRONT.finditer(c.text):
            _, hi = _sentence_bounds(c.text, m_drop.start())
            if not any(w in c.text[m_drop.end():hi] for w in NOT_HIT_DROP):
                return c
    return None
# 점수판이 타구보다 늦게 바뀌는 시간 — 주자가 홈을 밟을 때까지 직전 상태가 남는다(2025 플레이오프
# 2차전 3회초: 295.4초 적시타 뒤 298.5초 판독도 직전 상태)
BOARD_LAG_SEC = 5.0
LOST_RUNNER_SEC = 60.0  # 사라진 주자의 아웃이 다음 판독(다음 반 이닝일 수도)에 올라오기까지
DP_SAID_SEC = 30.0  # 해설이 병살이라 할 때 두 아웃을 합치는 최대 간격(KS2 실측 18초)
# 병살 표현 — '아웃 카운트 2개' 단독은 '2개가 남아 있습니다'·'노리는'과 겹쳐 '한꺼번에/한 번에'
# 동반 구문만 받는다(2025 KS 3차전 '한꺼번에 아웃파트 2개', PO 1차전 '아웃 카운트 두 개를 한 번에')
DP_WORDS = (
    "병살", "더블플레이", "더블 플레이", "더블아웃", "더블 아웃",
    "한꺼번에 아웃카운트 2", "한꺼번에 아웃 카운트 2",
    "한꺼번에 아웃카운트 두", "한꺼번에 아웃 카운트 두",
    "아웃 카운트 두 개를 한 번에", "아웃카운트 두 개를 한 번에",
    "아웃 카운트 2개를 한 번에", "아웃카운트 2개를 한 번에",
)
# 병살 의도·회피·미완료 문맥 — 모든 병살 해설 조회(_dp_said)에서 일관 배제(독립 리뷰)
NOT_DP_WORDS = ("노려", "노리", "면했", "면한", "면하", "면해", "피했", "피하", "피해", "남아")


def _dp_said(cues: Sequence[Cue]) -> Optional[Cue]:
    """해설이 병살이 실제로 일어났다고 말했나(의도·회피·미완료 멘트 제외)."""
    return _speech(
        [c for c in cues if c.kind != "speech" or not any(w in c.text for w in NOT_DP_WORDS)],
        *DP_WORDS,
    )


def _split_half(trs: Sequence[Transition], cues: Sequence[Cue]) -> list[Transition]:
    """반 이닝이 바뀐 전이에 새 반 이닝 플레이까지 들어 있으면 둘로 가른다(하이라이트).

    '3회말 2사' → '4회초 무사 1루'처럼 새 반 이닝이 이미 진행됐으면 3아웃 플레이와 새 반 이닝
    첫 플레이가 한 전이로 합쳐져 '아웃' 하나가 됐다(삼성-LG 3아웃 땅볼 + 4회초 안타). 앞 반 이닝이
    2아웃이었고(남은 아웃 하나 = 다음 결정구) 사이에 투구 화면이 둘 이상이면, 첫 투구 화면에서
    앞 반 이닝이 끝나고 새 반 이닝이 빈 상태로 시작한 것으로 본다. 바로 다음 반 이닝일 때만.
    """
    out: list[Transition] = []
    for tr in trs:
        a, b = tr.before, tr.after
        nxt = (a.inning, "bot") if a.half == "top" else (a.inning + 1, "top")
        new_runs = (b.home - a.home) if b.half == "bot" else (b.away - a.away)
        progressed = b.outs > 0 or any(b.bases) or new_runs > 0
        # 같은 시각의 투구 화면 단서(경기장·못 가름)는 공 하나다 — 시각이 같으면 대조가 섞인다
        views = sorted({c.t for c in cues if c.kind in (IN_PLAY, NO_PLAY, VIEW_UNKNOWN)
                        and a.t < c.t <= b.t and not _thrown_before(cues, c.t, a.t)})
        if not (tr.half_change and (b.inning, b.half) == nxt and a.outs == 2 and progressed
                and len(views) >= 2):
            out.append(tr)
            continue
        away, home = (b.away, a.home) if b.half == "bot" else (a.away, b.home)
        empty = (b.inning, b.half, 0, 0, 0, (False, False, False), away, home)
        out += transitions([a, Reading(views[0], *empty)])
        # 새 반 이닝은 둘째 투구 화면 직전에 시작했다 — 그 사이 단서(앞 플레이 다이빙 다시보기 등)는
        # 새 반 이닝 첫 플레이의 것이 아니다(독립 리뷰). 스윙은 투구 화면 단서보다 1초쯤 앞선다
        out += transitions([Reading(max(views[0], views[1] - NEW_HALF_LEAD), *empty), b])
    return out


def _thrown_before(cues: Sequence[Cue], view_end: float, state_t: float) -> bool:
    """`view_end`에 끝난 투구 화면의 투구가 `state_t`(그 상태가 처음 보인 때) 전에 던져졌나.

    볼카운트를 올린 투구 화면이 끝나는 순간(0.03초 뒤)에 그 상태가 처음 읽히면, 그 화면은
    상태 '뒤'의
    투구로 잡힌다 — 준플레이오프 1차전: '2사 2-2'를 만든 볼 화면이 3아웃 투구로 쓰여 삼진이 앞 칸에
    붙었다. 그 화면에서 잰 투구 순간이 상태보다 앞이면 그 상태를 만든 투구다. 관절이 투구 순간을
    못 쟀으면(단서 없음) 알 수 없으니 예전대로 뒤의 투구로 둔다.
    """
    # 그 화면의 투구 순간 = 앞 투구 화면이 끝난 뒤 ~ 이 화면이 끝날 때. 화면 시작 단서로 자르면 시작
    # 단서가 빠진 화면이 앞 화면의 투구 순간을 가져가고, 화면 안 다시보기 시작이 투구를 가린다
    # (독립 리뷰)
    prev_end = max((c.t for c in cues if c.kind in (IN_PLAY, NO_PLAY, VIEW_UNKNOWN)
                    and c.t < view_end), default=float("-inf"))
    thrown = [c.t for c in cues if c.kind == PITCH_SEEN and prev_end < c.t <= view_end]
    return bool(thrown) and max(thrown) <= state_t


def _scored_before_third_out(tr: Transition, skipped: bool = False) -> bool:
    """반 이닝이 바로 다음으로 바뀐 전이에서 앞 반 이닝 공격 팀이 점수를 냈나.

    `skipped`: 반 이닝을 건너뛴 전이도 본다 — 대신 상대 팀 점수는 그대로여야 한다(건너뛴 반 이닝의
    점수가 섞였을 수 있다 — 근거는 부르는 쪽이 해설로 더한다).
    """
    a, b = tr.before, tr.after
    nxt = (a.inning, "bot") if a.half == "top" else (a.inning + 1, "top")
    if (b.inning, b.half) != nxt:
        if not skipped:
            return False
        other = b.home - a.home if a.half == "top" else b.away - a.away
        if other:
            return False
    return (b.away - a.away if a.half == "top" else b.home - a.home) >= 1


def _tagged_up(before: tuple, after: tuple) -> bool:
    """3루 주자가 들어오고 1·2루 주자는 그대로이거나 한 베이스씩 간 모양(새 주자 없음)."""
    first, second, third = before
    if not third:
        return False
    moves = [(False, False)] if not first else [(True, False), (False, True)]  # 1루 주자: 1루·2루
    out = set()
    for one in moves:
        for two in ([(False, False)] if not second else [(True, False), (False, True)]):
            # one = (1루에 있음, 2루로 감), two = (2루에 있음, 3루로 감)
            bases = (one[0], one[1] or two[0], two[1])
            if not (one[1] and two[0]):  # 같은 베이스에 둘은 없다
                out.add(bases)
    return after in out


def _merge_split(trs: Sequence[Transition], cues: Sequence[Cue]) -> list[Transition]:
    """점수판이 아웃을 먼저, 득점을 몇 초 뒤 따로 반영한 것을 한 전이로 합친다(희생플라이 실측).

    앞 전이: 아웃 하나·득점 없음·주자 그대로·3루 주자 있음. 뒤 전이(SPLIT_SEC 안): 새 타자로 안
    바뀜, 아웃 없이 3루 주자 하나만 들어오고 다른 주자는 그대로 — 득점만 늦게 반영됐다(다음 타자
    초구 카운트와 함께 보이기도 한다). 폭투·보크는 다른 주자도 함께 움직인다.
    아웃의 마지막 공이 맞아 나갔을 때만(삼진 뒤 다음 타자 초구 폭투 득점과 가른다), 득점 쪽 해설에
    폭투·포일·보크·도루가 없을 때만 합친다(독립 리뷰 재현).
    """
    has_pose = any(c.kind in (IN_PLAY, NO_PLAY, VIEW_UNKNOWN, PITCH_SEEN) for c in cues)
    out: list[Transition] = []
    for tr in trs:
        prev = out[-1] if out else None
        split = (
            prev is not None and tr.t - prev.t <= SPLIT_SEC
            and prev.outs_made == 1 and prev.runs == 0 and not prev.half_change
            and prev.before.bases == prev.after.bases and prev.before.bases[2]
            and tr.outs_made == 0 and tr.runs >= 1 and not tr.half_change
            and tr.runs == 1
            # 카운트가 그대로(0-0 그대로도 '리셋'으로 잡힌다)거나 새 타자로 안 바뀜
            and ((tr.before.balls, tr.before.strikes) == (tr.after.balls, tr.after.strikes)
                 or not tr.count_reset)
            and tr.before.bases[2]
        )
        # 아웃만 먼저 올라가고(3루 주자 그대로·점수 그대로) 득점은 바로 다음 반 이닝 판독에서야
        # 보였다 — 하이라이트가 남은 아웃을 건너뛴 희생플라이(준플레이오프 1차전 '우익수 잡았습니다.
        # 3루주자 … 홈플레이트'). 외야수 포구·희생플라이 말이 있고 공이 맞아 나갔을 때만 그 득점을
        # 앞 아웃에 붙인다 — 뒤 타자의 적시타일 수도 있다
        late_run = (
            prev is not None and prev.outs_made == 1 and prev.runs == 0 and not prev.half_change
            and prev.before.bases == prev.after.bases and prev.before.bases[2]
            and prev.before.outs <= 1 and tr.half_change and _scored_before_third_out(tr)
            and tr.runs == 1  # 둘 이상이면 뒤 타자의 타점이 섞였다(독립 리뷰)
        )
        if late_run and prev is not None:
            pv = _pitch_view(cues, prev)
            lag_v = None if pv is not None else _lag_in_play(cues, prev)
            view = pv or lag_v
            # 지연 판독 타구(_lag_in_play)일 때만 그 타구와 직전 상태를 덮는 고정 ASR_LEAD 조각 허용
            said = [c for c in _near(cues, prev.t)
                    if c.t < tr.t and (
                        c.t > prev.before.t
                        or (lag_v is not None and c.t <= lag_v.t < c.t + ASR_LEAD
                            and c.t + ASR_LEAD > prev.before.t))]
            # '태그업하지 못/태그업 못' 부정 문맥과 다음 타석 적시타 개입은 차단(독립 리뷰)
            no_tag = any("태그업하지 못" in c.text or "태그업 못" in c.text
                         for c in said if c.kind == "speech")
            next_hit = (
                any(c.kind == IN_PLAY and prev.t < c.t <= tr.t for c in cues)
                and _hit_said([c for c in cues if prev.t < c.t <= tr.t]) is not None
            )
            # 잡았다는 말만으로는 주자가 3루에 묶였을 수도 있다 — 들어왔다는 말까지 있어야 한다
            sf = None if (no_tag or next_hit) else (
                _speech(said, *SF_STRONG)
                or (_outfield_catch(said) and _speech(said, *SCORED_WORDS)))
            if sf and view is not None and view.kind == IN_PLAY:
                bot = prev.after.half == "bot"
                kept = (prev.after.bases[0], prev.after.bases[1], False)
                scored = replace(prev.after, bases=kept,
                                 away=prev.after.away + (0 if bot else 1),
                                 home=prev.after.home + (1 if bot else 0))
                out[-1] = Transition(t=prev.t, before=prev.before, after=scored, outs_made=1,
                                     runs=1, half_change=False, count_reset=prev.count_reset)
                out += transitions([scored, tr.after])
                continue
        if split and prev is not None:
            held = tr.after.bases == (tr.before.bases[0], tr.before.bases[1], False)
            # 다른 주자도 태그업해 한 베이스 갔으면(2루 → 3루) — 폭투·보크와 같은 모양이라 카운트가
            # 그대로이고 사이에 투구가 없을 때만(PO 2차전 희생플라이, 2026-11-08)
            pitched = any(c.kind in (IN_PLAY, NO_PLAY, VIEW_UNKNOWN) and prev.t < c.t <= tr.t
                          for c in cues)
            same = (tr.before.balls, tr.before.strikes) == (tr.after.balls, tr.after.strikes)
            # 투수 정지(보크)·슬라이딩(도루)이 보였으면 태그업이 아니다(독립 리뷰)
            moved = any(c.kind in ("pitcher_stops", "slide") and prev.t < c.t <= tr.t for c in cues)
            split = held or (same and not pitched and not moved
                             and _tagged_up(tr.before.bases, tr.after.bases))
        if split and prev is not None:
            view = _pitch_view(cues, prev) or _lag_in_play(cues, prev)
            other = _speech(_near(cues, tr.t), "폭투", "포일", "보크", "도루", "홈스틸")
            # 그 타석의 투구 화면이 아예 없으면(다른 각도로만 보여 줌) 공이 맞아 나갔는지 모른다 —
            # 해설이 희생플라이·태그업을 말했을 때만(준플레이오프 2차전 7회말 '3루 주자 태그업 …
            # 희생 플라이': 아웃 5초 뒤 득점이 '아웃' + '출루' 둘로 나왔다)
            unseen = view is None and not any(
                c.kind in (IN_PLAY, NO_PLAY, VIEW_UNKNOWN) and prev.before.t < c.t <= prev.t
                for c in cues)
            said = unseen and _speech(
                [c for c in _near(cues, tr.t) if c.t > prev.before.t], *SF_STRONG)
            split = other is None and (
                (view is not None and view.kind == IN_PLAY) or bool(said))
        if split and prev is not None:
            out[-1] = Transition(t=prev.t, before=prev.before, after=tr.after, outs_made=1,
                                 runs=tr.runs, half_change=False, count_reset=prev.count_reset)
            continue
        # 병살: 점수판이 아웃을 하나씩 두 번 올렸다(2아웃 → 4초 뒤 3아웃). 사이에 투구가 없어야 한다
        pitched = any(c.kind in (IN_PLAY, NO_PLAY, VIEW_UNKNOWN)
                      and prev is not None and prev.t < c.t <= tr.t for c in cues)
        # 해설이 병살이라 하면 간격이 길어도(다음 점수판이 다음 반 이닝 — 한국시리즈 2차전 '더블
        # 플레이', 18초) 사이에 투구가 없을 때 합친다
        # 첫 아웃의 직전 상태가 보인 뒤 ~ 둘째 아웃 사이의 말만, '병살 노려야'·'병살을 면했다'는
        # 빼고,
        # 30초 안만(독립 리뷰 — 앞 플레이 말·몇 분 떨어진 두 아웃)
        said = ([c for c in _near(cues, prev.t) if prev.before.t < c.t <= tr.t]
                if prev is not None else [])
        dp_said = prev is not None and tr.t - prev.t <= DP_SAID_SEC and _dp_said(said) is not None
        # 앞 전이에서 주자가 아웃·득점 없이 사라졌으면(1사 1루 → 2사 주자 없음 — 직선타 뒤
        # 귀루 못 한 주자의 아웃이 아직 안 올라감) 그 플레이는 안 끝났다 — 다음 아웃까지 한
        # 플레이(PO 3차전, 41초)
        # 타석이 끝난 전이(카운트가 새로)여야 하고 도루·견제 단서가 없어야 한다 — 도루 실패·견제사도
        # 주자가 사라지지만 타자는 그대로다(독립 리뷰)
        moved = prev is not None and (
            any(c.kind in ("slide", "pickoff_throw") and prev.before.t < c.t <= prev.t
                for c in cues)
            or _speech(_near(cues, prev.t), "도루", "견제", "주루사") is not None)
        lost = prev is not None and tr.t - prev.t <= LOST_RUNNER_SEC and prev.count_reset and (
            not moved) and (
            prev.outs_made + prev.runs + prev.runners_after < prev.runners_before + 1)
        # 1루 주자가 있던 병살 상황에서 1차 아웃 뒤 투구·도루·견제 없이 2차 아웃과 함께 주자가
        # 줄었으면, 다음 타자 카운트가 먼저 올라왔어도(예: 0-0 → 2-1) 같은 병살의 두 번째 아웃이다.
        # 앞 타자 삼진+다음 초구 도루실패·무관절 영상 오합병을 막기 위해 prev IN_PLAY(또는 dp_said),
        # 사이 PITCH_SEEN/VIEW_START 부재, 도루/견제 단서 부재, 무관절 시 dp_said 필수를 강제한다
        prev_pv = _pitch_view(cues, prev) if prev is not None else None
        prev_view = prev_pv or (_lag_in_play(cues, prev) if prev is not None else None)
        prev_in_play = prev_view is not None and prev_view.kind == IN_PLAY
        tr_pitch = prev is not None and any(
            c.kind in (PITCH_SEEN, VIEW_START) and prev.t < c.t <= tr.t for c in cues)
        tr_moved = prev is not None and (
            any(c.kind in ("slide", "slide_tag", "pickoff_throw")
                and prev.t < c.t <= tr.t for c in cues)
            or _speech(_near(cues, tr.t), "도루", "견제", "주루사") is not None)
        dp_runner_out = (
            prev is not None and prev.before.bases[0] and prev.after.bases[0]
            and tr.runners_after < tr.runners_before
            and (tr.t - prev.t <= OUTS_SPLIT_SEC or dp_said)
            and (prev_in_play or dp_said)
            and (has_pose or dp_said)
            and not tr_pitch and not tr_moved
        )
        outs_split = (
            prev is not None and (tr.t - prev.t <= OUTS_SPLIT_SEC or dp_said or lost)
            and not pitched
            and prev.outs_made == 1 and prev.runs == 0 and not prev.half_change
            and tr.outs_made >= 1 and tr.runs == 0
            and (tr.half_change or (tr.before.balls, tr.before.strikes)
                 == (tr.after.balls, tr.after.strikes) or dp_runner_out)
        )
        if outs_split and prev is not None:
            out[-1] = Transition(t=prev.t, before=prev.before, after=tr.after,
                                 outs_made=prev.outs_made + tr.outs_made, runs=0,
                                 half_change=tr.half_change, count_reset=True,
                                 lost_runner=bool(lost) and not dp_said)
            continue
        out.append(tr)
    return out


GAME_END_WORDS = ("경기 종료", "경기가 끝")


def _game_end(stable: Sequence[Reading], cues: Sequence[Cue]) -> list[Transition]:
    """경기 끝 — 마지막 아웃 뒤엔 점수판이 다시 안 보여 전이가 없다. 9회 이후 앞선 팀이
    수비 중이면 경기는 세 번째 아웃(2사 단아웃 또는 1사 1루 포함 병살)으로 끝난다.
    마지막 점수판 뒤에 투구 화면이 있거나, 2사 마지막 공 직후 카운트만 바뀐 판독(is_count_only)이
    남아 있으면 그 투구가 마지막 아웃이다(하이라이트 실측).
    """
    if not stable:
        return []
    last = stable[-1]
    leading_defense = last.inning >= 9 and (
        (last.half == "top" and last.home > last.away)
        or (last.half == "bot" and last.away > last.home))
    if not leading_defense:
        return []
    base = last
    pitches = [c for c in cues if c.kind in (IN_PLAY, NO_PLAY, VIEW_UNKNOWN)
               and last.t < c.t <= last.t + GAME_END_SEC
               and not _thrown_before(cues, c.t, last.t)]
    # 9회 2사 마지막 공 직후 3아웃 대신 그 공의 카운트만 1~4초 띄우고 점수판이 사라진 경우
    # (2025 준PO 1차전 9회말 5-2, 2025 PO 2차전 9회말 7-3) — 직전 2사 판독과 카운트만 다른
    # 상태(is_count_only)이고 BOARD_LAG_SEC 안에 타구(IN_PLAY) 또는 스트라이크 증가 투구가
    # 있으면 직전 판독(prev)을 before로, last.t + 1을 after로 삼아 시간 역전 없이 복원한다
    late_count_end = False
    if last.outs == 2 and not pitches and len(stable) >= 2:
        prev = stable[-2]
        if is_count_only(transitions([prev, last])[0]):
            lo = max(prev.t, last.t - BOARD_LAG_SEC)
            near_p = [c for c in cues if c.kind in (IN_PLAY, NO_PLAY, VIEW_UNKNOWN)
                      and lo < c.t <= last.t and not _thrown_before(cues, c.t, prev.t)]
            if near_p and (any(c.kind == IN_PLAY for c in near_p)
                           or last.strikes > prev.strikes):
                pitches, base, late_count_end = near_p, prev, True
    after_base = [c for c in cues if c.kind == "speech" and c.t > base.t]
    if last.outs == 2:
        if not pitches:
            return []
        # 9회말 끝내기 홈런 뒤 영상이 끝나면 점수판이 안 바뀐 채 끝난다 — 그 말이 있으면 아웃이
        # 아니다. 초 공격(홈 팀이 앞섬)엔 끝내기가 없다 — 경기 정리 해설의 '홈런'이 마지막
        # 아웃을 막았다(KS3)
        if last.half == "bot" and _speech(after_base, "끝내기", *HR_WORDS):
            return []
        t = (last.t + 1.0) if late_count_end else (max(c.t for c in pitches) + 1.0)
        after = Reading(t, last.inning, last.half, 0, 0, 3, (False, False, False),
                        last.away, last.home)
        return [Transition(t=t, before=base, after=after, outs_made=1, runs=0, half_change=True,
                           count_reset=True)]
    # 9회 이후 앞선 팀 수비 중 1사 1루 포함 — 마지막 점수판 뒤 단일 IN_PLAY 타구와 제한 창 안의
    # 경기 종료/병살 해설이 있고 후속 투구·K마크·안타/끝내기 말이 없으면 병살 3아웃 경기 종료다
    # (2025 KS 3차전 9회초 3-7, 독립 리뷰 반례 반영)
    if (last.outs == 1 and last.bases[0] and len({c.t for c in pitches}) == 1
            and all(c.kind == IN_PLAY for c in pitches)):
        p_t = pitches[0].t
        end_speech = [c for c in after_base if c.t <= p_t + GAME_END_SEC]
        extra_play = any(c.kind in (PITCH_SEEN, VIEW_START, K_MARK)
                         and p_t < c.t <= p_t + GAME_END_SEC for c in cues)
        if (not extra_play and (_speech(end_speech, *GAME_END_WORDS) or _dp_said(end_speech))
                and _hit_said(end_speech) is None
                and not (last.half == "bot" and _speech(end_speech, "끝내기", *HR_WORDS))):
            t = p_t + 1.0
            after = Reading(t, last.inning, last.half, 0, 0, 3, (False, False, False),
                            last.away, last.home)
            return [Transition(t=t, before=last, after=after, outs_made=2, runs=0,
                               half_change=True, count_reset=True)]
    return []


def _mentions(c: Cue, code: str) -> int:
    """해설 한 조각이 그 판정을 몇 번 말했나 — 판정 낱말(별칭 포함)이 나온 횟수, 최소 1."""
    words = next((w for k, _kind, w in _CUE_ONLY if k == code), ())
    alts = [*words]
    for w in words:
        alts += [e for k, en in _EN_WORDS.items() if k in w for e in en]
        alts += [e for k, alt in _ASR_WORDS.items() if k in w for e in alt]
    text = c.text.lower()
    return max(1, sum(_without_homonyms(text, w.lower()).count(w.lower()) for w in alts))


def _judge_spending_words(
    tr: Transition, cues: Sequence[Cue], window: tuple[float, float], spent: Counter
) -> Optional[Judgment]:
    """해설 한 조각의 '삼진' 한 마디는 삼진 하나만 설명한다.

    받아쓰기는 30초 조각이라 한 조각 안에 앞 타자 삼진과 다음 타자 땅볼이 같이 든다. 앞 전이가
    그 말로 삼진을 냈으면 다음 전이는 같은 말로 다시 삼진을 낼 수 없다(2026-11-07 하이라이트
    실측: 땅볼 아웃 두 개가 앞 타자의 '삼진'으로 삼진 카드가 됐다). 다른 종류(홈런 등)에는 쓴다.
    """
    pool = list(cues)
    while True:
        j = judge_transition(tr, pool, window)
        if j is None:
            return None
        said = [c for c in pool if c.kind == "speech" and _ev(c) in j.evidence]
        over = [c for c in said if spent[(c, j.code)] >= _mentions(c, j.code)]
        if not over:
            for c in said:
                spent[(c, j.code)] += 1
            # 삼진 표시로 낸 삼진도 표시 시각을 덮는 조각의 '삼진' 한 마디는 이 삼진 말이다 —
            # 남겨 두면 다음 아웃이 그 말로 삼진이 된다(2025 와일드카드 2차전 2회말 김헌곤 삼진
            # 뒤 이재현 뜬공)
            if j.code == "strikeout" and not said:
                piece = _piece_sec(pool)
                marks = [c.t for c in pool if c.kind == K_MARK]
                # 판정 하나는 삼진 하나 — 같은 띠를 여러 번 읽은 표시가 근거에 여럿 들어도 말은
                # 한 번만 쓴다(2025 PO 3차전 6회말: 이재현 삼진 표시 둘이 다음 김태훈의 '삼진'까지
                # 씀)
                for m in [c for c in pool if c.kind == K_MARK and _ev(c) in j.evidence][:1]:
                    pieces = sorted((c for c in pool if c.kind == "speech"
                                     and c.t <= m.t + piece and m.t < c.t + piece),
                                    key=lambda c: c.t)
                    # 표시를 덮는 조각, 그 조각에 '삼진'이 없으면 다음 조각 — 다음 조각이 다른
                    # 표시(다음 삼진)를 덮으면 그 조각은 다음 삼진 말이다(2025 준PO 2차전 1회초,
                    # 독립 리뷰)
                    for c in pieces:
                        other = any(t != m.t and abs(t - m.t) > K_MARK_BAR
                                    and c.t <= t < c.t + piece for t in marks)
                        if c.t > m.t and other:
                            break
                        if _speech([c], "삼진") and spent[(c, j.code)] < _mentions(c, j.code):
                            spent[(c, j.code)] += 1
                            break
            return j
        pool = [c for c in pool if c not in over]


def _mark_start(cues: Sequence[Cue], m: Cue) -> float:
    """삼진 표시 m이 속한 띠가 처음 읽힌 시각.

    띠는 2~3초 떠 있어 한 삼진이 여러 번 읽힌다(화소 훑기·판독 각각). K_MARK_BAR 안에 이어진 표시는
    같은 띠다(독립 리뷰: 다시 읽힌 띠가 다음 뜬공을 삼진으로).
    """
    marks = sorted(c.t for c in cues if c.kind == K_MARK and c.t <= m.t)
    start = m.t
    for t in reversed(marks):
        if start - t <= K_MARK_BAR:
            start = t
        else:
            break
    return start


def _view_of_earlier_pitch(cues: Sequence[Cue], view: Cue, since: float) -> bool:
    """투구 뒤 화면 view가 since 전에 던진 공의 것인가 — view 바로 앞 투구 순간이 since보다 앞."""
    pitch = max((c.t for c in cues if c.kind == PITCH_SEEN and c.t <= view.t), default=None)
    return pitch is not None and pitch <= since


def _lag_in_play(cues: Sequence[Cue], tr: Transition) -> Optional[Cue]:
    """직전 상태가 처음 읽히기 직전(BOARD_LAG_SEC 안)에 공이 맞아 나간 화면이 있고, 그 뒤 새 상태가
    보일 때까지 다른 투구가 없으면 그 타구 화면.

    판독은 8초마다라 카운트가 바뀐 점수판을 늦게 읽는다 — 2025 플레이오프 3차전 4회말 1사 구자욱
    2-2 안타(277초 타구)의 점수판을 280초에야 '1사 2-2 주자 없음'으로 처음 읽고, 290초 '1사 1루'
    판독 조각의 '볼넷 주자 2명으로'(다음 타자 디아즈 볼넷 말)로 그 안타를 볼넷이라 했다. 직전 상태가
    보인 뒤의 투구 화면이 하나도 없을 때만 — 있으면 그 화면이 이 플레이다.
    """
    # 직전 상태가 새 타석(0-0)이면 그 타구가 직전 상태를 만든 앞 타자 것일 수 있다 — 앞 타자 2루타
    # 뒤 자동 고의4구(투구 없음)의 볼넷을 지웠다(독립 리뷰). 카운트가 진행된 상태만 본다
    if (tr.before.balls, tr.before.strikes) == (0, 0):
        return None
    if _speech(_near(cues, tr.t), "고의"):
        return None
    if any(c.kind in (IN_PLAY, NO_PLAY, VIEW_UNKNOWN) and tr.before.t < c.t <= tr.t for c in cues):
        return None
    last = max((c for c in cues if c.kind in (IN_PLAY, NO_PLAY, VIEW_UNKNOWN)
                and tr.before.t - BOARD_LAG_SEC <= c.t <= tr.before.t), key=lambda c: c.t,
               default=None)
    if last is None or last.kind != IN_PLAY:
        return None
    if any(c.kind == PITCH_SEEN and last.t < c.t <= tr.t for c in cues):
        return None
    return last


def _pitch_view(cues: Sequence[Cue], tr: Transition) -> Optional[Cue]:
    """그 타석 마지막 공 뒤 화면 — 직전 상태가 처음 보인 때부터 새 상태가 보인 때 사이의 마지막
    투구. 하이라이트는 다시보기가 길어 새 점수판이 투구 뒤 수십 초에야 보인다(스윙 단서의
    LAST_PITCH_SEC보다 넓게 본다)."""
    views = [c for c in cues if c.kind in (IN_PLAY, NO_PLAY, VIEW_UNKNOWN)
             and tr.before.t < c.t <= tr.t]
    own = _in_progress_view(tr, cues)  # 점수판이 그 투구 화면 도중에 바뀌었으면 그 화면이다
    if own is not None:
        views.append(own)
    last = max(views, key=lambda c: c.t) if views else None
    return last if last is not None and last.kind != VIEW_UNKNOWN else None


def _last_pitch(cues: Sequence[Cue], t: float, since: float = float("-inf")) -> list[Cue]:
    """전이 시각 `t` 직전의 공에 속한 스윙 단서들. 전이 뒤의 것은 다시보기다.

    `since`(직전 상태가 처음 보인 때) 전의 스윙은 앞 타석 공이다 — 그 상태(예: 3-1)가 보인 뒤에
    결정구를 던졌다(삼성-LG 볼넷이 9초 앞 3아웃 스윙 때문에 '출루'로, 2026-11-08).
    """
    seen = [c for c in cues if c.kind in ("swing", "no_swing")
            and t - LAST_PITCH_SEC <= c.t <= t and c.t > since]
    if not seen:
        return []
    last = max(c.t for c in seen)
    return [c for c in seen if last - c.t <= SWING_GAP]


def _took_last_pitch(cues: Sequence[Cue], t: float, since: float = float("-inf")) -> Optional[Cue]:
    """마지막 공을 그냥 보냈나. 같은 공에 스윙이 하나라도 보이면 아니다 — 느린 다시보기는 손이
    느려 '안 침'으로 재진다."""
    pitch = _last_pitch(cues, t, since)
    if not pitch or any(c.kind == "swing" for c in pitch):
        return None
    return pitch[-1]


def _swung_last_pitch(cues: Sequence[Cue], t: float, since: float = float("-inf")) -> Optional[Cue]:
    return next((c for c in _last_pitch(cues, t, since) if c.kind == "swing"), None)


def _strike_three_miss(cues: Sequence[Cue]) -> Optional[Cue]:
    """낫아웃(5.05(a)(2))의 '포수가 3스트라이크를 놓침' — 타구(contact) 직후 3초 안의 놓침은
    인플레이 타구를 처리하다 놓친 것이라 낫아웃이 아니다(실측: 끝내기 뜬공 직후 '포수 놓침')."""
    hits = [c.t for c in cues if c.kind == "contact"]
    for c in cues:
        if c.kind == "catcher_miss" and not any(0 <= c.t - h <= 3 for h in hits):
            return c
    return None


def one_play(tr: Transition) -> bool:
    """한 플레이로 설명되나 — 직전 주자와 타자는 아웃·득점·베이스 중 하나로 끝난다(사람 수 보존).
    아웃 + 득점 + 남은 주자가 직전 주자 + 타자 한 명보다 많으면 타자가 둘 이상 지나간 것이다
    (실측: 2분짜리 클립의 처음·끝 점수판 '무사 1·2루 → 2사 1·2루 3득점'을 병살로 냈다).
    이닝이 바뀌면 남은 주자를 알 수 없어 따지지 않는다."""
    if tr.half_change:
        return True
    return tr.outs_made + tr.runs + tr.runners_after <= tr.runners_before + 1


def dts_possible(before: Reading) -> bool:
    """낫아웃 성립 조건(5.09(a)(3)): 1루가 비었거나 2아웃. 아니면 공을 놓쳐도 타자는 아웃이다."""
    return not before.bases[0] or before.outs == 2


def is_walk_off(tr: Transition) -> bool:
    """9회 이후 말 공격에서 홈팀이 뒤지거나 비기다 앞서게 된 전이."""
    b, a = tr.before, tr.after
    return (a.half == "bot" and a.inning >= 9 and not tr.half_change
            and b.home <= b.away and a.home > a.away)


def _walk_off_kind(near: Sequence[Cue]) -> Optional[tuple[str, Cue]]:
    """끝내기 결승점의 종류 — 단서가 분명한 것만. 순서는 오인 비용이 큰 것부터."""
    checks = (
        ("homerun", _has(near, "ball_over_fence") or _speech(near, "홈런")),
        ("balk", _speech(near, "보크") or _has(near, "pitcher_stops")),
        ("wild_pitch", _speech(near, "폭투")),
        ("passed_ball", _speech(near, "포일")),
        ("hbp", _has(near, "hit_by_pitch") or _hbp_speech(near, runs=1)),
        ("dropped_third_strike", _speech(near, "낫아웃", "낫 아웃")),
        ("walk", _walk_speech(near, runs=1, strikes=None) or _has(near, "ball_four")),
        ("sac_fly", _speech(near, "희생플라이", "희생 플라이") or _has(near, "deep_fly")),
    )
    for code, cue in checks:
        if cue is not None:
            return code, cue
    return None


K_MARK = "k_mark"  # 점수판이 주자·아웃 칸을 'nK'로 덮은 판독(scorebug_layout.decode_mark)
K_MARK_TEXT = "[점수판] 삼진 표시(K)"
K_MARK_SEC = 8.0  # 표시가 뜬 뒤 아웃이 올라간 판독까지(처음 본 시험 경기 실측 2~5초)
K_MARK_JUMP_SEC = 30.0  # 사이에 투구 화면이 없으면(하이라이트가 다음 장면으로 건너뜀) 여기까지
K_MARK_STALE_SEC = 60.0  # 표시만으로 삼진을 낼 때 바로 전 판독이 이보다 오래면 안 낸다
# 아웃을 먼저 올리고 표시를 띄우는 판(MBC 포스트시즌 상자)에서 아웃 뒤 표시까지(실측 1.1초)
K_MARK_LAG = 3.0
K_MARK_BAR = 4.0  # 'nK' 띠가 떠 있는 시간(2~3초) + 1초 — 그 뒤에 찍힌 아웃 판독도 이 표시의 것
K_MARK_OWN_VIEW = 2.0  # 표시 뒤 이 안에 끝난 투구 화면은 그 삼진 투구 자신(표시가 0.5초 먼저 뜸)


def _half_key(r: Reading) -> tuple[int, str]:
    return (r.inning, r.half)


def _apply_k_marks(judged: list[Judgment], cues: Sequence[Cue], stable: Sequence[Reading],
                   finished: bool = False, raw: Sequence[Reading] = ()) -> None:
    """삼진 표시 뒤 첫 아웃 판정을 삼진으로. 표시 하나는 판정 하나에만 쓴다.

    표시는 2~3초 떠 있어 연달아 두 번 읽히기도 한다 — 표시 뒤 첫 아웃 판정이 이미 쓰였으면
    더 뒤의 아웃으로 넘어가지 않는다(같은 삼진의 표시다). 표시 직전 판독이 2스트라이크가
    아니면(아웃이 이미 올라갔다 등) 쓰지 않는다 — 뒤따르는 다른 타자의 아웃을 삼진으로 바꾼다.
    하이라이트가 건너뛰어 아웃 둘이 한 전이로 합쳐진 판정(merged)도 보이는 플레이는 삼진이다 —
    처음 본 시험 경기 3칸. merged 표시는 남겨 상태(아웃 둘)와 카드가 어긋나지 않게 한다.
    건너뛴 뒤의 판독은 표시보다 10~25초 늦다 — 그 사이에 투구 화면이 없을 때만 30초까지 본다
    (다른 타자의 아웃이면 투구가 있었어야 한다).

    다 본 녹화본(`finished`)에서 표시 뒤 30초 안에 아웃 판정이 아예 없으면(영상 끝·점수판이 사라짐)
    표시만으로 삼진을 낸다 — 점수판 상태는 바꾸지 않는 선언(call)이다. 처음 본 시험 경기 놓침 3칸이
    모두 이 경우였다. 실시간은 아웃 판독이 뒤에 오면 카드가 둘이 되어 쓰지 않는다.
    """
    used: set[int] = set()
    alone: list[Judgment] = []
    # 투구 화면 단서(관절)가 아예 없으면 '사이에 투구가 없었다'를 알 수 없다 — 연장하지 않는다
    viewed = any(c.kind in (IN_PLAY, NO_PLAY, VIEW_UNKNOWN) for c in cues)
    for m in sorted((c for c in cues if c.kind == K_MARK), key=lambda c: c.t):
        prev = [r for r in stable if r.t <= m.t]
        # 점수판이 그 투구 화면 도중 먼저 바뀌었으면(TVING) 표시 직전 판독은 이미 새 상태다 — 그
        # 전이의 직전 상태를 본다
        own = [j.transition.before for j in judged if j.transition is not None
               and j.t <= m.t <= j.detail.get("pitch_t", j.t) and "pitch_t" in j.detail]
        basis = own[0] if own else (prev[-1] if prev else None)
        if basis is not None and basis.strikes != 2 and not own:
            # 안정 상태가 아니라고 버린 한 장(타석을 건너뛴 2스트라이크)이 표시 바로 앞에 있으면 그
            # 판독이 이 표시의 타석이다 — 투수 모음 5K: '1사 0-0' 뒤 '2사 2루 0-2' 한 장,
            # 5초 뒤 K 표시
            # (그 한 장은 주자가 늘어 못 본 플레이를 판정으로 만들어 상태에선 버린다)
            late = [r for r in raw if basis.t < r.t < m.t and m.t - r.t <= K_MARK_SEC
                    and _half_key(r) == _half_key(basis) and r.outs >= basis.outs]
            if late and max(late, key=lambda r: r.t).strikes == 2:
                basis = max(late, key=lambda r: r.t)
        # 2스트라이크째를 못 읽었어도 진행 중인 타석(1스트라이크)이 방금 보였으면 그 타석의
        # 삼진이다 —
        # 표시는 삼진 0~3초 뒤에 뜬다(준플레이오프 2차전 5회초: '1-1' 15초 뒤 표시, 1-2는 못 읽음).
        # 아웃이 이미 올라간 뒤의 판독은 0-0이라 여기 안 든다
        # 그 아웃의 공이 안 맞아 나갔을 때만 쓴다(아래) — 표시를 잘못 본 한 장이 타구 아웃을
        # 삼진으로 바꾸지 않게
        # 판정 화면 안에서 점수판이 바뀐 뒤 뜬 표시(own)도 — MBC 포스트시즌 상자는 아웃을
        # 먼저 올리고 1초 뒤 'nK'를 띄운다(준플레이오프 3차전 1회말: 2스트라이크째를 못 읽음,
        # 직전 판독 0-1)
        in_pa = (basis is not None and basis.strikes == 1
                 and m.t - basis.t <= K_MARK_JUMP_SEC)
        if basis is None or (basis.strikes != 2 and not in_pa):
            # MBC 포스트시즌 상자는 아웃을 올린 1초쯤 뒤 'nK' 띠를 띄운다 — 표시 직전
            # K_MARK_LAG 안에 아웃 하나가 올라갔고(주자·점수 그대로) 그 사이 공이 맞아 나간 화면이
            # 없으면 그 아웃의 삼진이다(준플레이오프 3차전 1회말: 2스트라이크째를 못 읽음). 다음
            # 타자가 삼진을 당하기엔 3초는 짧다
            # 띠가 뜬 초는 화소 상태가 없어(pixel_states) 앞당긴 판독이 띠 뒤로 찍힌다 — 표시 뒤
            # K_MARK_BAR 안의 아웃도, 그 사이 투구가 없으면(독립 리뷰). 3아웃이면 점수판이 주자를
            # 지우니 주자 모양은 보지 않는다(독립 리뷰)
            lag = [i for i, j in enumerate(judged) if i not in used and j.code == "out"
                   and j.transition is not None
                   and j.t - K_MARK_BAR <= m.t <= j.t + K_MARK_LAG
                   and j.transition.outs_made == 1 and not j.transition.runs
                   and (j.transition.before.bases == j.transition.after.bases
                        or j.transition.half_change)
                   and not any(c.kind == IN_PLAY and j.transition.before.t < c.t <= max(m.t, j.t)
                               for c in cues)
                   and not any(c.kind in (PITCH_SEEN, NO_PLAY, VIEW_UNKNOWN) and m.t < c.t < j.t
                               for c in cues)]
            if (not lag and viewed and basis is not None and basis.strikes == 0
                    and m.t - basis.t <= K_MARK_JUMP_SEC):
                # 2사 0-0 직전 판독에서 2스트라이크를 못 읽고 3아웃(바로 다음 반 이닝 교체)으로
                # 끝난 삼진은 다음 이닝 점수판이 K_MARK_BAR(4초)보다 늦게 뜬다 — 오래되지 않은
                # basis·바로 다음 반 이닝·K와 시간 인접한 NO_PLAY·이후 무투구일 때만 승격한다
                m0 = _mark_start(cues, m)
                for i, j in enumerate(judged):
                    if i in used or j.code != "out" or j.transition is None:
                        continue
                    tr = j.transition
                    b_r, a_r = tr.before, tr.after
                    nxt = ((b_r.inning, "bot") if b_r.half == "top"
                           else (b_r.inning + 1, "top"))
                    end_half = (
                        (a_r.inning, a_r.half) == nxt
                        or ((a_r.inning, a_r.half) == (b_r.inning, b_r.half) and a_r.outs == 3)
                    )
                    if not (tr.half_change and end_half and tr.outs_made == 1 and not tr.runs
                            and b_r.t + K_MARK_LAG < m0 <= j.t <= m.t + K_MARK_JUMP_SEC):
                        continue
                    v = _pitch_view(cues, tr)
                    if (v is not None and v.kind == NO_PLAY
                            and m0 - K_MARK_SEC <= v.t <= m.t + K_MARK_OWN_VIEW
                            and not any(c.kind == IN_PLAY and b_r.t < c.t <= j.t for c in cues)
                            and not any(c.kind in (PITCH_SEEN, NO_PLAY, VIEW_UNKNOWN)
                                        and m.t + K_MARK_OWN_VIEW < c.t <= j.t for c in cues)):
                        lag.append(i)
            if lag:
                i = lag[-1]
                used.add(i)
                j = judged[i]
                judged[i] = Judgment(j.t, "result", "strikeout", max(j.confidence, 0.6),
                                     j.evidence + [_ev(m)], j.transition, dict(j.detail))
            continue
        # 점수판이 그 투구 화면 도중에 먼저 바뀌고 표시가 화면이 끝나기 전에 떴어도 그 전이다(TVING)
        after = [i for i, j in enumerate(judged) if j.transition is not None
                 and j.transition.outs_made >= 1
                 and m.t <= max(j.t, j.detail.get("pitch_t", j.t))
                 and j.t <= m.t + K_MARK_JUMP_SEC
                 and (j.t <= m.t + K_MARK_SEC or viewed and not any(
                     c.kind in (IN_PLAY, NO_PLAY, VIEW_UNKNOWN)
                     and m.t + K_MARK_OWN_VIEW < c.t <= j.t for c in cues))]
        if not after:
            # 아웃 전이가 표시를 품고 있고 사이에 다른 투구가 없으면 그 전이의 삼진이다 — 표시만으로
            # 또 내면 삼진이 둘이 된다(PO 2차전 3K, 아웃 판독이 34초 뒤)
            after = [i for i, j in enumerate(judged) if j.transition is not None
                     and j.transition.outs_made >= 1 and j.transition.before.t < m.t <= j.t
                     and viewed and not any(c.kind in (IN_PLAY, NO_PLAY, VIEW_UNKNOWN)
                                            and m.t + K_MARK_OWN_VIEW < c.t <= j.t for c in cues)]
        if not after and basis.strikes != 2:
            continue  # 2스트라이크를 못 본 표시만으로는 삼진을 내지 않는다
        if not after:
            outs_near = any(j.transition is not None and j.transition.outs_made >= 1
                            and m.t - 3.0 <= j.t <= m.t + K_MARK_JUMP_SEC for j in judged)
            # 바로 전 판독이 오래전이면(판독이 끊김) 그 상태를 이 표시의 타석으로 볼 수 없다.
            # 상태가 그대로라 판독이 37초 비었던 정상 사례(정우주 3K)는 넘기도록 60초
            recent = m.t - prev[-1].t <= K_MARK_STALE_SEC
            if (finished and recent and not outs_near
                    and all(abs(a.t - m.t) > K_MARK_JUMP_SEC for a in alone)):
                where = prev[-1]
                # 표시가 그 삼진 투구 화면보다 먼저 떴으면 판정을 그 투구(화면 끝)에 붙인다
                own = [c.t for c in cues if c.kind in (IN_PLAY, NO_PLAY, VIEW_UNKNOWN)
                       and m.t <= c.t <= m.t + K_MARK_OWN_VIEW]
                info = {"inning": where.inning, "half": where.half, "mark_only": True}
                alone.append(Judgment(max(own, default=m.t), "call", "strikeout", 0.5,
                                      [_ev(m)], None, info))
            continue
        i = min(after, key=lambda i: judged[i].t)
        if i in used:
            continue
        j = judged[i]
        tr = j.transition
        # 같은 이닝에 점수가 났으면 삼진이 아니다(희생플라이·땅볼 타점) — 이닝이 바뀐 전이의 점수는
        # 다른 공격 차례에서 났을 수 있다
        scored = tr is not None and tr.runs and not tr.half_change
        if basis.strikes != 2 and tr is not None:
            view = _pitch_view(cues, tr)
            unbatted = (view is not None and view.kind == NO_PLAY and tr.outs_made == 1
                        and (tr.half_change or tr.before.bases == tr.after.bases))
            if not unbatted:
                continue
        used.add(i)
        if (j.code == "out" and tr is not None and not scored
                and (tr.outs_made == 1 or j.detail.get("merged"))):
            judged[i] = Judgment(j.t, "result", "strikeout", max(j.confidence, 0.6),
                                 j.evidence + [_ev(m)], j.transition, dict(j.detail))
        elif j.code == "strikeout":
            j.evidence.append(_ev(m))
    judged.extend(alone)


def judge(
    readings: Sequence[Reading],
    cues: Sequence[Cue],
    min_repeat: int = 2,
    window: tuple[float, float] = (CUE_BEFORE, CUE_AFTER),
    finished: bool = False,
) -> list[Judgment]:
    """점수판 판독 열 + 단서 → 판정 목록 (시간순). 투수 교체는 단서만으로 판정한다.

    `finished`: 다 본 녹화본이면 마지막 점수판 뒤 투구로 경기 끝 아웃을 판정한다(_game_end).
    실시간은 꺼 둔다 — 9회 2아웃에 공 하나 던진 뒤 다음 점수판을 읽기 전에 경기 끝이 뜬다.

    `min_repeat`: 같은 점수판이 몇 번 연속 보여야 믿나. 경기 전체는 2(오독 거르기),
    점수판이 몇 번밖에 안 나오는 하이라이트 클립은 1로 쓴다.
    `window`: 전이 앞뒤로 단서를 볼 범위(초). 하이라이트는 느린 화면 뒤에야 점수판이 다시
    보여 단서와 멀리 떨어진다 — 클립 평가에선 클립 전체를 본다.
    """
    # 3아웃 뒤 카운트만 지운 판독은 플레이가 아니다 — 빼고 전이를 만든다(scorebug.fold_cleared)
    stable = fold_cleared(stabilize(readings, min_repeat=min_repeat))
    out = []
    spent: Counter = Counter()
    trs = _split_half(_merge_split(transitions(stable), cues), cues)
    # 직전 상태가 새 상태 전에 마지막으로 다시 읽힌 시각(_in_progress_view의 VIEW_GAP)
    trs = [replace(tr, before_seen=max((r.t for r in readings if r.key() == tr.before.key()
                                        and tr.before.t <= r.t < tr.t), default=tr.before.t))
           for tr in trs]
    for tr in trs + (_game_end(stable, cues) if finished else []):
        j = _judge_spending_words(tr, cues, window, spent)
        if j is not None:
            out.append(j)
    for j in out:
        own = _in_progress_view(j.transition, cues) if j.transition is not None else None
        if own is not None:
            j.detail["pitch_t"] = own.t
    _apply_k_marks(out, cues, stable, finished, readings)
    order = {id(tr): i for i, tr in enumerate(trs)}
    last_read = max((r.t for r in readings), default=0.0)
    for j in out:
        shown = play_time(j, cues)
        if shown is not None:
            j.detail["play_t"] = round(shown, 1)
        # 루타 표시는 안타일 때만 — 실책 말이 있거나 3볼 스윙 출루(체크스윙 볼넷일 수 있음)면
        # 안 한다(독립 리뷰). 실시간은 뛰는 타자가 더 갈 수 있는 BATTER_RUN_SEC가 지나기 전엔 미룬다
        tr_ = j.transition
        said = ([c for c in cues if c.kind == "speech" and tr_.before.t <= c.t <= tr_.t]
                if tr_ is not None else [])
        settled = finished or (tr_ is not None and last_read >= tr_.t + BATTER_RUN_SEC)
        if (j.code == "reach" and tr_ is not None and settled and "observed" not in j.detail
                and not _speech(said, *NOT_HIT)):
            i = order.get(id(tr_))
            later = trs[i + 1:] if i is not None else []
            reached = (reached_base(tr_, later, cues)
                       or _hit_bases_said(tr_, cues))
            if reached:
                j.detail["hit_bases"] = reached
    # 투수 교체: 점수판 투구 수 초기화·급감과 VLM/해설 단서를 시각순으로 합친다.
    # 먼저 일어난 쪽의 시각·id를 유지해 실시간 청크 유입 시 SSE 중복·id 흔들림을 막고,
    # 서로 다른 채널(점수판 ↔ 해설/VLM)이 같은 수비 팀 60초 안에 겹칠 때만 근거를 보강한다.
    # 첫 플레이 전 선발 소개('마운드에 올라와 있는 후라도')는 교체가 아니다(독립 리뷰)
    first_play = min((j.t for j in out if j.transition is not None), default=float("inf"))
    candidates: list[tuple[float, str, str, Judgment]] = []
    for j in _pitch_count_changes(readings, stable, min_repeat):
        candidates.append((j.t, "scorebug", j.detail.get("half", ""), j))
    for c in sorted(cues, key=lambda c: c.t):
        is_change = c.kind == "pitching_change" or (
            c.kind == "speech" and (("투수" in c.text and "교체" in c.text)
                                    or (c.t >= first_play and _pitcher_in_said(c.text)))
        )
        if not is_change:
            continue
        # 교체는 보통 이닝 사이에 한다 — 점수판이 다음 이닝으로 넘어가는 몇 초를 기다린다
        at = [r for r in stable if r.t <= c.t + SUB_LOOKAHEAD]
        where = at[-1] if at else (stable[0] if stable else None)
        half_key = where.half if where else ""
        half = {"inning": where.inning, "half": where.half} if where else {}
        src = "vlm" if c.kind == "pitching_change" else "speech"
        candidates.append((c.t, src, half_key,
                           Judgment(c.t, "sub", "pitcher", 0.6, [_ev(c)], None, half)))
    # 시각순 병합 — 같은 시각이면 점수판(영상)을 먼저 둔다
    candidates.sort(key=lambda item: (item[0], item[1] != "scorebug"))
    sb_subs = [
        (t, half_key, sub.detail.get("inning"))
        for t, src, half_key, sub in candidates if src == "scorebug"
    ]

    def _can_merge_sub(
        t: float, src: str, half_key: str, inn: Optional[int],
        item_t: float, item_srcs: set[str], dup: Judgment,
    ) -> bool:
        if abs(t - item_t) > SUB_DEDUP_SEC:
            return False
        dup_half = dup.detail.get("half") or ""
        if half_key and dup_half and dup_half != half_key:
            return False
        dup_inn = dup.detail.get("inning")
        if inn is None or dup_inn is None or inn == dup_inn:
            return True
        both_sb = src == "scorebug" and "scorebug" in item_srcs
        if both_sb:
            return False
        neither_sb = src != "scorebug" and "scorebug" not in item_srcs
        if neither_sb:
            return abs(inn - dup_inn) <= 1
        # 점수판 ↔ 해설/VLM 교차 경계: 이닝 전환 직전/직후 ±1 이닝 추정 오차만 허용
        if abs(inn - dup_inn) > 1:
            return False
        t_sb, t_cue, cue_inn = (
            (t, item_t, dup_inn) if src == "scorebug" else (item_t, t, inn)
        )
        # 앞 이닝 점수판 교체가 끝난 뒤(SUB_LOOKAHEAD 초과) 나온 다음 이닝 해설은 별개 교체
        if t_cue > t_sb + SUB_LOOKAHEAD:
            return False
        # 해설 이닝과 정확히 일치하는 점수판 교체가 근처에 따로 있으면 그쪽에 양보
        if any(
            sb_inn == cue_inn and abs(sb_t - t_cue) <= SUB_DEDUP_SEC
            and (not half_key or not sb_half or sb_half == half_key)
            for sb_t, sb_half, sb_inn in sb_subs
        ):
            return False
        return True

    seen_change: list[tuple[float, set[str], Judgment]] = []
    for t, src, half_key, sub in candidates:
        inning_key = sub.detail.get("inning")
        matches = [
            item for item in seen_change
            if _can_merge_sub(t, src, half_key, inning_key, item[0], item[1], item[2])
        ]
        if matches:
            _, srcs, dup = min(matches, key=lambda item: abs(t - item[0]))
            for k in ("inning", "half"):
                if k in sub.detail and k not in dup.detail:
                    dup.detail[k] = sub.detail[k]
            # 서로 다른 채널(점수판 ↔ 해설/VLM) 교차 확인일 때만 근거·확신도 1회 보강
            if src not in srcs and ("scorebug" in srcs or src == "scorebug"):
                srcs.add(src)
                for ev_text in sub.evidence:
                    if ev_text not in dup.evidence:
                        dup.evidence.append(ev_text)
                if src == "scorebug" and "inning" in sub.detail:
                    # 점수판 확정 이닝이 해설 추정 이닝보다 정확하다
                    dup.detail["inning"] = sub.detail["inning"]
                for k in ("pitch_count_before", "pitch_count_after"):
                    if k in sub.detail and k not in dup.detail:
                        dup.detail[k] = sub.detail[k]
                dup.confidence = min(1.0, max(dup.confidence, 0.75) + 0.2)
            continue
        seen_change.append((t, {src}, sub))
        out.append(sub)
    out += judge_calls(cues, stable)
    for j in out:
        _balk_kind(j, cues)
    return sorted(out, key=lambda j: j.t)


# 점수판 투구 수 기반 투수 교체 판별 기준 — 수비 팀(top=홈 투수, bot=원정 투수)별 독립 추적
PITCH_CHANGE_MIN_PREV = 5  # 최소 이만큼 던진 투수가 내려갈 때만(초반 1→0 오독 방어)
PITCH_CHANGE_DROP = 5  # 이전 누적 최대 투구 수보다 최소 이만큼 줄어야 교체 후보
PITCH_CHANGE_MAX_NEW = 15  # 새 투수 첫 포착 시 최대 투구 수(하이라이트 이닝 건너뜀 허용)
PITCH_CHANGE_SPIKE_JUMP = 30  # 단일 판독 급상승 스파이크 상한(뒷받침 없으면 오독으로 무시)
PITCH_CHANGE_CONFIRM_GAP = 15  # min_repeat>=2 확인 시 새 투수 투구 수 허용 증가 폭
PITCH_CHANGE_CONFIRM_SEC = 45.0  # min_repeat>=2 확인 창 상한(초 — 원거리 오독 결합 방지)
SUB_DEDUP_SEC = 60.0  # 같은 수비 팀 투수 교체 중복 방지 창(초)
MAX_VALID_INNING = 15  # 투구 수(109·21 등)를 이닝으로 오독한 비정상 이닝 차단 상한


def _pitch_count_changes(
    readings: Sequence[Reading], stable: Sequence[Reading], min_repeat: int = 2
) -> list[Judgment]:
    """점수판 투구 수(pitch_count) 초기화·급감으로 투수 교체를 감지한다.

    원정 공격(top)은 홈 팀 투수, 홈 공격(bot)은 원정 팀 투수가 던지므로 반 이닝 종류별로
    독립 추적한다. 안정 반 이닝 밖의 이닝 오독(109회·21회 등), 동일 시각 중복 판독,
    1~2장 급상승 구속 스파이크(13→153→153→18), 1장 급락 오독(68→0→69)을 모두 걸러낸다.
    """
    max_inning = max(MAX_VALID_INNING, max((s.inning for s in stable), default=0))
    raw = [r for r in sorted(readings, key=lambda x: x.t)
           if r.pitch_count is not None and 0 <= r.pitch_count <= MAX_PITCH_COUNT
           and r.half in ("top", "bot") and 1 <= r.inning <= max_inning]
    by_half: dict[str, list[Reading]] = {}
    for half in ("top", "bot"):
        st_half = [s for s in stable if s.half == half and 1 <= s.inning <= max_inning]
        min_st = min((s.inning for s in st_half), default=1)
        max_st = max((s.inning for s in st_half), default=max_inning)
        max_st_t = max((s.t for s in st_half), default=-1e9)
        cand: list[Reading] = []
        for r in raw:
            if r.half != half:
                continue
            # 안정(stable) 이닝 범위 [min_st, max_st] 밖의 이닝 오독 제거
            # (중간 이닝 누락은 [5, 7] 범위로 보존, 실시간 끝단 신규 이닝 +2 허용)
            if st_half:
                hi = max_st + 2 if r.t > max_st_t else max_st
                if not (min_st <= r.inning <= hi):
                    continue
            if cand and r.t == cand[-1].t:  # 동일 시각 중복 판독은 1장만
                if r.inning == cand[-1].inning:
                    cand[-1] = r
                else:
                    prev_c = cand[-2].inning if len(cand) >= 2 else None
                    keep_prev = prev_c is not None and (
                        cand[-1].inning == prev_c or r.inning < prev_c <= cand[-1].inning
                    )
                    if not keep_prev:
                        cand[-1] = r
                continue
            cand.append(r)
        # 앞뒤가 같은 이닝인 1장 오독(2→5→2)뿐 아니라, 시작·이닝 경계의 1장 상향 이닝 오독
        # (7→6→6, 5→7→6→6)이 뒤 정상 이닝 블록을 통째로 역행 제거하는 것을 막는다.
        # 단, 뒤 2장이 이미 지나온 과거 이닝(next_in < prev_in)이면 정상 진입 판독을 유지한다
        cleaned: list[Reading] = []
        for idx, r in enumerate(cand):
            prev_in = cleaned[-1].inning if cleaned else None
            next_in = cand[idx + 1].inning if idx + 1 < len(cand) else None
            next2_in = cand[idx + 2].inning if idx + 2 < len(cand) else None
            if prev_in is not None and next_in is not None and prev_in == next_in != r.inning:
                continue
            if (prev_in != r.inning and next_in is not None and next2_in is not None
                    and r.inning > next_in and next_in == next2_in
                    and (prev_in is None or next_in >= prev_in)):
                continue
            if cleaned and r.inning < cleaned[-1].inning:
                continue
            cleaned.append(r)
        by_half[half] = cleaned

    found: list[Judgment] = []
    for half, seq in by_half.items():
        cur_max: Optional[int] = None
        cur_max_t = -1e9
        cur_max_inning: Optional[int] = None
        last_sub_t = -1e9
        last_sub_inning: Optional[int] = None
        for i, r in enumerate(seq):
            pc = r.pitch_count
            assert pc is not None
            tail = seq[i + 1:]
            if cur_max is None:
                if min_repeat >= 2:
                    # 첫 판독이 1장짜리 급상승 오독(92→13→14)이면 건너뛴다
                    confirmed = any(
                        t.pitch_count is not None
                        and abs(t.pitch_count - pc) <= PITCH_CHANGE_SPIKE_JUMP
                        and t.pitch_count >= pc - 2
                        for t in tail[:2]
                    )
                    if confirmed:
                        cur_max, cur_max_t, cur_max_inning = pc, r.t, r.inning
                else:
                    cur_max, cur_max_t, cur_max_inning = pc, r.t, r.inning
                continue
            if pc >= cur_max:
                jump = pc - cur_max
                # 구속(149~156 km/h) 1~2장 스파이크: 같은 이닝·단시간 +30 급등 뒤 원복 시 무시
                # (이닝 점프나 중간 교체 리셋(t < cur_max) 이후는 스파이크로 보지 않는다)
                near_prev = (
                    r.inning == cur_max_inning or r.t - cur_max_t <= PITCH_CHANGE_CONFIRM_SEC
                )
                if jump >= PITCH_CHANGE_SPIKE_JUMP and near_prev:
                    reverted = False
                    for t in tail[:3]:
                        if t.pitch_count is None:
                            continue
                        if t.pitch_count < cur_max:
                            break
                        if (t.inning <= r.inning + 1
                                and t.pitch_count <= cur_max + PITCH_CHANGE_SPIKE_JUMP):
                            reverted = True
                            break
                    if reverted:
                        continue
                # min_repeat>=2에서 DROP(5) 이상 상승은 다음 판독 뒷받침이 있어야 cur_max 갱신
                # (10→21→11 · 교체 직후 0→12→1 단일 상승 스파이크 오탐 차단, 독립 리뷰)
                need_confirm = (jump >= PITCH_CHANGE_DROP if min_repeat >= 2
                                else jump > PITCH_CHANGE_SPIKE_JUMP)
                if not need_confirm:
                    cur_max, cur_max_t, cur_max_inning = pc, r.t, r.inning
                elif any(t.pitch_count is not None and t.pitch_count >= pc - 5
                         for t in tail[:2]):
                    cur_max, cur_max_t, cur_max_inning = pc, r.t, r.inning
                continue
            # 감소 — 교체 후보 조건 확인
            if (cur_max < PITCH_CHANGE_MIN_PREV
                    or cur_max - pc < PITCH_CHANGE_DROP
                    or pc > PITCH_CHANGE_MAX_NEW):
                continue
            # 하이라이트는 이닝이 40초 만에 바뀔 수 있어 같은 이닝 안에서만 쿨다운 적용
            # (이닝 역행 오독은 위 cleaned 필터에서 이미 제거됨)
            if r.t - last_sub_t <= SUB_DEDUP_SEC and r.inning == last_sub_inning:
                continue
            if min_repeat >= 2:
                ok = False
                for nxt in tail[:3]:
                    if nxt.t - r.t > PITCH_CHANGE_CONFIRM_SEC:
                        break
                    npc = nxt.pitch_count
                    assert npc is not None
                    if npc >= cur_max - 2:  # 이전 투구 수로 원복 → 1장 급락 오독
                        break
                    if (npc <= pc + PITCH_CHANGE_CONFIRM_GAP
                            and npc <= cur_max - PITCH_CHANGE_DROP):
                        ok = True
                        break
                if not ok:
                    continue
            else:
                if tail and tail[0].pitch_count is not None:
                    n0 = tail[0]
                    assert n0.pitch_count is not None
                    same_short = (
                        n0.inning == r.inning and n0.t - r.t <= PITCH_CHANGE_CONFIRM_SEC
                    )
                    if n0.pitch_count >= cur_max - 2 or (
                        same_short and n0.pitch_count > pc + PITCH_CHANGE_CONFIRM_GAP
                    ):
                        continue
            found.append(Judgment(
                r.t, "sub", "pitcher", 0.75,
                [f"[점수판] 투구 수 {cur_max}→{pc} ({r.t:.0f}s)"], None,
                {"inning": r.inning, "half": half,
                 "pitch_count_before": cur_max, "pitch_count_after": pc},
            ))
            cur_max, cur_max_t, cur_max_inning = pc, r.t, r.inning
            last_sub_t = r.t
            last_sub_inning = r.inning
    return sorted(found, key=lambda j: j.t)


# 녹화본 화면에서 결과를 띄우는 시각 — 점수판이 바뀐 때(다시보기 뒤라 투구보다 중앙값 8.5초, 길게는
# 30초 늦다, 2025 플레이오프 4차전 앞 10분)가 아니라 그 공 뒤 화면이 시작되고 이만큼 뒤
REVEAL_SEC = 3.0
# 이보다 많이 당기지 않는다 — 관절이 결정구 화면을 놓치면 앞 공 화면이 잡혀 결과가 공보다 먼저 뜬다
# (전 재료: 20초 넘게 당긴 57건 중 8건이 그 칸 시작보다 앞, 20초 안은 545건 중 34건 — 그중 반은
# 0~2초 차이로 판정이 다음 칸에 늦게 넘어온 것)
MAX_SHIFT_SEC = 20.0
# 투수 교체 해설 — '마운드에 올라왔습니다'·'마운드 위에 황준서가 있습니다'·'등판을 마무리'·
# '마운드에서 내려갑니다'(받아쓰기 전체 2026-11-30, 83곳). 코치·감독의 마운드 방문은 아니다
PITCHER_IN = re.compile(
    r"마운드(?:에|를|가|에서)?\s*[^.!?]{0,14}?(?:올라왔|올라와\s*있|올랐|오르게|올렸|넘겼|이어받|지키게|"
    r"교체|바뀌었|내려[가갔오와])"
    r"|마운드\s*위에는?\s*[^.!?]{0,14}?(?:있습니다|서\s*있)|등판을\s*마무리")
# 코치·감독·포수가 '올라왔다/올라간다'(방문)와 '올라왔을 때·올랐던'(회상)은 교체가 아니다.
# 감독이 투수를 '올렸다'(타동사)는 교체다(독립 리뷰: '투수코치가 다시 마운드에…'·
# '포수 박동원이…'가 교체로)
MOUND_VISIT = re.compile(r"(?:코치|감독|포수)[^.!?]{0,20}?마운드[^.!?]{0,6}?올라(?:왔|와|갑|가|간)"
                         r"|마운드에?\s*올라(?:왔을|온)\s*때|올라왔던|올랐던")


def _pitcher_in_said(text: str) -> bool:
    return bool(PITCHER_IN.search(text)) and not MOUND_VISIT.search(text)


def play_time(j: "Judgment", cues: Sequence[Cue]) -> Optional[float]:
    """녹화본에서 이 결과를 화면에 띄울 시각 — 그 공 뒤 화면 + REVEAL_SEC.
    모르면 None(판정 시각 그대로).

    한 플레이로 끝난 전이만: 여러 플레이가 합쳐진 전이(merged, 사람 수가 안 맞음, 1사 이하에서
    반 이닝이 끝났는데 병살이 아님)는 첫 공에 띄우면 뒤 플레이의 아웃·득점까지 미리 보인다."""
    tr = j.transition
    # 점수판이 그 공의 화면 도중에 바뀌었으면(pitch_t) 이미 그 공에 붙어 있다
    if (tr is None or j.kind == "sub" or j.detail.get("merged") or not one_play(tr)
            or "pitch_t" in j.detail):
        return None
    if tr.half_change and tr.outs_made > 1 and j.code not in ("double_play", "triple_play"):
        return None
    view = _pitch_view(cues, tr)
    # 그 화면의 공이 직전 상태가 보이기 전에 던진 것이면(화면이 직전 상태 판독 직후에 끝남) 결정구가
    # 아니다 — 관절이 결정구를 놓쳤다(독립 리뷰: 2-2를 만든 공 화면에 삼진을 띄움)
    if (view is None or view.t <= tr.before.t
            or _view_of_earlier_pitch(cues, view, tr.before.t)):
        return None
    # 그 화면 뒤에 새 투구 화면·투구가 있으면 결정구는 그 뒤 공이다 — 앞 공 화면에 띄우면 결과가
    # 공보다 먼저 뜬다(전 재료 검사: 판정 701건 중 140건이 그 칸 시작보다 앞)
    if any(c.kind in (VIEW_START, PITCH_SEEN) and view.t < c.t <= tr.t for c in cues):
        return None
    shown = view.t + REVEAL_SEC
    return shown if j.t - MAX_SHIFT_SEC <= shown < j.t else None


BATTER_RUN_SEC = 15.0  # 점수판이 타자를 1루에 먼저 찍고 2루로 옮기기까지(KS2 187초 1루 → 194초 2루)


def reached_base(tr: Transition, later: Sequence[Transition] = (),
                 cues: Sequence[Cue] = ()) -> Optional[int]:
    """베이스가 빈 채로 타자 혼자 나갔으면 도착한 베이스(1·2·3) — 1루타·2루타·3루타 모양.
    주자가 있었으면 누가 어디로 갔는지 점수판만으로 못 가린다.

    점수판은 뛰는 타자를 한 베이스씩 옮겨 찍는다 — 새 투구 없이 BATTER_RUN_SEC 안에 그 타자 혼자
    다음 베이스로 가면 같은 안타다(2루타 5개가 '1루타'로, 2024 한국시리즈 2차전)."""
    if tr.half_change or tr.outs_made or tr.runs or any(tr.before.bases):
        return None
    after = tr.after.bases
    if sum(after) != 1:
        return None
    base, cur = after.index(True) + 1, tr
    for nxt in later:
        if nxt.t - tr.t > BATTER_RUN_SEC or nxt.half_change or nxt.outs_made or nxt.runs:
            break
        if any(c.kind in (VIEW_START, PITCH_SEEN) and cur.t < c.t <= nxt.t for c in cues):
            break
        b, a = nxt.before.bases, nxt.after.bases
        if b == a:  # 카운트만 바뀜 — 다음 타자다
            break
        if not (sum(b) == 1 and sum(a) == 1 and b.index(True) == base - 1
                and a.index(True) == base):
            # 판독이 빠져 두 베이스를 한 번에 갔거나 다른 모양 — 어디서 멈췄는지 모른다(독립 리뷰:
            # 1루 → 3루가 '1루타')
            return None
        base, cur = base + 1, nxt
    return base


def _hit_bases_said(tr: Transition, cues: Sequence[Cue]) -> Optional[int]:
    """직전 상태가 보인 뒤 ~ 새 상태가 보일 때의 해설이 2루타·3루타라고 했나.
    새 상태 모양이 그 베이스에 선 타자와 맞을 때만 — 타자가 2루면 1루가 비고, 3루면 1·2루가
    빈다(독립 리뷰: 1루 → 1·2루에 앞 타석 '2루타' 말이 '2루타'로)."""
    said = [c for c in cues if c.kind == "speech" and tr.before.t <= c.t <= tr.t]
    a = tr.after.bases
    if a[2] and not a[0] and not a[1] and _speech(said, "3루타", "쓰리베이스"):
        return 3
    if a[1] and not a[0] and _speech(said, "2루타", "투베이스"):
        return 2
    return None


NOT_HIT = ("실책", "에러", "악송구", "포구 실수")


def _in_progress_view(tr: Transition, cues: Sequence[Cue]) -> Optional[Cue]:
    """새 점수판이 투구 순간 뒤, 그 투구 화면이 끝나기 전에 보였으면 그 투구 화면이 끝난 단서.

    그 플레이는 이 투구의 결과다 — TVING은 투구 화면이 이어지는 동안(타자가 1루로 걷는 동안,
    투수가 공을 받는 동안) 점수판을 바꿔 판정이 앞 투구 칸에 들어갔다(KS1 볼넷 둘·삼진 둘,
    2026-11-09). 판정 시각(점수판이 바뀐 때)은 그대로 두고 `detail["pitch_t"]`로 싣는다.
    아니다: 투구 순간이 직전 상태가 보이기 전(앞 타석 공), 반 이닝이 바뀐 전이(진행 중인 투구가
    새 반 이닝 것일 수 있다 — PO 1차전 3아웃이 다음 이닝 삼진 화면을 가져감), 직전 상태 뒤에
    공이 맞아 나간 화면이 이미 끝났다(그 타구의 결과가 늦게 보인 것 — 독립 리뷰). 관절이 없으면
    (실시간) 없다.
    """
    if tr.half_change:
        return None
    # 타석이 끝난 전이인데 새 타자 카운트가 벌써 진행됐으면 진행 중인 투구는 새 타자 것이다(KS3:
    # 삼진 뒤 다음 타자 3-1에서야 읽힌 점수판이 그 투구 칸으로 가 삼진이 한 칸 밀림)
    # 새 상태의 카운트를 그 시각보다 한참 뒤에 읽었으면(판독기가 시각을 주자·아웃이 바뀐 초로
    # 앞당김) 그 카운트는 그 뒤 투구까지 담는다 — 진행된 카운트로 보지 않는다(2025 와일드카드
    # 1차전 4회초 볼넷: 479초로 앞당긴 판독의 카운트 0-1은 다음 타자 첫 공 뒤 화면 값이라 볼넷이
    # 앞 칸에 들어감)
    b, a = tr.before, tr.after
    a_count = (0, 0) if a.late_count() else (a.balls, a.strikes)
    if (a_count[0] < b.balls or a_count[1] < b.strikes) and a_count != (0, 0):
        return None
    seen = max(tr.before.t, tr.before_seen if tr.before_seen is not None else tr.before.t)
    views = [c for c in cues if c.kind in (IN_PLAY, NO_PLAY, VIEW_UNKNOWN)]
    # 직전 상태 재판독(seen)보다 BOARD_LAG_SEC 넘게 앞서 이미 화면이 끝난 과거 파울·볼 투구는
    # 진행 중인 투구가 아니다(PO 2차전 5회말 3-2) — 지연 재판독 안의 결정구는 보존한다(독립 리뷰)
    thrown = [c.t for c in cues if c.kind == PITCH_SEEN and tr.before.t < c.t < tr.t
              and not any(c.t < v.t <= seen - BOARD_LAG_SEC for v in views)]
    if not thrown:
        # 직전 상태가 그 투구 화면 안에서 처음 보였고 화면이 끝나기 전에 바뀌었으면 그 투구의
        # 결과다 —
        # 관절이 잰 투구 순간(스윙 시각)이 판독 시각보다 늦게 잡혀도(KS4 볼넷 둘: 판독은 구간 시작
        # 시각이라 이르다)
        starts = [c.t for c in cues if c.kind == VIEW_START and c.t <= tr.before.t]
        # 직전 상태가 보인 뒤 시작한 투구 화면도 — 그 사이 끝난 투구 화면이 없으면 직전 상태 다음
        # 공은 이 화면의 공이다. 판독 시각을 화소가 바뀐 초로 앞당기면(판독기 v5) 점수판이 관절이 잰
        # 투구 순간보다 1초쯤 먼저 바뀐 것으로 찍힌다(준플레이오프 2차전 3-0 볼넷, 한국시리즈 1차전)
        # 새 상태의 카운트가 0-0일 때만 — 벌써 진행된 카운트(0-2)면 그 화면의 공은 다음 타자
        # 것이다(투수 모음 4K: 앞 아웃이 다음 타자 삼진 화면으로 옮겨 삼진 표시를 가져감).
        # 화면이 시작하고 공을 던지기 전(PITCH_WINDUP)에 바뀐 점수판은 앞 플레이다(한국시리즈
        # 3차전: 땅볼 아웃이 다음 화면 시작 0.2초 뒤에야 올라감)
        # 그 화면이 직전 상태 뒤 첫 투구 화면이고 직전 상태가 보이고 곧바로(VIEW_GAP 안) 시작했어야
        # 한다 — 그 사이 다른 투구가 끼어들 틈이 없다. 앞 타석 화면의 단서가 빠진 채 한참 뒤 다음
        # 타자 화면이 앞 플레이를 가져가 홈런이 '출루', 땅볼이 '삼진'이 됐다(독립 리뷰)
        # 직전 상태가 마지막으로 다시 읽힌 때부터 잰다(PO 4차전: 2-2가 1097초에 처음, 1101초에
        # 다시 읽히고 1101.1초에 투구 화면 시작)
        after_before = [c.t for c in cues if c.kind == VIEW_START and seen < c.t <= tr.t]
        later = [t for t in after_before if t <= tr.t - PITCH_WINDUP]
        if (len(after_before) == 1 and later and later[0] - seen <= VIEW_GAP
                and a_count == (0, 0)
                and not any(c.kind in (IN_PLAY, NO_PLAY, VIEW_UNKNOWN)
                            and seen < c.t < later[0] for c in cues)):
            starts = [later[0]]
        if not starts:
            return None
        # 투구 하나짜리 화면이어야 하고(긴 화면엔 다른 투구가 섞인다), 그 화면에서 잰 투구가 직전
        # 상태가 보인 뒤다 — 앞 투구로 이미 바뀐 상태가 늦게 읽힌 게 아니다(독립 리뷰). 투구 순간은
        # 그 화면이 끝나기 전 것만 — 뒤쪽 다른 화면의 투구를 빌리지 않는다(독립 리뷰)
        ends = [c.t for c in cues
                if c.kind in (IN_PLAY, NO_PLAY, VIEW_UNKNOWN) and c.t > max(starts)]
        own = [c.t for c in cues if c.kind == PITCH_SEEN and max(starts) < c.t
               and (not ends or c.t <= min(ends))]
        long_shot = bool(ends) and min(ends) - max(starts) > ONE_PITCH_SHOT
        if not own or not ends or long_shot or min(own) <= tr.before.t:
            return None
        thrown, marker = [max(starts)], VIEW_START
    else:
        marker = PITCH_SEEN
    pitch = max(thrown)
    batted = [c for c in views if c.kind == IN_PLAY and tr.before.t < c.t <= tr.t]
    # 앞 투구 뒤 '맞아 나감'이 있어도, 마지막 투구 뒤 점수판이 삼진 표시를 띄웠으면 그 투구가
    # 결정구다
    # — 2025 플레이오프 3차전 8회말 김태훈: 777초 스트라이크 뒤 넓은 화면(2루 주자를 비춤)을 관절이
    # '맞아 나감'으로 봐 780초 헛스윙 삼진(782.8초 3K)이 앞 칸 '아웃'으로 갔다
    marked = batted and max(c.t for c in batted) < pitch and any(
        c.kind == K_MARK and pitch < c.t <= pitch + K_MARK_SEC for c in cues)
    if batted and not marked:
        return None
    ends = [c for c in views if c.t > pitch]
    end = min(ends, key=lambda c: c.t) if ends else None
    if end is None or end.t <= tr.t:
        return None
    # 그 투구의 화면 단서가 빠졌으면 다음 투구 화면을 빌리지 않는다(독립 리뷰)
    if any(c.kind == marker and pitch < c.t < end.t for c in cues):
        return None
    return end


# ── 영상 먼저, 해설은 검사 ────────────────────────────────────────────────
# 영상 판정은 해설을 보지 않고 끝낸다. 해설은 그 판정이 맞는지 되묻는 데만 쓴다.
CHECK_CONFIRMED = "confirmed"  # 영상 판정을 해설이 뒷받침
CHECK_VIDEO_ONLY = "video_only"  # 해설이 말이 없다 — 영상 판정 그대로
CHECK_REFINED = "refined"  # 영상은 일반 결과까지, 종류는 해설이 댔다 — 서로 어긋나지 않는다
# (아래 둘은 영상 신호가 늘면 줄어야 할 몫 — 지금은 카드를 띄운다. 해설뿐인 판정을 막으면
#  클립 평가에서 정답이 그만큼 빠진다: data/clip_eval/ABLATION.md)
CHECK_SPEECH_ONLY = "speech_only"  # 영상 판정 없이 해설 낱말로만 — 영상으로 옮겨야 할 몫
CHECK_CONFLICT = "conflict"  # 영상과 해설이 다른 판정 — 카드를 보류한다
HOLD_CONFIDENCE = 0.4  # 보류 — MIN_CONFIDENCE 아래라 상태만 반영하고 카드는 안 뜬다
CHECK_WINDOW = (10.0, CUE_AFTER)  # 해설을 대조할 범위 — 지난 일 언급을 덜 받게 판정보다 좁다
# 이름은 달라도 같은 판정: (영상, 해설)이 이 짝이면 어긋난 것이 아니다
SAME_KIND = frozenset({("strikeout", "dropped_third_strike"), ("caught_stealing", "steal")})


def split_cues(cues: Sequence[Cue]) -> tuple[list[Cue], list[Cue]]:
    """(화면에서 본 단서, 귀로 들은 해설). 자막은 화면에 있는 글자라 본 쪽이다."""
    def heard(c: Cue) -> bool:
        return c.kind == "speech" and not c.text.startswith("[자막]")

    return [c for c in cues if not heard(c)], [c for c in cues if heard(c)]


def _same_play(j: Judgment, video: Sequence[Judgment]) -> Optional[Judgment]:
    if j.transition is not None:
        return next((v for v in video if v.transition is not None and v.t == j.t), None)
    jh = j.detail.get("half")
    ji = j.detail.get("inning")
    matches = [
        v for v in video
        if v.transition is None and v.code == j.code
        and abs(v.t - j.t) <= CALL_GAP
        and (not jh or not v.detail.get("half") or v.detail.get("half") == jh)
        and (ji is None or v.detail.get("inning") is None or v.detail.get("inning") == ji)
    ]
    if not matches:
        return None
    return min(matches, key=lambda v: abs(v.t - j.t))


def _commentary_says(t: float, heard: Sequence[Cue], window: tuple[float, float],
                     tr: Optional[Transition] = None) -> set[str]:
    """그 장면 앞뒤로 해설이 말한 판정 코드. 점수판 전이면 직전 상태가 보인 때부터 새 상태가 보인
    때까지 한 말도 본다 — 하이라이트는 다시보기가 길어 새 점수판이 30초 넘게 뒤에 보인다."""
    near = list(_near(heard, t, *window))
    if tr is not None:
        piece = _piece_sec(heard)
        lo = tr.before.t - piece if tr.half_change else tr.before.t
        near += [c for c in heard if (c.t > lo if tr.half_change else c.t >= lo)
                 and c.t <= tr.t + window[1] and c not in near]
    said: set[str] = set()
    for code, _, words in _CUE_ONLY:
        if code == "double_play":
            hit = _dp_said(near) is not None
        elif code == "hbp":
            hit = _hbp_speech(near, tr.runs if tr is not None else 1) is not None
        elif code == "walk":
            hit = _walk_speech(
                near, tr.runs if tr is not None else 1,
                tr.before.strikes if tr is not None else None,
            ) is not None
        else:
            hit = _speech(near, *words) is not None
        if hit:
            said.add(code)
    return said


def _agrees(code: str, said: set[str]) -> bool:
    return code in said or any((code, s) in SAME_KIND or (s, code) in SAME_KIND for s in said)


def _same_transition_shape(v: Judgment, j: Judgment) -> bool:
    """두 판정의 전이 결과(아웃·득점·종료 상태)가 같은가 — _merge_split 병합 손실 방지."""
    if v.transition is None or j.transition is None:
        return False
    return (v.transition.after == j.transition.after
            and v.transition.outs_made == j.transition.outs_made
            and v.transition.runs == j.transition.runs)


def _check_play(j: Judgment, v: Judgment, said: set[str]) -> Judgment:
    """점수판 전이 판정 하나의 대조 — 영상이 종류까지 낸 판정은 해설이 말한 것과 맞춘다."""
    same_tr = _same_transition_shape(v, j)
    # 카운트 누락 시 영상만으로 4사구(walk/hbp)를 추정한 판정(inferred=True)은
    # 같은 4사구 해설 정제(walk↔hbp) 및 몸 맞음 충돌 보류(reach)를 허용한다(독립 리뷰)
    inferred_bb = bool(v.detail.get("inferred")) and v.code in ("walk", "hbp")
    # same_count 보크 모양에서 슬라이딩만으로 낸 영상 더블스틸이 해설 '보크'와 만나면 보크 정제 허용
    same_cnt_ds = bool(v.detail.get("same_count_double")) and v.code == "steal"
    # 2스트라이크를 못 본 채 스윙·클로즈업으로만 추정한 삼진(inferred)은 해설까지 넣은 판정이 타구
    # 말로 그 추정을 접었으면(일반 아웃) 해설 쪽을 따른다 — 번트는 스윙·클로즈업으로 잡힌다
    inferred_k = bool(v.detail.get("inferred")) and v.code == "strikeout"
    if v.code in GENERIC_CODES or v.confidence < MIN_CONFIDENCE:
        if v.code == j.code:
            j.detail["check"] = CHECK_VIDEO_ONLY
        else:
            j.detail.update(check=CHECK_REFINED, video_code=v.code)
    elif same_cnt_ds and j.code != v.code and (
            (j.code in ("balk", "wild_pitch", "passed_ball") and _agrees(j.code, said))
            or (j.code == "balk" and j.confidence < MIN_CONFIDENCE and not said)):
        if j.confidence < MIN_CONFIDENCE and not said:
            j.detail["check"] = CHECK_VIDEO_ONLY
        else:
            j.detail.update(check=CHECK_REFINED, video_code=v.code)
    elif inferred_k and j.code in GENERIC_CODES and _same_transition_shape(v, j):
        j.detail.update(check=CHECK_REFINED, video_code=v.code)
        j.evidence.append("해설이 타구를 말해 영상의 삼진 추정을 접음")
    elif inferred_bb and j.code != v.code and (
            (j.code in ("walk", "hbp") and _agrees(j.code, said))
            or (j.code == "reach" and not said)):
        if j.code == "reach":
            j.detail["check"] = CHECK_VIDEO_ONLY
        else:
            j.detail.update(check=CHECK_REFINED, video_code=v.code)
    elif _agrees(v.code, said):
        if (same_tr and v.code != j.code and not _agrees(v.code, {j.code})
                and not _agrees(j.code, said)):
            v.detail["check"] = CHECK_CONFIRMED
            return v
        j.detail["check"] = CHECK_CONFIRMED
    elif said:
        j.detail.update(check=CHECK_CONFLICT, video_code=v.code)
        j.evidence.append(f"영상은 {_CODE_TEXT.get(v.code, v.code)} — 해설과 달라 보류")
        j.confidence = min(j.confidence, HOLD_CONFIDENCE)
    elif same_tr:  # 대조 범위 밖의 말이 판정을 바꿨다 — 영상 판정을 그대로 둔다
        v.detail["check"] = CHECK_VIDEO_ONLY
        return v
    else:
        j.detail["check"] = CHECK_VIDEO_ONLY
    return j


def judge_checked(
    readings: Sequence[Reading],
    cues: Sequence[Cue],
    min_repeat: int = 2,
    window: tuple[float, float] = (CUE_BEFORE, CUE_AFTER),
    check_window: tuple[float, float] = CHECK_WINDOW,
    finished: bool = False,
) -> list[Judgment]:
    """영상 판정 → 해설 대조. 판정마다 `detail["check"]`에 대조 결과를 단다.

    영상 판정은 해설 없이 끝낸 뒤, 그 장면 앞뒤로 해설이 말한 판정과 맞춘다. 해설이 다른 판정을
    말하면 보류한다(점수판 상태는 그대로 반영하고 카드만 안 뜬다). 해설까지 넣은 판정(merged)은
    영상이 일반 결과까지만 냈을 때 종류를 대는 데 쓴다.
    """
    seen, heard = split_cues(cues)
    video = judge(readings, seen, min_repeat, window, finished)
    out = []
    for j in judge(readings, cues, min_repeat, window, finished):
        v = _same_play(j, video)
        if v is None:
            j.detail["check"] = CHECK_SPEECH_ONLY
        elif j.transition is not None:
            j = _check_play(j, v, _commentary_says(j.t, heard, check_window, j.transition))
        else:  # 교체·심판 선언 — 함께 일어날 수 있어 서로 어긋난다고 보지 않는다
            backed = set(j.evidence) - set(v.evidence)
            j.detail["check"] = CHECK_CONFIRMED if backed else CHECK_VIDEO_ONLY
        out.append(j)
    return out


def _balk_kind(j: Judgment, cues: Sequence[Cue]) -> None:
    """보크 판정에 '어떤 동작이 반칙이었나'를 붙인다 — 해설이 동작을 설명했을 때만.

    자세로 고른 종류는 해설과 9건 중 2건만 같아(balk_judge 실측) 쓰지 않는다. '보크'라는 말이
    같이 나온 설명만 — VLM 장면 글 '투수가 몸을 정지시킵니다'가 '정지 없음'으로 읽혔다(실측).
    """
    if j.code != "balk" or "balk_kind" in j.detail:
        return
    talk = [(c, speech_type(c.text)) for c in _near(cues, j.t, *BALK_TALK)
            if c.kind == "speech" and BALK_WORDS.search(c.text)]
    talk = [(c, k) for c, k in talk if k != "unknown"]
    if not talk:
        return
    c, kind = min(talk, key=lambda ck: abs(ck[0].t - j.t))
    j.detail["balk_kind"] = kind
    j.evidence.append(f"해설이 말한 동작: {TYPE_LABELS[kind]} ({c.t:.0f}s)")


# ── 심판 선언·특수 판정 — 해설·자막 낱말 + 확인 (점수판 전이와 따로) ─────────────
# (코드, 낱말, 확인 장면). 낱말은 무슨 판정인지를, 확인은 실제로 일어났는지를 준다.
# 해설은 '타격방해 아니었나요?', '스퀴즈 가능성도 있죠'처럼 일어나지 않은 일도 말한다 —
# 낱말 앞뒤 CALL_SPAN초에 확인 장면(심판 동작·판독 화면 등)이 있거나, 자막에 나왔거나,
# 60초 안에 두 번 넘게 말했을 때만 낸다. 흔한 말과 겹치는 낱말은 넣지 않는다
# ('퇴장'은 박수 받으며 퇴장, '블로킹'은 포수가 원바운드를 막는 것과 겹친다).
_UMPIRE = ("umpire_signal", "replay_review")
CALL_TABLE = (
    ("catcher_interference", ("타격방해", "타격 방해", "캐처 인터페어", "포수 인터페어"), _UMPIRE),
    ("obstruction", ("주루방해", "주루 방해"), _UMPIRE + ("collision",)),
    ("interference", ("수비방해", "수비 방해"), _UMPIRE + ("collision",)),
    ("video_review", ("비디오 판독", "비디오판독"), _UMPIRE),
    ("check_swing", ("체크스윙", "체크 스윙"), _UMPIRE),
    ("ejection",
     ("퇴장 명령", "퇴장 조치", "퇴장을 당", "퇴장당", "퇴장 선언", "퇴장을 선언", "퇴장이 됐",
      "퇴장 사유"), _UMPIRE),
    ("bench_clearing", ("벤치클리어링", "벤치 클리어링"), _UMPIRE),
    ("ground_rule_double", ("인정 2루타", "인정2루타"), _UMPIRE + ("ball_over_fence",)),
    ("foreign_substance", ("이물질",), _UMPIRE),
    ("pitch_clock", ("피치클락 위반", "피치 클락 위반", "피치클락 바이올레이션"), _UMPIRE),
    ("squeeze", ("스퀴즈", "스쿠즈"), ("runner_scores",)),  # Whisper '스쿠즈'(실측)
    ("missed_base", ("누의 공과", "누의공과"), _UMPIRE),
    # 관절로 잰 충돌·미끄러져 닿음(contact.py)도 '실제로 부딪혔다'는 확인이 된다
    ("home_collision", ("홈 충돌", "충돌 방지 규정", "홈플레이트 충돌"),
     _UMPIRE + ("collision", "slide_tag")),
    ("slide_rule", ("슬라이딩 규정", "슬라이딩 방해", "병살 방해 슬라이딩"),
     _UMPIRE + ("slide_tag", "collision")),
    ("runner_lane", ("3피트", "쓰리피트", "스리피트"), _UMPIRE),
    ("fan_interference", ("관중 방해", "팬 방해", "관중이 공을 건드"), _UMPIRE),
    ("intentional_drop", ("고의낙구", "고의 낙구"), _UMPIRE),
    ("passing_runner", ("주자 추월", "앞 주자를 추월", "추월 아웃"), _UMPIRE),
    ("called_game", ("콜드게임", "콜드 게임", "강우 콜드", "노게임", "서스펜디드"), _UMPIRE),
)
CALL_SPAN = 20.0
CALL_GAP = 60.0  # 같은 판정을 다시 내지 않는 간격(다시보기·해설 반복)


def _confirmation(c: Cue, cues: Sequence[Cue], words: Sequence[str],
                  kinds: Sequence[str]) -> Optional[tuple[float, str]]:
    """(확신도, 근거) — 그 말이 실제로 일어난 일이라는 확인. 없으면 None."""
    if c.text.startswith("[자막]"):
        return 0.75, "중계 자막"
    seen = next((x for x in cues if x.kind in kinds and abs(x.t - c.t) <= CALL_SPAN), None)
    if seen is not None:
        return 0.75, _ev(seen)
    again = [x for x in cues if x is not c and x.kind == "speech" and 0 < x.t - c.t <= CALL_GAP
             and any(_says(x.text.lower(), w) for w in words)]
    if again:
        return 0.5, f"해설이 다시 말함 ({again[0].t:.0f}s)"
    return None


def judge_calls(cues: Sequence[Cue], stable: Sequence[Reading] = ()) -> list[Judgment]:
    """심판 선언·특수 판정 — 점수판 모양이 없거나 한 가지로 정해지지 않는 규칙들."""
    out: list[Judgment] = []
    speech = sorted((c for c in cues if c.kind == "speech"), key=lambda c: c.t)
    for code, words, kinds in CALL_TABLE:
        last = -1e9
        for c in speech:
            if c.t - last < CALL_GAP or not any(_says(c.text.lower(), w) for w in words):
                continue
            found = _confirmation(c, cues, words, kinds)
            if found is None:
                continue
            last = c.t
            at = [r for r in stable if r.t <= c.t]
            where = at[-1] if at else (stable[0] if stable else None)
            half = {"inning": where.inning, "half": where.half} if where else {}
            out.append(Judgment(c.t, "call", code, found[0], [_ev(c), found[1]], None, half))
    return out


# 점수판 없이 단서만으로 (직캠·느린 화면 위주 하이라이트). 드문 것부터 — 흔한 말("삼진")이
# 드문 판정("낫아웃")을 덮지 않게.
_CUE_ONLY = (
    ("triple_play", "call", TRIPLE_WORDS),
    ("balk", "call", ("보크",)),
    ("dropped_third_strike", "call", ("낫아웃", "낫 아웃")),
    ("infield_fly", "call", ("인필드 플라이", "인필드플라이")),
    ("passed_ball", "call", ("포일",)),
    ("wild_pitch", "call", ("폭투",)),
    ("sac_fly", "result", ("희생플라이", "희생 플라이")),
    ("hbp", "result", HBP_WORDS),
    ("steal", "steal", ("홈스틸", "더블스틸", "더블 스틸", "도루")),
    ("double_play", "result", DP_WORDS),
    ("homerun", "result", HR_WORDS),
    ("walk", "result", WALK_WORDS),
    ("strikeout", "result", ("삼진",)),
)
GENERIC_CODES = frozenset({"out", "reach", "runner", "pitcher"})


def _keyword_judgment(cues: Sequence[Cue], conf: float, label: str) -> Optional[Judgment]:
    for code, kind, words in _CUE_ONLY:
        if code == "double_play":
            hit = _dp_said(cues)
        elif code == "hbp":
            hit = _hbp_speech(cues, runs=1)
        elif code == "walk":
            hit = _walk_speech(cues, runs=1, strikes=None)
        else:
            hit = _speech(cues, *words)
        if hit is not None:
            return Judgment(hit.t, kind, code, conf, [f"단서만({label}): " + _ev(hit)])
    return None


def _cluster(cues: Sequence[Cue], kind: str, span: float) -> list[Cue]:
    """`span`초 안에 몰린 같은 종류 단서 중 가장 큰 묶음."""
    hits = sorted((c for c in cues if c.kind == kind), key=lambda c: c.t)
    best: list[Cue] = []
    for i, c in enumerate(hits):
        group = [h for h in hits[i:] if h.t - c.t <= span]
        if len(group) > len(best):
            best = group
    return best


def _event_judgment(cues: Sequence[Cue]) -> Optional[Judgment]:
    """장면 단서의 순서로 — 해설을 못 알아들어도 동작은 보인다 (2026-10-26 KBO 클립 실측)."""
    def make(code: str, kind: str, cue: Cue, why: str) -> Judgment:
        return Judgment(cue.t, kind, code, 0.5, [f"장면 순서: {why}"])

    outs = _cluster(cues, "out_at_base", 15.0)
    if len(outs) > 3:  # 아웃은 반 이닝에 셋뿐(5.09(e)) — 넘으면 같은 장면을 되풀이해 지어낸 것
        outs = []
    if len(outs) == 3:
        return make("triple_play", "result", outs[0], f"베이스 아웃 {len(outs)}번이 15초 안에")
    over = _has(cues, "ball_over_fence")
    if over:
        return make("homerun", "result", over, "타구가 담장을 넘어감")
    hbp = _has(cues, "hit_by_pitch")
    if hbp:
        return make("hbp", "result", hbp, "투구가 타자 몸에 맞음")
    scores = [c for c in cues if c.kind == "runner_scores"]
    for score in scores:
        before = [c for c in cues if score.t - 15 <= c.t <= score.t]
        caught_fly = next((c for c in before if c.kind == "deep_fly" and "잡" in c.text), None)
        if caught_fly:
            return make("sac_fly", "result", score, "외야 뜬공을 잡은 뒤 득점")
        slide = next((c for c in before if c.kind == "slide" and score.t - c.t <= 5), None)
        # 득점 전 15초 안에 타구가 있었으면 홈스틸이 아니다(2루타에 홈 슬라이딩)
        contact = any(c.kind == "contact" for c in before)
        missed = any(c.kind in ("catcher_miss", "fielder_drops_ball") for c in before)
        if slide and not contact and not missed:  # 포수가 놓쳤으면 폭투·포일 득점
            return make("steal", "steal", score, "타격 없이 슬라이딩 득점(홈스틸)")
    if len(outs) == 2:
        # 병살은 한 플레이 — 직전 10초에 타구·헛스윙이 없으면 견제·도루 아웃이 따로 둘이다
        batted = any(c.kind in ("contact", "swing_miss", "strikeout")
                     and 0 <= outs[0].t - c.t <= 10 for c in cues)
        if batted:
            return make("double_play", "result", outs[0], "베이스 아웃 2번이 15초 안에")
        lead = _has(cues, "pickoff_throw") or _has(cues, "slide") or _speech(cues, "견제", "도루")
        if lead:
            return make("caught_stealing", "steal", outs[0], "타구 없이 베이스 아웃(견제·도루)")
    k = _has(cues, "strikeout") or _has(cues, "swing_miss")
    miss = _has(cues, "catcher_miss") or _has(cues, "fielder_drops_ball")
    if k and miss and abs(k.t - miss.t) <= 5:
        tip = _speech(cues, *FOUL_TIP_WORDS)
        if tip:  # 파울팁은 포수가 잡은 것 — 놓친 게 아니라 저글링(5.09(a)(2) 삼진)
            return make("strikeout", "result", tip, "헛스윙·포수 저글링 + 해설 '파울팁'")
        return make("dropped_third_strike", "call", miss, "헛스윙 직후 포수가 공을 놓침")
    return None


def judge_from_cues(cues: Sequence[Cue]) -> Optional[Judgment]:
    """점수판 전이로 종류를 못 가렸을 때 단서만으로 하나 고른다 (하이라이트 클립 전용).

    믿을 만한 순서: 화면 자막 → 장면 동작의 순서 → 해설. 한국어 해설 받아쓰기는 실측상
    지어낸 문장이 많아 마지막에 둔다. 경기 전체 판정에는 쓰지 않는다 — 해설은
    '도루 조심해야죠'처럼 일어나지 않은 일도 말한다.
    """
    captions = [c for c in cues if c.kind == "speech" and c.text.startswith("[자막]")]
    found = _keyword_judgment(captions, 0.6, "자막")
    if found is None:
        found = _event_judgment(cues)
        tp = _speech(cues, *TRIPLE_WORDS) if found and found.code == "double_play" else None
        if found and tp:  # 삼중살 안에 아웃 두 개가 들어 있다 — 장면이 하나를 놓쳤다
            found = Judgment(found.t, "result", "triple_play", 0.5,
                             found.evidence + [f"해설이 더 구체적: {_ev(tp)}"])
    found = found or _keyword_judgment([c for c in cues if c not in captions], 0.5, "해설·설명")
    if found is not None:
        _balk_kind(found, cues)
    return found


# ── 분석 스냅샷(analyze_video.py) → 판독·단서 ───────────────────────────
def from_snapshot(snap: dict) -> tuple[list[Reading], list[Cue]]:
    """`data/video/{id}.json` → (점수판 판독, 장면·해설 단서)."""
    readings, marks = [], []
    for r in snap.get("scoreboard") or []:
        if r.get("mark") == "strikeout":  # 주자·아웃 칸이 삼진 표시로 덮인 판독 — 상태는 엉터리다
            marks.append(Cue(float(r["t"]), K_MARK, K_MARK_TEXT))
            continue
        bases = tuple(n in (r.get("bases") or []) for n in (1, 2, 3))
        readings.append(Reading(float(r["t"]), int(r["inning"]), r["half"], int(r["balls"]),
                                int(r["strikes"]), int(r["outs"]), bases,  # type: ignore[arg-type]
                                int(r["away"]), int(r["home"]),
                                float(r["read_t"]) if r.get("read_t") is not None else None,
                                parse_pitch_count(r.get("pitch_count"))))
    cues = [Cue(float(e["t_start"]), e["event_type"], e.get("description", ""))
            for e in snap.get("events") or [] if e.get("event_type") in CUE_KINDS]
    cues += [Cue(float(s["t"]), "speech", s["text"]) for s in snap.get("speech") or []
             if not is_echoed_keyword(s.get("text", ""))]
    return readings, sorted(cues + marks + pose_cues(snap.get("pose") or {}), key=lambda c: c.t)


def observe(snap: dict) -> tuple[list[Reading], list[Cue], int]:
    """스냅샷 → (점수판 판독, 단서, 안정화 기준). 클립 평가와 경기 분석이 같은 입력을 쓰게 한다.

    점수판 전용 판독(scorebug_reader)이 있으면 영상 통째 판독 대신 쓴다 — 더 정확하다.
    하이라이트 방식(바뀔 때마다 한 장)은 상태마다 한 장이라 안정화 1(앞뒤와 수지가 안 맞는 한 장은
    stabilize가 버린다), 경기 영상 방식(`every`초마다)은 같은 상태를 여러 번 읽어 안정화 2.
    Whisper 받아쓰기가 있으면 VLM 받아쓰기 대신 쓴다 — VLM은 한국어 해설을 지어냈다(실측).
    화면 자막은 남긴다.
    """
    readings, cues = from_snapshot(snap)
    asr = [s for s in (snap.get("asr") or {}).get("segments") or [] if s.get("text")]
    if asr:
        cues = [c for c in cues if c.kind != "speech" or c.text.startswith("[자막]")]
        cues = sorted(
            cues + [Cue(float(s["t"]), "speech", s["text"]) for s in asr], key=lambda c: c.t
        )
    bug = snap.get("scorebug") or {}
    # 화소로 훑어 찾은 삼진 표시(scorebug_reader.scan_marks) — 판독 사이 2~3초짜리 표시
    scanned = [Cue(float(t), K_MARK, K_MARK_TEXT) for t in bug.get("marks") or []]
    cues = sorted(cues + scanned, key=lambda c: c.t)
    crop = bug.get("scoreboard") or []
    if crop:
        readings, marks = from_snapshot({"scoreboard": crop})
        cues = sorted(cues + marks, key=lambda c: c.t)
        # 하이라이트를 일정 간격으로 읽으면 한 상태가 한 번만 읽히는 일이 많다 — 분석할 때
        # 정한 기준(analyze_video --min-repeat)이 있으면 그것을 쓴다
        fixed = snap["scorebug"].get("min_repeat")
        return readings, cues, int(fixed) if fixed else (2 if snap["scorebug"].get("every") else 1)
    return readings, cues, 2


def _slide_text(s: dict) -> str:
    far = s.get("distance")
    if far is None:
        how = ""
    elif s.get("thrown"):
        how = f" — 달려와 몸을 던져 몸길이 {far:.1f}배 이동"
    else:
        how = f" — 누운 채 몸길이 {far:.1f}배 미끄러짐"
    return f"슬라이딩·다이빙{how}, {s['t0']:.1f}~{s['t1']:.1f}초"


def _slide_kind(s: dict) -> str:
    """잔디 위면 수비 다이빙, 아니면 주자 슬라이딩. 색을 못 쟀으면 지금처럼 슬라이딩."""
    grass = s.get("grass")
    return "dive" if grass is not None and grass >= DIVE_GRASS else "slide"


def pose_cues(pose: dict) -> list[Cue]:
    """관절 분석(contact.py·swing.py) → 장면 단서. 슬라이딩은 VLM 'slide'와 같은 종류."""
    cues = [Cue(float(s["t0"]), _slide_kind(s), POSE_TAG + _slide_text(s))
            for s in pose.get("slides") or []]
    cues += [Cue(float(c["t0"]), c["kind"], POSE_TAG + POSE_TEXT[c["kind"]])
             for c in pose.get("contacts") or [] if c.get("kind") in POSE_TEXT]
    for s in pose.get("swings") or []:
        if s.get("clear", True):  # 경계에 걸친 값은 어느 쪽 단서로도 쓰지 않는다
            kind = "swing" if s["swing"] else "no_swing"
            cues.append(Cue(float(s["t"]), kind, POSE_TAG + POSE_TEXT[kind]))
        if "t1" in s:  # 투구 화면이 끝난 때 — 못 가른 투구도 남겨 앞 공 화면을 대신 쓰지 않는다
            t_pitch = float(s["t"])
            t1 = float(s["t1"])
            t0 = float(s["t0"]) if s.get("t0") is not None else None
            has_view = "view" in s
            raw_view = s.get("view") if s.get("view") in (IN_PLAY, NO_PLAY) else None
            if has_view:
                resolved = resolve_pitch_view(raw_view, t0, t_pitch, t1)
            else:
                # play_view 미실행 스윙("view" 키 부재)은 IN_PLAY 가능성을 열어 4.0s 기준만 적용
                cand = resolve_pitch_view(IN_PLAY, t0, t_pitch, t1)
                resolved = NO_PLAY if cand == NO_PLAY else None
            view = resolved if resolved in (IN_PLAY, NO_PLAY) else VIEW_UNKNOWN
            desc = (
                "투구 화면 유지 — 공이 안 맞음"
                if view == NO_PLAY and raw_view != NO_PLAY
                else POSE_TEXT[view]
            )
            cues.append(Cue(t1, view, POSE_TAG + desc))
            cues.append(Cue(t_pitch, PITCH_SEEN, POSE_TAG + POSE_TEXT[PITCH_SEEN]))
            if t0 is not None:
                cues.append(Cue(t0, VIEW_START, POSE_TAG + POSE_TEXT[VIEW_START]))
    return cues


def is_echoed_keyword(text: str) -> bool:
    """VLM이 해설을 받아 적지 않고 지시문의 키워드 목록을 따라 적은 것.

    실측(2026-10-26): 해설이 없는 클립에서도 '보크', '포일', '몸에 맞는 공', '투수 교체'를
    한 단어씩 '들었다'고 내놓았다. 실제 해설은 문장이라 키워드 한 단어로만 오지 않는다.
    """
    bare = text.strip().strip(".!?~ ").replace(" ", "")
    return bare in {k.replace(" ", "") for k in SPEECH_KEYWORDS}


# ── RelayEvent 변환 (기존 엔진으로 넘기기) ────────────────────────────────
_CODE_TEXT = {
    "balk": "보크", "steal": "도루", "caught_stealing": "도루 실패", "wild_pitch": "폭투",
    "passed_ball": "포일", "runner": "주자 진루", "double_play": "병살",
    "triple_play": "삼중살", "homerun": "홈런", "sac_fly": "희생플라이",
    "infield_fly": "인필드플라이", "hbp": "몸에 맞는 공",
    "dropped_third_strike": "낫아웃", "walk": "볼넷", "strikeout": "삼진", "out": "아웃",
    "reach": "출루", "pitcher": "투수 교체",
    "catcher_interference": "타격방해", "obstruction": "주루방해", "interference": "수비방해",
    "video_review": "비디오 판독", "check_swing": "체크스윙", "ejection": "퇴장",
    "bench_clearing": "벤치클리어링", "ground_rule_double": "인정 2루타",
    "foreign_substance": "이물질", "pitch_clock": "피치클락 위반", "squeeze": "스퀴즈",
    "missed_base": "누의 공과", "home_collision": "홈 충돌", "slide_rule": "슬라이딩 규정",
    "runner_lane": "3피트 라인", "fan_interference": "관중 방해", "intentional_drop": "고의낙구",
    "passing_runner": "주자 추월", "called_game": "콜드게임·노게임",
    "dive_out": "몸을 던진 수비로 아웃", "dive_hit": "몸을 던졌지만 안타",
}


def _call_extra(j: Judgment) -> dict:
    """카드 설명에 쓰는 판정 세부 — 지금은 보크 동작 종류만."""
    return {"balk_kind": j.detail["balk_kind"]} if "balk_kind" in j.detail else {}


def _observed_extra(j: Judgment) -> dict:
    """영상 관측이 공식 판정과 갈렸다는 기록 — 판정·카드는 바꾸지 않는다."""
    return {"observed": j.detail["observed"]} if "observed" in j.detail else {}


def _check_extra(j: Judgment) -> dict:
    """영상↔해설 대조 결과 — judge_checked를 거친 판정에만 있다."""
    return {"check": j.detail["check"]} if "check" in j.detail else {}


def _bases_list(bases: tuple) -> list[int]:
    return [n for n, on in zip((1, 2, 3), bases) if on]


def state_events(stable: Sequence[Reading]) -> list[RelayEvent]:
    """안정된 점수판 상태마다 그대로 — 화면 스코어보드가 중계 점수판과 같게(점수판이 뼈대다).

    판정 이벤트는 변화량만 싣는다. 이것이 없으면 경기 중간에서 시작한 녹화본의 점수·아웃·주자가
    0에서 시작하고, 볼카운트는 늘 0-0이었다. 판정이 아니라 카드·장면 요약에는 쓰이지 않는다.
    같은 시각이면 판정 이벤트 뒤에 와야 한다 — `merge_states`.
    """
    out, used = [], set()
    for r in stable:
        n = f"st{int(round(r.t * 10))}"
        while n in used:
            n += "b"
        used.add(n)
        out.append(RelayEvent(
            id=n, t=int(r.t), inning=r.inning, half=r.half, kind=KIND_STATE, text="점수판 (영상)",
            detail={"balls": r.balls, "strikes": r.strikes, "outs": r.outs,
                    "bases": _bases_list(r.bases), "away": r.away, "home": r.home},
        ))
    return out


def drop_stale_states(states: Sequence[RelayEvent],
                      judgments: Sequence[Judgment]) -> list[RelayEvent]:
    """결과를 그 공 뒤 화면으로 당긴 판정(play_t)이 있으면, 그 시각부터 새 상태가 보이기 전까지의
    점수판 상태는 뺀다 — 다시 읽힌 직전 상태·카운트만 지운 판독이라 당겨 띄운 결과를 되돌린다."""
    # 끝은 새 상태가 처음 보인 때 — 점수판이 아웃을 먼저 올리고 득점을 뒤에 올린
    # 전이(_merge_split)는 판정 시각이 앞 아웃 때라 그 사이 중간 상태가 결과를 되돌렸다
    # (독립 리뷰: 희생플라이 1 → 0 → 1점)
    spans = [(int(j.detail["play_t"]),
              int(max(j.t, j.transition.after.t if j.transition is not None else j.t)))
             for j in judgments if "play_t" in j.detail]
    return [s for s in states if not any(a <= s.t < b for a, b in spans)]


def merge_states(events: Sequence[RelayEvent], states: Sequence[RelayEvent]) -> list[RelayEvent]:
    """판정 이벤트 + 점수판 상태 — 시각순, 같은 시각이면 상태가 뒤(판정 변화량 다음 절댓값)."""
    return sorted([*events, *states], key=lambda e: (e.t, e.kind == KIND_STATE))


HIT_TEXT = {1: "1루타", 2: "2루타", 3: "3루타"}


def to_relay_events(
    judgments: Sequence[Judgment], min_confidence: float = MIN_CONFIDENCE,
    use_play_time: bool = False,
) -> list[RelayEvent]:
    """판정 → RelayEvent. 확신도가 모자란 판정은 '상태만 반영하는 일반 결과'로 낮춘다.

    상태(아웃·주자·점수)는 확신도와 무관하게 점수판 값 그대로 넘긴다 — 점수판이 뼈대다.
    종류(보크인지)만 확신이 있을 때 붙인다. 그래서 확신 없는 판정은 카드가 안 뜬다.
    """
    events: list[RelayEvent] = []
    used: set[str] = set()
    for j in judgments:
        # id는 판정 시각에서 만든다 — 실시간 모드에서 판정이 늘어나도
        # 기존 이벤트 id(=카드 캐시 키)가 바뀌지 않게. 같은 0.1초에 둘이면 글자를 붙인다.
        n = ("s" if j.kind == "sub" else "") + str(int(round(j.t * 10)))
        while n in used:
            n += "b"
        used.add(n)
        if j.kind == "sub":
            events.append(RelayEvent(
                id=f"v{n}", t=int(j.t), inning=j.detail.get("inning", 1),
                half=j.detail.get("half", "top"), kind="sub",
                text="투수 교체 (영상)", detail={"sub_type": "pitcher", "evidence": j.evidence,
                                             "confidence": j.confidence, **_check_extra(j)},
            ))
            continue
        tr = j.transition
        if tr is None:  # 심판 선언 — 점수판 상태는 바꾸지 않는다
            if j.confidence >= min_confidence:
                events.append(RelayEvent(
                    id=f"v{n}", t=int(j.t), inning=j.detail.get("inning", 1),
                    half=j.detail.get("half", "top"), kind="call",
                    text=f"{_CODE_TEXT.get(j.code, j.code)} (영상 판정, 확신도 {j.confidence:.2f})",
                    detail={"call": j.code, "evidence": j.evidence,
                            "confidence": round(j.confidence, 2), "source": "video",
                            **_call_extra(j), **_check_extra(j)},
                ))
            continue
        confident = (j.confidence >= min_confidence
                     and j.detail.get("check") != CHECK_CONFLICT)
        code = j.code if confident else ("out" if tr.outs_made else "reach")
        kind = j.kind if confident else "result"
        delta = {
            "outs_made": tr.outs_made, "runs": tr.runs,
            "bases_after": _bases_list(tr.after.bases),
            "evidence": j.evidence, "confidence": round(j.confidence, 2), "source": "video",
            **({"hit_bases": j.detail["hit_bases"]} if code == "reach" and j.detail.get("hit_bases")
               else {}),
            **_check_extra(j), **_observed_extra(j),
        }
        base = dict(inning=tr.before.inning, half=tr.before.half)
        label = (HIT_TEXT[j.detail["hit_bases"]] if code == "reach" and j.detail.get("hit_bases")
                 else _CODE_TEXT.get(code, code))
        # 녹화본은 그 공 뒤 화면에 띄운다(play_time) — id는 판정 시각 그대로(카드 캐시 키)
        at = int(j.detail.get("play_t", j.t)) if use_play_time else int(j.t)
        text = f"{label} (영상 판정, 확신도 {j.confidence:.2f})"
        if kind == "call" and code == "dropped_third_strike":
            events.append(RelayEvent(id=f"v{n}c", t=at, kind="call", text=text,
                                     detail={"call": code, **_check_extra(j)}, **base))
            result = "strikeout" if j.detail.get("out") else "dropped_third_strike_safe"
            events.append(RelayEvent(id=f"v{n}", t=at, kind="result", text=text,
                                     detail={"result": result, **delta}, **base))
        elif kind == "call" and code in DIVE_RESULT:  # 카드는 call, 타석 끝은 result로
            events.append(RelayEvent(id=f"v{n}c", t=at, kind="call", text=text,
                                     detail={"call": code, **_check_extra(j)}, **base))
            events.append(RelayEvent(id=f"v{n}", t=at, kind="result", text=text,
                                     detail={"result": DIVE_RESULT[code], **delta}, **base))
        elif kind == "call" and code == "infield_fly":
            events.append(RelayEvent(id=f"v{n}c", t=at, kind="call", text=text,
                                     detail={"call": code, **_check_extra(j)}, **base))
            events.append(RelayEvent(id=f"v{n}", t=at, kind="result", text=text,
                                     detail={"result": "infield_fly", **delta}, **base))
        elif kind == "call":
            events.append(RelayEvent(id=f"v{n}", t=at, kind="call", text=text,
                                     detail={"call": code, **delta, **_call_extra(j)}, **base))
        elif kind == "steal":
            extra = {"caught": True} if j.detail.get("caught") else {"base": j.detail.get("base")}
            events.append(RelayEvent(id=f"v{n}", t=at, kind="steal", text=text,
                                     detail={**extra, **delta}, **base))
        else:
            events.append(RelayEvent(id=f"v{n}", t=at, kind="result", text=text,
                                     detail={"result": code, **delta}, **base))
    return events
