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
