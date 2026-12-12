from pathlib import Path

import pytest

from app.core.config import Settings
from app.domains.compare.pipeline import judge
from app.domains.compare.pipeline.contract import AlignmentResult, Note, NotesResult

SETTINGS = Settings(_env_file=None)


def note(start: int, pitch: int = 64, length: int = 200, confidence: float = 0.9) -> Note:
    return Note(start_ms=start, end_ms=start + length, pitch=pitch, confidence=confidence)


def straight(slope: float = 1.0, end_ms: int = 10_000) -> list[tuple[int, int]]:
    """기준과 연주가 일정한 빠르기로 대응하는 경로."""
    return [(t, round(t * slope)) for t in range(0, end_ms + 1, 23)]


def run(ref: list[Note], perf: list[Note], slope: float = 1.0) -> judge.JudgeResult:
    alignment = AlignmentResult(path=straight(slope), slope=slope, is_slow=slope >= 1.1)
    return judge.judge(alignment, NotesResult(reference=ref, performance=perf), SETTINGS)


def kinds(result: judge.JudgeResult) -> list[tuple[str, int, str | None]]:
    return [(r.type, r.start_ms, r.reason) for r in result.regions]


REF = [note(1000 + i * 500, 60 + i) for i in range(8)]
HOP_MS = 23.2


def chroma_with(pitch: int, at_ms: int, end_ms: int = 10_000) -> list[list[float]]:
    """at_ms 근처에서만 pitch 음이 들리는 연주 크로마."""
    frames = [[0.1] * 12 for _ in range(int(end_ms / HOP_MS))]
    for i in range(int((at_ms - 20) / HOP_MS), int((at_ms + 200) / HOP_MS)):
        frames[i][pitch % 12] = 1.0
    return frames


def run_with(notes: NotesResult) -> judge.JudgeResult:
    alignment = AlignmentResult(path=straight(), slope=1.0, is_slow=False)
    return judge.judge(alignment, notes, SETTINGS)


# ---- 인식 오차 보정 (같은 연주가 틀렸다고 나오지 않게) ----


def test_snap_moves_late_start_to_onset_before() -> None:
    notes = [note(2730, 71), note(3000, 69)]

    snapped = judge.snap_to_onsets(notes, [2485, 2995, 3500])

    assert [n.start_ms for n in snapped] == [2485, 2995]


def test_snap_keeps_start_without_nearby_onset() -> None:
    assert judge.snap_to_onsets([note(2000)], [1000, 2600])[0].start_ms == 2000


def test_missing_but_heard_in_audio_is_not_missing() -> None:
    """인식이 놓친 작은 음이라도 연주 소리에 그 음이 있으면 빠진 음이 아니다."""
    perf = [n for i, n in enumerate(REF) if i != 5]
    notes = NotesResult(
        REF,
        perf,
        performance_chroma=chroma_with(REF[5].pitch, REF[5].start_ms),
        chroma_hop_ms=HOP_MS,
    )

    assert run_with(notes).regions == []


def test_missing_and_not_heard_is_missing() -> None:
    perf = [n for i, n in enumerate(REF) if i != 5]
    notes = NotesResult(
        REF,
        perf,
        performance_chroma=chroma_with(REF[2].pitch, REF[2].start_ms),
        chroma_hop_ms=HOP_MS,
    )

    assert kinds(run_with(notes)) == [("missing_note", REF[5].start_ms, None)]


def test_other_note_picked_but_reference_heard_is_not_difference() -> None:
    """섞인 반주가 대신 인식돼도 기준 음이 소리에 있으면 음 차이가 아니다."""
    perf = list(REF)
    perf[4] = note(REF[4].start_ms, REF[4].pitch - 4, confidence=0.9)
    notes = NotesResult(
        REF,
        perf,
        performance_chroma=chroma_with(REF[4].pitch, REF[4].start_ms),
        chroma_hop_ms=HOP_MS,
    )

    assert run_with(notes).regions == []


def test_timing_uses_real_onset_before_late_recognized_start() -> None:
    """기준 음 인식 시작이 늦게 잡혀도, 실제 onset에 맞게 친 연주는 타이밍 차이가 아니다."""
    ref = list(REF)
    ref[3] = note(REF[3].start_ms + 230, REF[3].pitch)  # 인식이 230ms 늦게 잡음
    notes = NotesResult(ref, list(REF), reference_onsets=[REF[3].start_ms])

    assert run_with(notes).regions == []


def test_notes_json_round_trip_and_old_format() -> None:
    """새 필드는 저장·복원되고, 예전 저장 결과(필드 없음)도 읽힌다."""
    from app.domains.compare.pipeline import contract

    new = NotesResult(REF, REF, None, [[0.5] * 12], HOP_MS, [1000], [1010])
    assert contract.notes_from_json(contract.to_json(new)) == new
    old = b'{"reference": [], "performance": [], "rerecord_reason": null}'
    assert contract.notes_from_json(old) == NotesResult([], [])


def test_timing_still_caught_when_no_onset_explains_it() -> None:
    ref = list(REF)
    ref[3] = note(REF[3].start_ms + 130, REF[3].pitch)

    assert kinds(run_with(NotesResult(ref, list(REF)))) == [
        ("timing_difference", REF[3].start_ms + 130, None)
    ]


def test_timing_uses_real_onset_before_late_performance_start() -> None:
    """연주 음 인식 시작이 늦게 잡혀도, 실제 onset이 제때면 타이밍 차이가 아니다."""
    perf = list(REF)
    perf[3] = note(REF[3].start_ms + 130, REF[3].pitch)
    notes = NotesResult(REF, perf, performance_onsets=[REF[3].start_ms])

    assert run_with(notes).regions == []


def test_late_note_is_caught_when_both_sides_have_onsets() -> None:
    """양쪽에 onset이 모두 있어도 실제로 늦게 친 음은 타이밍 차이로 남는다."""
    perf = list(REF)
    perf[3] = note(REF[3].start_ms + 130, REF[3].pitch)
    notes = NotesResult(
        REF,
        perf,
        reference_onsets=[n.start_ms for n in REF],
        performance_onsets=[n.start_ms for n in perf],
    )

    assert kinds(run_with(notes)) == [("timing_difference", REF[3].start_ms, None)]


# ---- 전체 빠르기 직선 ----


def test_silent_tail_does_not_shift_timing_line() -> None:
    """소리가 끝난 뒤 무음 길이가 달라도 제때 친 음은 타이밍 차이가 아니다."""
    sound_end = 5100
    tail = [(sound_end + t, sound_end) for t in range(23, 2500, 23)]  # 연주가 먼저 끝난다
    alignment = AlignmentResult(path=straight(end_ms=sound_end) + tail, slope=1.0, is_slow=False)

    assert judge.judge(alignment, NotesResult(REF, list(REF)), SETTINGS).regions == []


def test_few_matched_notes_use_alignment_line() -> None:
    """짝지은 음이 적으면 늦은 음 하나가 직선을 끌고 가므로 정렬 경로의 직선을 쓴다."""
    ref = REF[:4]
    perf = [*ref[:3], note(ref[3].start_ms + 130, ref[3].pitch)]

    assert kinds(run(ref, perf)) == [("timing_difference", ref[3].start_ms, None)]


@pytest.mark.parametrize("gap", [250, 500, 1000])
@pytest.mark.parametrize("late", [0, 3, 7])
def test_fit_note_line_ignores_one_late_note(gap: int, late: int) -> None:
    """음이 최소 개수뿐이고 늦은 음이 맨 끝에 있어도 그 음만 직선에서 벗어난다."""
    refs = [1000 + i * gap for i in range(judge.LINE_MIN_STARTS)]
    pairs = [(t, round(t * 1.2) + 50 + (130 if i == late else 0)) for i, t in enumerate(refs)]

    line = judge.fit_note_line(pairs)

    assert line is not None
    off = [abs(y - (line[0] * x + line[1])) > SETTINGS.ai_compare_timing_ms for x, y in pairs]
    assert [i for i, v in enumerate(off) if v] == [late]


@pytest.mark.parametrize(
    "pairs",
    [
        [],
        [(t, t) for t in range(1000, 4500, 500)],  # 시각이 7개뿐
        [(t, t + d) for t in range(1000, 5000, 1000) for d in (0, 5, 10)],  # 화음 4개: 시각은 4개
        [(t, t) for t in range(1000, 1900, 100)],  # 모두 1초 안에 몰려 있다
    ],
)
def test_fit_note_line_needs_enough_spread_notes(pairs: list[tuple[int, int]]) -> None:
    assert judge.fit_note_line(pairs) is None


# ---- 입력 검사 ----


@pytest.mark.parametrize(
    ("perf_sec", "active", "reason"),
    [
        (4.9, 1.0, "RERECORD_TOO_SHORT"),
        (20.1, 1.0, "RERECORD_TOO_LONG"),
        (10.0, 0.1, "RERECORD_TOO_QUIET"),
        (10.0, 1.0, None),
        (5.0, 0.2, None),
    ],
)
def test_check_input(perf_sec: float, active: float, reason: str | None) -> None:
    assert judge.check_input(10.0, perf_sec, active, SETTINGS) == reason


def test_fit_line_finds_slope_and_offset() -> None:
    slope, intercept = judge.fit_line([(0, 200), (1000, 1400), (2000, 2600)])

    assert slope == pytest.approx(1.2)
    assert intercept == pytest.approx(200)


# ---- 판정 ----


def test_same_performance_has_no_regions() -> None:
    assert run(REF, list(REF)).regions == []


def test_slower_performance_is_not_timing_difference() -> None:
    perf = [note(round(n.start_ms * 1.2), n.pitch) for n in REF]

    assert run(REF, perf, slope=1.2).regions == []


def test_wrong_pitch_is_pitch_difference() -> None:
    perf = list(REF)
    perf[3] = note(REF[3].start_ms, REF[3].pitch + 2)

    assert kinds(run(REF, perf)) == [("pitch_difference", REF[3].start_ms, None)]


def test_missing_note() -> None:
    perf = [n for i, n in enumerate(REF) if i != 5]

    assert kinds(run(REF, perf)) == [("missing_note", REF[5].start_ms, None)]


def test_late_note_is_timing_difference() -> None:
    perf = list(REF)
    perf[2] = note(REF[2].start_ms + 130, REF[2].pitch)

    assert kinds(run(REF, perf)) == [("timing_difference", REF[2].start_ms, None)]


def test_small_timing_error_is_allowed() -> None:
    perf = list(REF)
    perf[2] = note(REF[2].start_ms + 60, REF[2].pitch)

    assert run(REF, perf).regions == []


def test_low_confidence_is_unavailable_not_difference() -> None:
    ref, perf = list(REF), list(REF)
    ref[4] = note(REF[4].start_ms, REF[4].pitch, confidence=0.3)
    perf[4] = note(REF[4].start_ms, REF[4].pitch + 1, confidence=0.2)

    assert kinds(run(ref, perf)) == [("unavailable", REF[4].start_ms, "LOW_CONFIDENCE")]


def test_one_low_side_timing_is_judged_by_average() -> None:
    """타이밍은 한쪽만 낮아도 평균이 기준 이상이면 보류하지 않고 판정한다."""
    perf = list(REF)
    perf[4] = note(REF[4].start_ms + 130, REF[4].pitch, confidence=0.2)  # 평균 0.55

    assert kinds(run(REF, perf)) == [("timing_difference", REF[4].start_ms, None)]


@pytest.mark.parametrize("perf_confidence", [0.2, 0.35])
def test_unsure_pitch_difference_is_unavailable(perf_confidence: float) -> None:
    """음 차이는 두 음 모두 신뢰도 0.4 이상일 때만. 아니면 판단 보류."""
    perf = list(REF)
    perf[4] = note(REF[4].start_ms, REF[4].pitch + 1, confidence=perf_confidence)

    assert kinds(run(REF, perf)) == [("unavailable", REF[4].start_ms, "LOW_CONFIDENCE")]


@pytest.mark.parametrize("shift", [12, -12, 24])
def test_octave_difference_is_same_note(shift: int) -> None:
    """분리 음원의 옥타브 오인식은 음 차이로 보지 않는다."""
    perf = list(REF)
    perf[4] = note(REF[4].start_ms, REF[4].pitch + shift, confidence=0.9)

    assert run(REF, perf).regions == []


def test_octave_check_keeps_timing_judgement() -> None:
    perf = list(REF)
    perf[4] = note(REF[4].start_ms + 130, REF[4].pitch + 12, confidence=0.9)

    assert kinds(run(REF, perf)) == [("timing_difference", REF[4].start_ms, None)]


def test_sure_semitone_difference_is_pitch_difference() -> None:
    perf = list(REF)
    perf[4] = note(REF[4].start_ms, REF[4].pitch + 1, confidence=0.8)

    assert kinds(run(REF, perf)) == [("pitch_difference", REF[4].start_ms, None)]


def test_unreliable_reference_is_not_comparable() -> None:
    """기준 음의 절반 이상이 low_confidence면 그 기준으로는 비교하지 않는다."""
    ref = [note(n.start_ms, n.pitch, confidence=0.35 if i % 2 else 0.9) for i, n in enumerate(REF)]

    result = run(ref, list(ref))

    assert (result.not_comparable_reason, result.regions) == ("REFERENCE_LOW_CONFIDENCE", [])


def test_few_unreliable_reference_notes_are_compared() -> None:
    ref = [note(n.start_ms, n.pitch, confidence=0.35 if i < 3 else 0.9) for i, n in enumerate(REF)]

    assert run(ref, list(ref)).not_comparable_reason is None


def test_difference_hides_overlapping_unavailable() -> None:
    """타이밍 차이 구간 안에 판단 보류가 끼면 차이만 남긴다."""
    dense = [note(1000 + i * 250, 60 + i) for i in range(8)]  # 2번과 4번 차이가 합쳐질 만큼 촘촘히
    ref, perf = list(dense), list(dense)
    perf[2] = note(dense[2].start_ms + 130, dense[2].pitch)
    perf[4] = note(dense[4].start_ms + 130, dense[4].pitch)
    ref[3] = note(dense[3].start_ms, dense[3].pitch, confidence=0.2)
    perf[3] = note(dense[3].start_ms, dense[3].pitch, confidence=0.2)

    result = run(ref, perf)

    assert kinds(result) == [("timing_difference", dense[2].start_ms, None)]
    assert result.regions[0].end_ms == dense[4].end_ms


def test_overlap_cuts_lower_priority_region() -> None:
    unavailable = judge.Region("unavailable", 1000, 2000, 1000, 3000, "LOW_CONFIDENCE")
    pitch = judge.Region("pitch_difference", 1400, 1600, 1800, 2200)

    result = judge.resolve_overlaps([unavailable, pitch])

    assert [
        (r.type, r.start_ms, r.end_ms, r.performance_start_ms, r.performance_end_ms) for r in result
    ] == [
        ("unavailable", 1000, 1400, 1000, 1800),
        ("pitch_difference", 1400, 1600, 1800, 2200),
        ("unavailable", 1600, 2000, 2200, 3000),
    ]


def test_cut_ends_take_neighbor_performance_times() -> None:
    """구역 안에서 빠르기가 바뀌면 직선 비율로 자른 끝이 맞닿은 구역 경계와 어긋난다."""
    timing = judge.Region("timing_difference", 1000, 2000, 1000, 3000)
    missing = judge.Region("missing_note", 1200, 1400, 1700, 1900)  # 앞쪽이 빠르고 뒤쪽이 느리다

    result = judge.resolve_overlaps([timing, missing])

    assert [(r.type, r.performance_start_ms, r.performance_end_ms) for r in result] == [
        ("timing_difference", 1000, 1700),
        ("missing_note", 1700, 1900),
        ("timing_difference", 1900, 3000),
    ]


def test_touching_regions_share_performance_time_when_tempo_varies() -> None:
    """합친 타이밍 구역이 음 차이 구역에 잘려도 맞닿은 경계의 연주 시간이 같다 (QA-23)."""

    def perf_ms(t: int) -> float:  # 1750~2100 ms는 빠르게, 2100~2450 ms는 느리게 가서 다시 만난다
        if 1750 <= t <= 2100:
            return 1750 + (t - 1750) * 1.2
        if 2100 < t <= 2450:
            return 2170 + (t - 2100) * 0.8
        return t

    path = [(t, round(perf_ms(t))) for t in range(0, 10_001, 23)]
    ref = [note(1000 + i * 250, 60 + i) for i in range(8)]
    perf = [note(round(perf_ms(n.start_ms)), n.pitch) for n in ref]
    # 3번과 5번이 늦어 한 타이밍 구역으로 합쳐지고, 사이의 4번 음 차이가 그 구역을 자른다
    perf[3] = note(perf[3].start_ms + 140, ref[3].pitch)
    perf[4] = note(perf[4].start_ms, ref[4].pitch + 5)
    perf[5] = note(perf[5].start_ms + 140, ref[5].pitch)
    alignment = AlignmentResult(path=path, slope=1.0, is_slow=False)

    regions = judge.judge(alignment, NotesResult(reference=ref, performance=perf), SETTINGS).regions

    assert [r.type for r in regions] == [
        "timing_difference",
        "pitch_difference",
        "timing_difference",
    ]
    for a, b in zip(regions, regions[1:], strict=False):
        assert a.end_ms == b.start_ms
        assert a.performance_end_ms == b.performance_start_ms


def test_regions_never_overlap() -> None:
    perf = [note(n.start_ms + (130 if i % 2 else 0), n.pitch + (i == 3)) for i, n in enumerate(REF)]
    ref = [note(n.start_ms, n.pitch, confidence=0.2 if i == 4 else 0.9) for i, n in enumerate(REF)]

    regions = run(ref, perf).regions

    assert all(a.end_ms <= b.start_ms for a, b in zip(regions, regions[1:], strict=False))


def test_missing_low_confidence_reference_is_unavailable() -> None:
    ref = list(REF)
    ref[4] = note(REF[4].start_ms, REF[4].pitch, confidence=0.2)
    perf = [n for i, n in enumerate(REF) if i != 4]

    assert kinds(run(ref, perf)) == [("unavailable", REF[4].start_ms, "LOW_CONFIDENCE")]


def test_unclear_alignment_is_unavailable() -> None:
    path = (
        [(t, t) for t in range(0, 2600, 23)]
        + [(2600, 2600)]
        + [(t, 6000 + t) for t in range(2623, 10000, 23)]
    )
    alignment = AlignmentResult(path=path, slope=1.0, is_slow=False)

    result = judge.judge(alignment, NotesResult(reference=REF, performance=list(REF)), SETTINGS)

    assert any(r.reason == "UNCLEAR_ALIGNMENT" for r in result.regions)


def test_neighboring_same_regions_are_merged() -> None:
    perf = [n for i, n in enumerate(REF) if i not in (3, 4)]

    result = run(REF, perf)

    assert kinds(result) == [("missing_note", REF[3].start_ms, None)]
    assert result.regions[0].end_ms == REF[4].end_ms


def test_regions_have_performance_times() -> None:
    perf = [note(round(n.start_ms * 1.2), n.pitch) for i, n in enumerate(REF) if i != 6]

    region = run(REF, perf, slope=1.2).regions[0]

    assert region.performance_start_ms == round(REF[6].start_ms * 1.2)


def test_low_match_rate_is_not_comparable() -> None:
    result = run(REF, [note(9000, 40)])

    assert (result.not_comparable_reason, result.regions) == ("LOW_MATCH_RATE", [])


@pytest.mark.parametrize("slope", [2.1, 0.45])
def test_tempo_out_of_range_is_not_comparable(slope: float) -> None:
    assert run(REF, list(REF), slope=slope).not_comparable_reason == "TEMPO_OUT_OF_RANGE"


@pytest.mark.parametrize("slope", [1.9, 0.55])
def test_half_or_double_speed_is_compared(slope: float) -> None:
    """절반 속도 연습(기울기 2배 이내)도 비교한다 (명세 0.5~2배)."""
    perf = [note(round(n.start_ms * slope), n.pitch) for n in REF]

    result = run(REF, perf, slope=slope)

    assert (result.not_comparable_reason, result.regions) == (None, [])


def test_empty_reference_or_path_is_not_comparable() -> None:
    empty = AlignmentResult(path=[], slope=1.0, is_slow=False)

    assert (
        judge.judge(empty, NotesResult(REF, REF), SETTINGS).not_comparable_reason
        == "LOW_MATCH_RATE"
    )
    assert run([], REF).not_comparable_reason == "LOW_MATCH_RATE"


# ---- 실제 라이브러리 (AI 패키지가 없는 CI에서는 건너뜀) ----


def _write(tmp: Path, name: str, pitches: list[int], gap: float, stretch: float = 1.0) -> str:
    np = pytest.importorskip("numpy")
    soundfile = pytest.importorskip("soundfile")
    sr = judge.SAMPLE_RATE
    length = gap * stretch
    audio = np.zeros(int(sr * (len(pitches) * length + 1.0)), dtype=np.float32)
    for i, pitch in enumerate(pitches):
        t = np.arange(int(sr * length * 0.9)) / sr
        tone = np.sin(2 * np.pi * 440 * 2 ** ((pitch - 69) / 12) * t) * np.exp(-3 * t)
        first = int((0.5 + i * length) * sr)
        audio[first : first + len(tone)] += 0.5 * tone
    path = tmp / name
    soundfile.write(path, audio, sr)
    return str(path)


def test_align_measures_overall_tempo(tmp_path: Path) -> None:
    pytest.importorskip("librosa")
    pitches = [60, 64, 67, 72, 67, 64, 60, 62, 65, 69, 65, 62]
    ref = _write(tmp_path, "ref.wav", pitches, 0.4)
    slow = _write(tmp_path, "slow.wav", pitches, 0.4, stretch=1.25)

    same = judge.align(ref, ref, SETTINGS)
    result = judge.align(ref, slow, SETTINGS)

    assert same.slope == pytest.approx(1.0, abs=0.05)
    assert not same.is_slow
    assert result.slope == pytest.approx(1.25, abs=0.1)
    assert result.is_slow
    assert result.rerecord_reason is None


def test_align_handles_exact_silence(tmp_path: Path) -> None:
    """앞뒤가 완전한 무음(0)이어도 거리 계산이 NaN으로 실패하지 않는다."""
    pytest.importorskip("librosa")
    import numpy as np
    import soundfile

    pitches = [60, 64, 67, 72, 67, 64, 60, 62]
    ref = _write(tmp_path, "ref.wav", pitches, 0.4)
    signal, sr = soundfile.read(ref)
    silence = np.zeros(sr)
    padded = tmp_path / "padded.wav"
    soundfile.write(padded, np.concatenate([silence, signal, silence]), sr)

    result = judge.align(str(padded), ref, SETTINGS)

    assert result.rerecord_reason is None
    assert result.path


def test_align_asks_rerecord_for_short_performance(tmp_path: Path) -> None:
    pytest.importorskip("librosa")
    ref = _write(tmp_path, "ref.wav", [60, 64, 67, 72] * 3, 0.4)
    short = _write(tmp_path, "short.wav", [60, 64], 0.4)

    result = judge.align(ref, short, SETTINGS)

    assert (result.rerecord_reason, result.path) == ("RERECORD_TOO_SHORT", [])


def test_transcribe_both_keeps_performance_onsets_and_drops_quiet_chroma(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """연주 쪽 onset을 결과에 남기고, 거의 무음인 프레임은 어떤 음도 들린다고 하지 않는다."""
    pytest.importorskip("librosa")
    import numpy as np
    import soundfile

    from app.domains.tab.pipeline import transcription

    monkeypatch.setattr(transcription, "transcribe", lambda *_, **__: [])
    path = _write(tmp_path, "perf.wav", [60, 64, 67, 72], 0.5)
    signal, sr = soundfile.read(path)
    hiss = np.random.default_rng(0).normal(0, 0.0005, sr * 2)  # 약 -66 dBFS
    soundfile.write(path, np.concatenate([signal, hiss]), sr)

    result = judge.transcribe_both(path, path, SETTINGS)

    assert result.performance_onsets
    assert result.performance_onsets == result.reference_onsets
    heard = judge.Heard(result.performance_chroma, result.chroma_hop_ms)
    assert heard(60, 500)  # 첫 음
    quiet_ms = len(signal) / sr * 1000 + 1000
    assert not any(heard(pitch, quiet_ms) for pitch in range(12))


def test_transcribe_both_merges_touching_repicked_notes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """타브는 다시 친 음을 나누지만, 비교는 한쪽에서만 인식될 수 있어 합쳐서 본다."""
    pytest.importorskip("librosa")
    from app.domains.tab.pipeline import transcription
    from app.domains.tab.schemas import PlayingCondition

    repicked = [
        transcription.RawNote(start=s, end=s + 0.5, pitch=60, velocity=0.8, confidence=0.8)
        for s in (0.5, 1.0)  # _write는 0.5초 무음 뒤에 첫 음을 둔다
    ]
    monkeypatch.setattr(transcription, "_infer", lambda *_: repicked)
    path = _write(tmp_path, "perf.wav", [60, 60], 0.5)

    tab_notes = transcription.transcribe(path, PlayingCondition(), SETTINGS)
    result = judge.transcribe_both(path, path, SETTINGS)

    assert len(tab_notes) == 2
    assert [n.pitch for n in result.reference] == [60]
    assert [n.pitch for n in result.performance] == [60]
