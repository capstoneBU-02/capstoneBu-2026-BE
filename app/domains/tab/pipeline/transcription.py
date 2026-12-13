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
LOCAL_ENERGY_WINDOW_SEC = 3.0
LOCAL_ENERGY_MAX_DROP_DB = 12.0
CQT_SR = 22050
CQT_HOP = 512
CQT_MIN_MIDI = 36  # C2
CQT_N_BINS = 60  # C2..B6 (MIDI 36..95)
NOTE_ENERGY_MIN_WINDOW_SEC = 0.06
NOTE_ENERGY_MAX_WINDOW_SEC = 0.15
CHORD_MELODY_MIN_DUR_SEC = 0.45
CHORD_MELODY_MIN_CONF = 0.35
CHORD_MELODY_MIN_ONSET = 0.55
CHORD_WEAK_REL_DB = -8.0
KEY_MIN_CONFIDENCE = 0.65
KEY_GHOST_MAX_DUR_SEC = 0.20
KEY_GHOST_MAX_ONSET = 0.65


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
    pitch_rel_energy_db: float | None = None


def transcribe(
    audio_path: str,
    condition: PlayingCondition,
    settings: Settings,
    *,
    split_repicked: bool = True,
    chord_audio_path: str | None = None,
) -> list[Note]:
    """기타 음원에서 음을 찾는다. 음이 없으면 빈 목록이고, 실패 판정은 호출한 쪽이 한다.

    split_repicked가 False면 틈 없이 다시 친 같은 음을 하나로 합친다.
    """
    open_pitches = [pitch_from_name(name) + condition.capo for name in condition.tuning]
    lowest_hz = 440.0 * (2.0 ** ((min(open_pitches) - 69) / 12.0))
    raw_notes = _attach_audio_energy(
        _infer(audio_path, settings, lowest_hz=lowest_hz), audio_path, settings
    )
    chord_timeline = estimate_audio_chords(chord_audio_path or audio_path, settings)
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
    """음역·에너지 게이트, 짧은 끊김 합치기, 배음·유령음·코드/조성 외 블리드 제거, 동시 음 제한."""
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
        settings.ai_note_min_repick_ioi_ms / 1000,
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
    notes: Sequence[RawNote],
    max_gap: float,
    onset_threshold: float,
    split_repicked: bool = True,
    min_repick_ioi: float = 0.07,
) -> list[RawNote]:
    """같은 음높이가 max_gap초 이내로 끊겼다 이어지면 하나로 합친다.

    앞 음이 끝난 뒤 물리적으로 가능한 간격(min_repick_ioi) 이상에서 뚜렷한 재피킹(onset)이
    관측된 경우만 별도 음으로 유지한다. split_repicked면 맞닿은(==) 재피킹도 별도 음으로 둔다.
    """
    merged: list[RawNote] = []
    for note in sorted(notes, key=lambda n: (n.pitch, n.start)):
        last = merged[-1] if merged else None
        is_genuine_repick = (
            last is not None
            and note.onset_confidence >= onset_threshold
            and note.start - last.start >= min_repick_ioi
            and (note.start > last.end or (split_repicked and note.start == last.end))
        )
        if (
            last is not None
            and last.pitch == note.pitch
            and note.start - last.end <= max_gap
            and not is_genuine_repick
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
        pitch_rel_energy_db=_max_opt(first.pitch_rel_energy_db, second.pitch_rel_energy_db),
    )


def _attach_audio_energy(
    notes: Sequence[RawNote], audio_path: str, settings: Settings
) -> list[RawNote]:
    """음표 시작 구간의 로컬 RMS 상대 dB와 해당 pitch CQT 대역 상대 dB를 기록한다."""
    import librosa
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
        frame_times: Any = np.array([0.0], dtype=np.float64)
    else:
        csum = np.concatenate(([0.0], np.cumsum(sq)))
        starts = np.arange(0, len(sq) - frame_len + 1, hop)
        frame_rms = np.sqrt(np.maximum((csum[starts + frame_len] - csum[starts]) / frame_len, 0.0))
        frame_times = (starts + frame_len * 0.5) / float(sr)
    frame_dbs = np.where(frame_rms > 1e-12, 20.0 * np.log10(np.maximum(frame_rms, 1e-12)), -120.0)
    active_mask = frame_dbs >= settings.ai_silence_dbfs
    active_dbs = frame_dbs[active_mask]
    if active_dbs.size == 0:
        return []
    global_ref_db = float(np.percentile(active_dbs, 90))
    active_times = frame_times[active_mask]

    # 해당 pitch 대역의 스펙트럼 에너지를 계산해 저음 지속음 위의 고역 블리드를 분리한다
    cqt_db: Any = None
    cqt_frame_times: Any = None
    cqt_active_peaks: Any = None
    cqt_active_times: Any = None
    cqt_global_ref_db: float | None = None
    mono_cqt = librosa.resample(mono, orig_sr=sr, target_sr=CQT_SR) if sr != CQT_SR else mono
    if len(mono_cqt) >= CQT_HOP * 2:
        # 반음당 3빈(33센트 해상도)으로 CQT를 계산해 미세 튜닝 편차에도 대역 에너지 손실을 막는다
        cqt_mag = np.abs(
            librosa.cqt(
                y=mono_cqt,
                sr=CQT_SR,
                hop_length=CQT_HOP,
                fmin=float(librosa.midi_to_hz(CQT_MIN_MIDI)) * (2.0 ** (-1.0 / 36.0)),
                n_bins=CQT_N_BINS * 3,
                bins_per_octave=36,
            )
        )
        if cqt_mag.size > 0:
            # 반음별 3개 서브빈 중 최댓값으로 반음 단위 스펙트럼 에너지를 요약한다
            cqt_semi = cqt_mag.reshape(CQT_N_BINS, 3, -1).max(axis=1)
            cqt_db = 20.0 * np.log10(np.maximum(cqt_semi, 1e-12))
            cqt_peaks = np.max(cqt_db, axis=0)
            cqt_frame_times = np.arange(cqt_db.shape[1], dtype=np.float64) * (CQT_HOP / CQT_SR)
            cqt_max_peak = float(np.max(cqt_peaks))
            cqt_active = cqt_peaks >= cqt_max_peak - 35.0
            if np.any(cqt_active):
                cqt_active_peaks = cqt_peaks[cqt_active]
                cqt_active_times = cqt_frame_times[cqt_active]
                cqt_global_ref_db = float(np.percentile(cqt_active_peaks, 90))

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

        # 로컬 윈도우(±3초) P90 기준으로 동적 구간(조용한 아르페지오 등) 보존
        win_mask = np.abs(active_times - note.start) <= LOCAL_ENERGY_WINDOW_SEC
        if np.any(win_mask):
            local_p90 = float(np.percentile(active_dbs[win_mask], 90))
            ref_db = max(local_p90, global_ref_db - LOCAL_ENERGY_MAX_DROP_DB)
        else:
            ref_db = global_ref_db

        pitch_rel_db: float | None = None
        if (
            cqt_db is not None
            and cqt_global_ref_db is not None
            and CQT_MIN_MIDI <= note.pitch < CQT_MIN_MIDI + CQT_N_BINS
        ):
            bin_idx = note.pitch - CQT_MIN_MIDI
            f0 = int(np.searchsorted(cqt_frame_times, note.start, side="left"))
            f1 = int(np.searchsorted(cqt_frame_times, win_end, side="right"))
            f0 = max(0, min(f0, cqt_db.shape[1] - 1))
            f1 = max(f0 + 1, min(f1, cqt_db.shape[1]))
            bin_slice = cqt_db[bin_idx, f0:f1]
            note_bin_db = float(np.percentile(bin_slice, 75)) if bin_slice.size else -120.0
            cqt_win = np.abs(cqt_active_times - note.start) <= LOCAL_ENERGY_WINDOW_SEC
            if np.any(cqt_win):
                local_cqt_ref = max(
                    float(np.percentile(cqt_active_peaks[cqt_win], 90)),
                    cqt_global_ref_db - LOCAL_ENERGY_MAX_DROP_DB,
                )
            else:
                local_cqt_ref = cqt_global_ref_db
            pitch_rel_db = note_bin_db - local_cqt_ref

        attached.append(
            replace(
                note,
                energy_db=note_db,
                rel_energy_db=note_db - ref_db,
                pitch_rel_energy_db=pitch_rel_db,
            )
        )
    return attached


def _filter_by_energy(notes: Sequence[RawNote], settings: Settings) -> list[RawNote]:
    """소리 없는 무음·잔류 블리드 구간의 가짜 음표를 광대역·대역별 에너지로 걸러낸다."""
    kept: list[RawNote] = []
    for note in notes:
        if note.energy_db is not None and note.rel_energy_db is not None:
            if note.energy_db < settings.ai_note_energy_abs_floor_dbfs:
                continue
            if note.rel_energy_db < settings.ai_note_energy_min_rel_db:
                continue
            if note.rel_energy_db < settings.ai_note_energy_soft_rel_db and (
                note.confidence < settings.ai_low_confidence
                or note.onset_confidence < settings.ai_onset_threshold
            ):
                continue
        if note.pitch_rel_energy_db is not None:
            dur = note.end - note.start
            # 길고 확신도 높은 지속음은 보호하고, 단발·저신뢰 대역 블리드만 제거한다
            if note.pitch_rel_energy_db < settings.ai_note_pitch_min_rel_db and (
                dur < 0.25 or note.confidence < 0.45
            ):
                continue
            if (
                note.pitch_rel_energy_db < settings.ai_note_pitch_min_rel_db + 4.0
                and note.confidence < 0.55
                and dur < 0.16
            ):
                continue
        kept.append(note)
    return kept


def _filter_out_of_chord_bleed(
    notes: Sequence[RawNote], chord_timeline: ChordTimeline | None, settings: Settings
) -> list[RawNote]:
    """확신된 코드·조성 구간 밖의 약한 블리드·유령음만 선별적으로 억제한다."""
    if chord_timeline is None or (
        not chord_timeline.spans and chord_timeline.key_confidence < KEY_MIN_CONFIDENCE
    ):
        return list(notes)
    kept: list[RawNote] = []
    for note in notes:
        span = chord_timeline.chord_at(note.start)
        if (
            span is not None
            and span.root >= 0
            and span.confidence >= settings.ai_chord_min_confidence
        ):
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
            continue

        # 코드 미확정 구간에서도 조성이 확실하면 스케일 밖 약한 단발 반음 누수를 억제한다
        if (
            chord_timeline.key_confidence >= KEY_MIN_CONFIDENCE
            and chord_timeline.key_pitch_classes
            and (note.pitch % 12) not in chord_timeline.key_pitch_classes
            and note.confidence < settings.ai_low_confidence
            and (note.end - note.start) < KEY_GHOST_MAX_DUR_SEC
            and note.onset_confidence < KEY_GHOST_MAX_ONSET
        ):
            continue
        kept.append(note)
    return kept


def _suppress_harmonics(notes: Sequence[RawNote], settings: Settings) -> list[RawNote]:
    """동시 시작하거나 기음 지속 중 튀어오르는 옥타브/12도 위 약한 배음 스파이크를 억제한다."""
    window = settings.ai_harmonic_window_ms / 1000
    ratio = settings.ai_harmonic_confidence_ratio
    ordered = sorted(notes, key=lambda n: (n.start, n.pitch))
    removed: set[int] = set()
    for i, high in enumerate(ordered):
        for j, low in enumerate(ordered):
            if i == j or j in removed:
                continue
            if high.pitch - low.pitch not in HARMONIC_INTERVALS:
                continue
            simultaneous = abs(high.start - low.start) <= window
            during_sustain = low.start - window <= high.start <= low.end and (
                high.pitch_rel_energy_db is None or high.pitch_rel_energy_db < -6.0
            )
            if not (simultaneous or during_sustain):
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


def _normalized_audio_path(
    audio_path: str,
    settings: Settings,
    tmp_dir: Path,
    *,
    lowest_hz: float | None = None,
) -> str:
    """전사 직전 임시 WAV에 하이패스·경량 HPSS·미세 튜닝 보정·활성 RMS 평탄화를 적용한다."""
    import librosa
    import numpy as np
    import soundfile as sf
    from scipy.signal import butter, sosfiltfilt  # type: ignore[import-untyped]

    data, sr = sf.read(audio_path, dtype="float32", always_2d=True)
    if data.size == 0:
        return audio_path
    mono = data.mean(axis=1).astype(np.float32)
    rms = float(np.sqrt(np.mean(np.square(mono, dtype=np.float64))))
    rms_db = 20.0 * math.log10(rms) if rms > 0 else -math.inf
    peak = float(np.max(np.abs(mono)))
    if rms_db < settings.ai_input_norm_min_dbfs or peak <= 0.0:
        return audio_path

    # 1. 최저 기타 음 아래의 저역 럼블/베이스 잔류 제거 (zero-phase로 onset 시프트 없음)
    base_min_hz = lowest_hz if lowest_hz is not None else settings.ai_min_frequency_hz
    cutoff_hz = max(45.0, min(base_min_hz * 0.85, sr * 0.45))
    if len(mono) > 32:
        sos = butter(2, cutoff_hz, btype="highpass", fs=sr, output="sos")
        mono = sosfiltfilt(sos, mono).astype(np.float32)

    # 2. 경량 HPSS로 드럼·피크 타악 블리드를 줄이되 기타 어택은 일부 유지한다
    if len(mono) >= int(sr * 0.5) and 0.0 <= settings.ai_input_percussive_mix < 1.0:
        harm, perc = librosa.effects.hpss(mono, margin=1.5)
        mono = (harm + settings.ai_input_percussive_mix * perc).astype(np.float32)

    # 3. 활성 프레임 P75 RMS 기반 레벨링 + 소프트 리미터로 약한 피킹/아르페지오 보존
    frame_len = max(int(sr * ENERGY_FRAME_SEC), 1)
    hop = max(int(sr * ENERGY_HOP_SEC), 1)
    if len(mono) >= frame_len:
        sq = np.square(mono, dtype=np.float64)
        csum = np.concatenate(([0.0], np.cumsum(sq)))
        starts = np.arange(0, len(sq) - frame_len + 1, hop)
        frame_rms = np.sqrt(np.maximum((csum[starts + frame_len] - csum[starts]) / frame_len, 0.0))
        frame_dbs = np.where(
            frame_rms > 1e-12, 20.0 * np.log10(np.maximum(frame_rms, 1e-12)), -120.0
        )
        active = frame_rms[frame_dbs >= settings.ai_silence_dbfs]
        ref_rms = float(np.percentile(active, 75)) if active.size else rms
    else:
        ref_rms = rms

    target_rms = 10.0 ** (settings.ai_input_target_rms_dbfs / 20.0)
    target_peak = 10.0 ** (settings.ai_input_peak_dbfs / 20.0)
    max_gain = 10.0 ** (settings.ai_input_norm_max_gain_db / 20.0)
    gain = min(max(target_rms / max(ref_rms, 1e-6), 0.5), max_gain)
    leveled = mono * gain

    # 소프트 니 리미터: 0.7 * target_peak 이상만 부드럽게 압축해 피크 클리핑 방지
    knee = target_peak * 0.7
    headroom = target_peak - knee
    abs_x = np.abs(leveled)
    if float(np.max(abs_x)) > knee and headroom > 1e-6:
        over = np.maximum(abs_x - knee, 0.0)
        compressed = knee + headroom * np.tanh(over / headroom)
        leveled = np.where(abs_x > knee, np.sign(leveled) * compressed, leveled)

    out_path = tmp_dir / "normalized.wav"
    sf.write(str(out_path), np.clip(leveled, -1.0, 1.0).astype(np.float32), sr, subtype="FLOAT")
    return str(out_path)


def _infer(audio_path: str, settings: Settings, *, lowest_hz: float | None = None) -> list[RawNote]:
    from basic_pitch.inference import predict
    from basic_pitch.note_creation import model_frames_to_time

    # 상한 주파수가 MIDI bin 경계에 걸려 E6 등 최고음이 누락되지 않도록 1반음 여유를 둔다
    max_freq = settings.ai_max_frequency_hz * (2.0 ** (1.0 / 12.0))
    with tempfile.TemporaryDirectory(prefix="bp-norm-") as tmp_dir:
        infer_path = _normalized_audio_path(
            audio_path, settings, Path(tmp_dir), lowest_hz=lowest_hz
        )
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
