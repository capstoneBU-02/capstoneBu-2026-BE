from pathlib import Path

import pytest

from app.core.config import Settings
from app.domains.tab.pipeline.chords import (
    ChordSpan,
    ChordTimeline,
    estimate_audio_chords,
    is_standard_guitar_tuning,
    voicing_bonus,
)

SETTINGS = Settings(_env_file=None)


def test_chord_timeline_lookup_handles_empty_gaps_and_boundaries() -> None:
    empty = ChordTimeline(())
    assert empty.chord_at(0.5) is None

    c_span = ChordSpan(0.0, 1.5, 0, "", frozenset({0, 4, 7}), 0.8)
    g_span = ChordSpan(2.0, 4.0, 7, "", frozenset({7, 11, 2}), 0.85)
    timeline = ChordTimeline((c_span, g_span))

    assert timeline.chord_at(-0.1) is None
    assert timeline.chord_at(0.0) == c_span
    assert timeline.chord_at(1.49) == c_span
    assert timeline.chord_at(1.5) is None
    assert timeline.chord_at(1.8) is None
    assert timeline.chord_at(2.0) == g_span
    assert timeline.chord_at(4.0) == g_span
    assert timeline.chord_at(4.1) is None


def test_is_standard_guitar_tuning_variants() -> None:
    e_standard = {6: 40, 5: 45, 4: 50, 3: 55, 2: 59, 1: 64}
    capo_2 = {s: p + 2 for s, p in e_standard.items()}
    eb_standard = {s: p - 1 for s, p in e_standard.items()}
    drop_d = {6: 38, 5: 45, 4: 50, 3: 55, 2: 59, 1: 64}
    bass = {4: 28, 3: 33, 2: 38, 1: 43}

    assert is_standard_guitar_tuning(e_standard) is True
    assert is_standard_guitar_tuning(capo_2) is True
    assert is_standard_guitar_tuning(eb_standard) is True
    assert is_standard_guitar_tuning(drop_d) is False
    assert is_standard_guitar_tuning(bass) is False


@pytest.mark.parametrize(
    "positions",
    [
        [(5, 3), (4, 2), (3, 0), (2, 1), (1, 0)],  # Open C
        [(6, 3), (5, 2), (4, 0), (3, 0), (2, 0), (1, 3)],  # Open G
        [(4, 0), (3, 2), (2, 3), (1, 2)],  # Open D
        [(6, 0), (5, 2), (4, 2), (3, 0), (2, 0), (1, 0)],  # Open Em
        [(5, 0), (4, 2), (3, 2), (2, 1), (1, 0)],  # Open Am
        [(6, 0), (5, 2), (4, 2)],  # Open E5
        [(6, 1), (5, 3), (4, 3), (3, 2), (2, 1), (1, 1)],  # Movable F barre
        [(5, 2), (4, 4), (3, 4), (2, 3), (1, 2)],  # Movable Bm barre
        [(6, 3), (5, 5), (4, 5)],  # Movable G5 power chord
        [(3, 5), (2, 5), (1, 3)],  # Top-3 triad
        [(4, 4), (3, 2), (2, 3)],  # Mid-3 triad (4-3-2)
        [(5, 5), (4, 4), (3, 2)],  # 5-4-3 triad
        [(6, 5), (5, 4), (4, 2)],  # 6-5-4 triad
        [(3, 4), (2, 5), (1, 5)],  # Top-3 sus4 triad
        [(4, 4), (3, 2), (2, 4)],  # Mid-3 dim triad
        [(4, 4), (3, 3), (2, 3)],  # Mid-3 aug triad
        [(5, 3), (4, 2), (3, 3), (2, 3)],  # C9
        [(6, 3), (5, 5), (4, 7), (3, 4), (2, 3), (1, 3)],  # Gadd9 movable
        [(5, 3), (4, 5), (3, 7), (2, 4), (1, 3)],  # Cm(add9) movable
        [(6, 5), (5, 7), (4, 5), (3, 7), (2, 5), (1, 5)],  # A7sus4 barre
        [(5, 3), (4, 2), (3, 4), (2, 3)],  # Cmaj9 movable
        [(6, 5), (4, 5), (3, 6), (2, 7)],  # A13 shell
        [(5, 5), (4, 4), (3, 4), (2, 5)],  # D6 movable
        [(5, 3), (4, 4), (3, 3), (2, 4)],  # Cm7b5
        [(5, 4), (4, 5), (3, 3), (2, 5)],  # C#dim7
        [(6, 2), (4, 0), (3, 2), (2, 3), (1, 2)],  # D/F#
        [(5, 2), (4, 0), (3, 0), (2, 3), (1, 3)],  # G/B
        [(6, 3), (5, 3), (4, 2), (3, 0), (2, 1), (1, 0)],  # C/G
        [(6, 0), (5, 2), (4, 2), (3, 0), (2, 0), (1, 2)],  # Em(add9)
        [(5, 0), (4, 2), (3, 0), (2, 3), (1, 0)],  # A7sus4 open
    ],
)
def test_voicing_bonus_matches_standard_shapes(positions: list[tuple[int, int]]) -> None:
    assert voicing_bonus(positions, 1.8) == pytest.approx(1.8)


def test_voicing_bonus_matches_dyads_and_rejects_unnatural_or_duplicate() -> None:
    assert voicing_bonus([(5, 3), (3, 5)], 1.8) == pytest.approx(1.2)
    assert voicing_bonus([(6, 0), (5, 2)], 1.8) == pytest.approx(1.2)
    assert voicing_bonus([(6, 1), (3, 7), (1, 12)], 1.8) == 0.0
    assert voicing_bonus([(6, 3), (6, 5), (5, 5)], 1.8) == 0.0


def test_estimate_audio_chords_detects_chords_and_guards_silence_and_mono(tmp_path: Path) -> None:
    pytest.importorskip("librosa")
    np = pytest.importorskip("numpy")
    sf = pytest.importorskip("soundfile")

    sr = 22050

    def chord_audio(pitches: list[int], sec: float) -> object:
        t = np.arange(int(sr * sec), dtype=np.float32) / sr
        wave = np.zeros_like(t)
        for p in pitches:
            f0 = 440.0 * (2.0 ** ((p - 69) / 12.0))
            wave += 0.25 * np.sin(2 * np.pi * f0 * t)
        return wave

    # G major -> C major
    prog = np.concatenate(
        [
            chord_audio([43, 47, 50, 55, 59, 67], 1.5),
            chord_audio([48, 52, 55, 60, 64], 1.5),
        ]
    )
    prog_path = tmp_path / "prog.wav"
    sf.write(prog_path, prog, sr)
    timeline = estimate_audio_chords(str(prog_path), SETTINGS)
    detected = {(s.root, s.quality) for s in timeline.spans}
    assert (7, "") in detected
    assert (0, "") in detected

    # 순수 무음 -> 빈 타임라인
    silent_path = tmp_path / "silent.wav"
    sf.write(silent_path, np.zeros(sr, dtype=np.float32), sr)
    assert estimate_audio_chords(str(silent_path), SETTINGS) == ChordTimeline(())

    # 단선율(순수 사인파 1음) -> 다성 지지 가드로 코드 미검출
    mono_path = tmp_path / "mono.wav"
    sf.write(mono_path, chord_audio([64], 1.2), sr)
    assert estimate_audio_chords(str(mono_path), SETTINGS) == ChordTimeline(())

    # 7sus4 + m(add9) 확장 코드 추정 검증 (A7sus4 -> Em(add9))
    ext_prog = np.concatenate(
        [
            chord_audio([45, 52, 55, 57, 62], 1.5),  # A7sus4
            chord_audio([40, 47, 52, 54, 55, 59], 1.5),  # Em(add9)
        ]
    )
    ext_path = tmp_path / "ext_prog.wav"
    sf.write(ext_path, ext_prog, sr)
    ext_tl = estimate_audio_chords(str(ext_path), SETTINGS)
    ext_detected = {(s.root, s.quality) for s in ext_tl.spans}
    assert (9, "7sus4") in ext_detected
    assert (4, "madd9") in ext_detected
