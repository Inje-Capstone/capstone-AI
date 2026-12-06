"""프론트/백엔드에 넘기는 API 계약.

내부 모델을 그대로 노출하지 않고 여기서 한 번 걸러 낸다. 필드 이름과 모양이
와이어프레임 S3·S4·S5의 화면 요소와 1:1로 대응하도록 잡았다.
"""

from typing import Any, Optional

from pydantic import BaseModel, Field

from app.domain.diagnostic import Diagnosis
from app.domain.models import Card, GameMeta, GameState, Matchup


class GameOut(BaseModel):
    """S3 홈 경기 카드."""

    id: str
    date: str
    stadium: str
    away_team: str
    home_team: str
    score_text: Optional[str] = None
    has_video: bool
    unavailable_reason: Optional[str] = None
    video_duration_sec: int
    video_url: Optional[str] = None  # 원본 영상 주소(유튜브 등) — 없으면 프론트 설정

    @classmethod
    def of(cls, meta: GameMeta) -> "GameOut":
        score = None
        if meta.final_away is not None and meta.final_home is not None:
            score = f"{meta.away_team} {meta.final_away} : {meta.final_home} {meta.home_team}"
        return cls(
            id=meta.id,
            date=meta.date,
            stadium=meta.stadium,
            away_team=meta.away_team,
            home_team=meta.home_team,
            score_text=score,
            has_video=meta.has_video,
            unavailable_reason=meta.unavailable_reason
            or (None if meta.has_video else "영상 미확보"),
            video_duration_sec=meta.video_duration_sec,
            video_url=meta.video_url,
        )


class StateOut(BaseModel):
    """S4 좌측 하단 스코어보드."""

    scoreboard: str
    inning: int
    half: str
    balls: int
    strikes: int
    outs: int
    bases: list[bool]
    runners_text: str
    away_team: str
    home_team: str
    away_score: int
    home_score: int
    batter: Optional[str]
    pitcher: Optional[str]
    game_over: bool

    @classmethod
    def of(cls, state: GameState) -> "StateOut":
        return cls(
            scoreboard=state.scoreboard_text(),
            inning=state.inning,
            half=state.half,
            balls=state.balls,
            strikes=state.strikes,
            outs=state.outs,
            bases=list(state.bases),
            runners_text=state.runners_text(),
            away_team=state.away_team,
            home_team=state.home_team,
            away_score=state.away_score,
            home_score=state.home_score,
            batter=state.batter,
            pitcher=state.pitcher,
            game_over=state.game_over,
        )


class CardOut(BaseModel):
    """S4 우측 상단 AI 설명 카드 1장."""

    id: str
    t: int
    title: str
    body: str
    term_id: str = Field(description="용어 사전(S5) 딥링크 키")
    category: str
    rule_id: str
    level: int
    source: str = Field(description="llm | mock | snapshot — 시연 여부를 화면에서 밝히기 위한 값")
    can_simplify: bool
    reasons: list[str] = Field(description="이 카드가 왜 떴는지 (core-belief 4)")

    @classmethod
    def of(cls, card: Card) -> "CardOut":
        return cls(
            id=card.id,
            t=card.t,
            title=card.title,
            body=card.body,
            term_id=card.term_id,
            category=card.category,
            rule_id=card.rule_id,
            level=card.level,
            source=card.source,
            can_simplify=card.level > 0,
            reasons=card.reasons,
        )


class CardsOut(BaseModel):
    game_id: str
    t: Optional[int]
    level: int
    cards: list[CardOut]
    degraded: bool = Field(
        default=False,
        description="True면 설명 생성이 실패해 카드가 비었다는 뜻. 화면은 정상 유지한다.",
    )


class MatchupOut(BaseModel):
    """S4 우측 하단 선수·매치업 분석."""

    available: bool
    unavailable_reason: Optional[str] = None
    batter: Optional[str] = None
    batter_line: Optional[str] = None
    recent_form: Optional[str] = None
    vs_pitcher: Optional[str] = None
    team_form: Optional[str] = None
    ai_note: Optional[str] = None
    source: Optional[str] = Field(
        default=None, description="fixture(가상 기록) | relay(중계에 실린 실제 기록)"
    )

    @classmethod
    def of(cls, matchup: Matchup) -> "MatchupOut":
        if not matchup.available:
            return cls(available=False, unavailable_reason=matchup.unavailable_reason)
        return cls(
            available=True,
            batter=matchup.batter,
            batter_line=matchup.batter_line,
            recent_form=matchup.recent_form,
            vs_pitcher=matchup.vs_pitcher,
            team_form=matchup.team_form,
            ai_note=matchup.ai_note,
            source=matchup.source,
        )


class ChatIn(BaseModel):
    """S4 하단 챗봇 입력."""

    question: str = Field(min_length=1, max_length=500)
    t: Optional[int] = Field(default=None, description="영상 타임코드(초). 없으면 경기 전체 맥락.")
    level: Optional[str] = Field(default=None, description="입문 | 초보 | 익숙")
    categories: Optional[list[str]] = None


class ChatOut(BaseModel):
    answer: str
    ok: bool
    source: str
    context: str = Field(description="답변에 쓴 경기 상황 요약 — 근거 표시용")
    used_event_ids: list[str]


class TermSummaryOut(BaseModel):
    """S5 용어 사전 목록 1행 / 관련 용어 칩."""

    id: str = Field(description="카드의 term_id와 같은 키 — 딥링크 대상")
    name: str
    category: str
    category_label: str
    aliases: list[str]
    summary: str = Field(description="입문 난이도 한 줄 정의")

    @classmethod
    def of(cls, entry: dict[str, Any], category_label: str) -> "TermSummaryOut":
        return cls(
            id=entry["id"],
            name=entry.get("name", entry["id"]),
            category=entry.get("category", ""),
            category_label=category_label,
            aliases=entry.get("aliases", []),
            summary=entry.get("easy", ""),
        )


class TermOut(TermSummaryOut):
    """S5 용어 상세."""

    level: int
    body: str = Field(description="요청한 난이도의 설명")
    levels: dict[str, str] = Field(description="난이도 토글용: 입문 | 초보 | 익숙 → 설명")
    related: list[TermSummaryOut]


NO_CLAUSE = "—"  # 카탈로그에서 조항이 없는 규칙(전술·응원)의 표시


class RuleOut(BaseModel):
    """S5 규칙 탭 1행. 규칙 한 줄이 곧 한 항목이다 — 용어 사전과 합치지 않는다."""

    id: str
    name: str
    chapter: str = Field(description="규칙 목록의 장")
    category_label: str = Field(description="사전 화면의 버튼 — 기본 룰, 구종 · 투구, 심판 콜 등")
    rule_ref: str = Field(description="근거 조항 — 조항이 없는 규칙은 빈 값")
    action: str = Field(description="상황")
    ruling: str = Field(description="판정")
    term_id: str = Field(description="관련 용어 — 용어 사전 딥링크 키")

    @classmethod
    def of(cls, rule: dict[str, Any], category_label: str) -> "RuleOut":
        return cls(
            id=rule["id"],
            name=rule["name"],
            chapter=rule["chapter"],
            category_label=category_label,
            rule_ref="" if rule["rule"] == NO_CLAUSE else rule["rule"],
            action=rule["action"],
            ruling=rule["ruling"],
            term_id=rule["glossary"],
        )


class TodayRuleOut(BaseModel):
    """오늘 이 경기에서 카드로 본 룰 1개 — 시청 종료 팝업·퀴즈 재료."""

    rule_id: str
    term_id: str
    label: str
    category: str
    category_label: str
    first_t: int = Field(description="처음 본 시점(영상 타임코드, 초)")
    count: int = Field(description="이 룰로 뜬 카드 수")


class TodayRulesOut(BaseModel):
    game_id: str
    t: Optional[int]
    level: int
    rules: list[TodayRuleOut]
    term_ids: list[str] = Field(description="퀴즈 요청에 그대로 넘길 용어 키 (처음 본 순)")


class QuizIn(BaseModel):
    """하루 5문제. 백엔드가 그날 본 term_ids를 모아(여러 경기 합산) 넘긴다."""

    term_ids: list[str] = Field(default_factory=list, max_length=50)
    level: Optional[str] = Field(default=None, description="입문 | 초보 | 익숙")
    count: int = Field(default=5, ge=1, le=10)
    seed: Optional[str] = Field(
        default=None, max_length=100,
        description="같은 값이면 같은 문제·보기 순서 (예: 사용자ID+날짜). 없으면 term_ids 기준",
    )


class QuizItemOut(BaseModel):
    id: str
    term_id: str = Field(description="용어 사전(S5) 딥링크 키 — 해설 화면에서 이동")
    question: str
    choices: list[str]
    answer_index: int
    explanation: str
    source: str = Field(description="glossary(용어 사전 조립) | llm(생성)")


class QuizOut(BaseModel):
    level: int
    items: list[QuizItemOut]


class MomentOut(BaseModel):
    """S4 방금 장면 한 줄 요약."""

    event_id: Optional[str] = Field(description="근거 중계 이벤트. 경기 시작 전이면 null")
    t: Optional[int] = Field(description="그 장면의 영상 타임코드(초)")
    text: str
    source: str = Field(
        description="llm | snapshot | template(중계 원문 조립 — 모델 없이도 항상 나온다)"
    )
    scoreboard: str


class DiagnosticQuestionOut(BaseModel):
    """온보딩 B① 수준 진단 문항 1개.

    **정답(`answer_index`)과 해설을 담지 않는다** — 클라이언트 번들에 정답이 실리면
    진단 자체가 무의미해진다. 채점은 같은 경로의 POST가 서버에서 한다.
    """

    id: str
    term_id: str = Field(description="용어 사전(S5) 딥링크 키 — 결과 해설에서 이동")
    question: str
    choices: list[str]

    @classmethod
    def of(cls, entry: dict[str, Any]) -> "DiagnosticQuestionOut":
        return cls(
            id=entry["id"],
            term_id=entry.get("term_id", ""),
            question=entry["question"],
            choices=list(entry.get("choices", [])),
        )


class DiagnosticOut(BaseModel):
    total: int = Field(description="문항 수 — 온보딩 진행 표시에 쓴다")
    questions: list[DiagnosticQuestionOut]


class DiagnosticAnswersIn(BaseModel):
    """고른 보기 인덱스를 문항 순서대로. 안 고른 문항은 null(= 틀림으로 센다)."""

    answers: list[Optional[int]] = Field(
        min_length=1,
        # 요청 크기 상한일 뿐이다 — 문제은행(현재 3문항)이 늘어도 걸리지 않게 넉넉히 둔다.
        max_length=20,
        description="0부터 시작하는 보기 인덱스. 범위를 벗어나면 틀림으로 센다.",
    )


class DiagnosticAnswerOut(BaseModel):
    """문항별 채점 결과 — 결과 화면의 해설·용어 사전 링크."""

    question_id: str
    term_id: str
    chosen_index: Optional[int]
    answer_index: Optional[int] = Field(
        default=None, description="정답 인덱스 — **답을 낸 문항에만** 채워진다"
    )
    correct: bool
    explanation: Optional[str] = Field(
        default=None, description="해설 — **답을 낸 문항에만** 채워진다"
    )


class DiagnosticResultOut(BaseModel):
    """진단 결과 화면. `level_label`을 이후 요청의 `level`에 그대로 넘기면 된다."""

    correct_count: int
    total: int
    level: int
    level_label: str = Field(description="입문 | 초보 | 익숙")
    message: str = Field(description="결과 화면 문구")
    answers: list[DiagnosticAnswerOut]
    reasons: list[str] = Field(description="이 수준이 나온 근거 (core-belief 4)")

    @classmethod
    def of(cls, diagnosis: Diagnosis) -> "DiagnosticResultOut":
        return cls(**diagnosis.model_dump())


# ── 백엔드(Spring Boot) 연동 — 필드 이름을 백엔드 DTO와 같은 camelCase로 맞춘다 ──
class BackendOptionOut(BaseModel):
    optionId: int = Field(description="1부터")
    text: str


class BackendQuestionOut(BaseModel):
    """백엔드 `DiagnosisQuestionResponse`와 같은 모양 (+ termId). 정답은 담지 않는다."""

    questionId: int = Field(description="1부터 — 문제은행 순서")
    termId: str = Field(description="용어 사전 딥링크 키")
    question: str
    options: list[BackendOptionOut]


class BackendAnswerIn(BaseModel):
    questionId: int
    optionId: int = Field(description="1부터. 범위를 벗어나면 틀림으로 센다")


class BackendDiagnosisIn(BaseModel):
    """백엔드 `DiagnosisSubmitRequest` 그대로 (+ 선택: 관심 카테고리)."""

    answers: list[BackendAnswerIn] = Field(min_length=1, max_length=20)
    categories: Optional[list[str]] = Field(
        default=None, description="관심 카테고리 키 또는 한글 라벨. 없으면 전부 관심"
    )


class BackendQuestionResult(BaseModel):
    questionId: int
    termId: str
    chosenOptionId: Optional[int]
    answerOptionId: Optional[int] = Field(
        default=None, description="정답 번호 — **답을 낸 문항에만** 채워진다"
    )
    correct: bool
    explanation: Optional[str] = None


class BackendCategoryWeight(BaseModel):
    label: str
    selected: bool
    interestWeight: float = Field(description="고른 카테고리 1.0 · 안 고른 카테고리 0.35")
    levelMultiplier: float = Field(description="난이도별 카테고리 배율")


class BackendRuleWeight(BaseModel):
    ruleId: str
    label: str
    termId: str
    category: str
    priority: float = Field(description="규칙 고유 중요도")
    score: float = Field(description="priority × interestWeight × levelMultiplier")
    shown: bool = Field(description="score ≥ threshold — 이 사용자에게 카드가 뜨는지")


class BackendWeightsOut(BaseModel):
    """개인화 가중치. 카드 노출 점수 = 중요도 × 관심도 × 난이도 배율, threshold 이상만 노출."""

    learningLevel: str = Field(description="INTRODUCTORY | BEGINNER | FAMILIAR")
    levelLabel: str = Field(description="입문 | 초보 | 익숙")
    threshold: float
    categories: dict[str, BackendCategoryWeight]
    rules: list[BackendRuleWeight]


class BackendDiagnosisOut(BaseModel):
    """백엔드 `DiagnosisResultResponse`(correctCount·totalCount·learningLevel) + 해설·가중치."""

    correctCount: int
    totalCount: int
    learningLevel: str = Field(description="백엔드 LearningLevel enum 이름 그대로")
    levelLabel: str
    message: str = Field(description="결과 화면 문구")
    results: list[BackendQuestionResult]
    weights: BackendWeightsOut


class BackendQuizQuestionOut(BaseModel):
    """백엔드 `QuizQuestionResponse`(questionId·text·options)와 같은 모양 (+ termId). 정답 없음."""

    questionId: int = Field(description="고정 문제은행 번호 — 풀이 기록의 키")
    termId: str = Field(description="용어 사전 딥링크 키")
    text: str
    options: list[BackendOptionOut]


class BackendQuizDetailOut(BackendQuizQuestionOut):
    """채점·풀이 기록 상세용 — **정답이 들어 있다.** 백엔드만 부르고 프론트에 넘기지 않는다."""

    correctOptionId: int = Field(description="1부터")
    explanation: str


class CheerSongOut(BaseModel):
    """응원가 안내 — 곡명과 구단 공식 채널 링크만. 가사·음원은 담지 않는다(저작권)."""

    team: str
    player: Optional[str] = Field(default=None, description="없으면 팀 응원가")
    title: str
    url: str = Field(description="구단 공식 채널 등 https 링크")


class GameCheerSongOut(BaseModel):
    """지금 타석 타자의 응원가 (없으면 그 팀 응원가)."""

    available: bool
    unavailable_reason: Optional[str] = None
    batter: Optional[str] = None
    batting_team: Optional[str] = None
    song: Optional[CheerSongOut] = None


class WatchRangeIn(BaseModel):
    start: int = Field(ge=0, le=86_400, description="본 구간 시작(영상 초)")
    end: int = Field(ge=0, le=86_400, description="본 구간 끝(영상 초, 포함 안 함)")


class InningsWatchedIn(BaseModel):
    """사용자가 본 영상 구간들. 겹쳐도 된다(한 번만 센다)."""

    ranges: list[WatchRangeIn] = Field(default_factory=list, max_length=500)


class HalfInningWatchOut(BaseModel):
    inning: int
    half: str = Field(description="top | bot")
    video_start: int
    video_end: int
    watched_sec: int
    counted: bool = Field(description="그 반 이닝 구간의 절반 이상을 봤나")


class InningsWatchedOut(BaseModel):
    """이닝 시청 분석 — 포인트(이닝당 1점·하루 상한)는 백엔드가 계산한다."""

    game_id: str
    innings: list[int] = Field(description="본 이닝 번호(올림: 초·말 중 하나라도 봤으면 그 이닝)")
    innings_count: int
    halves: list[HalfInningWatchOut]
    rule: str


class PlayerValueOut(BaseModel):
    """주전 한 명의 연봉 대비 활약. 순위·판정은 같은 구단 주전(국내 선수)끼리 비교한 것."""

    name: str
    group: str = Field(description="타자 | 투수")
    spot: Optional[str] = Field(default=None, description="포지션 또는 보직")
    line: str = Field(description="시즌 기록 한 줄")
    war: Optional[float] = Field(default=None, description="sWAR(나무위키 표기)")
    salary_10k: Optional[int] = Field(default=None, description="2026 연봉(만원, 국내 선수)")
    contract_usd: Optional[int] = Field(default=None, description="외국인 계약 총액(달러)")
    war_per_eok: Optional[float] = Field(default=None, description="연봉 1억당 WAR")
    salary_rank: Optional[int] = None
    war_rank: Optional[int] = None
    verdict: Optional[str] = Field(
        default=None, description="연봉보다 활약 | 연봉만큼 | 연봉보다 아쉬움 (비교 불가면 없음)"
    )
    page_url: Optional[str] = None


class HeadToHeadOut(BaseModel):
    opponent: str
    wins: Optional[int] = None
    losses: Optional[int] = None
    draws: Optional[int] = None


class PitchMixOut(BaseModel):
    name: str
    role: Optional[str] = None
    pitches: list[str]
    line: str


class TeamAnalysisOut(BaseModel):
    """팀 분석 — 순위표에 없는 것(연봉 대비 활약·맞대결·주전 투수 구종).

    출처는 공개 보도·나무위키.
    """

    team: str
    available: bool
    unavailable_reason: Optional[str] = None
    season: Optional[int] = None
    rank: Optional[int] = Field(default=None, description="정규시즌 승률 순위")
    wins: Optional[int] = None
    losses: Optional[int] = None
    draws: Optional[int] = None
    win_pct: Optional[float] = None
    avg_salary_10k: Optional[int] = None
    top29_avg_salary_10k: Optional[int] = None
    total_salary_10k: Optional[int] = None
    league_avg_salary_10k: Optional[int] = None
    values: list[PlayerValueOut] = Field(default_factory=list)
    head_to_head: list[HeadToHeadOut] = Field(default_factory=list)
    pitchers: list[PitchMixOut] = Field(default_factory=list)
    source: str = "공개 보도·나무위키(2026 시즌)"


class GameTeamAnalysisOut(BaseModel):
    """경기 화면용 — 두 팀 분석 + 둘의 올 시즌 맞대결(원정 팀 쪽에서 본 승·패·무)."""

    game_id: str
    away: TeamAnalysisOut
    home: TeamAnalysisOut
    season_head_to_head: Optional[HeadToHeadOut] = Field(
        default=None, description="원정 팀 기준 상대 전적(opponent = 홈 팀)"
    )


class BackendTicketReadIn(BaseModel):
    """티켓 사진 1장(base64). 사진은 저장하지 않는다."""

    # 길이 제한은 라우트에서 건다 — 여기서 걸면 FastAPI 422 응답이 사진 전체를 되돌려 보낸다.
    imageBase64: str = Field(description="이미지 바이트의 base64(줄바꿈 없음). 원본 3.75MB 이하")
    mediaType: Optional[str] = Field(
        default=None,
        description="image/jpeg | image/png | image/webp | image/gif — 실제 형식은 바이트로 판단",
    )


class BackendTicketCheckOut(BaseModel):
    name: str = Field(description="is_ticket | not_sample | date | stadium | teams | seat")
    ok: bool
    detail: str


class BackendTicketSeatOut(BaseModel):
    section: Optional[str] = None
    block: Optional[str] = None
    row: Optional[str] = None
    number: Optional[str] = None


class BackendTicketReadOut(BaseModel):
    """티켓 판독 + 검사. 중복(같은 seatKey)·주 2회·포인트는 백엔드가 판단한다."""

    ok: bool = Field(description="검사를 모두 통과했나")
    reasons: list[str] = Field(description="통과 못 한 이유(사용자에게 보여도 되는 말)")
    gameDate: Optional[str] = None
    stadium: Optional[str] = Field(default=None, description="구장 키(잠실·고척·인천 …)")
    stadiumText: Optional[str] = Field(default=None, description="사진에서 읽은 구장 이름")
    homeTeam: Optional[str] = None
    awayTeam: Optional[str] = None
    seat: BackendTicketSeatOut
    kind: str = Field(description="online | paper | unknown")
    seatKey: Optional[str] = Field(
        default=None, description="중복 판단 키 '일자|구장|구역|블록|열|번호' — ok일 때만"
    )
    checks: list[BackendTicketCheckOut]
    scheduleChecked: bool = Field(
        default=False,
        description="그날 실제 경기가 있었는지 일정과 대조했나(일정 데이터 없음 → false)",
    )
    model: str
