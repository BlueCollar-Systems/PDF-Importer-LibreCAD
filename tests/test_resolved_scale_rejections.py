import time

from pdfcadcore.primitives import NormalizedText, PageData
from pdfcadcore.resolved_scale import (
    _without_temporal_context,
    resolve_page_scale,
)


def _page(*texts: str) -> PageData:
    return PageData(
        page_number=1,
        width=1000.0,
        height=700.0,
        text_items=[
            NormalizedText(
                id=index,
                text=value,
                normalized=value.upper(),
                insertion=(900.0, 100.0),
                generic_tags=["titleblock_like", "scale_like"],
            )
            for index, value in enumerate(texts, start=1)
        ],
    )


def test_titleblock_date_time_is_never_accepted_as_drawing_scale() -> None:
    result = resolve_page_scale(_page("5/27/2016 9:10:47 AM"))

    assert result.factor == 1.0
    assert result.notation == "1:1"
    assert result.source == "default"
    assert result.fallback_reason == "no_scale_detected"


def test_clock_time_is_never_accepted_as_ratio_scale() -> None:
    for clock in ("9:10:47 AM", "9:10:47", "23:10:47"):
        result = resolve_page_scale(_page(clock))

        assert result.source == "default", clock
        assert result.fallback_reason == "no_scale_detected", clock


def test_real_architectural_and_ratio_scales_remain_valid() -> None:
    architectural = resolve_page_scale(_page('SCALE: 1/4" = 1\'-0"'))
    ratio = resolve_page_scale(_page("SCALE 1:50"))

    assert architectural.factor == 48.0
    assert architectural.source == "titleblock"
    assert ratio.factor == 50.0
    assert ratio.source == "titleblock"


def test_temporal_context_is_removed_without_discarding_a_real_scale() -> None:
    with_date = resolve_page_scale(_page("SCALE 1:50 DATE 5/27/2016"))
    with_time = resolve_page_scale(_page("SCALE 1:50 9:10:47"))

    assert with_date.factor == 50.0
    assert with_date.source == "titleblock"
    assert with_time.factor == 50.0
    assert with_time.source == "titleblock"


def test_spacing_and_repeat_count_notes_are_never_accepted_as_scale() -> None:
    for note in (
        "10@11=9'-2",
        "12@11=11'-0",
        "11@11=10'-1",
        "8@4=2'-8",
        "3@4=1'-0",
        "10 @ 11\" = 9'-2\"",
        "10 SP @ 4\" = 3'-4\"",
        "10 TREADS @ 11\" = 9'-2\"",
        "6X11=5'-6\"",
        "6 x 11\" = 5'-6\"",
        "(10) @ 11\" = 9'-2\"",
        "10 BALUSTERS @ 4\" = 3'-4\"",
        "10 SPCS @ 11\" = 9'-2\"",
        "17R @ 7\" = 9'-11\"",
        "16T @ 11\" = 14'-8\"",
        "11 = 9'-2",
    ):
        result = resolve_page_scale(_page(note))

        assert result.factor == 1.0, note
        assert result.source == "default", note
        assert result.confidence == 0.0, note
        assert result.fallback_reason == "no_scale_detected", note


def test_spacing_note_on_same_line_does_not_hide_real_scale() -> None:
    result = resolve_page_scale(_page("10@11=9'-2 SCALE: 1/4\" = 1'-0\""))
    sheet_dim = resolve_page_scale(_page("24X36 SHEET: 1/4\" = 1'-0\""))
    plate_dim = resolve_page_scale(_page("PL 3/8 X 6 - SCALE: 1\" = 1'-0\""))

    assert result.factor == 48.0
    assert result.source == "titleblock"
    assert sheet_dim.factor == 48.0
    assert plate_dim.factor == 12.0


def test_mixed_fraction_and_engineering_scales_remain_valid() -> None:
    mixed = resolve_page_scale(_page('1-1/2" = 1\'-0"'))
    eng = resolve_page_scale(_page('1" = 10\''))

    assert mixed.factor == 8.0
    assert eng.factor == 120.0


def test_spacing_regex_stays_linear_on_long_letter_runs_and_preserves_word_x_scales() -> None:
    for payload in ("1 " + "A" * 5000, "1 " + "X" * 5000, "1 " + "A." * 2500):
        t0 = time.monotonic()
        cleaned = _without_temporal_context(payload)
        elapsed = time.monotonic() - t0
        assert cleaned == payload
        assert elapsed < 0.5, f"spacing regex took {elapsed:.3f}s on {len(payload)} chars"

    assert resolve_page_scale(_page('2 BOX 3/4" = 1\'-0"')).factor == 16.0
    assert resolve_page_scale(_page('TYP 2 APPROX 1/4" = 1\'-0"')).factor == 48.0
    assert resolve_page_scale(_page('DETAIL 2 MAX 1" = 1\'-0"')).factor == 12.0


def test_equal_spacing_dimensions_do_not_set_page_scale() -> None:
    for note in ("7@4=2'-4", '6 @ 3 1/2" = 1\u2032-9\u2033',
                 '3 @ 1/2 in = 1 1/2 inches', "4@3.5=14",
                 "4@1'-6=6'-0", '2 @ 1\u2032-2 1/2\u2033 = 2\u2032-5\u2033'):
        assert resolve_page_scale(_page(note)).source == "default", note


def test_scale_beside_equal_spacing_dimensions_is_preserved() -> None:
    note = "7@4=2'-4"
    for scale, expected in (("1:75", 75.0), ('1/8" = 1\'-0"', 96.0)):
        for text in (f"{note}  SCALE {scale}", f"SCALE {scale}  {note}"):
            assert resolve_page_scale(_page(text)).factor == expected, text


def test_unrelated_dimensions_before_a_real_scale_do_not_consume_its_equation() -> None:
    for note in ('4 x 4 POST', '4 @ 6" O.C.'):
        assert resolve_page_scale(_page(f'{note}  SCALE: 1/8" = 1\'-0"')).factor == 96.0


def test_written_spacing_units_leave_adjacent_scales_intact() -> None:
    for note in (
        "3 @ 1/2 in = 1 1/2 inches",
        "3 SPACES @ 1 ft 6 in. = 4 ft 6 in.",
        "3 @ 4 in. O.C. = 1 ft.",
    ):
        assert resolve_page_scale(_page(note)).source == "default", note
        for drawing_scale, factor in (("SCALE: 1:25", 25.0), ('1/4" = 1\'-0"', 48.0)):
            for text in (f"{note}; {drawing_scale}", f"{drawing_scale}; {note}"):
                assert resolve_page_scale(_page(text)).factor == factor, text


def test_spacing_clause_without_an_equation_preserves_long_whitespace() -> None:
    note = "3 @ 4" + " " * 5000 + "POST"
    start = time.monotonic()
    assert _without_temporal_context(note) == note
    assert time.monotonic() - start < 0.5
