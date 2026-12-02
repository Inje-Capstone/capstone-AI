"""영상 → 프레임별 투수 관절 좌표. 선택 설치: pip install -e ".[pose]" (rtmlib + onnxruntime, CPU)

rtmlib(Apache-2.0)의 RTMDet + RTMPose로 사람마다 COCO 17점을 뽑고, 그중 투수를 고른다.
투수 고르기 — 국내 중계의 기본 화면(중견수 쪽 카메라)에서 투수는 화면 가운데 아래쪽에
가장 크게 잡힌다. 타자·포수·심판은 위쪽에 작게 모여 있다. 다른 화면(느린 화면·클로즈업)은
이 조건에 안 맞아 저절로 빠진다.
"""

from collections.abc import Iterator
from pathlib import Path
from typing import Any, Optional

from app.adapters.video.base import VideoAnalyzerError
from app.adapters.video.frames import open_frames, video_size
from app.domain.contact import PeopleFrame
from app.domain.pitch_motion import PoseFrame

Person = list[tuple[float, float, float]]

CENTER_BAND = (0.2, 0.8)  # 투수 몸 중심 x (화면 비율)
LOWER_MIN = 0.4  # 투수 몸 중심 y가 이보다 아래
MIN_HEIGHT = 0.12  # 투수 키(관절 범위)가 화면 높이의 이 비율 이상
TRACK_JUMP = 0.12  # 앞 프레임 투수와 이만큼(화면 너비) 이상 떨어지면 다른 사람
FIELD_MIN = 0.15  # 화면에서 잔디·흙 색 비율 — 이보다 적으면 경기장 화면이 아니다
CAM_WIDTH = 320  # 카메라 움직임은 이 너비로 줄여 잰다
CAM_POINTS = 150  # 따라갈 배경 특징점 수
CAM_INLIERS = 12  # 같은 움직임에 맞는 특징점이 이보다 적으면(흐림) 앞 움직임을 이어 쓴다
CAM_HOLD = 6  # 앞 움직임은 이 프레임까지만 이어 쓴다 — 밋밋한 잔디 화면에서 밀려가지 않게
CUT_HIST = 0.5  # 앞 프레임과 색 분포 상관 — 이보다 낮으면 화면 전환
# 한 프레임(1/30초)에 화면이 이 배 넘게 커지거나 작아지면 줌이 아니라 화면 전환(와이프·로고 넘김).
# 실측(2026-10-27): 중계 줌은 3초에 4배 = 프레임당 1.016배, 와이프는 한 번에 1.3배 튀었다.
ZOOM_JUMP = 1.1
CAM_MAX_FPS = 30.0  # 60fps 영상도 30fps로 솎아 광류 비용 절반 절감 (30fps 이하는 step=1)
MIN_BOX_RATIO = 0.08  # contact MIN_SCALE(0.1) 미만 관중 박스 제외(관절 키 <= 박스 높이)
TOP_K_SMALL = 3  # 넓은 화면에서도 play_view.tallest용 가장 큰 상위 K명은 항상 유지
CUT_HIST_DET = 0.55  # det_every > 1일 때 색 분포 상관이 이보다 낮으면 화면 전환 → 즉시 재검출
TRACK_PAD = 0.25  # 직전 관절 범위에서 다음 0.1초 추적 박스로 늘릴 여유 비율
TRACK_MIN_PAD = 12.0  # 작은 선수도 놓치지 않을 최소 여유(화소)
TRACK_MIN_POINTS = 5  # 직전 관절에서 추적 박스를 만들 최소 유효 관절 수


def ground_under(img: Any, box: tuple[float, float, float, float]) -> tuple[float, float]:
    """(잔디 비율, 흙 비율) — 몸 바로 아래 띠. 주자는 흙 위로 미끄러지고 외야 다이빙은 잔디 위다.

    실측: KBO 정답 클립 슬라이딩 24건은 잔디 최대 52%(주자는 흙 위), 호수비 모음의 수비 다이빙
    35건은 잔디 중앙값 93%(2026-11-03). 흙 위의 내야 다이빙은 이 색만으로는 주자와 구분되지 않는다.
    """
    import cv2

    x0, y0, x1, y1 = (int(v) for v in box)
    if y1 >= img.shape[0] - 2:  # 몸이 화면 아래에 잘렸다 — 바닥이 안 보인다
        return 0.0, 0.0
    tall = y1 - y0
    strip = img[max(y1, 0):min(y1 + tall // 2 + 6, img.shape[0]),
                max(x0, 0):max(x1, x0 + 1)]
    if strip.size == 0:
        return 0.0, 0.0
    hsv = cv2.cvtColor(strip, cv2.COLOR_BGR2HSV)
    h, s_, v = hsv[..., 0], hsv[..., 1], hsv[..., 2]
    grass = (h >= 30) & (h <= 90) & (s_ >= 50) & (v >= 40)  # field_ratio와 같은 색 기준
    dirt = (h >= 5) & (h <= 25) & (s_ >= 60) & (v >= 60)
    return round(float(grass.mean()), 3), round(float(dirt.mean()), 3)


def field_ratio(img: Any) -> float:
    """잔디(초록)·흙(주황 갈색) 화소 비율. 점수판 유무와 상관없이 '경기장 화면'을 가른다.

    실측(2026-10-26): 보크 해설 영상은 화면 대부분이 해설자라 해설자의 모은 손이 투수 세트로
    잡혔다. 점수판으로 거르면 직캠·해설 속 다시보기를 잃는다 — 색으로 거른다.
    """
    import cv2

    small = cv2.resize(img, (64, 36))
    hsv = cv2.cvtColor(small, cv2.COLOR_BGR2HSV)
    h, s_, v = hsv[..., 0], hsv[..., 1], hsv[..., 2]
    grass = (h >= 30) & (h <= 90) & (s_ >= 50) & (v >= 40)
    dirt = (h >= 5) & (h <= 25) & (s_ >= 60) & (v >= 60)
    return float((grass | dirt).mean())


def _center_y(pts: list[tuple[float, float, float]], height: int) -> Optional[float]:
    ys = [y for _, y, s in pts if s >= 0.3]
    return sum(ys) / len(ys) / height if len(ys) >= 5 else None


def pick_pitcher(
    people: list[list[tuple[float, float, float]]],
    width: int,
    height: int,
    previous: Optional[tuple[float, float]] = None,
) -> Optional[int]:
    """사람들 중 투수 번호. 조건에 맞는 사람이 없으면 None."""
    best, best_key = None, None
    for k, pts in enumerate(people):
        good = [(x, y) for x, y, s in pts if s >= 0.3]
        if len(good) < 8:
            continue
        xs, ys = [p[0] for p in good], [p[1] for p in good]
        cx, cy = sum(xs) / len(xs) / width, sum(ys) / len(ys) / height
        h = (max(ys) - min(ys)) / height
        w = (max(xs) - min(xs)) / width * width / height  # 화면 높이 기준 너비
        if not (CENTER_BAND[0] <= cx <= CENTER_BAND[1] and cy >= LOWER_MIN and h >= MIN_HEIGHT):
            continue
        if w > h * 1.6:  # 누운 사람(슬라이딩 주자) — 다른 장면
            continue
        above = sum(
            1
            for other in people
            if other is not pts
            and _center_y(other, height) is not None
            and _center_y(other, height) < cy - 0.1
        )
        if above < 2:  # 투수 위쪽에 타자·포수·심판이 없으면 중견수 쪽 화면이 아니다
            continue
        near = previous is not None and abs(cx - previous[0]) < TRACK_JUMP
        key = (near, h)
        if best_key is None or key > best_key:
            best, best_key = k, key
    return best


def filter_people_bboxes(
    bboxes: Any,
    img_height: int,
    min_ratio: float = MIN_BOX_RATIO,
    top_k: int = TOP_K_SMALL,
) -> Any:
    """관중석 소형 박스 제외: 긴 변 `min_ratio * img_height` 이상 + 세로 상위 `top_k`명 유지.

    contact.py의 Body.scale은 누운 슬라이딩 주자도 놓치지 않게 max(너비, 높이)를 쓰고
    화면 높이의 10% 미만만 버린다. play_view.py는 세로(tallest) 가장 큰 사람만 본다.
    유효하지 않은(NaN·역전) 박스는 제거하고 두 기준의 합집합을 남겨 두 도메인 모두 무손실이다.
    """
    import numpy as np

    arr = np.asarray(bboxes, dtype=np.float32)
    if arr.ndim != 2 or arr.shape[1] < 4 or len(arr) == 0:
        return np.zeros((0, 4), dtype=np.float32)
    widths = arr[:, 2] - arr[:, 0]
    heights = arr[:, 3] - arr[:, 1]
    valid = np.isfinite(arr[:, :4]).all(axis=1) & (widths > 0) & (heights > 0)
    arr = arr[valid]
    if len(arr) == 0 or min_ratio <= 0 or img_height <= 0:
        return arr
    widths = arr[:, 2] - arr[:, 0]
    heights = arr[:, 3] - arr[:, 1]
    sizes = np.maximum(widths, heights)
    keep = sizes >= min_ratio * img_height
    k = max(0, top_k)
    if k > 0 and int(keep.sum()) < len(arr):
        top_idx = np.argsort(heights)[-k:]
        keep[top_idx] = True
    return arr[keep]


def boxes_from_keypoints(
    keypoints: Any,
    scores: Any,
    width: int,
    height: int,
    pad: float = TRACK_PAD,
    min_pad: float = TRACK_MIN_PAD,
) -> Any:
    """직전 프레임 유효 관절 범위에서 다음 프레임용 확장 추적 박스(N×4)를 만든다."""
    import numpy as np

    if width <= 0 or height <= 0:
        return np.zeros((0, 4), dtype=np.float32)
    boxes = []
    for kp, sc in zip(keypoints, scores):
        kp_arr = np.asarray(kp, dtype=np.float32)
        sc_arr = np.asarray(sc, dtype=np.float32)
        if kp_arr.ndim != 2 or kp_arr.shape[1] < 2 or len(kp_arr) != len(sc_arr):
            continue
        ok = np.isfinite(sc_arr) & (sc_arr >= 0.3) & np.isfinite(kp_arr[:, :2]).all(axis=1)
        good = kp_arr[ok]
        if len(good) < TRACK_MIN_POINTS:
            continue
        x0, y0 = float(good[:, 0].min()), float(good[:, 1].min())
        x1, y1 = float(good[:, 0].max()), float(good[:, 1].max())
        pw = (x1 - x0) * pad + min_pad
        ph = (y1 - y0) * pad + min_pad
        bx0, by0 = max(0.0, x0 - pw), max(0.0, y0 - ph)
        bx1, by1 = min(float(width), x1 + pw), min(float(height), y1 + ph)
        if bx1 > bx0 and by1 > by0:
            boxes.append([bx0, by0, bx1, by1])
    if not boxes:
        return np.zeros((0, 4), dtype=np.float32)
    return np.asarray(boxes, dtype=np.float32)


def _frame_hist(img: Any) -> Any:
    import cv2

    small = cv2.resize(img, (64, 36))
    hist = cv2.calcHist(
        [cv2.cvtColor(small, cv2.COLOR_BGR2HSV)], [0, 1], None, [16, 8], [0, 180, 0, 256]
    )
    cv2.normalize(hist, hist)
    return hist


class _PoseRunner:
    """rtmlib 모델을 한 번 올리고, 영상을 fps로 솎아 경기장 화면마다 사람들의 관절을 낸다."""

    def __init__(
        self,
        fps: float = 15.0,
        mode: str = "balanced",
        det_every: int = 1,
        min_box_ratio: float = 0.0,
        top_k_small: int = TOP_K_SMALL,
        body: Any = None,
    ) -> None:
        if det_every < 1:
            raise ValueError(f"det_every는 1 이상이어야 한다: {det_every}")
        self.fps = fps
        self.mode = mode
        self.det_every = det_every
        self.min_box_ratio = min_box_ratio
        self.top_k_small = top_k_small
        if body is not None:
            self._body = body
        else:
            try:
                from rtmlib import Body
            except ImportError as exc:
                raise VideoAnalyzerError('자세 분석은 pip install -e ".[pose]"가 필요하다') from exc
            self._body = Body(mode=mode, backend="onnxruntime", device="cpu")
        self.size = (0, 0)  # 마지막 영상의 (너비, 높이)

    @property
    def body(self) -> Any:
        """내부 rtmlib Body 인스턴스 — 같은 프로세스 내 다른 추출기와 ONNX 세션을 공유할 때 쓴다."""
        return self._body

    def _can_split_det_pose(self) -> bool:
        return (
            not getattr(self._body, "one_stage", False)
            and hasattr(self._body, "det_model")
            and hasattr(self._body, "pose_model")
        )

    def _people(
        self, video: Path, start: float, end: Optional[float]
    ) -> Iterator[tuple[float, Optional[list[Person]]]]:
        """(시각, 사람들) — 경기장이 아닌 화면(스튜디오·해설자)은 사람들 대신 None."""
        source = open_frames(video, start, end, target_fps=self.fps)
        self.size = source.size
        width, height = self.size
        split = self._can_split_det_pose() and (self.det_every > 1 or self.min_box_ratio > 0)
        cv2 = None
        if split and self.det_every > 1:
            import cv2 as _cv2

            cv2 = _cv2
        prev_hist = None
        prev_boxes: Any = None
        stride_idx = 0
        for t, img in source.frames:
            if field_ratio(img) < FIELD_MIN:
                prev_hist = None
                prev_boxes = None
                stride_idx = 0
                yield t, None
                continue
            if not split:
                keypoints, scores = self._body(img)
            else:
                if self.det_every > 1:
                    hist = _frame_hist(img)
                    cut = (
                        prev_hist is None
                        or cv2.compareHist(prev_hist, hist, cv2.HISTCMP_CORREL) < CUT_HIST_DET
                    )
                    prev_hist = hist
                    need_det = (
                        cut
                        or prev_boxes is None
                        or len(prev_boxes) == 0
                        or (stride_idx % self.det_every == 0)
                    )
                else:
                    need_det = True
                if need_det:
                    stride_idx = 0
                    bboxes = self._body.det_model(img)
                else:
                    bboxes = prev_boxes
                if self.min_box_ratio > 0 and len(bboxes) > 0:
                    bboxes = filter_people_bboxes(
                        bboxes, height, min_ratio=self.min_box_ratio, top_k=self.top_k_small
                    )
                if len(bboxes) == 0:
                    keypoints, scores = [], []
                    prev_boxes = None
                else:
                    keypoints, scores = self._body.pose_model(img, bboxes=bboxes)
                    if self.det_every > 1:
                        prev_boxes = boxes_from_keypoints(keypoints, scores, width, height)
                stride_idx += 1
            yield t, [
                [(float(x), float(y), float(s)) for (x, y), s in zip(kp, sc)]
                for kp, sc in zip(keypoints, scores)
            ]


class PitcherPoseExtractor(_PoseRunner):
    def extract(
        self, video: Path, start: float = 0.0, end: Optional[float] = None
    ) -> list[PoseFrame]:
        frames: list[PoseFrame] = []
        previous: Optional[tuple[float, float]] = None
        for t, people in self._people(video, start, end):
            if people is None:  # 스튜디오·해설자 화면 — 경기장이 아니다
                previous = None
                continue
            width, height = self.size
            k = pick_pitcher(people, width, height, previous)
            if k is None:
                previous = None
                continue
            pts = people[k]
            good = [(x, y) for x, y, s in pts if s >= 0.3]
            previous = (
                sum(p[0] for p in good) / len(good) / width,
                sum(p[1] for p in good) / len(good) / height,
            )
            frames.append(PoseFrame(round(t, 3), tuple(pts)))
        return frames


class PeoplePoseExtractor(_PoseRunner):
    """화면 속 모든 사람 — 선수 접촉·충돌·슬라이딩(app/domain/contact.py)용.

    경기장이 아닌 화면은 건너뛴다. 그 공백이 contact.track에서 장면 전환으로 읽힌다.
    기본값(det_every=2, min_box_ratio=0.08)은 현행 balanced 모델 정밀도를 유지하면서
    검출 횟수를 절반으로 줄이고 관중석 소형 박스 관절 추론을 생략해 CPU 속도를 약 1.6배 높인다.
    """

    def __init__(
        self,
        fps: float = 10.0,
        mode: str = "balanced",
        det_every: int = 2,
        min_box_ratio: float = MIN_BOX_RATIO,
        top_k_small: int = TOP_K_SMALL,
        body: Any = None,
    ) -> None:
        super().__init__(
            fps=fps,
            mode=mode,
            det_every=det_every,
            min_box_ratio=min_box_ratio,
            top_k_small=top_k_small,
            body=body,
        )

    def extract(
        self, video: Path, start: float = 0.0, end: Optional[float] = None
    ) -> list[PeopleFrame]:
        return [
            PeopleFrame(round(t, 3), tuple(tuple(p) for p in people), height=self.size[1])
            for t, people in self._people(video, start, end)
            if people is not None
        ]


Camera = tuple[float, float, float, float]  # 화면 = [[a,-b],[b,a]]·세상 + (tx, ty)


def camera_motion(
    video: Path, start: float = 0.0, end: Optional[float] = None
) -> list[tuple[float, Camera, bool]]:
    """프레임마다 (시각, 장면 시작 화면 → 지금 화면의 닮음 변환, 화면 전환 여부).

    중계 카메라는 돌고(패닝) 당긴다(줌). 실측(2026-10-27 홈 송구 클립): 0.1초에 화면 너비의
    1/4을 돌면서 3초 동안 4배 당겼다. 배경 특징점을 광류로 따라가 이동·확대·회전을 RANSAC으로
    맞추면 움직이는 선수는 어긋난 점으로 빠진다. 흐려서 점을 놓치면 앞 움직임을 이어 쓴다.
    화면 전환은 색 분포로 가르고 거기서 처음으로 되돌린다(장면이 다르면 좌표도 다르다).
    """
    import cv2
    import numpy as np

    width, height = video_size(video)
    width, height = width or CAM_WIDTH, height or CAM_WIDTH
    small = (CAM_WIDTH, max(16, round(CAM_WIDTH * height / width)))
    ratio = width / CAM_WIDTH
    out: list[tuple[float, Camera, bool]] = []
    prev_gray, prev_hist = None, None
    total, step = np.eye(3), np.eye(3)
    blind = 0  # 특징점이 모자라 앞 움직임을 이어 쓴 프레임 수
    for t, tiny in open_frames(video, start, end, target_fps=CAM_MAX_FPS, size=small).frames:
        gray = cv2.cvtColor(tiny, cv2.COLOR_BGR2GRAY)
        hist = cv2.calcHist([cv2.cvtColor(tiny, cv2.COLOR_BGR2HSV)], [0, 1], None,
                            [16, 8], [0, 180, 0, 256])
        cv2.normalize(hist, hist)
        cut = prev_gray is None
        if prev_gray is not None:
            move, inliers = _similarity(cv2, np, prev_gray, gray)
            same = cv2.compareHist(prev_hist, hist, cv2.HISTCMP_CORREL)
            zoom = (move[0, 0] ** 2 + move[1, 0] ** 2) ** 0.5
            jump = inliers >= CAM_INLIERS and not 1 / ZOOM_JUMP <= zoom <= ZOOM_JUMP
            cut = same < CUT_HIST or (inliers < CAM_INLIERS and same < 0.9) or jump
            if cut:
                total, step, blind = np.eye(3), np.eye(3), 0
            else:
                if inliers >= CAM_INLIERS:
                    step, blind = move, 0
                    step[:2, 2] *= ratio
                else:
                    blind += 1
                    if blind > CAM_HOLD:
                        step = np.eye(3)
                total = step @ total
        a, b, tx, ty = total[0, 0], total[1, 0], total[0, 2], total[1, 2]
        cam = (round(a, 4), round(b, 4), round(tx, 1), round(ty, 1))
        out.append((round(t, 3), cam, cut))
        prev_gray, prev_hist = gray, hist
    return out


def _similarity(cv2: Any, np: Any, prev: Any, cur: Any) -> tuple[Any, int]:
    """두 프레임 사이 배경의 닮음 변환(3×3)과 그에 맞는 특징점 수."""
    p0 = cv2.goodFeaturesToTrack(prev, CAM_POINTS, 0.01, 6)
    if p0 is None:
        return np.eye(3), 0
    p1, status, _err = cv2.calcOpticalFlowPyrLK(prev, cur, p0, None, winSize=(21, 21), maxLevel=3)
    good = status.ravel() == 1
    if good.sum() < CAM_INLIERS:
        return np.eye(3), 0
    m, mask = cv2.estimateAffinePartial2D(p0[good], p1[good], method=cv2.RANSAC,
                                          ransacReprojThreshold=2.0)
    if m is None or mask is None:
        return np.eye(3), 0
    return np.vstack([m, [0.0, 0.0, 1.0]]), int(mask.sum())


def attach_camera(
    frames: list[PeopleFrame], motion: list[tuple[float, Camera, bool]]
) -> list[PeopleFrame]:
    """사람 관절 프레임에 그 시각의 카메라 변환과, 앞 프레임 뒤 화면 전환이 있었는지를 붙인다."""
    if not motion:
        return frames
    out, k = [], 0
    for n, f in enumerate(frames):
        cut = False
        while k + 1 < len(motion) and motion[k + 1][0] <= f.t + 1e-3:
            k += 1
            cut = cut or (n > 0 and motion[k][2])
        a, b, tx, ty = motion[k][1]
        out.append(PeopleFrame(f.t, f.people, (a, b, tx, ty), cut, f.height))
    return out


def frames_to_json(frames: list[PoseFrame]) -> list[dict[str, Any]]:
    return [
        {"t": f.t, "p": [[round(x, 1), round(y, 1), round(s, 2)] for x, y, s in f.points]}
        for f in frames
    ]


def frames_from_json(rows: list[dict[str, Any]]) -> list[PoseFrame]:
    return [PoseFrame(float(r["t"]), tuple(tuple(p) for p in r["p"])) for r in rows]


def people_to_json(frames: list[PeopleFrame], size: tuple[int, int]) -> dict[str, Any]:
    return {
        "size": list(size),
        "frames": [
            {
                "t": f.t,
                "people": [
                    [[round(x, 1), round(y, 1), round(s, 2)] for x, y, s in person]
                    for person in f.people
                ],
            }
            for f in frames
        ],
    }


def people_from_json(doc: dict[str, Any]) -> list[PeopleFrame]:
    height = int((doc.get("size") or [0, 0])[1])
    return [
        PeopleFrame(
            float(f["t"]),
            tuple(tuple(tuple(p) for p in person) for person in f["people"]),
            height=height,
        )
        for f in doc["frames"]
    ]
