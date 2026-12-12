"""음 인식. Basic Pitch(ONNX)로 기타 음원의 음을 찾고 후처리한다 (AI 설계서 7장).

CMP의 transcribe_both도 이 함수를 쓴다. 시간은 구간 시작 기준 초 단위다.
AI 라이브러리는 api·CI에 없으므로 함수 안에서 import한다.
"""

import math
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path
from typing import Any

from app.core.config import Settings
from app.domains.tab.pipeline.chords import ChordTimeline, estimate_audio_chords
from app.domains.tab.pipeline.fingering import pitch_from_name
from app.domains.tab.schemas import Note, PlayingCondition

PUBLIC_WEIGHTS = "icassp2022-onnx"
LOWEST_MIDI_PITCH = 21  # Basic Pitch 출력의 첫 칸 (A0)
BEND_STEPS_PER_SEMITONE = 3  # Basic Pitch 벤딩 단위는 1/3 반음
HARMONIC_INTERVALS = frozenset({12, 19, 24})
HARMONIC_MAX_DURATION_SEC = 0.18
HARMONIC_MIN_ONSET_CONF = 0.35
BEND_NOISE_THRESHOLD = 0.5  # 반음 미만 일정 미세 편차는 벤딩에서 제외
ENERGY_FRAME_SEC = 0.05
ENERGY_HOP_SEC = 0.025
NOTE_ENERGY_MIN_WINDOW_SEC = 0.06
NOTE_ENERGY_MAX_WINDOW_SEC = 0.15
CHORD_MELODY_MIN_DUR_SEC = 0.45
CHORD_MELODY_MIN_CONF = 0.35
CHORD_MELODY_MIN_ONSET = 0.55
CHORD_WEAK_REL_DB = -8.0


@dataclass(frozen=True)
class RawNote:
    """모델이 찾은 음. 후처리 전이다."""

    start: float
    end: float
    pitch: int
    velocity: float
    confidence: float
    bend: tuple[float, ...] = ()
    onset_confidence: float = 1.0
    energy_db: float | None = None
    rel_energy_db: float | None = None


def transcribe(
    audio_path: str,
    condition: PlayingCondition,
    settings: Settings,
    *,
    split_repicked: bool = True,
) -> list[Note]:
    """기타 음원에서 음을 찾는다. 음이 없으면 빈 목록이고, 실패 판정은 호출한 쪽이 한다.

    split_repicked가 False면 틈 없이 다시 친 같은 음을 하나로 합친다.
    """
    raw_notes = _attach_audio_energy(_infer(audio_path, settings), audio_path, settings)
    chord_timeline = estimate_audio_chords(audio_path, settings)
    return postprocess(
        raw_notes,
        condition,
        settings,
        chord_timeline=chord_timeline,
        split_repicked=split_repicked,
    )


def postprocess(
    notes: Sequence[RawNote],
    condition: PlayingCondition,
    settings: Settings,
    chord_timeline: ChordTimeline | None = None,
    *,
    split_repicked: bool = True,
) -> list[Note]:
    """음역·에너지 게이트, 짧은 끊김 합치기, 배음·유령음·코드 외 블리드 제거, 동시 음 제한."""
    open_pitches = [pitch_from_name(name) + condition.capo for name in condition.tuning]
    lowest = min(open_pitches)
    highest = max(open_pitches) + settings.ai_tab_max_fret + 2
    in_range = [note for note in notes if lowest <= note.pitch <= highest]
    energized = _filter_by_energy(in_range, settings)
    merged = _merge_short_gaps(
        energized,
        settings.ai_note_merge_gap_ms / 1000,
        settings.ai_onset_threshold,
        split_repicked,
    )
    cleaned = _drop_ghost_notes(_suppress_harmonics(merged, settings), settings)
    chord_filtered = _filter_out_of_chord_bleed(cleaned, chord_timeline, settings)
    limited = _limit_polyphony(chord_filtered, condition.strings)
    return [
        Note(
            start=note.start,
            end=note.end,
            pitch=note.pitch,
            velocity=note.velocity,
            confidence=note.confidence,
            bend=_clean_bend(note.bend),
            low_confidence=note.confidence < settings.ai_low_confidence,
        )
        for note in limited
    ]


def _merge_short_gaps(
    notes: Sequence[RawNote], max_gap: float, onset_threshold: float, split_repicked: bool
) -> list[RawNote]:
    """같은 음높이가 max_gap초 이내로 끊겼다 이어지면 하나로 합친다.

    단, 앞 음이 끝난 뒤 뚜렷한 재피킹(onset)이 관측된 경우는 별도 음으로 유지한다.
    모델은 다시 친 음을 틈 없이(앞 음의 끝 == 다음 음의 시작) 내므로, split_repicked면
    맞닿은 경우도 별도 음으로 둔다.
    """
    merged: list[RawNote] = []
    for note in sorted(notes, key=lambda n: (n.pitch, n.start)):
        last = merged[-1] if merged else None
        if (
            last is not None
            and last.pitch == note.pitch
            and note.start - last.end <= max_gap
            and not (
                note.onset_confidence >= onset_threshold
                and (note.start > last.end or (split_repicked and note.start == last.end))
            )
        ):
            merged[-1] = _join(last, note)
        else:
            merged.append(note)
    return sorted(merged, key=lambda n: (n.start, n.pitch))


def _max_opt(first: float | None, second: float | None) -> float | None:
    if first is None:
        return second
    if second is None:
        return first
    return max(first, second)


def _join(first: RawNote, second: RawNote) -> RawNote:
    """신뢰도는 길이로 가중 평균한다."""
    first_length = max(first.end - first.start, 0.0)
    second_length = max(second.end - second.start, 0.0)
    total = first_length + second_length
    confidence = (
        (first.confidence * first_length + second.confidence * second_length) / total
        if total > 0
        else max(first.confidence, second.confidence)
    )
    return RawNote(
        start=first.start,
        end=max(first.end, second.end),
        pitch=first.pitch,
        velocity=max(first.velocity, second.velocity),
        confidence=confidence,
        bend=first.bend + second.bend,
        onset_confidence=max(first.onset_confidence, second.onset_confidence),
        energy_db=_max_opt(first.energy_db, second.energy_db),
        rel_energy_db=_max_opt(first.rel_energy_db, second.rel_energy_db),
    )


def _attach_audio_energy(
    notes: Sequence[RawNote], audio_path: str, settings: Settings
) -> list[RawNote]:
    """음표 시작 구간의 실제 오디오 RMS와 활성 연주 P90 대비 상대 dB를 기록한다."""
    import numpy as np
    import soundfile as sf

    if not notes:
        return []
    data, sr = sf.read(audio_path, dtype="float32", always_2d=True)
    if data.size == 0:
        return []
    mono = data.mean(axis=1)
    if mono.size == 0:
        return []

    frame_len = max(int(sr * ENERGY_FRAME_SEC), 1)
    hop = max(int(sr * ENERGY_HOP_SEC), 1)
    sq = np.square(mono, dtype=np.float64)
    if len(sq) < frame_len:
        frame_rms = np.array([math.sqrt(float(np.mean(sq)))], dtype=np.float64)
    else:
        csum = np.concatenate(([0.0], np.cumsum(sq)))
        starts = np.arange(0, len(sq) - frame_len + 1, hop)
        frame_rms = np.sqrt(np.maximum((csum[starts + frame_len] - csum[starts]) / frame_len, 0.0))
    frame_dbs = np.where(frame_rms > 1e-12, 20.0 * np.log10(np.maximum(frame_rms, 1e-12)), -120.0)
    active_dbs = frame_dbs[frame_dbs >= settings.ai_silence_dbfs]
    if active_dbs.size == 0:
        return []
    active_ref_db = float(np.percentile(active_dbs, 90))

    attached: list[RawNote] = []
    for note in notes:
        start_idx = max(0, min(int(note.start * sr), len(mono) - 1))
        win_end = max(
            note.start + NOTE_ENERGY_MIN_WINDOW_SEC,
            min(note.end, note.start + NOTE_ENERGY_MAX_WINDOW_SEC),
        )
        end_idx = max(start_idx + 1, min(int(win_end * sr), len(mono)))
        seg = mono[start_idx:end_idx]
        note_rms = float(np.sqrt(np.mean(np.square(seg, dtype=np.float64)))) if seg.size else 0.0
        note_db = 20.0 * math.log10(note_rms) if note_rms > 1e-12 else -120.0
        attached.append(replace(note, energy_db=note_db, rel_energy_db=note_db - active_ref_db))
    return attached


def _filter_by_energy(notes: Sequence[RawNote], settings: Settings) -> list[RawNote]:
    """소리 없는 무음·잔류 블리드 구간의 가짜 음표를 실제 오디오 에너지로 걸러낸다."""
    kept: list[RawNote] = []
    for note in notes:
        if note.energy_db is None or note.rel_energy_db is None:
            kept.append(note)
            continue
        if note.energy_db < settings.ai_note_energy_abs_floor_dbfs:
            continue
        if note.rel_energy_db < settings.ai_note_energy_min_rel_db:
            continue
        if note.rel_energy_db < settings.ai_note_energy_soft_rel_db and (
            note.confidence < settings.ai_low_confidence
            or note.onset_confidence < settings.ai_onset_threshold
        ):
            continue
        kept.append(note)
    return kept


def _filter_out_of_chord_bleed(
    notes: Sequence[RawNote], chord_timeline: ChordTimeline | None, settings: Settings
) -> list[RawNote]:
    """확신된 코드 구간 밖의 약한 블리드·유령음만 선별적으로 억제한다."""
    if chord_timeline is None or not chord_timeline.spans:
        return list(notes)
    kept: list[RawNote] = []
    for note in notes:
        span = chord_timeline.chord_at(note.start)
        if span is None or span.root < 0 or span.confidence < settings.ai_chord_min_confidence:
            kept.append(note)
            continue
        if (note.pitch % 12) in span.pitch_classes:
            kept.append(note)
            continue
        dur = note.end - note.start
        if (
            dur >= CHORD_MELODY_MIN_DUR_SEC
            and note.confidence >= CHORD_MELODY_MIN_CONF
            and note.onset_confidence >= CHORD_MELODY_MIN_ONSET
        ):
            kept.append(note)
            continue
        if note.confidence < settings.ai_low_confidence:
            continue
        if note.confidence < settings.ai_chord_filter_max_confidence and (
            note.onset_confidence < settings.ai_onset_threshold
            or (note.rel_energy_db is not None and note.rel_energy_db < CHORD_WEAK_REL_DB)
        ):
            continue
        kept.append(note)
    return kept


def _suppress_harmonics(notes: Sequence[RawNote], settings: Settings) -> list[RawNote]:
    """동시 시작하는 기음의 옥타브/12도 위 약한 배음 스파이크를 억제한다."""
    window = settings.ai_harmonic_window_ms / 1000
    ratio = settings.ai_harmonic_confidence_ratio
    ordered = sorted(notes, key=lambda n: (n.start, n.pitch))
    removed: set[int] = set()
    for i, high in enumerate(ordered):
        for j, low in enumerate(ordered):
            if i == j or j in removed:
                continue
            if abs(high.start - low.start) > window:
                continue
            if high.pitch - low.pitch not in HARMONIC_INTERVALS:
                continue
            if high.confidence >= low.confidence * ratio:
                continue
            dur = high.end - high.start
            if (
                high.confidence < settings.ai_low_confidence
                or dur < HARMONIC_MAX_DURATION_SEC
                or high.onset_confidence < HARMONIC_MIN_ONSET_CONF
            ):
                removed.add(i)
                break
    return [note for i, note in enumerate(ordered) if i not in removed]


def _drop_ghost_notes(notes: Sequence[RawNote], settings: Settings) -> list[RawNote]:
    """극저신뢰 유령음, 짧은 저신뢰 스파이크, onset 없는 저신뢰 잔향을 제거한다."""
    min_conf = settings.ai_min_note_confidence
    max_ghost_sec = settings.ai_ghost_note_max_ms / 1000
    low_conf = settings.ai_low_confidence
    min_onset = settings.ai_min_onset_confidence
    kept: list[RawNote] = []
    for note in notes:
        if note.confidence < min_conf:
            continue
        dur = note.end - note.start
        if note.confidence < low_conf and (
            dur < max_ghost_sec or note.onset_confidence < min_onset
        ):
            continue
        kept.append(note)
    return kept


def _clean_bend(bend: tuple[float, ...]) -> tuple[float, ...]:
    """미세 튜닝 편차(반음 미만)만 일정하게 깔린 노이즈성 벤딩을 정리한다."""
    if not bend:
        return ()
    if max(abs(step) for step in bend) < BEND_NOISE_THRESHOLD and (
        max(bend) - min(bend) < BEND_NOISE_THRESHOLD
    ):
        return ()
    return bend


def _limit_polyphony(notes: Sequence[RawNote], max_notes: int) -> list[RawNote]:
    """어느 순간에든 울리는 음이 max_notes개를 넘으면 신뢰도 낮은 음부터 뺀다."""
    removed: set[int] = set()
    for i, note in enumerate(notes):
        sounding = [
            j
            for j, other in enumerate(notes[: i + 1])
            if j not in removed and other.start <= note.start < other.end
        ]
        sounding.sort(key=lambda j: (notes[j].confidence, -notes[j].start))
        removed.update(sounding[: max(len(sounding) - max_notes, 0)])
    return [note for i, note in enumerate(notes) if i not in removed]


def model_path(settings: Settings) -> Path:
    """공개 가중치는 basic-pitch 패키지에 들어 있고, 미세조정 가중치는 모델 캐시에서 읽는다."""
    if settings.ai_transcription_weights == PUBLIC_WEIGHTS:
        import basic_pitch

        package = Path(basic_pitch.__file__).parent
        return package / "saved_models" / "icassp_2022" / "nmp.onnx"
    cache = Path(settings.ai_model_cache_dir)
    return cache / "basic_pitch" / f"{settings.ai_transcription_weights}.onnx"


def preload(settings: Settings) -> None:
    """워커 시작 시 모델을 한 번 읽어 둔다."""
    _load_model(str(model_path(settings)))


@lru_cache(maxsize=2)
def _load_model(path: str) -> Any:
    from basic_pitch.inference import Model

    return Model(path)


def _normalized_audio_path(audio_path: str, settings: Settings, tmp_dir: Path) -> str:
    """전사 직전 임시 WAV의 피크를 목표 dBFS로 맞춘다 (원본 저장 파일은 수정하지 않음)."""
    import numpy as np
    import soundfile as sf

    data, sr = sf.read(audio_path, dtype="float32", always_2d=True)
    if data.size == 0:
        return audio_path
    rms = float(np.sqrt(np.mean(np.square(data))))
    rms_db = 20.0 * math.log10(rms) if rms > 0 else -math.inf
    peak = float(np.max(np.abs(data)))
    if rms_db < settings.ai_input_norm_min_dbfs or peak <= 0.0:
        return audio_path

    target_peak = 10.0 ** (settings.ai_input_peak_dbfs / 20.0)
    max_gain = 10.0 ** (settings.ai_input_norm_max_gain_db / 20.0)
    gain = min(target_peak / peak, max_gain)
    if abs(gain - 1.0) <= 0.05:
        return audio_path

    out_path = tmp_dir / "normalized.wav"
    normalized = np.clip(data * gain, -1.0, 1.0)
    sf.write(str(out_path), normalized, sr, subtype="FLOAT")
    return str(out_path)


def _infer(audio_path: str, settings: Settings) -> list[RawNote]:
    from basic_pitch.inference import predict
    from basic_pitch.note_creation import model_frames_to_time

    # 상한 주파수가 MIDI bin 경계에 걸려 E6 등 최고음이 누락되지 않도록 1반음 여유를 둔다
    max_freq = settings.ai_max_frequency_hz * (2.0 ** (1.0 / 12.0))
    with tempfile.TemporaryDirectory(prefix="bp-norm-") as tmp_dir:
        infer_path = _normalized_audio_path(audio_path, settings, Path(tmp_dir))
        model_output, _, events = predict(
            infer_path,
            _load_model(str(model_path(settings))),
            onset_threshold=settings.ai_onset_threshold,
            frame_threshold=settings.ai_frame_threshold,
            minimum_note_length=settings.ai_min_note_length_ms,
            minimum_frequency=settings.ai_min_frequency_hz,
            maximum_frequency=max_freq,
        )
    frames = model_output["note"]
    onsets = model_output["onset"]
    times = model_frames_to_time(frames.shape[0])
    return [_to_raw_note(event, frames, onsets, times) for event in events]


def _to_raw_note(event: Any, frames: Any, onsets: Any, times: Any) -> RawNote:
    """음이 울리는 동안의 note 확률 평균과 시작 부근 onset 피크 확률을 함께 기록한다."""
    import numpy as np

    start, end, pitch, amplitude, bends = event
    pitch_idx = int(pitch) - LOWEST_MIDI_PITCH
    first = int(np.searchsorted(times, start, side="left"))
    last = max(int(np.searchsorted(times, end, side="right")), first + 1)
    confidence = float(np.mean(frames[first:last, pitch_idx]))
    onset_slice = onsets[max(0, first - 1) : min(onsets.shape[0], first + 2), pitch_idx]
    onset_confidence = float(np.max(onset_slice)) if onset_slice.size else confidence
    return RawNote(
        start=max(float(start), 0.0),
        end=max(float(end), float(start), 0.0),
        pitch=int(pitch),
        velocity=min(max(float(amplitude), 0.0), 1.0),
        confidence=min(max(confidence, 0.0), 1.0),
        bend=tuple(step / BEND_STEPS_PER_SEMITONE for step in (bends or [])),
        onset_confidence=min(max(onset_confidence, 0.0), 1.0),
    )
