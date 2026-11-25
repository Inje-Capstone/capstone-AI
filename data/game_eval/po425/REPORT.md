# 1080p 경기 하이라이트 채점

> `python scripts/eval_games.py --snapshots <analyze_video 결과 폴더> [--ablation]`로 다시 만든다(조정용 3경기는 ../clips_private/game_eval_final). 정답은 `labels.json`(사람이 투구 화면마다 매김), 칸별 결과는 `plays.csv`.

| 영상 | 채점 칸 | 맞음 | 틀림 | 놓침 | 헛판정/조용함 |
|---|---|---|---|---|---|
| d4gSvm9vebQ (시험용 · 2025 KBO 플레이오프 4차전 한화-삼성(대구) 하이라이트 · TVING(SBS 중계)) | 45 | 41 | 3 | 1 | 0/6 |
| 합계 | 45 | 41 | 3 | 1 | 0/6 |

확실한 정답만: 38칸 중 맞음 36, 틀림 2, 놓침 0.

## 정답 종류별

| 정답 | 칸 | 맞음 | 틀림 | 놓침 |
|---|---|---|---|---|
| 안타·출루 | 11 | 11 | 0 | 0 |
| 아웃(인플레이) | 9 | 9 | 0 | 0 |
| 삼진 | 16 | 15 | 1 | 0 |
| 볼넷 | 4 | 2 | 1 | 1 |
| 몸에 맞는 공 | 1 | 1 | 0 | 0 |
| 홈런 | 3 | 3 | 0 | 0 |
| 병살 | 1 | 0 | 1 | 0 |

## 정답 × 엔진

| 정답 | 엔진 | 칸 |
|---|---|---|
| double_play | out | 1 |
| hbp | hbp | 1 |
| homerun | homerun out | 3 |
| out | out | 7 |
| out | out reach | 1 |
| out | out runner | 1 |
| reach | dive_hit | 1 |
| reach | reach | 9 |
| reach | reach out reach | 1 |
| strikeout | dropped_third_strike | 1 |
| strikeout | out | 1 |
| strikeout | strikeout | 13 |
| strikeout | strikeout walk | 1 |
| walk | (없음) | 1 |
| walk | hbp | 1 |
| walk | walk | 2 |

## 입력별

| 입력 | 맞음 | 틀림 | 놓침 | 헛판정 |
|---|---|---|---|---|
| 점수판+관절+해설 | 41 | 3 | 1 | 0 |
| 점수판+관절(해설 없이) | 36 | 8 | 1 | 0 |
| 점수판+해설(관절 없이) | 33 | 10 | 2 | 0 |
| 점수판만 | 31 | 12 | 2 | 0 |
