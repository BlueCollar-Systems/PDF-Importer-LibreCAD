# -*- coding: utf-8 -*-
"""One length rule for typed fields and drawing text, the same as Tag Logic and Steel Logic."""
import pytest

from pdfcadcore import length_reader as reader
from pdfcadcore.dimension_parser import parse
from pdfcadcore.model3d_intent import analyze_model3d_intent
from pdfcadcore.parts_bootstrap import _extract_sequence_rows, _feet_inches_to_inches
from pdfcadcore.resolved_scale import _factor_from_arch_match


@pytest.mark.parametrize("text", [
    "10'-6 1/2\"", "10ft 6 1/2 in", "10ft - 6 1/2 in", "10 ft. 6 1/2 in.", "10'-6-1/2\"",
    "10\u2032-6\u00bd\u2033", "10' \u2013 6 1/2\"", "10'-6 -1/2\"", "10 feet and 6 1/2 inches",
    "10 pies 6 1/2 pulgadas", "10'-6,5\"", "10'-6\" 1/2\"", "126-1/2\"",
])
def test_every_shop_spelling_is_one_length(text):
    assert reader.read_length(text).inches == 126.5
    assert parse(text).value == pytest.approx(126.5 * 25.4)


@pytest.mark.parametrize("text,mm", [
    ("3,200 mm", 3200), ("25,4 mm", 25.4), (".5mm", 0.5), ("1/2 cm", 5), ("3 m 200 mm", 3200),
    ("3-1/2\"", 88.9), (".5\"", 12.7), ("10ft-18in", 138 * 25.4), ("10 yd", 9144), ("3 metres", 3000),
])
def test_part_of_a_number_is_never_the_length(text, mm):
    assert reader.read_length(text).inches == pytest.approx(mm / 25.4)
    assert parse(text).value == pytest.approx(mm)


@pytest.mark.parametrize("text", [
    "61/2\"", "10'-61/2\"", "6 4/2\"", "10' - 18\"", "10.5'-6\"", "10'-6 - 1/2\"", "1,250 cm",
    "10ft2", "10-14", "1/0\"", "-6\"", "1.2.3 in", "", None,
])
def test_text_with_two_meanings_is_refused(text):
    reading = reader.read_length(text)
    assert reading.inches is None and reading.reason


def test_shorthand_is_for_typed_fields_only():
    assert reader.read_length("10-6").inches == 126
    assert reader.read_length("10 6 1/2").inches == 126.5
    assert parse("10-6").value is None  # on a drawing it can be a mark


@pytest.mark.parametrize("text,inches", [
    ("W8X31 10'-6-1/2\"", 126.5), ("W8X31 10\u2019-6\u201d", 126), ("W8X31 10ft - 6in", 126),
    ("L3X3X1/4X5'-6\"", 66), ("10.5' PIPE", 126), ("10-1/2 ft LG", 126), ("11'-6 PLATE", 138),
    ("55 FT-LB", None), ("100 FT2", None), ("PL 3/8 X 4", None), ("10'-61/2\"", None),
])
def test_a_length_in_a_note(text, inches):
    assert _feet_inches_to_inches(text) == inches


def test_metric_in_a_note_keeps_the_whole_number():
    assert parse("GAP .5 mm MAX").value == pytest.approx(0.5)
    assert parse("TOTAL 3,200 mm LG").value == pytest.approx(3200)
    assert parse("TOTAL 1,250 cm LG").value is None


def test_hole_counts_stay_as_they_were():
    hole = parse("4-13/16 DIA")
    assert (hole.quantity, hole.kind, hole.value) == (4, "diameter", pytest.approx(0.8125 * 25.4))


def test_plate_width_keeps_its_dash_fraction():
    plate = analyze_model3d_intent(["PL3/8\"X5-1/2\"X1'-3\""]).plates[0]
    assert (plate.thickness_in, plate.width_in, plate.length_in) == (0.375, 5.5, 15.0)


@pytest.mark.parametrize("text,factor", [
    ("1/4\"=1'-0\"", 48), ("1/4\"=12\"", 48), ("1\"=10", 120), ("1\"=10'", 120), ("1-1/2\"=1'-0\"", 8),
])
def test_scale_notes(text, factor):
    assert _factor_from_arch_match(text)[0] == pytest.approx(factor)


@pytest.mark.parametrize("text,inches", [
    ("EL.21'-4\"", 256), ("EL.9'-7\"3/8", 115.375), ("PL .5' LG", 6),
    ("X 0'-5 34/ X 2'-1 12/", 5.75), ("STD X 0'-4 38/ 77z123", 4.375), ("3'-858/", None),
    ("4'-21116", None), ("12.25'", 147), ("10-ft 6 in LG", 126),
    ("X 0'-5 716", None), ("9'-8 1316", None), ("7 2 ' 0 \"", None), ("1/2\"=3'-0\" 3/8\"=2'-0\"", 36),
])
def test_lengths_as_pdf_text_prints_them(text, inches):
    assert _feet_inches_to_inches(text) == (None if inches is None else pytest.approx(inches))


def test_run_together_fractions_and_scales_are_no_dimension():
    for text in ("31/2", "5'-0516", "3/4\" = 1'-0\""):
        assert parse(text).value is None, text
    assert parse("3/4\" CAP PLATE").value == pytest.approx(19.05)


@pytest.mark.parametrize("text", ["2. IN ALL ROOMS", '4. "NOTE" BELOW', "50 IN ACCORDANCE WITH"])
def test_the_word_in_is_no_inch_mark(text):
    assert parse(text).value is None


@pytest.mark.parametrize("text", ["6 in x 4 in", "6 IN LG", "6 IN O.C."])
def test_in_before_a_size_word_is_an_inch_mark(text):
    assert parse(text).value == pytest.approx(6 * 25.4)


def test_a_part_row_stays_when_its_length_cannot_be_read():
    rows = _extract_sequence_rows([(t, 1) for t in ("m101", "2", "W8X31", "3'-858/")])
    assert [(r["piece_mark"], r["length_in"], r["length_text"]) for r in rows] == [("m101", None, "3'-858/")]
