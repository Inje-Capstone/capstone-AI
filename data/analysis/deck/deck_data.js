// scripts/build_deck_data.py가 만든다. 손으로 고치지 말고 facts.json·progress.csv를 고친다.
window.DECK = {
 "as_of": "2026-12-06",
 "project": "LOOKIE — 야구 입문자를 위한 중계 해설 AI",
 "headline": {
  "ok": 1147,
  "total": 1199,
  "pct": 95.66,
  "fp": 12,
  "tests": 829,
  "pr": "#28",
  "date": "2026-12-06"
 },
 "modes": [
  {
   "mode": "full",
   "label": "전부 사용",
   "ok": 1147,
   "total": 1199,
   "pct": 95.66
  },
  {
   "mode": "no_asr",
   "label": "해설 빼기",
   "ok": 1068,
   "total": 1199,
   "pct": 89.07
  },
  {
   "mode": "no_pose",
   "label": "관절 빼기",
   "ok": 976,
   "total": 1199,
   "pct": 81.4
  },
  {
   "mode": "sb_only",
   "label": "점수판만",
   "ok": 892,
   "total": 1199,
   "pct": 74.4
  }
 ],
 "progress": [
  {
   "date": "2026-11-25",
   "pr": "base",
   "summary": "27개 재료 v7 기준선 (2025 PO 4차전 추가 직후)",
   "full": 92.41,
   "no_asr": 85.57,
   "fp": 18,
   "tests": 775
  },
  {
   "date": "2026-11-25",
   "pr": "#1",
   "summary": "2025 PO 4차전 개선(fold_cleared 확장·2S 미만 낫아웃·받아쓰기 변형)",
   "full": 92.66,
   "no_asr": 85.57,
   "fp": 18,
   "tests": 777
  },
  {
   "date": "2026-11-26",
   "pr": "#2",
   "summary": "연속 4사구 덮어쓰기 수정 및 _check_play 병합 손실 방지",
   "full": 92.99,
   "no_asr": 85.57,
   "fp": 18,
   "tests": 778
  },
  {
   "date": "2026-11-26",
   "pr": "#3",
   "summary": "2S count_reset=False 삼진 누락 수정(영상만 +8)·2S 미만 VIEW_UNKNOWN 삼진",
   "full": 93.24,
   "no_asr": 86.24,
   "fp": 18,
   "tests": 780
  },
  {
   "date": "2026-11-26",
   "pr": "#4",
   "summary": "무사 득점 반 이닝 종료 적시타·3루 주자 없는 1득점+1아웃 적시타 복원",
   "full": 93.41,
   "no_asr": 86.24,
   "fp": 18,
   "tests": 781
  },
  {
   "date": "2026-11-26",
   "pr": "#5",
   "summary": "합쳐진 전이 삼진 및 반 이닝 종료 2S 낫아웃 복원",
   "full": 93.66,
   "no_asr": 86.24,
   "fp": 18,
   "tests": 782
  },
  {
   "date": "2026-11-30",
   "pr": "#6",
   "summary": "시청 화면 반응 속도(play_time)·안타 루타 구분·투수 교체 해설 확장",
   "full": 93.66,
   "no_asr": 86.24,
   "fp": 18,
   "tests": 789
  },
  {
   "date": "2026-12-02",
   "pr": "#8",
   "summary": "반 이닝 종료 단일 인플레이 병살 복원(영상만 +6)·병살 해설 및 _dp_said 가드",
   "full": 94.08,
   "no_asr": 86.74,
   "fp": 18,
   "tests": 791
  },
  {
   "date": "2026-12-02",
   "pr": "#9",
   "summary": "2볼 이하 4볼 추정·카운트 누락 4사구 정제(_check_play)·볼넷 받아쓰기 보강",
   "full": 94.41,
   "no_asr": 86.82,
   "fp": 18,
   "tests": 793
  },
  {
   "date": "2026-12-02",
   "pr": "#10",
   "summary": "경기 종료 아웃·병살 복원·_in_progress_view 과거 파울 제외·무투구 점프 헛판정 -6",
   "full": 94.75,
   "no_asr": 87.07,
   "fp": 12,
   "tests": 796
  },
  {
   "date": "2026-12-02",
   "pr": "#12",
   "summary": "점수판 투구 수(pitch_count) 판독·수비팀별 독립 추적·해설/VLM 교차 투수 교체 감지",
   "full": 94.75,
   "no_asr": 87.07,
   "fp": 12,
   "tests": 798
  },
  {
   "date": "2026-12-02",
   "pr": "#13",
   "summary": "관절 play_view 개선(CLOSE_TALL=0.35·until 침범 차단·초반 클로즈업 가드·창 경계 보강",
   "full": 95.16,
   "no_asr": 88.24,
   "fp": 12,
   "tests": 801
  },
  {
   "date": "2026-12-02",
   "pr": "#14",
   "summary": "관절 CPU 무손실 속도 최적화(det_every=2·긴 변 소형 박스 필터·카메라 30fps 상한·ONNX 모델 공유",
   "full": 95.16,
   "no_asr": 88.24,
   "fp": 12,
   "tests": 808
  },
  {
   "date": "2026-12-02",
   "pr": "#16",
   "summary": "점수판 로컬 화소 보간(VLM 0회",
   "full": 95.33,
   "no_asr": 88.41,
   "fp": 12,
   "tests": 811
  },
  {
   "date": "2026-12-02",
   "pr": "#17",
   "summary": "SBS pitch_crop 분리·이닝별 투수 교체 분리(600초 실측 해설 2/4→v3 4/4 100%)·v7 27세트 회귀 0",
   "full": 95.33,
   "no_asr": 88.41,
   "fp": 12,
   "tests": 813
  },
  {
   "date": "2026-12-02",
   "pr": "#18",
   "summary": "1차 3사 블라인드 홀드아웃 118/139(84.89% 놓침 0) 채점 후 일반화 규칙 보강(사구·볼넷·태그업 오타·요약/무득점 밀어내기·0S 스트레이트 볼넷·지연 희생플라이",
   "full": 95.33,
   "no_asr": 88.41,
   "fp": 12,
   "tests": 815
  },
  {
   "date": "2026-12-02",
   "pr": "#19",
   "summary": "KBS·MBC pitch_crop 확장·이닝/구속/급반등 오독 필터·지상파 3사 v3 투수 교체 실측 3→14건(정밀도 100%",
   "full": 95.33,
   "no_asr": 88.41,
   "fp": 12,
   "tests": 816
  },
  {
   "date": "2026-12-02",
   "pr": "#20",
   "summary": "2차 블라인드 홀드아웃(hj8mmCibbeg 43/50 86.00% 놓침 0",
   "full": 95.33,
   "no_asr": 88.41,
   "fp": 12,
   "tests": 816
  },
  {
   "date": "2026-12-02",
   "pr": "#21",
   "summary": "실시간 live_video 결함 4종 수정(FrameReadError 꼬리 폴백·해설/전송 예외 격리·치명 4xx future 취소·1080p crf 24 기본화)·121초 꼬리 포함 25/25(100%)·실제 홈런 카드 SSE 중복 0 실측",
   "full": 95.33,
   "no_asr": 88.41,
   "fp": 12,
   "tests": 820
  },
  {
   "date": "2026-12-02",
   "pr": "#22",
   "summary": "삼진('섭진'·0S 3아웃 K_MARK)·희생플라이(_lag_in_play)·병살(1루주자 2차아웃) 일반화 규칙 보강(v7 회귀 0·no_pose +1·사후 HO2 46/50 92.00%)",
   "full": 95.33,
   "no_asr": 88.41,
   "fp": 12,
   "tests": 821
  },
  {
   "date": "2026-12-02",
   "pr": "#23",
   "summary": "TVING·MBC 스포츠+·2024 SBS·KBO 정규시즌 4종 pitch_crop 확장(7개 중계사 지원)·시작 이닝 오독 방어·5대 중계 v3 투수 교체 실측 해설 8→23건(2.88배",
   "full": 95.33,
   "no_asr": 88.41,
   "fp": 12,
   "tests": 823
  },
  {
   "date": "2026-12-02",
   "pr": "#24",
   "summary": "더블스틸 same_count·안타 묘사(HIT_PASS_THROUGH/HIT_DROP_FRONT)·3볼 주자 이동 넓은 화면 볼넷 일반화(v7 full +2·no_asr +1·회귀 0",
   "full": 95.5,
   "no_asr": 88.49,
   "fp": 12,
   "tests": 824
  },
  {
   "date": "2026-12-03",
   "pr": "#25",
   "summary": "과적합 감사(어휘 추가 동결) 및 투구 화면 유지 시간 물리 신호(resolve_pitch_view) 도입(40경기 전수 회귀 0·v7 full +2·no_asr +5·결합 95.66%/영상만 88.91%)",
   "full": 95.66,
   "no_asr": 88.91,
   "fp": 12,
   "tests": 826
  },
  {
   "date": "2026-12-03",
   "pr": "#27",
   "summary": "물리 신호 2단계(긴 와인드업 미판정 보정·점수 불변 이닝 경계 화소 카운트 보간) — 결합 기준 no_asr +2·no_pose +1·sb_only +1·회귀 0",
   "full": 95.66,
   "no_asr": 89.07,
   "fp": 12,
   "tests": 828
  },
  {
   "date": "2026-12-06",
   "pr": "#28",
   "summary": "서버 시연 영상 연결(video_url·2025 PO4 유튜브) — 엔진 변경 없음. 병합된 main 저장본 재측정 1140/1051/969/889(헛판정 12) #27 보고값과 일치",
   "full": 95.66,
   "no_asr": 89.07,
   "fp": 12,
   "tests": 829
  }
 ],
 "cells": {
  "source": "score_stage3_20261206.json",
  "scored": 1199,
  "quiet": 311,
  "correct": 1143,
  "wrong": 41,
  "missed": 15,
  "false_pos": 12,
  "modes": {
   "full": 1143,
   "no_asr": 1057,
   "no_pose": 969,
   "sb_only": 889
  },
  "by_play": [
   {
    "label": "출루(안타 등)",
    "ok": 327,
    "total": 337,
    "pct": 97.03
   },
   {
    "label": "아웃",
    "ok": 290,
    "total": 296,
    "pct": 97.97
   },
   {
    "label": "삼진",
    "ok": 204,
    "total": 217,
    "pct": 94.01
   },
   {
    "label": "볼넷",
    "ok": 95,
    "total": 105,
    "pct": 90.48
   },
   {
    "label": "아웃(종류 무관)",
    "ok": 103,
    "total": 104,
    "pct": 99.04
   },
   {
    "label": "홈런",
    "ok": 52,
    "total": 53,
    "pct": 98.11
   },
   {
    "label": "병살",
    "ok": 22,
    "total": 27,
    "pct": 81.48
   },
   {
    "label": "몸에 맞는 공",
    "ok": 14,
    "total": 17,
    "pct": 82.35
   },
   {
    "label": "볼넷·사구",
    "ok": 15,
    "total": 16,
    "pct": 93.75
   },
   {
    "label": "도루",
    "ok": 11,
    "total": 15,
    "pct": 73.33
   },
   {
    "label": "희생플라이",
    "ok": 8,
    "total": 10,
    "pct": 80.0
   },
   {
    "label": "도루 실패",
    "ok": 2,
    "total": 2,
    "pct": 100.0
   }
  ],
  "by_set": [
   {
    "label": "PO 2차전",
    "code": "PO2",
    "ok": 35,
    "total": 35,
    "pct": 100.0
   },
   {
    "label": "준PO 1차전",
    "code": "SPO1",
    "ok": 28,
    "total": 28,
    "pct": 100.0
   },
   {
    "label": "준PO 2차전",
    "code": "SPO2",
    "ok": 38,
    "total": 38,
    "pct": 100.0
   },
   {
    "label": "’25 한국시리즈 1차전",
    "code": "KS25",
    "ok": 17,
    "total": 17,
    "pct": 100.0
   },
   {
    "label": "’25 PO 1차전",
    "code": "PO125",
    "ok": 48,
    "total": 48,
    "pct": 100.0
   },
   {
    "label": "’25 와일드카드 1차전",
    "code": "WC125",
    "ok": 27,
    "total": 27,
    "pct": 100.0
   },
   {
    "label": "’25 PO 3차전",
    "code": "PO325",
    "ok": 51,
    "total": 51,
    "pct": 100.0
   },
   {
    "label": "’25 준PO 2차전",
    "code": "SPO225",
    "ok": 50,
    "total": 50,
    "pct": 100.0
   },
   {
    "label": "투수 모음 8편",
    "code": "투수",
    "ok": 60,
    "total": 61,
    "pct": 98.36
   },
   {
    "label": "한국시리즈 5차전",
    "code": "KS5",
    "ok": 43,
    "total": 44,
    "pct": 97.73
   },
   {
    "label": "조정용 3편",
    "code": "조정용",
    "ok": 116,
    "total": 119,
    "pct": 97.48
   },
   {
    "label": "PO 5차전",
    "code": "PO5",
    "ok": 37,
    "total": 38,
    "pct": 97.37
   },
   {
    "label": "PO 3차전",
    "code": "PO3",
    "ok": 28,
    "total": 29,
    "pct": 96.55
   },
   {
    "label": "’25 PO 4차전",
    "code": "PO425",
    "ok": 43,
    "total": 45,
    "pct": 95.56
   },
   {
    "label": "한국시리즈 2차전",
    "code": "KS2",
    "ok": 62,
    "total": 65,
    "pct": 95.38
   },
   {
    "label": "’25 한국시리즈 3차전",
    "code": "KS325",
    "ok": 40,
    "total": 42,
    "pct": 95.24
   },
   {
    "label": "한국시리즈 3차전",
    "code": "KS3",
    "ok": 39,
    "total": 41,
    "pct": 95.12
   },
   {
    "label": "준PO 3차전",
    "code": "SPO3",
    "ok": 34,
    "total": 36,
    "pct": 94.44
   },
   {
    "label": "’25 준PO 1차전",
    "code": "SPO125",
    "ok": 44,
    "total": 47,
    "pct": 93.62
   },
   {
    "label": "’25 PO 2차전",
    "code": "PO225",
    "ok": 40,
    "total": 43,
    "pct": 93.02
   },
   {
    "label": "’25 준PO 4차전",
    "code": "SPO25",
    "ok": 25,
    "total": 27,
    "pct": 92.59
   },
   {
    "label": "PO 4차전",
    "code": "PO4",
    "ok": 35,
    "total": 38,
    "pct": 92.11
   },
   {
    "label": "한국시리즈 1차전",
    "code": "KS1",
    "ok": 46,
    "total": 50,
    "pct": 92.0
   },
   {
    "label": "와일드카드 1차전",
    "code": "WC1",
    "ok": 46,
    "total": 50,
    "pct": 92.0
   },
   {
    "label": "’25 와일드카드 2차전",
    "code": "WC25",
    "ok": 38,
    "total": 43,
    "pct": 88.37
   },
   {
    "label": "’25 한국시리즈 2차전",
    "code": "KS225",
    "ok": 35,
    "total": 41,
    "pct": 85.37
   },
   {
    "label": "한국시리즈 4차전",
    "code": "KS4",
    "ok": 38,
    "total": 46,
    "pct": 82.61
   }
  ],
  "confusions": [
   [
    "삼진",
    "아웃",
    8
   ],
   [
    "출루(안타 등)",
    "아웃",
    4
   ],
   [
    "도루",
    "주자 진루",
    3
   ],
   [
    "몸에 맞는 공",
    "출루(안타 등)",
    3
   ],
   [
    "볼넷",
    "출루(안타 등)",
    3
   ],
   [
    "병살",
    "아웃·아웃",
    2
   ]
  ],
  "ablation": [
   {
    "mode": "no_asr",
    "label": "해설 빼기",
    "only_full": 86,
    "only_other": 0,
    "p": 2.5849394142282115e-26
   },
   {
    "mode": "no_pose",
    "label": "관절 빼기",
    "only_full": 178,
    "only_other": 4,
    "p": 1.475682890876291e-47
   },
   {
    "mode": "sb_only",
    "label": "점수판만",
    "only_full": 257,
    "only_other": 3,
    "p": 3.1625120283431857e-72
   }
  ]
 },
 "generalization": [
  {
   "label": "조정용 3편",
   "note": "엔진을 고칠 때 본 경기",
   "ok": 116,
   "total": 119,
   "pct": 97.48,
   "ci": [
    92.8,
    99.1
   ]
  },
  {
   "label": "27세트 전체",
   "note": "처음 본 뒤 고친 경기 포함",
   "ok": 1147,
   "total": 1199,
   "pct": 95.66,
   "ci": [
    94.4,
    96.7
   ]
  },
  {
   "label": "역대 처음 측정 25편",
   "note": "새 경기를 처음 넣었을 때(고치기 전) 잰 값의 합",
   "ok": 790,
   "total": 1019,
   "pct": 77.53,
   "ci": [
    74.9,
    80.0
   ]
  },
  {
   "label": "완전 블라인드 홀드아웃 4편",
   "note": "지상파 3사 2025 포스트시즌 4편 · 정답을 먼저 잠그고 엔진을 고치지 않은 채 단 1회 채점",
   "ok": 161,
   "total": 189,
   "pct": 85.19,
   "ci": [
    79.4,
    89.5
   ]
  }
 ],
 "facts": {
  "realtime": {
   "e2e_median_sec": 7.26,
   "e2e_p95_sec": 9.26,
   "chunk_sec": 5,
   "analysis_median_sec": 2.26,
   "analysis_p95_sec": 4.26,
   "source": "data/analysis/LOG.md 2026-12-02 — 실시간 5초 청크 120초 실측"
  },
  "pitcher_change": {
   "before": 8,
   "after": 23,
   "false_pos": 0,
   "broadcasters": 5,
   "detail": "5대 중계 투수 교체 감지 — 해설만 8건 → 점수판 투구 수 결합 23건",
   "source": "data/analysis/LOG.md 2026-12-02 — 5대 중계 v3"
  },
  "hours": {
   "total_15": 54.1,
   "total_30": 71.6,
   "period": "2026-09-27 ~ 2026-12-06",
   "by_month": [
    [
     "9월",
     2.1
    ],
    [
     "10월",
     13.1
    ],
    [
     "11월",
     37.3
    ],
    [
     "12월",
     1.6
    ]
   ],
   "detail": "Claude Code 세션 기록에서 이벤트 간격 15분 이하만 더한 값(쉬는 시간 제외). 다른 도구로 한 작업과 영상 분석 대기 시간은 빠짐",
   "source": "clips_private/_tools/scratch/work_hours.py (15 / 30)"
  },
  "pipeline": [
   {
    "name": "영상",
    "detail": "1080p 하이라이트 · 17~24분"
   },
   {
    "name": "점수판",
    "detail": "사각형 잘라 VLM + 점 색 세기"
   },
   {
    "name": "관절",
    "detail": "사람 사각형 + 17점 (CPU)"
   },
   {
    "name": "해설",
    "detail": "Whisper · 10초 조각"
   },
   {
    "name": "판정",
    "detail": "점수판 전이 + 단서 → 플레이 종류"
   }
  ],
  "next": [
   {
    "title": "과적합 방지 2~4단계",
    "detail": "경기별 예외 대신 물리 신호·야구 규칙만 고도화 (어휘 추가 동결)"
   },
   {
    "title": "3차 블라인드 홀드아웃",
    "detail": "처음 보는 2~3경기를 고치지 않고 1회 채점 — 일반화 성능 재확인"
   },
   {
    "title": "남은 오류 줄이기",
    "detail": "병살을 아웃 2개로 나누는 문제 · 삼진 표시/카운트 엇갈림"
   }
  ],
  "holdout": {
   "label": "완전 블라인드 홀드아웃 4편",
   "ok": 161,
   "total": 189,
   "missed": 0,
   "false_pos": 3,
   "quiet_cells": 14,
   "detail": "지상파 3사 2025 포스트시즌 4편 · 정답을 먼저 잠그고 엔진을 고치지 않은 채 단 1회 채점",
   "source": "data/analysis/LOG.md 2026-12-02 — 1·2차 블라인드 홀드아웃 합계"
  }
 }
};
