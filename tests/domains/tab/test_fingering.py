from collections.abc import Sequence

import pytest

from app.core.config import Settings
from app.domains.tab.pipeline import fingering
from app.domains.tab.pipeline.fingering import assign_fingering, pitch_from_name
from app.domains.tab.pipeline.playability import check_playable
from app.domains.tab.schemas import PlayingCondition, QuantizedNote, TabNote

E_STANDARD = PlayingCondition()


@pytest.fixture(autouse=True)
def default_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """로컬 .env와 상관없이 기본 가중치로 검사한다."""
    monkeypatch.setattr(fingering, "get_settings", lambda: Settings(_env_file=None))


def make_note(pitch: int, beat: float = 0.0) -> QuantizedNote:
    return QuantizedNote(
        start=beat,
        end=beat + 0.1,
        pitch=pitch,
        velocity=0.5,
        confidence=0.9,
        beat=beat,
        duration=0.25,
    )


def chord(pitches: Sequence[int], beat: float = 0.0) -> list[QuantizedNote]:
    return [make_note(pitch, beat) for pitch in pitches]


def positions(notes: Sequence[TabNote]) -> list[tuple[int, int]]:
    return [(note.string, note.fret) for note in notes]


@pytest.mark.parametrize(
    "name, pitch",
    [("E2", 40), ("A2", 45), ("C4", 60), ("E4", 64), ("F#3", 54), ("Bb2", 46)],
)
def test_pitch_from_name(name: str, pitch: int) -> None:
    assert pitch_from_name(name) == pitch


@pytest.mark.parametrize("name", ["", "H2", "E", "e2"])
def test_pitch_from_name_rejects_invalid_name(name: str) -> None:
    with pytest.raises(ValueError):
        pitch_from_name(name)


def test_empty_notes() -> None:
    assert assign_fingering([], E_STANDARD) == []


@pytest.mark.parametrize(
    "pitch, expected",
    [(40, (6, 0)), (45, (5, 0)), (50, (4, 0)), (55, (3, 0)), (59, (2, 0)), (64, (1, 0))],
)
def test_single_note_prefers_open_string(pitch: int, expected: tuple[int, int]) -> None:
    assert positions(assign_fingering([make_note(pitch)], E_STANDARD)) == [expected]


def test_note_keeps_its_fields() -> None:
    note = make_note(64, beat=1.5)

    result = assign_fingering([note], E_STANDARD)[0]

    assert result.model_dump(include=set(QuantizedNote.model_fields)) == note.model_dump()
    assert result.playable is True


def test_every_position_sounds_the_same_pitch() -> None:
    open_pitches = {6: 40, 5: 45, 4: 50, 3: 55, 2: 59, 1: 64}
    notes = [make_note(pitch, beat=i * 0.5) for i, pitch in enumerate(range(40, 87))]

    for note in assign_fingering(notes, E_STANDARD):
        assert open_pitches[note.string] + note.fret == note.pitch
        assert note.playable is True


def test_next_note_stays_near_the_hand() -> None:
    notes = [make_note(76, beat=0.0), make_note(65, beat=0.25)]

    assert positions(assign_fingering(notes, E_STANDARD)) == [(1, 12), (3, 10)]


def test_open_chord_uses_open_position() -> None:
    c_major = chord([48, 52, 55, 60, 64])

    result = assign_fingering(c_major, E_STANDARD)

    assert positions(result) == [(5, 3), (4, 2), (3, 0), (2, 1), (1, 0)]
    assert all(note.playable for note in check_playable(result))


def test_six_open_strings_use_every_string() -> None:
    result = assign_fingering(chord([40, 45, 50, 55, 59, 64]), E_STANDARD)

    assert positions(result) == [(6, 0), (5, 0), (4, 0), (3, 0), (2, 0), (1, 0)]


def test_wide_chord_avoids_span_over_limit() -> None:
    # 낮은 프렛으로만 고르면 범위가 넓어지는 화음. 줄을 옮겨 4프렛 안으로 잡아야 한다
    result = assign_fingering(chord([43, 53, 62]), E_STANDARD)

    frets = [note.fret for note in result if note.fret > 0]
    assert max(frets) - min(frets) <= 4


def test_notes_with_only_one_string_share_it_and_are_flagged() -> None:
    result = assign_fingering(chord([40, 41]), E_STANDARD)

    assert positions(result) == [(6, 0), (6, 1)]
    assert [note.playable for note in check_playable(result)] == [False, False]


def test_more_notes_than_strings_keeps_every_note() -> None:
    pitches = [40, 45, 50, 55, 59, 64, 69]

    result = assign_fingering(chord(pitches), E_STANDARD)

    assert [note.pitch for note in result] == pitches
    assert not all(note.playable for note in check_playable(result))


def test_pitch_above_max_fret_goes_to_nearest_position() -> None:
    result = assign_fingering([make_note(88)], E_STANDARD)[0]

    assert (result.string, result.fret) == (1, 22)
    assert result.playable is False


def test_pitch_below_lowest_string_goes_to_nearest_position() -> None:
    result = assign_fingering([make_note(30)], E_STANDARD)[0]

    assert (result.string, result.fret) == (6, 0)
    assert result.playable is False


def test_input_order_is_kept_for_unsorted_notes() -> None:
    notes = [make_note(64, beat=1.0), make_note(40, beat=0.0)]

    assert positions(assign_fingering(notes, E_STANDARD)) == [(1, 0), (6, 0)]


def test_capo_raises_open_strings() -> None:
    condition = PlayingCondition(capo=2)

    assert positions(assign_fingering([make_note(66)], condition)) == [(1, 0)]


def test_other_tuning_and_string_count() -> None:
    bass = PlayingCondition(tuning=("E1", "A1", "D2", "G2"), strings=4)

    assert positions(assign_fingering([make_note(28), make_note(43, 1.0)], bass)) == [
        (4, 0),
        (1, 0),
    ]


def test_max_states_limits_candidates(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        fingering,
        "get_settings",
        lambda: Settings(_env_file=None, ai_tab_max_states=1),
    )

    result = assign_fingering(chord([48, 52, 55, 60, 64]), E_STANDARD)

    assert positions(result) == [(5, 3), (4, 2), (3, 0), (2, 1), (1, 0)]


def test_ringing_arpeggio_keeps_unused_string_and_compact_span() -> None:
    # 1현 8프렛 C5(72)가 2박 지속되는 동안 0.5박 뒤 G4(67)는 3현 12가 아닌 2현 8프렛으로 유지
    notes = [
        QuantizedNote(
            start=0.0,
            end=1.0,
            pitch=72,
            velocity=0.5,
            confidence=0.9,
            beat=0.0,
            duration=2.0,
        ),
        QuantizedNote(
            start=0.25,
            end=0.75,
            pitch=67,
            velocity=0.5,
            confidence=0.9,
            beat=0.5,
            duration=1.0,
        ),
        QuantizedNote(
            start=0.5,
            end=1.0,
            pitch=64,
            velocity=0.5,
            confidence=0.9,
            beat=1.0,
            duration=1.0,
        ),
    ]

    result = assign_fingering(notes, E_STANDARD)
    frets = [note.fret for note in result if note.fret > 0]

    assert len({note.string for note in result}) == 3
    assert max(frets) - min(frets) <= 4


def test_fast_sixteenth_sequence_avoids_large_fret_jump() -> None:
    # 16분음표 간격으로 이어질 때 22프렛 급점프 대신 가까운 포지션을 선택한다
    notes = [make_note(72, beat=0.0), make_note(64, beat=0.25), make_note(67, beat=0.5)]

    result = assign_fingering(notes, E_STANDARD)

    assert all(note.playable for note in check_playable(result))


def test_high_fret_melody_avoids_unnecessary_open_string_jump() -> None:
    notes = [make_note(76, beat=0.0), make_note(64, beat=0.25), make_note(74, beat=0.5)]

    result = assign_fingering(notes, E_STANDARD)

    # 1현 12 -> 2현 0 -> 1현 10 대신 고프렛 포지션(3현 9 등) 안에서 자연스럽게 이어진다
    assert result[1].fret > 0


def test_power_chord_prefers_standard_adjacent_shape() -> None:
    # G5 파워코드: 개방현 분산 [(6,3),(4,0),(3,0)] 대신 [(6,3),(5,5),(4,5)] 표준 파워코드 선택
    result = assign_fingering(chord([43, 50, 55]), E_STANDARD)

    assert positions(result) == [(6, 3), (5, 5), (4, 5)]


def test_octave_dyad_prefers_standard_octave_shape() -> None:
    # C3+C4 [(5,3),(3,5)] / F3+F4 [(5,8),(3,10)] 표준 5-3현 옥타브 운지 선호
    assert positions(assign_fingering(chord([48, 60]), E_STANDARD)) == [(5, 3), (3, 5)]
    assert positions(assign_fingering(chord([53, 65]), E_STANDARD)) == [(5, 8), (3, 10)]


def test_arpeggiated_chord_keeps_coherent_voicing() -> None:
    # C5 아르페지오가 울리는 동안 (3,0)/(2,1) 분산 대신 표준 파워코드 [(5,3),(4,5),(3,5)] 유지
    notes = [
        QuantizedNote(
            start=0.0, end=1.0, pitch=48, velocity=0.5, confidence=0.9, beat=0.0, duration=2.0
        ),
        QuantizedNote(
            start=0.25, end=1.0, pitch=55, velocity=0.5, confidence=0.9, beat=0.5, duration=1.5
        ),
        QuantizedNote(
            start=0.5, end=1.0, pitch=60, velocity=0.5, confidence=0.9, beat=1.0, duration=1.0
        ),
    ]

    result = assign_fingering(notes, E_STANDARD)

    assert positions(result) == [(5, 3), (4, 5), (3, 5)]


def test_repeated_same_pitch_keeps_same_string() -> None:
    # 1현 12프렛 직후 3현 10프렛(F4)을 두 번 연속 칠 때 줄이 바뀌지 않는다
    notes = [make_note(76, beat=0.0), make_note(65, beat=0.25), make_note(65, beat=0.5)]

    result = assign_fingering(notes, E_STANDARD)

    assert result[1].string == result[2].string
    assert result[1].fret == result[2].fret


def test_ninth_and_slash_chords_prefer_standard_voicings() -> None:
    # C9 펑크 보이싱 및 D/F# 분수코드 표준 운지 선호
    c9 = assign_fingering(chord([48, 52, 58, 62]), E_STANDARD)
    assert positions(c9) == [(5, 3), (4, 2), (3, 3), (2, 3)]

    d_over_f_sharp = assign_fingering(chord([42, 50, 57, 62, 66]), E_STANDARD)
    assert positions(d_over_f_sharp) == [(6, 2), (4, 0), (3, 2), (2, 3), (1, 2)]
