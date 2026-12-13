from pathlib import Path

import pytest

from app.core.config import Settings
from app.domains.tab.pipeline import transcription
from app.domains.tab.pipeline.chords import ChordSpan, ChordTimeline
from app.domains.tab.pipeline.transcription import RawNote, model_path, postprocess
from app.domains.tab.schemas import PlayingCondition

SETTINGS = Settings(_env_file=None)
E_STANDARD = PlayingCondition()


def raw(
    pitch: int,
    start: float,
    end: float,
    confidence: float = 0.9,
    bend: tuple[float, ...] = (),
    onset_confidence: float = 1.0,
    energy_db: float | None = None,
    rel_energy_db: float | None = None,
) -> RawNote:
    return RawNote(
        start=start,
        end=end,
        pitch=pitch,
        velocity=0.5,
        confidence=confidence,
        bend=bend,
        onset_confidence=onset_confidence,
        energy_db=energy_db,
        rel_energy_db=rel_energy_db,
    )


def test_empty_input() -> None:
    assert postprocess([], E_STANDARD, SETTINGS) == []


def test_notes_below_lowest_open_string_are_removed() -> None:
    notes = postprocess([raw(39, 0.0, 0.5), raw(40, 0.0, 0.5)], E_STANDARD, SETTINGS)

    assert [note.pitch for note in notes] == [40]


def test_notes_far_above_max_fret_are_removed() -> None:
    notes = postprocess([raw(88, 0.0, 0.5), raw(89, 0.0, 0.5)], E_STANDARD, SETTINGS)

    assert [note.pitch for note in notes] == [88]


def test_capo_raises_lowest_pitch() -> None:
    notes = postprocess([raw(41, 0.0, 0.5)], PlayingCondition(capo=2), SETTINGS)

    assert notes == []


def test_short_gap_of_same_pitch_is_merged() -> None:
    notes = postprocess(
        [
            raw(64, 0.0, 0.5, 0.8, (0.0,), onset_confidence=0.8),
            raw(64, 0.52, 1.0, 0.4, (1.0,), onset_confidence=0.2),
        ],
        E_STANDARD,
        SETTINGS,
    )

    assert len(notes) == 1
    assert (notes[0].start, notes[0].end) == (0.0, 1.0)
    assert notes[0].bend == (0.0, 1.0)
    assert notes[0].confidence == pytest.approx((0.8 * 0.5 + 0.4 * 0.48) / 0.98)


def test_repicked_same_pitch_with_strong_onset_is_not_merged() -> None:
    notes = postprocess(
        [
            raw(62, 0.0, 0.14, 0.8, onset_confidence=0.8),
            raw(62, 0.15, 0.30, 0.8, onset_confidence=0.75),
        ],
        E_STANDARD,
        SETTINGS,
    )

    assert len(notes) == 2


def test_repicked_note_touching_previous_one_is_not_merged() -> None:
    """모델은 다시 친 음을 틈 없이 낸다 (앞 음의 끝 == 다음 음의 시작)."""
    notes = postprocess(
        [
            raw(62, 0.0, 0.25, 0.8, onset_confidence=0.8),
            raw(62, 0.25, 0.5, 0.8, onset_confidence=0.75),
            raw(62, 0.5, 0.75, 0.8, onset_confidence=0.75),
        ],
        E_STANDARD,
        SETTINGS,
    )

    assert [(note.start, note.end) for note in notes] == [(0.0, 0.25), (0.25, 0.5), (0.5, 0.75)]


def test_touching_notes_are_merged_when_split_is_off() -> None:
    """비교 판정이 쓰는 방식. 틈이 있는 재피킹은 그대로 나눈다."""
    notes = postprocess(
        [
            raw(62, 0.0, 0.25, 0.8, onset_confidence=0.8),
            raw(62, 0.25, 0.5, 0.8, onset_confidence=0.75),
            raw(62, 0.51, 0.75, 0.8, onset_confidence=0.75),
        ],
        E_STANDARD,
        SETTINGS,
        split_repicked=False,
    )

    assert [(note.start, note.end) for note in notes] == [(0.0, 0.5), (0.51, 0.75)]


def test_touching_note_with_weak_onset_is_merged() -> None:
    notes = postprocess(
        [
            raw(62, 0.0, 0.25, 0.8, onset_confidence=0.8),
            raw(62, 0.25, 0.5, 0.8, onset_confidence=0.2),
        ],
        E_STANDARD,
        SETTINGS,
    )

    assert [(note.start, note.end) for note in notes] == [(0.0, 0.5)]


def test_overlapping_same_pitch_is_merged() -> None:
    notes = postprocess(
        [
            raw(62, 0.0, 0.3, 0.8, onset_confidence=0.8),
            raw(62, 0.25, 0.5, 0.8, onset_confidence=0.75),
        ],
        E_STANDARD,
        SETTINGS,
    )

    assert [(note.start, note.end) for note in notes] == [(0.0, 0.5)]


def test_double_trigger_same_pitch_under_min_repick_ioi_is_merged() -> None:
    notes = postprocess(
        [
            raw(64, 0.0, 0.04, 0.8, onset_confidence=0.8),
            raw(64, 0.055, 0.40, 0.8, onset_confidence=0.85),
        ],
        E_STANDARD,
        SETTINGS,
    )

    assert len(notes) == 1
    assert (notes[0].start, notes[0].end) == (0.0, 0.40)


def test_pitch_specific_energy_gate_drops_weak_high_bleed_over_loud_sustain() -> None:
    notes = postprocess(
        [
            RawNote(
                0.0,
                0.9,
                48,
                0.7,
                0.8,
                onset_confidence=0.8,
                energy_db=-18.0,
                rel_energy_db=0.0,
                pitch_rel_energy_db=-1.0,
            ),
            RawNote(
                0.25,
                0.35,
                79,
                0.4,
                0.50,
                onset_confidence=0.75,
                energy_db=-23.0,
                rel_energy_db=-5.0,
                pitch_rel_energy_db=-17.5,
            ),
        ],
        E_STANDARD,
        SETTINGS,
    )

    assert [n.pitch for n in notes] == [48]


def test_out_of_key_weak_short_semitone_ghost_is_dropped() -> None:
    # C major key (C, D, E, F, G, A, B), no chord spans
    c_major_key = ChordTimeline(
        (), key_pitch_classes=frozenset({0, 2, 4, 5, 7, 9, 11}), key_confidence=0.82
    )
    notes = postprocess(
        [
            raw(60, 0.0, 0.5, 0.8, onset_confidence=0.8),
            raw(61, 0.2, 0.32, 0.35, onset_confidence=0.50),  # C# weak & short -> drop
            raw(61, 0.6, 1.0, 0.75, onset_confidence=0.85),  # C# strong passing note -> keep
        ],
        E_STANDARD,
        SETTINGS,
        chord_timeline=c_major_key,
    )

    assert [(round(n.start, 1), n.pitch) for n in notes] == [(0.0, 60), (0.6, 61)]


def test_longer_gap_keeps_notes_apart() -> None:
    notes = postprocess([raw(64, 0.0, 0.5), raw(64, 0.6, 1.0)], E_STANDARD, SETTINGS)

    assert len(notes) == 2


def test_different_pitches_are_not_merged() -> None:
    notes = postprocess([raw(64, 0.0, 0.5), raw(65, 0.51, 1.0)], E_STANDARD, SETTINGS)

    assert [note.pitch for note in notes] == [64, 65]


def test_more_than_six_sounding_notes_drops_lowest_confidence() -> None:
    confidences = [0.9, 0.8, 0.7, 0.6, 0.5, 0.95, 0.3]
    chord = [raw(50 + i, 0.0, 1.0, c) for i, c in enumerate(confidences)]

    notes = postprocess(chord, E_STANDARD, SETTINGS)

    assert len(notes) == 6
    assert 56 not in [note.pitch for note in notes]


def test_polyphony_limit_counts_notes_still_ringing() -> None:
    held = [raw(50 + i, 0.0, 2.0, 0.9) for i in range(6)]
    late = raw(60, 1.0, 1.5, 0.3)

    notes = postprocess([*held, late], E_STANDARD, SETTINGS)

    assert 60 not in [note.pitch for note in notes]


def test_notes_after_others_end_are_kept() -> None:
    held = [raw(50 + i, 0.0, 1.0, 0.9) for i in range(6)]

    notes = postprocess([*held, raw(60, 1.0, 1.5, 0.3)], E_STANDARD, SETTINGS)

    assert len(notes) == 7


def test_low_confidence_sustained_note_is_marked_not_removed() -> None:
    notes = postprocess([raw(64, 0.0, 0.5, 0.39), raw(65, 0.6, 1.0, 0.4)], E_STANDARD, SETTINGS)

    assert [note.low_confidence for note in notes] == [True, False]


def test_short_low_confidence_ghost_note_and_below_min_conf_are_dropped() -> None:
    notes = postprocess(
        [
            raw(64, 0.0, 0.09, 0.35),  # 90ms + low_confidence -> 제거
            raw(65, 0.2, 0.7, 0.20),  # 0.25 미만 극저신뢰 -> 제거
            raw(67, 0.8, 1.2, 0.35, onset_confidence=0.10),  # onset 없는 저신뢰 잔향 -> 제거
            raw(69, 1.3, 1.7, 0.35, onset_confidence=0.50),  # 충분한 길이 + onset -> 유지
        ],
        E_STANDARD,
        SETTINGS,
    )

    assert [note.pitch for note in notes] == [69]
    assert notes[0].low_confidence is True


def test_weak_harmonic_spike_is_suppressed_while_strong_octave_is_kept() -> None:
    notes = postprocess(
        [
            raw(55, 0.0, 0.8, 0.80, onset_confidence=0.8),
            raw(67, 0.01, 0.12, 0.45, onset_confidence=0.5),  # +12 배음 약한 짧은 스파이크 -> 제거
            raw(48, 1.0, 1.8, 0.80, onset_confidence=0.8),
            raw(60, 1.01, 1.8, 0.75, onset_confidence=0.8),  # 강한 옥타브 주법 -> 보존
        ],
        E_STANDARD,
        SETTINGS,
    )

    assert [(n.start, n.pitch) for n in notes] == [(0.0, 55), (1.0, 48), (1.01, 60)]


def test_constant_micro_bend_noise_is_cleared() -> None:
    notes = postprocess(
        [raw(64, 0.0, 0.5, 0.9, bend=(1 / 3, 1 / 3, 0.0, 1 / 3))], E_STANDARD, SETTINGS
    )

    assert notes[0].bend == ()


def test_output_is_sorted_by_start() -> None:
    notes = postprocess([raw(70, 1.0, 1.5), raw(60, 0.0, 0.5)], E_STANDARD, SETTINGS)

    assert [note.start for note in notes] == [0.0, 1.0]


def test_energy_gate_drops_silent_and_bleed_notes() -> None:
    notes = postprocess(
        [
            raw(64, 0.0, 0.5, 0.85, onset_confidence=0.8, energy_db=-46.0, rel_energy_db=-6.0),
            raw(65, 0.6, 1.1, 0.85, onset_confidence=0.8, energy_db=-36.0, rel_energy_db=-15.0),
            raw(67, 1.2, 1.7, 0.35, onset_confidence=0.8, energy_db=-30.0, rel_energy_db=-11.0),
            raw(69, 1.8, 2.3, 0.80, onset_confidence=0.35, energy_db=-30.0, rel_energy_db=-11.0),
            raw(71, 2.4, 2.9, 0.80, onset_confidence=0.80, energy_db=-30.0, rel_energy_db=-11.0),
            raw(72, 3.0, 3.5, 0.55, onset_confidence=0.60, energy_db=-24.0, rel_energy_db=-4.0),
        ],
        E_STANDARD,
        SETTINGS,
    )

    assert [note.pitch for note in notes] == [71, 72]


def test_out_of_chord_bleed_filter_respects_confidence_and_melody() -> None:
    # C major (C=0, E=4, G=7)
    high_conf_c = ChordSpan(0.0, 3.0, 0, "", frozenset({0, 4, 7}), 0.80)
    low_conf_c = ChordSpan(3.0, 5.0, 0, "", frozenset({0, 4, 7}), 0.50)
    timeline = ChordTimeline((high_conf_c, low_conf_c))

    notes = postprocess(
        [
            # C 코드 구성음 -> 유지
            raw(60, 0.1, 0.6, 0.32, onset_confidence=0.30, rel_energy_db=-10.0),
            # 코드 외 저신뢰 -> 제거
            raw(61, 0.8, 1.1, 0.35, onset_confidence=0.60, rel_energy_db=-5.0),
            # 코드 외 약한 onset -> 제거
            raw(66, 1.2, 1.5, 0.44, onset_confidence=0.40, rel_energy_db=-5.0),
            # 긴 멜로디/텐션 -> 유지
            raw(62, 1.6, 2.2, 0.44, onset_confidence=0.70, rel_energy_db=-3.0),
            # 코드 확신 < 0.60 -> 필터 생략
            raw(61, 3.2, 3.6, 0.35, onset_confidence=0.40, rel_energy_db=-5.0),
        ],
        E_STANDARD,
        SETTINGS,
        chord_timeline=timeline,
    )

    assert [(round(note.start, 1), note.pitch) for note in notes] == [
        (0.1, 60),
        (1.6, 62),
        (3.2, 61),
    ]


def test_fine_tuned_weights_are_read_from_model_cache() -> None:
    settings = Settings(
        _env_file=None, ai_transcription_weights="ft-20261201", ai_model_cache_dir="/models"
    )

    assert model_path(settings) == Path("/models/basic_pitch/ft-20261201.onnx")


def test_transcribe_finds_sine_tones(tmp_path: Path) -> None:
    """실제 모델로 사인파 음을 찾는다. AI 패키지가 없는 CI에서는 건너뛴다."""
    pytest.importorskip("basic_pitch")
    pytest.importorskip("onnxruntime")
    np = pytest.importorskip("numpy")
    soundfile = pytest.importorskip("soundfile")

    sample_rate = 22050
    pitches = [52, 57, 64]
    audio = np.zeros(int(sample_rate * 3.0), dtype=np.float32)
    for i, pitch in enumerate(pitches):
        t = np.arange(int(sample_rate * 0.8)) / sample_rate
        frequency = 440.0 * 2 ** ((pitch - 69) / 12)
        first = int(i * sample_rate)
        audio[first : first + len(t)] = 0.5 * np.sin(2 * np.pi * frequency * t) * np.exp(-2 * t)
    path = tmp_path / "tones.wav"
    soundfile.write(path, audio, sample_rate)

    notes = transcription.transcribe(str(path), E_STANDARD, SETTINGS)

    found = {note.pitch for note in notes}
    assert set(pitches) <= found
    assert all(0.0 <= note.confidence <= 1.0 for note in notes)
