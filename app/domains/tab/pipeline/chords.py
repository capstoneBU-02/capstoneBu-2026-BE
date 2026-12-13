"""오디오 크로마 기반 코드 추정 및 표준 기타 코드 보이싱 라이브러리.

AI/오디오 라이브러리(numpy, soundfile, librosa)는 api·CI에 없으므로
estimate_audio_chords 내부에서만 지연 import한다.
"""

from __future__ import annotations

import itertools
import math
from bisect import bisect_right
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from app.core.config import Settings

TARGET_SAMPLE_RATE = 22050
FRAME_LENGTH = 2048
HOP_LENGTH = 2048
MIN_AUDIO_DURATION_SEC = 0.3
SMOOTH_WINDOW = 5
NO_CHORD_SCORE = 0.52
STAY_BONUS = 0.14
POLYPHONIC_CHROMA_RATIO = 0.25
SILENCE_MARGIN_DB = 18.0
STANDARD_GUITAR_INTERVALS = (0, 5, 10, 15, 19, 24)

# 15개 핵심 기타 코드 타입: (quality, intervals_with_weights, parsimony_bias)
_CHORD_SPECS: tuple[tuple[str, tuple[tuple[int, float], ...], float], ...] = (
    ("", ((0, 1.2), (4, 1.0), (7, 1.0)), 0.0),
    ("m", ((0, 1.2), (3, 1.0), (7, 1.0)), 0.0),
    ("5", ((0, 1.2), (7, 1.0)), -0.02),
    ("7", ((0, 1.2), (4, 1.0), (7, 1.0), (10, 0.8)), -0.03),
    ("maj7", ((0, 1.2), (4, 1.0), (7, 1.0), (11, 0.8)), -0.03),
    ("m7", ((0, 1.2), (3, 1.0), (7, 1.0), (10, 0.8)), -0.03),
    ("sus2", ((0, 1.2), (2, 1.0), (7, 1.0)), 0.0),
    ("sus4", ((0, 1.2), (5, 1.0), (7, 1.0)), 0.0),
    ("add9", ((0, 1.2), (2, 0.8), (4, 1.0), (7, 1.0)), -0.03),  # add2와 크로마 동일
    ("dim", ((0, 1.2), (3, 1.0), (6, 1.0)), 0.0),
    ("7sus4", ((0, 1.2), (5, 1.0), (7, 1.0), (10, 0.8)), -0.03),
    ("madd9", ((0, 1.2), (2, 0.8), (3, 1.0), (7, 1.0)), -0.03),
    ("6", ((0, 1.2), (4, 1.0), (7, 1.0), (9, 0.8)), -0.035),
    ("m7b5", ((0, 1.2), (3, 1.0), (6, 1.0), (10, 0.8)), -0.03),
    ("aug", ((0, 1.2), (4, 1.0), (8, 1.0)), -0.01),
)


@dataclass(frozen=True, slots=True)
class ChordSpan:
    """시간 구간별 추정 코드."""

    start: float
    end: float
    root: int  # 0=C .. 11=B, -1=N(No Chord)
    quality: str
    pitch_classes: frozenset[int]
    confidence: float


# Krumhansl-Schmuckler 장/단조 조성 프로파일 (C 기준, L2 정규화용)
_MAJOR_KEY_PROFILE: tuple[float, ...] = (
    6.35,
    2.23,
    3.48,
    2.33,
    4.38,
    4.09,
    2.52,
    5.19,
    2.39,
    3.66,
    2.29,
    2.88,
)
_MINOR_KEY_PROFILE: tuple[float, ...] = (
    6.33,
    2.68,
    3.52,
    5.38,
    2.60,
    3.53,
    2.54,
    4.75,
    3.98,
    2.69,
    3.34,
    3.17,
)
_MAJOR_SCALE_INTERVALS: tuple[int, ...] = (0, 2, 4, 5, 7, 9, 11)
_MINOR_SCALE_INTERVALS: tuple[int, ...] = (0, 2, 3, 5, 7, 8, 10)


@dataclass(frozen=True, slots=True)
class ChordTimeline:
    """시간 순으로 정렬된 코드 구간 목록과 곡 전체 추정 조성."""

    spans: tuple[ChordSpan, ...]
    key_pitch_classes: frozenset[int] = frozenset()
    key_confidence: float = 0.0

    def chord_at(self, time_sec: float) -> ChordSpan | None:
        """주어진 시각(초)에 해당하는 코드 구간을 돌려준다."""
        if not self.spans:
            return None
        starts = [span.start for span in self.spans]
        idx = bisect_right(starts, time_sec) - 1
        if idx < 0:
            return None
        span = self.spans[idx]
        if idx == len(self.spans) - 1:
            return span if span.start <= time_sec <= span.end else None
        return span if span.start <= time_sec < span.end else None


def is_standard_guitar_tuning(open_pitches: Mapping[int, int]) -> bool:
    """표준 6현 기타 상대 음정(카포/반음 내림 포함)인지 판별한다."""
    if len(open_pitches) != 6 or any(s not in open_pitches for s in (6, 5, 4, 3, 2, 1)):
        return False
    base = open_pitches[6]
    return tuple(open_pitches[s] - base for s in (6, 5, 4, 3, 2, 1)) == STANDARD_GUITAR_INTERVALS


# ---- 표준 기타 보이싱 라이브러리 (6현 -> 1현 표기) ----

_PositionSet = frozenset[tuple[int, int]]


def _shape(frets_6_to_1: tuple[int | None, ...]) -> _PositionSet:
    """(6현..1현) 프렛 튜플을 (string, fret) 집합으로 바꾼다."""
    return frozenset((6 - idx, fret) for idx, fret in enumerate(frets_6_to_1) if fret is not None)


def _normalize_movable(positions: _PositionSet) -> _PositionSet:
    min_fret = min(fret for _, fret in positions)
    return frozenset((string, fret - min_fret) for string, fret in positions)


def _all_subsets(shape: _PositionSet, min_size: int) -> list[_PositionSet]:
    ordered = sorted(shape)
    subsets: list[_PositionSet] = []
    for size in range(min_size, len(ordered) + 1):
        for combo in itertools.combinations(ordered, size):
            # 4음 이상 코드에서 3음만 뽑을 때는 인접 3줄(트라이어드/파워코드)만 허용한다
            if size == 3 and len(ordered) > 3 and combo[-1][0] - combo[0][0] != 2:
                continue
            subsets.append(frozenset(combo))
    return subsets


_OPEN_CHORD_TEMPLATES: tuple[tuple[int | None, ...], ...] = (
    # Major
    (None, 3, 2, 0, 1, 0),  # C
    (None, 0, 2, 2, 2, 0),  # A
    (3, 2, 0, 0, 0, 3),  # G (open 1)
    (3, 2, 0, 0, 3, 3),  # G (open 2)
    (0, 2, 2, 1, 0, 0),  # E
    (None, None, 0, 2, 3, 2),  # D
    # Minor
    (None, 0, 2, 2, 1, 0),  # Am
    (0, 2, 2, 0, 0, 0),  # Em
    (None, None, 0, 2, 3, 1),  # Dm
    # 7 / maj7 / m7
    (None, 3, 2, 3, 1, 0),  # C7
    (None, 3, 2, 0, 0, 0),  # Cmaj7
    (None, 0, 2, 0, 2, 0),  # A7
    (None, 0, 2, 1, 2, 0),  # Amaj7
    (None, 0, 2, 0, 1, 0),  # Am7
    (3, 2, 0, 0, 0, 1),  # G7
    (0, 2, 0, 1, 0, 0),  # E7
    (0, 2, 2, 0, 3, 0),  # Em7 (full)
    (0, 2, 0, 0, 0, 0),  # Em7 (easy)
    (None, None, 0, 2, 1, 2),  # D7
    (None, None, 0, 2, 2, 2),  # Dmaj7
    (None, None, 0, 2, 1, 1),  # Dm7
    (None, 2, 1, 2, 0, 2),  # B7
    (None, 2, 0, 2, 0, 2),  # Bm7 (open)
    (3, 2, 0, 0, 0, 2),  # Gmaj7
    (None, None, 3, 2, 1, 0),  # Fmaj7
    # Slash / inversions
    (2, None, 0, 2, 3, 2),  # D/F#
    (2, 0, 0, 2, 3, 2),  # D/F# (open A)
    (None, 2, 0, 0, 3, 3),  # G/B (doubled D)
    (None, 2, 0, 0, 0, 3),  # G/B
    (3, 3, 2, 0, 1, 0),  # C/G
    (0, 3, 2, 0, 1, 0),  # C/E
    (3, 0, 2, 2, 1, 0),  # Am/G
    (None, 3, 3, 2, 1, 0),  # Fmaj7/C
    (None, 4, 2, 2, 2, 0),  # A/C#
    (4, 2, 2, 1, 0, 0),  # E/G#
    # Sus / 7sus4 / add9(add2) / madd9 / 6 / 9 / maj9 / power
    (None, None, 0, 2, 3, 3),  # Dsus4
    (None, None, 0, 2, 3, 0),  # Dsus2
    (None, 0, 2, 2, 3, 0),  # Asus4
    (None, 0, 2, 2, 0, 0),  # Asus2
    (0, 2, 2, 2, 0, 0),  # Esus4
    (None, 0, 2, 0, 3, 0),  # A7sus4
    (None, None, 0, 2, 1, 3),  # D7sus4
    (0, 2, 0, 2, 0, 0),  # E7sus4
    (3, 3, 0, 0, 1, 1),  # G7sus4
    (None, 3, 2, 0, 3, 3),  # Cadd9 (G bass top)
    (None, 3, 2, 0, 3, 0),  # Cadd9 (open 1)
    (3, 0, 0, 2, 0, 3),  # Gadd9 (open A)
    (3, 2, 0, 2, 0, 3),  # Gadd9
    (0, 2, 2, 1, 0, 2),  # Eadd9
    (0, 2, 2, 0, 0, 2),  # Em(add9)
    (0, 2, 4, 0, 0, 0),  # Em(add9) alt
    (0, 2, 0, 0, 0, 2),  # Em9
    (None, 0, 2, 4, 1, 0),  # Am(add9)
    (None, 3, 2, 4, 3, 0),  # Cmaj9
    (None, 3, 2, 2, 1, 0),  # C6
    (None, 0, 2, 2, 2, 2),  # A6
    (3, 2, 0, 0, 0, 0),  # G6
    (None, None, 0, 2, 0, 2),  # D6
    (0, 2, 2, 1, 2, 0),  # E6
    (None, 0, 2, 2, 1, 2),  # Am6
    (0, 2, 2, 0, 2, 0),  # Em6
    (None, None, 0, 2, 0, 1),  # Dm6
    (0, 2, 0, 1, 0, 2),  # E9
    (None, 0, 2, 4, 2, 3),  # A9
    (2, 0, 0, 2, 1, 0),  # D9/F#
    (3, None, 0, 0, 3, 3),  # G5 (3-finger)
    (0, 2, 2, None, None, None),  # E5 (3-note)
    (None, 0, 2, 2, None, None),  # A5 (3-note)
    (None, None, 0, 2, 3, None),  # D5 (3-note)
)

_OPEN_DYAD_TEMPLATES: tuple[tuple[int | None, ...], ...] = (
    (0, 2, None, None, None, None),  # E5 (2-note)
    (None, 0, 2, None, None, None),  # A5 (2-note)
    (None, None, 0, 2, None, None),  # D5 (2-note)
)

_MOVABLE_CHORD_TEMPLATES: tuple[tuple[int | None, ...], ...] = (
    # E-shape barre
    (0, 2, 2, 1, 0, 0),
    (0, 2, 2, 0, 0, 0),
    (0, 2, 0, 1, 0, 0),
    (0, 2, 0, 0, 0, 0),
    (0, 2, 2, 2, 0, 0),
    (0, 2, 0, 2, 0, 0),  # E7sus4
    # A-shape barre
    (None, 0, 2, 2, 2, 0),
    (None, 0, 2, 2, 1, 0),
    (None, 0, 2, 0, 2, 0),
    (None, 0, 2, 1, 2, 0),
    (None, 0, 2, 0, 1, 0),
    (None, 0, 2, 2, 0, 0),
    (None, 0, 2, 2, 3, 0),
    (None, 0, 2, 0, 3, 0),  # A7sus4
    (None, 0, 0, 0, 0, 0),  # 9sus4
    # D-shape movable
    (None, None, 0, 2, 3, 2),
    (None, None, 0, 2, 3, 1),
    (None, None, 0, 2, 1, 2),
    (None, None, 0, 2, 2, 2),
    (None, None, 0, 2, 1, 1),
    (None, None, 0, 2, 3, 3),
    # C-shape partial
    (None, 3, 2, 0, 1, None),
    # Top-3 (3-2-1) triads: Maj, Min, Sus, Dim, Aug
    (None, None, None, 2, 2, 0),
    (None, None, None, 1, 0, 0),
    (None, None, None, 2, 3, 2),
    (None, None, None, 2, 1, 0),
    (None, None, None, 0, 0, 0),
    (None, None, None, 2, 3, 1),
    (None, None, None, 2, 3, 0),
    (None, None, None, 2, 0, 0),
    (None, None, None, 2, 3, 3),
    (None, None, None, 0, 1, 1),
    (None, None, None, 3, 2, 0),
    (None, None, None, 1, 0, 1),
    (None, None, None, 1, 3, 1),
    (None, None, None, 1, 1, 0),
    # Mid-3 (4-3-2) triads: Maj, Min, Sus, Dim, Aug
    (None, None, 2, 1, 0, None),
    (None, None, 2, 2, 2, None),
    (None, None, 0, 2, 3, None),
    (None, None, 2, 0, 1, None),
    (None, None, 2, 0, 0, None),
    (None, None, 2, 2, 1, None),
    (None, None, 1, 0, 1, None),
    (None, None, 2, 2, 0, None),
    (None, None, 3, 0, 1, None),
    (None, None, 2, 2, 3, None),
    (None, None, 3, 1, 0, None),
    (None, None, 2, 0, 2, None),
    (None, None, 1, 2, 1, None),
    (None, None, 2, 1, 1, None),
    # 5-4-3 triads: Maj, Min, Sus, Dim, Aug
    (None, 3, 2, 0, None, None),
    (None, 2, 0, 0, None, None),
    (None, 2, 2, 1, None, None),
    (None, 3, 1, 0, None, None),
    (None, 1, 0, 0, None, None),
    (None, 2, 2, 0, None, None),
    (None, 3, 3, 0, None, None),
    (None, 2, 2, 2, None, None),
    (None, 4, 2, 0, None, None),
    (None, 3, 2, 1, None, None),
    # 6-5-4 triads: Maj, Min, Sus, Aug
    (3, 2, 0, None, None, None),
    (2, 0, 0, None, None, None),
    (2, 2, 1, None, None, None),
    (3, 1, 0, None, None, None),
    (1, 0, 0, None, None, None),
    (2, 2, 0, None, None, None),
    (3, 3, 0, None, None, None),
    (2, 2, 2, None, None, None),
    (3, 2, 1, None, None, None),
    # Movable add9 / add2 / m(add9)
    (0, 2, 4, 1, 0, 0),
    (0, 2, 4, 0, 0, 0),
    (None, 0, 2, 4, 2, 0),
    (None, 0, 2, 4, 1, 0),
    (None, 3, 2, 0, 3, None),
    # Movable tensions: 9 / maj9 / m9 / 13 / m11
    (None, 1, 0, 1, 1, 1),
    (None, 1, 0, 2, 1, None),
    (None, 2, 0, 2, 2, None),
    (0, 2, 0, 0, 0, 2),
    (0, None, 1, 1, 0, 2),
    (0, None, 0, 1, 2, None),
    (0, 0, 0, 0, 0, None),
    (None, 0, 0, 0, 1, 0),
    # Movable 6 / m6 / 6-9 / m7b5 / dim7 / slash
    (1, None, 0, 2, 1, None),
    (1, None, 0, 1, 1, None),
    (None, 0, 2, 2, 2, 2),
    (None, 0, 2, 2, 1, 2),
    (None, 1, 0, 0, 1, 1),
    (None, 0, 1, 0, 1, None),
    (1, None, 1, 1, 0, None),
    (None, 1, 2, 0, 2, None),
    (1, None, 0, 1, 0, None),
    (None, None, 0, 1, 0, 1),
    (2, None, 0, 2, 3, 2),
    (None, 2, 0, 0, 0, None),
    (3, 3, 2, 0, 1, None),
    # Shell 7ths
    (0, None, 1, 1, None, None),
    (0, None, 0, 1, None, None),
    (0, None, 0, 0, None, None),
    (None, 0, 2, 1, None, None),
    (None, 0, 2, 0, None, None),
    # 3-note movable power chords
    (0, 2, 2, None, None, None),
    (None, 0, 2, 2, None, None),
    (None, None, 0, 2, 3, None),
)

_MOVABLE_DYAD_TEMPLATES: tuple[tuple[int | None, ...], ...] = (
    # 2-note movable power chords
    (0, 2, None, None, None, None),
    (None, 0, 2, None, None, None),
    (None, None, 0, 2, None, None),
    # 2-note octave shapes
    (0, None, 2, None, None, None),
    (None, 0, None, 2, None, None),
    (None, None, 0, None, 3, None),
    (None, None, None, 0, None, 3),
)

OPEN_CHORD_SUBSETS: frozenset[_PositionSet] = frozenset(
    subset
    for tmpl in _OPEN_CHORD_TEMPLATES
    for subset in _all_subsets(_shape(tmpl), 3)
    if any(fret > 0 for _, fret in subset)
)

OPEN_DYAD_SHAPES: frozenset[_PositionSet] = frozenset(_shape(tmpl) for tmpl in _OPEN_DYAD_TEMPLATES)

MOVABLE_CHORD_SUBSETS: frozenset[_PositionSet] = frozenset(
    _normalize_movable(subset)
    for tmpl in _MOVABLE_CHORD_TEMPLATES
    for subset in _all_subsets(_shape(tmpl), 3)
)

MOVABLE_DYAD_SHAPES: frozenset[_PositionSet] = frozenset(
    _normalize_movable(_shape(tmpl)) for tmpl in _MOVABLE_DYAD_TEMPLATES
)


def voicing_bonus(positions: Sequence[tuple[int, int]], bonus: float) -> float:
    """표준 기타 코드/파워코드/옥타브 운지 형태와 일치하면 보너스 점수를 돌려준다."""
    if bonus <= 0.0 or len(positions) < 2:
        return 0.0
    pos_set = frozenset(positions)
    if len(pos_set) != len(positions):
        return 0.0

    if len(pos_set) == 2:
        if pos_set in OPEN_DYAD_SHAPES:
            return bonus * (2.0 / 3.0)
        if (
            all(fret > 0 for _, fret in pos_set)
            and _normalize_movable(pos_set) in MOVABLE_DYAD_SHAPES
        ):
            return bonus * (2.0 / 3.0)
        return 0.0

    if pos_set in OPEN_CHORD_SUBSETS:
        return bonus
    if (
        all(fret > 0 for _, fret in pos_set)
        and _normalize_movable(pos_set) in MOVABLE_CHORD_SUBSETS
    ):
        return bonus
    return 0.0


# ---- 오디오 크로마 기반 코드 타임라인 추정 ----


def _build_chord_bank() -> tuple[
    list[tuple[int, str, frozenset[int]]], list[list[float]], list[float]
]:
    """180개 코드 템플릿(L2 정규화)과 메타데이터를 만든다."""
    meta: list[tuple[int, str, frozenset[int]]] = []
    vectors: list[list[float]] = []
    biases: list[float] = []
    for root in range(12):
        for quality, weighted_intervals, bias in _CHORD_SPECS:
            vec = [0.0] * 12
            pcs: set[int] = set()
            for interval, weight in weighted_intervals:
                pc = (root + interval) % 12
                vec[pc] = weight
                pcs.add(pc)
            norm = math.sqrt(sum(v * v for v in vec)) or 1.0
            vectors.append([v / norm for v in vec])
            meta.append((root, quality, frozenset(pcs)))
            biases.append(bias)
    return meta, vectors, biases


_CHORD_META, _CHORD_VECTORS, _CHORD_BIASES = _build_chord_bank()


def estimate_audio_chords(audio_path: str, settings: Settings) -> ChordTimeline:
    """기타 음원의 CQT 크로마에서 시간별 코드 진행을 추정한다."""
    import librosa
    import numpy as np
    import soundfile as sf

    signal, sr = sf.read(audio_path, dtype="float32", always_2d=True)
    if signal.size == 0:
        return ChordTimeline(())
    mono = signal.mean(axis=1)
    if sr != TARGET_SAMPLE_RATE:
        mono = librosa.resample(mono, orig_sr=sr, target_sr=TARGET_SAMPLE_RATE)
    if len(mono) < int(TARGET_SAMPLE_RATE * MIN_AUDIO_DURATION_SEC):
        return ChordTimeline(())
    if float(np.max(np.abs(mono))) <= 0.0:
        return ChordTimeline(())

    rms = librosa.feature.rms(
        y=mono, frame_length=FRAME_LENGTH, hop_length=HOP_LENGTH, center=True
    )[0]
    rms_db = 20.0 * np.log10(np.maximum(rms, 1e-12))
    active_dbs = rms_db[rms_db >= settings.ai_silence_dbfs]
    if active_dbs.size == 0:
        return ChordTimeline(())

    active_p90_db = float(np.percentile(active_dbs, 90))
    silence_cutoff = max(settings.ai_silence_dbfs, active_p90_db - SILENCE_MARGIN_DB)

    chroma = librosa.feature.chroma_cqt(
        y=mono,
        sr=TARGET_SAMPLE_RATE,
        hop_length=HOP_LENGTH,
        fmin=librosa.note_to_hz("C2"),
        n_octaves=5,
    )
    n_frames = min(int(chroma.shape[1]), len(rms_db))
    if n_frames == 0:
        return ChordTimeline(())
    chroma = chroma[:, :n_frames]
    silent_mask = rms_db[:n_frames] < silence_cutoff

    smoothed = _smooth_chroma(chroma, np)
    norms = np.linalg.norm(smoothed, axis=0, keepdims=True)
    chroma_norm = np.divide(smoothed, norms, out=np.zeros_like(smoothed), where=norms > 1e-8)

    templates = np.asarray(_CHORD_VECTORS, dtype=np.float32)
    biases = np.asarray(_CHORD_BIASES, dtype=np.float32)
    chord_scores = templates @ chroma_norm + biases[:, None]
    no_chord_row = np.full((1, n_frames), NO_CHORD_SCORE, dtype=np.float32)

    if np.any(silent_mask):
        chord_scores[:, silent_mask] = 0.0
        no_chord_row[0, silent_mask] = 1.0
    scores = np.vstack([chord_scores, no_chord_row])

    path = _viterbi_chords(scores, np)
    no_chord_idx = len(_CHORD_META)
    # 단선율 솔로·멜로디 구간을 코드로 오인하지 않도록 2음 이상 크로마 지지 여부를 확인한다
    for t in range(n_frames):
        idx = path[t]
        if idx == no_chord_idx:
            continue
        frame_chroma = smoothed[:, t]
        max_c = float(np.max(frame_chroma))
        if max_c <= 0.0:
            path[t] = no_chord_idx
            continue
        pcs = _CHORD_META[idx][2]
        supported = sum(
            1 for pc in pcs if float(frame_chroma[pc]) >= POLYPHONIC_CHROMA_RATIO * max_c
        )
        if supported < 2:
            path[t] = no_chord_idx

    key_pcs, key_conf = _estimate_key_from_chroma(chroma, silent_mask, np)
    timeline = _merge_chord_spans(path, scores, len(mono), no_chord_idx)
    if not timeline.spans:
        return ChordTimeline((), key_pitch_classes=key_pcs, key_confidence=key_conf)
    return ChordTimeline(timeline.spans, key_pitch_classes=key_pcs, key_confidence=key_conf)


def _estimate_key_from_chroma(
    chroma: Any, silent_mask: Any, np: Any
) -> tuple[frozenset[int], float]:
    """활성 프레임 평균 크로마에서 Krumhansl-Schmuckler 상관계수로 조성을 추정한다."""
    active_mask = ~silent_mask
    if int(np.sum(active_mask)) < 4:
        return frozenset(), 0.0
    mean_c = np.mean(chroma[:, active_mask], axis=1).astype(np.float64)
    max_c = float(np.max(mean_c))
    if max_c <= 1e-8 or int(np.sum(mean_c >= 0.25 * max_c)) < 3:
        return frozenset(), 0.0
    if float(np.std(mean_c)) <= 1e-8:
        return frozenset(), 0.0
    mean_c = (mean_c - np.mean(mean_c)) / np.std(mean_c)

    best_corr = -1.0
    best_pcs: frozenset[int] = frozenset()
    for base_profile, intervals in (
        (_MAJOR_KEY_PROFILE, _MAJOR_SCALE_INTERVALS),
        (_MINOR_KEY_PROFILE, _MINOR_SCALE_INTERVALS),
    ):
        prof = np.asarray(base_profile, dtype=np.float64)
        prof = (prof - np.mean(prof)) / np.std(prof)
        for root in range(12):
            rotated = np.roll(prof, root)
            corr = float(np.dot(mean_c, rotated) / 12.0)
            if corr > best_corr:
                best_corr = corr
                best_pcs = frozenset((root + iv) % 12 for iv in intervals)
    return best_pcs, max(best_corr, 0.0)


def _smooth_chroma(chroma: Any, np: Any) -> Any:
    pad = SMOOTH_WINDOW // 2
    padded = np.pad(chroma, ((0, 0), (pad, pad)), mode="edge")
    acc = np.zeros_like(chroma, dtype=np.float32)
    for offset in range(SMOOTH_WINDOW):
        acc += padded[:, offset : offset + chroma.shape[1]]
    return acc / float(SMOOTH_WINDOW)


def _viterbi_chords(scores: Any, np: Any) -> list[int]:
    n_states, n_frames = scores.shape
    backptr = np.zeros((n_frames, n_states), dtype=np.int32)
    dp = scores[:, 0].copy()
    for t in range(1, n_frames):
        best_prev_idx = int(np.argmax(dp))
        best_prev_val = float(dp[best_prev_idx])
        stay_vals = dp + STAY_BONUS
        use_stay = stay_vals >= best_prev_val
        prev_choice = np.where(use_stay, np.arange(n_states, dtype=np.int32), best_prev_idx)
        backptr[t] = prev_choice
        dp = scores[:, t] + np.where(use_stay, stay_vals, best_prev_val)

    path = [0] * n_frames
    cur = int(np.argmax(dp))
    for t in range(n_frames - 1, -1, -1):
        path[t] = cur
        cur = int(backptr[t, cur])
    return path


def _merge_chord_spans(
    path: Sequence[int], scores: Any, total_samples: int, no_chord_idx: int
) -> ChordTimeline:
    frame_sec = HOP_LENGTH / TARGET_SAMPLE_RATE
    total_sec = total_samples / TARGET_SAMPLE_RATE
    spans: list[ChordSpan] = []

    run_start = 0
    while run_start < len(path):
        idx = path[run_start]
        run_end = run_start + 1
        while run_end < len(path) and path[run_end] == idx:
            run_end += 1
        if idx != no_chord_idx:
            root, quality, pcs = _CHORD_META[idx]
            conf = float(scores[idx, run_start:run_end].mean())
            start_sec = run_start * frame_sec
            end_sec = min(run_end * frame_sec, total_sec)
            if end_sec > start_sec:
                spans.append(
                    ChordSpan(
                        start=start_sec,
                        end=end_sec,
                        root=root,
                        quality=quality,
                        pitch_classes=pcs,
                        confidence=min(max(conf, 0.0), 1.0),
                    )
                )
        run_start = run_end
    return ChordTimeline(tuple(spans))
