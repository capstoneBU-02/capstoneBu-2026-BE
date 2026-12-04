"""타브 생성 파이프라인 경량 진단·평가 스크립트 (Before/After 비교용).

합성 기타 클립 4종(저음량 단선율, 셋잇단, 지속음 아르페지오, 배음+잡음 리프)과
실제 QA 분리 기타 음원(있는 경우)에 대해 전사·리듬·운지·연주 가능성 지표를 측정한다.

실행 예시 (be-worker 컨테이너):
    python scripts/eval/tab_eval.py \\
        --qa-wav /outputs/qa-2026-12-03/media/QA-separated-guitar-15s.wav \\
        --output /outputs/tab-eval/baseline.json
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import soundfile as sf
from scipy.optimize import linear_sum_assignment

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app.core.config import Settings, get_settings
from app.domains.tab.pipeline.chords import voicing_bonus
from app.domains.tab.pipeline.fingering import assign_fingering
from app.domains.tab.pipeline.playability import check_playable, group_by_beat
from app.domains.tab.pipeline.rhythm import BeatGrid, estimate_beats, quantize
from app.domains.tab.pipeline.transcription import transcribe
from app.domains.tab.schemas import PlayingCondition, TabNote

SAMPLE_RATE = 44100
ONSET_TOL_SEC = 0.05


@dataclass(frozen=True)
class GtNote:
    start: float
    end: float
    pitch: int
    amplitude: float = 0.6


def _guitar_tone(
    pitch: int,
    duration: float,
    sr: int = SAMPLE_RATE,
    amplitude: float = 0.6,
    *,
    octave_bleed: float = 0.0,
) -> np.ndarray:
    """배음이 포함된 간단한 플럭드 기타 유사 합성음."""
    n = max(int(sr * duration), 1)
    t = np.arange(n, dtype=np.float32) / sr
    f0 = 440.0 * (2.0 ** ((pitch - 69) / 12.0))
    wave = (
        1.00 * np.sin(2 * np.pi * f0 * t)
        + 0.45 * np.sin(2 * np.pi * 2 * f0 * t) * np.exp(-3.0 * t)
        + 0.20 * np.sin(2 * np.pi * 3 * f0 * t) * np.exp(-5.0 * t)
    )
    if octave_bleed > 0:
        wave += octave_bleed * np.sin(2 * np.pi * 2 * f0 * t)
    env = np.minimum(t / 0.008, 1.0) * np.exp(-2.8 * t)
    # 릴리즈 페이드로 클릭 방지
    fade = min(int(0.015 * sr), n)
    if fade > 0:
        env[-fade:] *= np.linspace(1.0, 0.0, fade, dtype=np.float32)
    peak = float(np.max(np.abs(wave * env))) or 1.0
    return (wave * env / peak * amplitude).astype(np.float32)


def _render_clip(
    notes: Sequence[GtNote],
    total_sec: float,
    *,
    sr: int = SAMPLE_RATE,
    octave_bleed: float = 0.0,
    spike_times: Sequence[tuple[float, int, float]] = (),
) -> np.ndarray:
    audio = np.zeros(int(sr * total_sec), dtype=np.float32)
    for note in notes:
        seg = _guitar_tone(
            note.pitch,
            note.end - note.start,
            sr=sr,
            amplitude=note.amplitude,
            octave_bleed=octave_bleed,
        )
        idx = int(note.start * sr)
        end_idx = min(idx + len(seg), len(audio))
        if end_idx > idx:
            audio[idx:end_idx] += seg[: end_idx - idx]
    for st_time, st_pitch, st_amp in spike_times:
        seg = _guitar_tone(st_pitch, 0.075, sr=sr, amplitude=st_amp)
        idx = int(st_time * sr)
        end_idx = min(idx + len(seg), len(audio))
        if end_idx > idx:
            audio[idx:end_idx] += seg[: end_idx - idx]
    peak = float(np.max(np.abs(audio)))
    if peak > 0.95:
        audio = audio / peak * 0.95
    return audio


def _build_synthetic_cases() -> list[tuple[str, np.ndarray, list[GtNote], BeatGrid]]:
    # 120 BPM 고정 격자 (0.5s / beat)
    beats = tuple(i * 0.5 for i in range(17))
    grid = BeatGrid(beats=beats, downbeats=beats[::4])

    # 1. 저음량 단선율 멜로디 (-14 dBFS 부근)
    melody = [
        GtNote(0.0, 0.45, 64, 0.14),
        GtNote(0.5, 0.95, 67, 0.14),
        GtNote(1.0, 1.45, 69, 0.14),
        GtNote(1.5, 1.95, 71, 0.14),
        GtNote(2.0, 2.90, 72, 0.14),
        GtNote(3.0, 3.45, 71, 0.14),
        GtNote(3.5, 3.95, 69, 0.14),
    ]
    # 2. 셋잇단 패시지 (beat 0~1, 2~3에 8분 셋잇단)
    triplet = [
        GtNote(0.0, 0.16, 64, 0.55),
        GtNote(1 / 6, 0.32, 67, 0.55),
        GtNote(2 / 6, 0.49, 69, 0.55),
        GtNote(0.5, 0.95, 71, 0.55),
        GtNote(1.0, 1.0 + 0.16, 69, 0.55),
        GtNote(1.0 + 1 / 6, 1.0 + 0.32, 67, 0.55),
        GtNote(1.0 + 2 / 6, 1.49, 64, 0.55),
        GtNote(1.5, 2.40, 62, 0.55),
    ]
    # 3. 지속음이 겹치는 고프렛 아르페지오 (1현 8프렛 C5 + 2현 8프렛 G4 울리는 중 3현 9프렛 E4)
    arpeggio = [
        GtNote(0.0, 1.90, 72, 0.55),
        GtNote(0.0, 1.90, 67, 0.50),
        GtNote(0.5, 1.40, 64, 0.55),
        GtNote(1.0, 1.45, 69, 0.55),
        GtNote(1.5, 1.95, 71, 0.55),
        GtNote(2.0, 3.80, 72, 0.55),
        GtNote(2.5, 3.40, 67, 0.50),
    ]
    # 4. 배음 + 짧은 잡음 스파이크가 섞인 리프
    riff = [
        GtNote(0.0, 0.90, 48, 0.60),
        GtNote(1.0, 1.45, 50, 0.60),
        GtNote(1.5, 1.95, 52, 0.60),
        GtNote(2.0, 2.90, 55, 0.60),
        GtNote(3.0, 3.90, 53, 0.60),
    ]
    spikes = [
        (0.25, 79, 0.08),
        (1.25, 81, 0.08),
        (2.35, 76, 0.08),
        (3.40, 84, 0.08),
    ]
    # 5. 스트럼 코드(G, C) + 무음 구간 약한 잔류 블리드(-16 dB) + 코드 외 잡음 스파이크
    chord_prog = [
        *[GtNote(0.0, 0.90, p, 0.45) for p in (43, 47, 50, 55, 59, 67)],
        *[GtNote(1.0, 1.90, p, 0.45) for p in (48, 52, 55, 60, 64)],
    ]
    quiet_bleed = [
        (2.30, 66, 0.06),
        (2.70, 70, 0.06),
        (3.20, 61, 0.06),
    ]
    return [
        ("low_vol_melody", _render_clip(melody, 4.5), melody, grid),
        ("triplet_passage", _render_clip(triplet, 3.0), triplet, grid),
        ("ringing_arpeggio", _render_clip(arpeggio, 4.5), arpeggio, grid),
        (
            "harmonic_noise_riff",
            _render_clip(riff, 4.5, octave_bleed=0.65, spike_times=spikes),
            riff,
            grid,
        ),
        (
            "silent_bleed_chords",
            _render_clip(chord_prog, 4.0, spike_times=quiet_bleed),
            chord_prog,
            grid,
        ),
    ]


def _onset_pitch_metrics(
    reference: Sequence[GtNote], estimated: Sequence[TabNote]
) -> dict[str, float]:
    if not reference or not estimated:
        return {"f1": 0.0, "precision": 0.0, "recall": 0.0}
    cost = np.full((len(reference), len(estimated)), 1e6, dtype=np.float64)
    for i, r in enumerate(reference):
        for j, e in enumerate(estimated):
            if r.pitch == e.pitch and abs(r.start - e.start) <= ONSET_TOL_SEC:
                cost[i, j] = abs(r.start - e.start)
    row_ind, col_ind = linear_sum_assignment(cost)
    matched = sum(1 for r, c in zip(row_ind, col_ind, strict=True) if cost[r, c] < 1e5)
    precision = matched / len(estimated)
    recall = matched / len(reference)
    f1 = (2 * precision * recall / (precision + recall)) if (precision + recall) > 0 else 0.0
    return {
        "f1": round(f1, 4),
        "precision": round(precision, 4),
        "recall": round(recall, 4),
    }


def _is_clean_duration(dur: float) -> bool:
    rem16 = abs(dur * 4 - round(dur * 4))
    rem3 = abs(dur * 3 - round(dur * 3))
    return min(rem16, rem3) < 1e-3


def _tab_quality_metrics(notes: Sequence[TabNote], tempo_bpm: float) -> dict[str, Any]:
    if not notes:
        return {"note_count": 0}
    harmonic_pairs = 0
    for i in range(len(notes)):
        for j in range(i + 1, len(notes)):
            if abs(notes[i].start - notes[j].start) <= 0.06 and abs(
                notes[i].pitch - notes[j].pitch
            ) in (12, 19, 24):
                harmonic_pairs += 1

    short_low_conf = sum(1 for n in notes if (n.end - n.start) < 0.15 and n.low_confidence)
    weird_dur = sum(1 for n in notes if not _is_clean_duration(n.duration))
    triplet_notes = sum(1 for n in notes if abs(n.beat * 4 - round(n.beat * 4)) > 1e-3)

    beat_sec = 60.0 / max(tempo_bpm, 1.0)
    ratios = [
        (n.duration * beat_sec) / max(n.end - n.start, 1e-3)
        for n in notes
        if (n.end - n.start) >= 0.25
    ]
    dur_preservation = statistics.median(ratios) if ratios else 1.0

    groups = group_by_beat(notes)
    fast_big_jumps = 0
    prev_beat: float | None = None
    prev_center: float | None = None
    impossible_chords = 0
    multi_note_groups = 0
    standard_voicing_hits = 0
    for beat, idxs in groups:
        if len(idxs) >= 2:
            multi_note_groups += 1
            if voicing_bonus([(notes[i].string, notes[i].fret) for i in idxs], 1.0) > 0.0:
                standard_voicing_hits += 1
        pressed = [notes[i].fret for i in idxs if notes[i].fret > 0]
        if pressed:
            span = max(pressed) - min(pressed)
            if span > 5:
                impossible_chords += 1
            center = sum(pressed) / len(pressed)
            if (
                prev_beat is not None
                and prev_center is not None
                and beat - prev_beat <= 0.25 + 1e-6
                and abs(center - prev_center) >= 5.0
            ):
                fast_big_jumps += 1
            prev_beat, prev_center = beat, center

    ringing_conflicts = 0
    for i, cur in enumerate(notes):
        for prev in notes[:i]:
            if (
                prev.beat + prev.duration > cur.beat + 1e-6
                and prev.pitch != cur.pitch
                and (
                    prev.string == cur.string
                    or (prev.fret > 0 and cur.fret > 0 and abs(prev.fret - cur.fret) > 5)
                )
            ):
                ringing_conflicts += 1

    return {
        "note_count": len(notes),
        "low_confidence_count": sum(n.low_confidence for n in notes),
        "low_confidence_ratio": round(sum(n.low_confidence for n in notes) / len(notes), 3),
        "unplayable_count": sum(not n.playable for n in notes),
        "harmonic_pairs_60ms": harmonic_pairs,
        "short_low_conf_count": short_low_conf,
        "weird_duration_count": weird_dur,
        "triplet_note_count": triplet_notes,
        "duration_preservation_median": round(dur_preservation, 3),
        "fast_big_jumps_5plus": fast_big_jumps,
        "ringing_conflicts": ringing_conflicts,
        "impossible_chords": impossible_chords,
        "multi_note_groups": multi_note_groups,
        "standard_voicing_hits": standard_voicing_hits,
        "tempo_bpm": round(tempo_bpm, 2),
    }


def _evaluate_wav(
    wav_path: Path,
    condition: PlayingCondition,
    settings: Settings,
    *,
    fixed_grid: BeatGrid | None = None,
) -> tuple[list[TabNote], dict[str, Any]]:
    notes = transcribe(str(wav_path), condition, settings)
    if not notes:
        return [], {"note_count": 0}
    if fixed_grid is None:
        dur_ms = round(sf.info(str(wav_path)).duration * 1000)
        grid = estimate_beats(str(wav_path), 0, dur_ms, settings)
    else:
        grid = fixed_grid
    rhythm_res = quantize(notes, grid)
    tab_notes = check_playable(assign_fingering(rhythm_res.notes, condition))
    metrics = _tab_quality_metrics(tab_notes, rhythm_res.tempo_bpm)
    metrics["non_4_4"] = rhythm_res.non_4_4
    return tab_notes, metrics


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--qa-wav", type=Path, help="실제 QA 분리 기타 WAV 경로")
    parser.add_argument("--output", type=Path, help="결과 JSON 저장 경로")
    parser.add_argument("--dump-qa-notes", type=Path, help="QA 결과 노트 JSON 저장 경로")
    args = parser.parse_args()

    settings = get_settings()
    condition = PlayingCondition()
    report: dict[str, Any] = {"config_version": settings.ai_config_version, "cases": {}}

    with tempfile.TemporaryDirectory(prefix="tab-eval-") as tmp:
        for name, audio, gt, grid in _build_synthetic_cases():
            wav = Path(tmp) / f"{name}.wav"
            sf.write(str(wav), audio, SAMPLE_RATE, subtype="PCM_16")
            tab_notes, metrics = _evaluate_wav(wav, condition, settings, fixed_grid=grid)
            metrics.update(_onset_pitch_metrics(gt, tab_notes))
            metrics["gt_count"] = len(gt)
            report["cases"][name] = metrics

    if args.qa_wav and args.qa_wav.exists():
        qa_notes, qa_metrics = _evaluate_wav(args.qa_wav, condition, settings)
        report["cases"]["qa_separated_15s"] = qa_metrics
        if args.dump_qa_notes:
            args.dump_qa_notes.parent.mkdir(parents=True, exist_ok=True)
            args.dump_qa_notes.write_text(
                json.dumps([asdict_note(n) for n in qa_notes], indent=2), encoding="utf-8"
            )

    print(json.dumps(report, ensure_ascii=False, indent=2))
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")


def asdict_note(note: TabNote) -> dict[str, Any]:
    return note.model_dump()


if __name__ == "__main__":
    main()
