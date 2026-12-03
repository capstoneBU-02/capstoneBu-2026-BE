import shutil
from collections.abc import Callable
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.domains.compare import keys, service, tasks
from app.domains.compare.models import (
    Comparison,
    ComparisonRegion,
    ComparisonStage,
    ComparisonStageResult,
)
from app.domains.compare.pipeline import contract, judge, performance_audio
from app.domains.processing.models import Stem
from tests.domains.compare.conftest import WS, FakeStorage
from tests.domains.conftest import EnqueueSpy

ALIGN = contract.AlignmentResult(path=[(0, 0), (4000, 4400)], slope=1.1, is_slow=True)
NOTES = contract.NotesResult(
    reference=[contract.Note(0, 500, 64, 0.9)], performance=[contract.Note(30, 520, 64, 0.8)]
)
REGION = contract.Region("timing_difference", 1000, 1500, 1100, 1650)


@pytest.fixture
def comparison(
    db: Session,
    ready: Stem,
    enqueue: EnqueueSpy,
    fake_storage: FakeStorage,
    converted: list[tuple[str, str]],
) -> Comparison:
    fake_storage.files[ready.storage_key or ""] = b"RIFFref"
    fake_storage.files["10/performances/500.wav"] = b"RIFFperf"
    return service.request_comparison(db, WS, 500, enqueue=enqueue).comparison


@pytest.fixture
def converted(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """연주 WAV 변환 대역 (ffmpeg 없이 복사). 호출된 (원본, 결과) 경로를 남긴다."""
    calls: list[tuple[str, str]] = []

    def fake(src: str, out: str, *, sample_rate: int, silence_dbfs: float) -> None:
        calls.append((src, out))
        shutil.copyfile(src, out)

    monkeypatch.setattr(performance_audio, "to_wav", fake)
    return calls


@pytest.fixture
def fake_judge(monkeypatch: pytest.MonkeyPatch) -> dict[str, object]:
    """판정 함수 대역. 값을 바꿔 다음 호출 결과를 정한다."""
    out: dict[str, object] = {
        "align": ALIGN,
        "notes": NOTES,
        "judge": contract.JudgeResult([REGION]),
    }
    monkeypatch.setattr(judge, "align", lambda r, p, s: out["align"])
    monkeypatch.setattr(judge, "transcribe_both", lambda r, p, s: out["notes"])
    monkeypatch.setattr(judge, "judge", lambda a, n, s: out["judge"])
    return out


def _run_all(c: Comparison, factory: Callable[[], Session]) -> list[bool]:
    return [tasks.run_stage(c.id, s, tasks._WORK[s], factory) for s in ComparisonStage]


def _stages(db: Session, cid: int) -> list[tuple[str, str]]:
    rows = db.scalars(
        select(ComparisonStageResult)
        .where(ComparisonStageResult.comparison_id == cid)
        .order_by(ComparisonStageResult.id)
    ).all()
    return [(r.stage, r.status) for r in rows]


def _reload(db: Session, c: Comparison) -> Comparison:
    db.expire_all()
    got = db.get(Comparison, c.id)
    assert got is not None
    return got


def test_full_pipeline_saves_regions_and_result(
    db: Session,
    comparison: Comparison,
    fake_judge: dict[str, object],
    fake_storage: FakeStorage,
    session_factory: Callable[[], Session],
) -> None:
    assert _run_all(comparison, session_factory) == [True, True, True]
    c = _reload(db, comparison)
    assert (c.status, c.result_key) == ("success", keys.result_key(c))
    assert keys.alignment_key(c) in fake_storage.files and keys.notes_key(c) in fake_storage.files
    regions = db.scalars(
        select(ComparisonRegion).where(ComparisonRegion.comparison_id == c.id)
    ).all()
    assert [(r.type, r.start_ms, r.performance_end_ms) for r in regions] == [
        ("timing_difference", 1000, 1650)
    ]

    res = service.get_result(db, WS, c.id)
    assert res.overall_tempo is not None and res.overall_tempo.slope == 1.1


def test_rerecord_at_align_ends_not_comparable(
    db: Session,
    comparison: Comparison,
    fake_judge: dict[str, object],
    session_factory: Callable[[], Session],
) -> None:
    fake_judge["align"] = contract.AlignmentResult([], 1.0, False, "RERECORD_TOO_SHORT")
    assert _run_all(comparison, session_factory) == [False, False, False]
    c = _reload(db, comparison)
    assert (c.status, c.not_comparable_reason) == ("not_comparable", "RERECORD_TOO_SHORT")
    assert _stages(db, c.id) == [
        ("align", "success"),
        ("transcription", "skipped"),
        ("compare", "skipped"),
    ]
    res = service.get_result(db, WS, c.id)
    assert (res.regions, res.overall_tempo) == ([], None)  # 정렬 전에 끝나 전체 빠르기 없음


def test_not_comparable_from_judge(
    db: Session,
    comparison: Comparison,
    fake_judge: dict[str, object],
    session_factory: Callable[[], Session],
) -> None:
    fake_judge["judge"] = contract.JudgeResult([], "LOW_MATCH_RATE")
    _run_all(comparison, session_factory)
    c = _reload(db, comparison)
    assert (c.status, c.not_comparable_reason) == ("not_comparable", "LOW_MATCH_RATE")


@pytest.mark.parametrize(
    ("exc", "code"),
    [
        (contract.InvalidAudioError("silent"), "PERFORMANCE_INVALID_AUDIO"),
        (NotImplementedError("judge 미구현"), "AI_WORKER_ERROR"),
    ],
)
def test_align_failure_codes(
    db: Session,
    comparison: Comparison,
    monkeypatch: pytest.MonkeyPatch,
    session_factory: Callable[[], Session],
    exc: Exception,
    code: str,
) -> None:
    def boom(*a: object) -> contract.AlignmentResult:
        raise exc

    monkeypatch.setattr(judge, "align", boom)
    assert not tasks.run_stage(
        comparison.id, ComparisonStage.ALIGN, tasks.align_work, session_factory
    )
    c = _reload(db, comparison)
    assert (c.status, c.error_code, c.current_stage) == ("failed", code, "align")


def test_missing_stem_file_is_stem_missing(
    db: Session,
    comparison: Comparison,
    fake_judge: dict[str, object],
    fake_storage: FakeStorage,
    ready: Stem,
    session_factory: Callable[[], Session],
) -> None:
    del fake_storage.files[ready.storage_key or ""]
    tasks.run_stage(comparison.id, ComparisonStage.ALIGN, tasks.align_work, session_factory)
    assert _reload(db, comparison).error_code == "STEM_MISSING"


def test_rerun_compare_does_not_duplicate_regions(db: Session, comparison: Comparison) -> None:
    tasks._save_regions(db, comparison, [REGION, REGION])
    tasks._save_regions(db, comparison, [REGION])
    db.commit()
    count = db.scalars(
        select(ComparisonRegion).where(ComparisonRegion.comparison_id == comparison.id)
    ).all()
    assert len(count) == 1


def test_enqueue_pipeline_starts_from_stage(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[list[str]] = []

    class FakeChain:
        def __init__(self, *steps: object) -> None:
            sent.append([s.task for s in steps])  # type: ignore[attr-defined]

        def apply_async(self) -> None:
            pass

    monkeypatch.setattr(tasks, "chain", FakeChain)
    tasks.enqueue_pipeline(7, ComparisonStage.TRANSCRIPTION)
    assert sent == [["compare.transcribe", "compare.compare"]]


def test_stage_success_returns_to_queued_until_next_stage(
    db: Session,
    comparison: Comparison,
    fake_judge: dict[str, object],
    session_factory: Callable[[], Session],
) -> None:
    """다음 단계를 큐에서 기다리는 시간이 실행 시간으로 세어지지 않게 queued로 돌려 둔다."""
    tasks.run_stage(comparison.id, ComparisonStage.ALIGN, tasks.align_work, session_factory)
    c = _reload(db, comparison)
    assert (c.status, c.current_stage) == ("queued", "align")
    assert not service.is_stale(c)


def test_db_error_inside_work_still_records_failure(
    db: Session,
    comparison: Comparison,
    monkeypatch: pytest.MonkeyPatch,
    session_factory: Callable[[], Session],
) -> None:
    """작업 중 SQL 오류로 트랜잭션이 깨져도 실패가 기록된다."""
    from sqlalchemy import text as sql

    def broken(db_: Session, c: Comparison, tmp: object) -> tasks.StageOutcome:
        db_.execute(sql("SELECT * FROM no_such_table"))
        raise AssertionError("도달하지 않음")

    assert not tasks.run_stage(comparison.id, ComparisonStage.ALIGN, broken, session_factory)
    c = _reload(db, comparison)
    assert (c.status, c.error_code) == ("failed", "AI_WORKER_ERROR")


def test_performance_is_converted_to_wav_before_judge(
    db: Session,
    comparison: Comparison,
    converted: list[tuple[str, str]],
    monkeypatch: pytest.MonkeyPatch,
    session_factory: Callable[[], Session],
) -> None:
    seen: list[str] = []

    def align(ref: str, perf: str, s: object) -> contract.AlignmentResult:
        seen.append(Path(perf).read_bytes().decode())
        assert perf == converted[-1][1] and perf.endswith(".wav")
        return ALIGN

    monkeypatch.setattr(judge, "align", align)
    assert tasks.run_stage(comparison.id, ComparisonStage.ALIGN, tasks.align_work, session_factory)
    assert seen == ["RIFFperf"]


def test_unreadable_performance_is_invalid_audio(
    db: Session,
    comparison: Comparison,
    fake_judge: dict[str, object],
    monkeypatch: pytest.MonkeyPatch,
    session_factory: Callable[[], Session],
) -> None:
    def fail(src: str, out: str, *, sample_rate: int, silence_dbfs: float) -> None:
        raise contract.InvalidAudioError("디코딩 실패")

    monkeypatch.setattr(performance_audio, "to_wav", fail)
    assert not tasks.run_stage(
        comparison.id, ComparisonStage.ALIGN, tasks.align_work, session_factory
    )
    c = _reload(db, comparison)
    assert (c.status, c.error_code) == ("failed", "PERFORMANCE_INVALID_AUDIO")
    assert not service.is_retryable(c)


def test_late_success_after_stale_does_not_block_retry(
    db: Session,
    comparison: Comparison,
    fake_judge: dict[str, object],
    session_factory: Callable[[], Session],
    enqueue: EnqueueSpy,
) -> None:
    """멈춘 작업으로 실패 처리된 뒤 늦게 끝난 단계가 다시 시도를 막지 않는다 (#89)."""
    stages = list(ComparisonStage)
    for s in stages[:-1]:
        assert tasks.run_stage(comparison.id, s, tasks._WORK[s], session_factory)

    def late(db_: Session, c: Comparison, tmp: object) -> tasks.StageOutcome:
        with session_factory() as other:
            row = other.get(Comparison, c.id)
            assert row is not None
            row.status, row.error_code = "failed", "AI_WORKER_TIMEOUT"
            other.commit()
        return tasks.StageOutcome(output_key="late")

    assert not tasks.run_stage(comparison.id, stages[-1], late, session_factory)
    assert _stages(db, comparison.id)[-1] == (stages[-1], "failed")

    service.retry_comparison(db, WS, comparison.id, enqueue=enqueue)
    last = stages[-1]
    assert tasks.run_stage(comparison.id, last, tasks._WORK[last], session_factory)
    assert _reload(db, comparison).status in ("success", "needs_review")
    assert _stages(db, comparison.id)[-1] == (last, "success")
