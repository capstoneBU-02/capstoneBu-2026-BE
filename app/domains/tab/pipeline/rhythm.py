"""리듬 정량화. 박·마디 첫 박을 찾고, 음 인식 결과를 박 단위 격자에 맞춘다 (AI 설계서 8장).

박 추정은 드럼이 남아 있는 분리 전 구간 음원으로 한다. 기타 음원에는 박이 약하기 때문이다.
시간은 구간 시작 기준 초, 박 위치는 첫 마디 첫 박을 0으로 하는 박 단위다.
AI 라이브러리는 api·CI에 없으므로 함수 안에서 import한다.
"""

import logging
import math
import statistics
from bisect import bisect_right
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

from app.core.config import Settings
from app.domains.tab.schemas import Note, QuantizedNote

logger = logging.getLogger(__name__)

BEATS_PER_BAR = 4  # PoC 화면은 4/4로 표시한다
SIXTEENTH = 0.25
TRIPLET = 1 / 3  # 셋잇단 8분음표
TOLERANCE = 1e-9
STRUM_CLUSTER_SEC = 0.04  # 40ms 이내 다른 음높이의 미세 시차는 같은 스트럼/화음으로 묶는다
TRIPLET_MULTI_MARGIN = 0.02  # 2음 이상일 때 셋잇단이 16분보다 최소 이만큼 더 잘 맞아야 채택
TRIPLET_SINGLE_MAX_ERR = 0.04  # 1음일 때는 셋잇단 오차가 이 이하이고
TRIPLET_SINGLE_MARGIN = 0.04  # 16분보다 이만큼 이상 가깝지 않으면 16분 유지


class RhythmError(Exception):
    """박을 찾지 못했다 (RHYTHM_FAILED)."""


@dataclass(frozen=True)
class BeatGrid:
    """박과 마디 첫 박 시각(초, 구간 시작 기준)."""

    beats: tuple[float, ...]
    downbeats: tuple[float, ...] = ()


@dataclass(frozen=True)
class RhythmResult:
    notes: list[QuantizedNote]
    tempo_bpm: float
    beats_per_bar: int | None  # 마디 첫 박 간격으로 추정한 박자. 알 수 없으면 None
    non_4_4: bool


def quantize(notes: Sequence[Note], grid: BeatGrid) -> RhythmResult:
    """음의 시작·길이를 16분음표 또는 박 단위 셋잇단 격자에 맞춘다. 입력 순서를 유지한다.

    같은 박에 맞춰진 같은 음높이는 먼저 친 음 하나만 남긴다.
    """
    beats = list(grid.beats)
    if len(beats) < 2:
        raise RhythmError("박이 두 개 미만입니다")

    clustered_starts = _cluster_onsets(notes)
    origin = _origin(clustered_starts, grid, beats)
    raw_starts = [_position(start, beats) - origin for start in clustered_starts]
    snapped_starts, triplet_beats = _snap_by_beat(raw_starts)
    notes, starts = _merge_same_position(notes, snapped_starts)

    onsets_by_pitch: defaultdict[int, set[float]] = defaultdict(set)
    for note, start in zip(notes, starts, strict=True):
        onsets_by_pitch[note.pitch].add(start)
    sorted_by_pitch = {pitch: sorted(vals) for pitch, vals in onsets_by_pitch.items()}

    quantized = [
        QuantizedNote(
            **note.model_dump(),
            beat=start,
            duration=_duration(
                start,
                _position(note.end, beats) - origin,
                sorted_by_pitch[note.pitch],
                triplet_beats,
            ),
        )
        for note, start in zip(notes, starts, strict=True)
    ]

    beats_per_bar = _beats_per_bar(grid.downbeats, beats)
    return RhythmResult(
        notes=quantized,
        tempo_bpm=60.0 / statistics.median(b - a for a, b in zip(beats, beats[1:], strict=False)),
        beats_per_bar=beats_per_bar,
        non_4_4=beats_per_bar is not None and beats_per_bar != BEATS_PER_BAR,
    )


def _cluster_onsets(notes: Sequence[Note]) -> list[float]:
    """미세 시차(STRUM_CLUSTER_SEC 이내)로 시작하는 다른 음높이 화음을 같은 시작 시각으로 맞춘다."""
    if not notes:
        return []
    effective = [note.start for note in notes]
    order = sorted(range(len(notes)), key=lambda i: (notes[i].start, -notes[i].confidence))
    cluster: list[int] = []
    cluster_pitches: set[int] = set()
    anchor_start = 0.0

    def _flush() -> None:
        if len(cluster) > 1:
            best = max(cluster, key=lambda idx: (notes[idx].confidence, -notes[idx].start))
            rep = notes[best].start
            for idx in cluster:
                effective[idx] = rep

    for idx in order:
        note = notes[idx]
        if (
            cluster
            and note.start - anchor_start <= STRUM_CLUSTER_SEC
            and note.pitch not in cluster_pitches
        ):
            cluster.append(idx)
            cluster_pitches.add(note.pitch)
        else:
            _flush()
            cluster = [idx]
            cluster_pitches = {note.pitch}
            anchor_start = note.start
    _flush()
    return effective


def _position(time: float, beats: Sequence[float]) -> float:
    """시각을 박 번호(실수)로 바꾼다. 처음·마지막 박 밖은 가장 가까운 박 간격으로 늘린다."""
    i = bisect_right(beats, time) - 1
    if i < 0:
        return (time - beats[0]) / (beats[1] - beats[0])
    if i >= len(beats) - 1:
        return len(beats) - 1 + (time - beats[-1]) / (beats[-1] - beats[-2])
    return i + (time - beats[i]) / (beats[i + 1] - beats[i])


def _origin(starts: Sequence[float], grid: BeatGrid, beats: Sequence[float]) -> float:
    """박 0의 위치. 첫 마디 첫 박에 두고, 그보다 앞선 음이 있으면 한 마디씩 앞당긴다."""
    origin = float(round(_position(grid.downbeats[0], beats))) if grid.downbeats else 0.0
    earliest = min((_position(start, beats) for start in starts), default=origin)
    while _snap_sixteenth(earliest - origin) < 0:
        origin -= BEATS_PER_BAR
    return origin


def _snap_sixteenth(position: float) -> float:
    return round(position / SIXTEENTH) * SIXTEENTH


def _snap_triplet(position: float) -> float:
    return round(position / TRIPLET) * TRIPLET


def _beat_bucket(position: float) -> int:
    """박 경계 직전(예: 0.94 -> 1.0) 음을 다음 박으로 묶는다."""
    return math.floor(position + 0.125)


def _use_triplet_for_beat(rels: Sequence[float]) -> bool:
    """한 박 안의 음들이 셋잇단 격자에 더 잘 맞는지 판정한다."""
    if not rels:
        return False
    snapped_triplet = [_snap_triplet(r) for r in rels]
    has_subdivision = any(abs(s - round(s)) > 1e-6 for s in snapped_triplet)
    if not has_subdivision:
        return False

    err16 = sum(abs(r - _snap_sixteenth(r)) for r in rels)
    err3 = sum(abs(r - s) for r, s in zip(rels, snapped_triplet, strict=True))
    if len(rels) >= 2:
        return err3 + TRIPLET_MULTI_MARGIN < err16
    return err3 < TRIPLET_SINGLE_MAX_ERR and err3 + TRIPLET_SINGLE_MARGIN < err16


def _snap_by_beat(raw_starts: Sequence[float]) -> tuple[list[float], set[int]]:
    """박(1-beat) 단위로 16분 또는 셋잇단 격자를 고르고 일관되게 맞춘다."""
    buckets: defaultdict[int, list[int]] = defaultdict(list)
    for i, rel in enumerate(raw_starts):
        buckets[_beat_bucket(rel)].append(i)

    triplet_beats: set[int] = set()
    snapped = [0.0] * len(raw_starts)
    for bucket, indices in buckets.items():
        rels = [raw_starts[i] for i in indices]
        is_triplet = _use_triplet_for_beat(rels)
        if is_triplet:
            triplet_beats.add(bucket)
        for i in indices:
            pos = _snap_triplet(raw_starts[i]) if is_triplet else _snap_sixteenth(raw_starts[i])
            snapped[i] = max(pos, 0.0)
    return snapped, triplet_beats


def _merge_same_position(
    notes: Sequence[Note], starts: Sequence[float]
) -> tuple[list[Note], list[float]]:
    """격자보다 빠르게 다시 친 같은 음이 한 박 위치에 겹치면 먼저 친 음만 남긴다.

    겹친 채로 두면 같은 음이 화음처럼 서로 다른 줄에 놓인다. 끝은 겹친 음 중 가장 늦은 끝이다.
    """
    groups: defaultdict[tuple[float, int], list[int]] = defaultdict(list)
    for i, (note, start) in enumerate(zip(notes, starts, strict=True)):
        groups[(round(start, 6), note.pitch)].append(i)

    ends = {
        min(group, key=lambda i: notes[i].start): max(notes[i].end for i in group)
        for group in groups.values()
    }
    kept = sorted(ends)
    return [notes[i].model_copy(update={"end": ends[i]}) for i in kept], [starts[i] for i in kept]


def _duration(
    start: float,
    end: float,
    same_pitch_onsets: Sequence[float],
    triplet_beats: set[int],
) -> float:
    """같은 음높이의 다음 재발음까지만 자르고 다른 줄 지속음 길이는 보존한다."""
    later = [onset for onset in same_pitch_onsets if onset > start + TOLERANCE]
    end_bucket = _beat_bucket(end)
    snapped_end = _snap_triplet(end) if end_bucket in triplet_beats else _snap_sixteenth(end)
    stop = min(snapped_end, later[0]) if later else snapped_end
    start_bucket = _beat_bucket(start)
    unit = TRIPLET if start_bucket in triplet_beats else SIXTEENTH
    return max(stop - start, unit)


def _beats_per_bar(downbeats: Sequence[float], beats: Sequence[float]) -> int | None:
    if len(downbeats) < 2:
        return None
    positions = [_position(time, beats) for time in downbeats]
    gaps = [round(b - a) for a, b in zip(positions, positions[1:], strict=False)]
    return int(statistics.median(gaps))


def estimate_beats(
    audio_path: str, offset_ms: int, duration_ms: int, settings: Settings
) -> BeatGrid:
    """구간 음원에서 박을 찾는다. offset_ms는 앞쪽 여유(stems.input_pad_ms)다.

    앞뒤 여유까지 함께 넣어 경계 박 누락을 줄인 뒤, 구간 시작(0초) 기준으로 시프트한다.
    Beat This!를 쓸 수 없으면 librosa beat_track으로 대신하고, 마디 첫 박은 4박마다로 둔다.
    """
    import soundfile

    info = soundfile.info(audio_path)
    sample_rate = info.samplerate
    total_frames = int(info.frames)
    read_frames = min(total_frames, round((2 * offset_ms + duration_ms) * sample_rate / 1000))
    signal, _ = soundfile.read(
        audio_path,
        start=0,
        frames=read_frames if read_frames > 0 else None,
        dtype="float32",
        always_2d=True,
    )
    mono = signal.mean(axis=1)
    try:
        beats, downbeats = _load_beat_model(_checkpoint(settings))(mono, sample_rate)
    except Exception:
        logger.warning("Beat This! 박 추정 실패, librosa로 대신합니다", exc_info=True)
        beats, downbeats = _librosa_beats(mono, sample_rate)

    offset_sec = offset_ms / 1000.0
    end = duration_ms / 1000.0
    shifted_beats = tuple(
        float(t - offset_sec) for t in beats if -1e-6 <= t - offset_sec <= end + 1e-6
    )
    shifted_downbeats = tuple(
        float(t - offset_sec) for t in downbeats if -1e-6 <= t - offset_sec <= end + 1e-6
    )
    return BeatGrid(
        beats=tuple(max(t, 0.0) for t in shifted_beats),
        downbeats=tuple(max(t, 0.0) for t in shifted_downbeats),
    )


def _checkpoint(settings: Settings) -> str:
    """scripts/download_models.py가 받은 파일이 있으면 그것을, 없으면 이름으로 읽는다."""
    path = (
        Path(settings.ai_model_cache_dir) / "beat_this" / f"beat_this-{settings.ai_beat_model}.ckpt"
    )
    return str(path) if path.exists() else settings.ai_beat_model


@lru_cache(maxsize=2)
def _load_beat_model(checkpoint: str) -> Any:
    from beat_this.inference import Audio2Beats

    return Audio2Beats(checkpoint_path=checkpoint, device="cpu")


def _librosa_beats(signal: Any, sample_rate: int) -> tuple[list[float], list[float]]:
    import librosa

    _, beats = librosa.beat.beat_track(y=signal, sr=sample_rate, units="time")
    times = [float(t) for t in beats]
    return times, times[::BEATS_PER_BAR]
