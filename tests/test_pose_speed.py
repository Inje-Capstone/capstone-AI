"""관절 분석 속도 최적화(소형 박스 필터·검출 주기·화면 전환 리셋·모델 공유) 단위 테스트."""

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

np = pytest.importorskip("numpy")
cv2 = pytest.importorskip("cv2")

from app.adapters.video import pitch_view, pose  # noqa: E402
from app.adapters.video.frames import Frames, _step  # noqa: E402


def _grass_img(color=(40, 160, 40), size=(200, 100)):
    w, h = size
    img = np.zeros((h, w, 3), dtype=np.uint8)
    img[:] = color
    return img


def _non_field_img(size=(200, 100)):
    w, h = size
    img = np.zeros((h, w, 3), dtype=np.uint8)
    img[:] = (20, 20, 20)
    return img


def _fake_kps(bboxes):
    kps, scs = [], []
    for x0, y0, x1, y1 in bboxes:
        pts = np.linspace([x0 + 2, y0 + 2], [x1 - 2, y1 - 2], 17, dtype=np.float32)
        kps.append(pts)
        scs.append(np.full(17, 0.9, dtype=np.float32))
    return np.asarray(kps, dtype=np.float32), np.asarray(scs, dtype=np.float32)


class _StubBody:
    def __init__(self, det_boxes_seq):
        self.one_stage = False
        self.det_calls = 0
        self.pose_calls = 0
        self.pose_box_counts: list[int] = []
        self._seq = list(det_boxes_seq)

    def det_model(self, _img):
        idx = min(self.det_calls, len(self._seq) - 1)
        self.det_calls += 1
        return np.asarray(self._seq[idx], dtype=np.float32).reshape(-1, 4)

    def pose_model(self, _img, bboxes):
        self.pose_calls += 1
        self.pose_box_counts.append(len(bboxes))
        return _fake_kps(bboxes)

    def __call__(self, img):
        boxes = self.det_model(img)
        if len(boxes) == 0:
            return np.zeros((0, 17, 2), dtype=np.float32), np.zeros((0, 17), dtype=np.float32)
        return self.pose_model(img, bboxes=boxes)


def test_filter_people_bboxes_preserves_lying_sliding_runner_and_tallest():
    """P0 회귀 방지: 누운 슬라이딩 주자(가로 >= 0.08*H, 세로 < 0.08*H)를 절대 탈락시키지 않는다."""
    boxes = np.array([
        [0, 0, 140, 55],   # 누운 슬라이딩 주자 (가로 140 >= 86.4, 세로 55 < 86.4)
        [0, 0, 50, 120],   # 서 있는 야수 1
        [0, 0, 50, 130],   # 서 있는 야수 2
        [0, 0, 50, 140],   # 서 있는 심판 3
        [0, 0, 50, 150],   # 서 있는 포수 4
        [0, 0, 30, 35],    # 작은 관중 (제외 대상)
    ], dtype=np.float32)
    kept = pose.filter_people_bboxes(boxes, img_height=1080, min_ratio=0.08, top_k=3)
    # 누운 주자 + 서 있는 4명 = 5명 모두 유지, 관중 1명만 제외
    assert len(kept) == 5
    assert any(b[2] - b[0] == 140.0 and b[3] - b[1] == 55.0 for b in kept)

    # 모두 작은 넓은 경기장 화면에서도 세로 상위 3명은 play_view.tallest용으로 보존
    small = np.array([[0, 0, 30, h] for h in (20, 30, 40, 50, 60)], dtype=np.float32)
    kept_small = pose.filter_people_bboxes(small, img_height=1000, min_ratio=0.08, top_k=3)
    assert sorted((kept_small[:, 3] - kept_small[:, 1]).tolist()) == [40.0, 50.0, 60.0]


def test_filter_people_bboxes_handles_nan_inverted_bad_shapes_and_edge_topk():
    dirty = np.array([
        [0, 0, float("nan"), 900],  # NaN → 제거
        [50, 50, 10, 10],           # 역전 박스 → 제거
        [0, 0, 40, 50],             # 정상 작은 박스 1
        [0, 0, 40, 70],             # 정상 작은 박스 2
    ], dtype=np.float32)
    kept = pose.filter_people_bboxes(dirty, img_height=1000, min_ratio=0.08, top_k=1)
    assert kept.shape == (1, 4)
    assert kept[0].tolist() == [0.0, 0.0, 40.0, 70.0]

    # top_k=0 및 음수: 큰 박스만 유지, 크래시 없음
    assert len(pose.filter_people_bboxes(dirty, img_height=1000, min_ratio=0.08, top_k=0)) == 0
    assert len(pose.filter_people_bboxes(dirty, img_height=1000, min_ratio=0.08, top_k=-2)) == 0
    # 비정상 shape / 빈 입력 방어
    for bad in ([], (), np.zeros((0, 0)), np.zeros((2, 2)), np.array([1, 2, 3, 4])):
        assert pose.filter_people_bboxes(bad, img_height=1000).shape == (0, 4)
    # min_ratio <= 0이면 유효 박스 원본 유지
    valid_two = np.array([[0, 0, 30, 40], [0, 0, 30, 50]], dtype=np.float32)
    assert len(pose.filter_people_bboxes(valid_two, img_height=1000, min_ratio=0.0)) == 2


def test_boxes_from_keypoints_handles_nan_and_point_count_boundary():
    # 유효 관절 17개(정상), NaN 포함(제외), 유효 4개(TRACK_MIN_POINTS=5 미만 → 제외), 유효 5개(포함)
    kps = np.array([
        [[10, 10]] * 17,
        [[float("nan"), 10]] + [[20, 20]] * 16,
        [[30, 30]] * 17,
        [[40, 40]] * 17,
    ], dtype=np.float32)
    scs = np.array([
        [0.9] * 17,
        [0.9] * 17,
        [0.9] * 4 + [0.1] * 13,  # 4개 → 제외
        [0.9] * 5 + [0.1] * 12,  # 5개 → 포함
    ], dtype=np.float32)
    boxes = pose.boxes_from_keypoints(kps, scs, width=100, height=100, pad=0.25, min_pad=12.0)
    # NaN 박스가 전체 화면 [0, 0, 100, 100]으로 변질되지 않고 정상 16점으로 안전 추출됨
    assert len(boxes) == 3
    assert boxes[0].tolist() == [0.0, 0.0, 22.0, 22.0]
    assert boxes[1].tolist() == [8.0, 8.0, 32.0, 32.0]
    assert boxes[2].tolist() == [28.0, 28.0, 52.0, 52.0]
    # 모든 유효 관절이 NaN이면 제외
    all_nan = np.full((1, 17, 2), float("nan"), dtype=np.float32)
    assert len(pose.boxes_from_keypoints(all_nan, np.ones((1, 17)), 100, 100)) == 0
    assert len(pose.boxes_from_keypoints(kps, scs, width=0, height=100)) == 0


def test_people_pose_extractor_strides_det_and_resets_on_cut_gap_and_empty(monkeypatch):
    g1 = _grass_img((40, 160, 40))   # 초록 잔디
    g2 = _grass_img((40, 100, 190))  # 흙(색 분포 급변 → 화면 전환!)
    nf = _non_field_img()            # 경기장 밖 화면 → 공백 리셋

    # 프레임 7장:
    # 0: g1 (det #1)
    # 1: g1 (스킵)
    # 2: g2 (화면 전환 cut → 즉시 det #2, stride_idx 리셋)
    # 3: nf (경기장 아님 → 리셋)
    # 4: g1 (공백 뒤 복귀 → 즉시 det #3, 사람 0명)
    # 5: g1 (직전 0명 → 즉시 det #4, stride_idx 리셋)
    # 6: g1 (stride_idx=1 → 스킵! 2프레임 연속 검출 없음을 검증)
    stream = [(0.0, g1), (0.1, g1), (0.2, g2), (0.3, nf), (0.4, g1), (0.5, g1), (0.6, g1)]
    monkeypatch.setattr(
        pose, "open_frames", lambda *_a, **_kw: Frames(10.0, (200, 100), iter(stream))
    )
    stub = _StubBody([
        [[10, 10, 40, 60]],  # det #1
        [[20, 10, 50, 60]],  # det #2 (cut)
        [],                  # det #3 (gap 뒤 0명)
        [[30, 10, 60, 60]],  # det #4 (0명 직후 강제 재검출)
    ])
    ext = pose.PeoplePoseExtractor(fps=10.0, det_every=2, min_box_ratio=0.08, body=stub)
    got = ext.extract(Path("fake.mp4"))
    assert len(got) == 6  # nf 1장 제외
    assert stub.det_calls == 4  # 프레임 1, 6 스킵 / 0, 2, 4, 5만 검출
    assert stub.pose_calls == 5  # 빈 프레임 4만 pose 스킵


def test_det_every_validation_and_one_stage_fallback(monkeypatch):
    with pytest.raises(ValueError, match="det_every"):
        pose.PeoplePoseExtractor(det_every=0, body=SimpleNamespace(one_stage=True))

    calls = 0

    class OneStageBody:
        one_stage = True

        def __call__(self, _img):
            nonlocal calls
            calls += 1
            return _fake_kps([[10, 10, 40, 60]])

    g1 = _grass_img()
    seq = [(0.0, g1), (0.1, g1)]
    monkeypatch.setattr(pose, "open_frames", lambda *_a, **_kw: Frames(10.0, (200, 100), iter(seq)))
    ext = pose.PeoplePoseExtractor(fps=10.0, det_every=2, body=OneStageBody())
    assert len(ext.extract(Path("fake.mp4"))) == 2
    assert calls == 2


def test_camera_motion_caps_fps_at_30(monkeypatch):
    seen_kwargs: dict = {}

    def fake_open(_v, _s, _e, **kw):
        seen_kwargs.update(kw)
        return Frames(30.0, (320, 180), iter([]))

    monkeypatch.setattr(pose, "video_size", lambda _v: (1920, 1080))
    monkeypatch.setattr(pose, "open_frames", fake_open)
    assert pose.camera_motion(Path("g.mp4")) == []
    assert seen_kwargs["target_fps"] == pose.CAM_MAX_FPS
    # 30fps 이하 원본은 step=1, 60fps는 step=2
    assert _step(24.0, pose.CAM_MAX_FPS) == 1
    assert _step(29.97, pose.CAM_MAX_FPS) == 1
    assert _step(30.0, pose.CAM_MAX_FPS) == 1
    assert _step(60.0, pose.CAM_MAX_FPS) == 2


def test_contact_check_cache_isolation_and_body_sharing(monkeypatch):
    scripts_dir = str(Path(__file__).resolve().parents[1] / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import contact_check

    contact_check.clear_extractors()
    try:
        # 기본 det_every(2)는 기존 캐시 파일명 유지, 비기본(1, 3)은 .deN으로 분리
        assert contact_check.caches(Path("g.mp4"))[0] == Path("g.people.json")
        assert contact_check.caches(Path("g.mp4"), det_every=1)[0] == Path("g.de1.people.json")
        assert contact_check.caches(Path("g.mp4"), det_every=3)[0] == Path("g.de3.people.json")

        created_bodies = []

        class FakeExtractor(pose.PeoplePoseExtractor):
            def __init__(self, fps=10.0, mode="balanced", det_every=2, body=None, **_kw):
                if body is None:
                    body = SimpleNamespace(tag=f"body-{len(created_bodies)}")
                    created_bodies.append(body)
                super().__init__(fps=fps, mode=mode, det_every=det_every, body=body)

        monkeypatch.setattr(contact_check, "PeoplePoseExtractor", FakeExtractor)
        e1 = contact_check._get_extractor(10.0, "balanced", det_every=2)
        e2 = contact_check._get_extractor(10.0, "balanced", det_every=2)
        e3 = contact_check._get_extractor(10.0, "balanced", det_every=1)
        assert e1 is e2
        assert e1 is not e3
        # 같은 mode면 det_every가 달라도 같은 body 세션을 재사용
        assert e1.body is e3.body
        assert len(created_bodies) == 1
        assert contact_check.shared_body("balanced") is e1.body
        assert contact_check.shared_body("lightweight") is None

        # SwingExtractor도 주입된 body를 그대로 공유
        sw = pitch_view.SwingExtractor(mode="balanced", body=contact_check.shared_body("balanced"))
        assert sw.body is e1.body
    finally:
        contact_check.clear_extractors()
