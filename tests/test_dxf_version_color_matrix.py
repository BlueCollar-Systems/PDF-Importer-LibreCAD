"""Colour and text survive every DXF version the converter offers.

DXF stores a true colour only from R2004 on. R2000 used to get true colours
anyway: ezdxf dropped them on save, so every colour came out ACI 7 (red lines
drawn white/black), every text item failed its saved glyph-block check and was
delivered as an unverified raster patch, and a short round-cap stroke stopped
the whole import. R2000 now writes ACI colours; R12 keeps its own colour rules
and R2004+ keeps true colour.

Synthetic, deterministic fixtures only (mark EX207B1, job D042).
"""
from __future__ import annotations

import json
from pathlib import Path

import ezdxf
from ezdxf.colors import int2rgb
import pytest

try:
    import pymupdf as fitz
except ImportError:  # pragma: no cover
    import fitz  # type: ignore

import pdf2dxf
from librecad_pdf_importer import ink_color

RED = (255, 0, 0)
RED_ACI = 1


def _write_pdf(path: Path, font: Path, *, extras: bool = False) -> Path:
    with fitz.open() as pdf:
        page = pdf.new_page(width=300, height=200)
        page.draw_line((20, 150), (280, 150), color=(1, 0, 0), width=1.0)
        page.insert_text((30, 60), "MARK EX207B1", fontsize=12, color=(1, 0, 0),
                         fontname="BCFixture", fontfile=str(font))
        if extras:
            page.draw_line((20, 170), (280, 170), color=(0, 0, 0), width=0.5)
            # A short round-cap stroke: exported as an exact HATCH footprint.
            page.draw_line((250, 40), (250.01, 40), color=(1, 0, 0), width=8, lineCap=1)
            page.draw_rect((200, 80, 260, 120), color=None, fill=(0, 0, 1))
            page.insert_text((30, 100), "JOB D042", fontsize=12, color=(0, 0, 0),
                             fontname="BCFixture", fontfile=str(font))
        pdf.save(str(path))
    return path


def _convert(tmp_path: Path, pdf_path: Path, dxf_version: str, capsys):
    output = tmp_path / f"sheet_{dxf_version}.dxf"
    rc = pdf2dxf.main([str(pdf_path), str(output), "--dxf-version", dxf_version])
    captured = capsys.readouterr()
    assert rc == 0, captured.err
    report = json.loads(
        output.with_name(f"{output.stem}_import_report.json").read_text(encoding="utf-8")
    )
    return ezdxf.readfile(output), report, captured.err


def _true_rgb(entity):
    value = entity.dxf.get("true_color")
    return None if value is None else tuple(int2rgb(value))


@pytest.mark.parametrize(
    ("dxf_version", "acadver"),
    [("R12", "AC1009"), ("R2000", "AC1015"), ("R2004", "AC1018"), ("R2010", "AC1024")],
)
def test_red_line_keeps_its_colour_and_text_is_not_rasterised(
    tmp_path, capsys, deterministic_exact_font, dxf_version, acadver
) -> None:
    pdf_path = _write_pdf(tmp_path / "D042.pdf", deterministic_exact_font)
    doc, report, err = _convert(tmp_path, pdf_path, dxf_version, capsys)
    assert doc.dxfversion == acadver
    msp = doc.modelspace()

    # The red line keeps its colour: ACI where the file has no true colour.
    lines = list(msp.query("LINE"))
    assert len(lines) == 1
    if dxf_version in ("R12", "R2000"):
        assert lines[0].dxf.get("color") == RED_ACI
        assert lines[0].dxf.get("true_color") is None
    else:
        assert _true_rgb(lines[0]) == RED

    # The text item is not a picture: no IMAGE, no raster delivery, no warning.
    assert not list(msp.query("IMAGE"))
    items = report["extra"]["text_representation_delivery"]["items"]
    assert len(items) == 1
    assert all(item["final_representation"] not in (None, "raster") for item in items)
    assert all(item["verified"] is True for item in items)
    assert "raster" not in err

    # R2000 and later also keep the text colour. (R12 writes outline text
    # without a colour of its own; that older rule is unchanged.)
    glyphs = [entity for entity in msp.query("INSERT") if entity.dxf.layer == "P001_TEXT"]
    assert len(glyphs) == 1
    if dxf_version == "R2000":
        assert glyphs[0].dxf.get("color") == RED_ACI
        assert glyphs[0].dxf.get("true_color") is None
    elif dxf_version != "R12":
        assert _true_rgb(glyphs[0]) == RED


def test_r2000_keeps_black_adaptive_fills_coloured_and_round_dots_importing(
    tmp_path, capsys, deterministic_exact_font
) -> None:
    pdf_path = _write_pdf(tmp_path / "D042-mixed.pdf", deterministic_exact_font, extras=True)
    doc, report, err = _convert(tmp_path, pdf_path, "R2000", capsys)
    msp = doc.modelspace()

    # Nothing in an R2000 file carries a true colour: it would not be saved.
    assert all(entity.dxf.get("true_color") is None for entity in msp)
    assert all(layer.dxf.get("true_color") is None for layer in doc.layers)

    by_layer = {}
    for entity in msp:
        by_layer.setdefault(entity.dxf.layer, []).append(entity)
    # Black ink is ACI 7, the adaptive foreground pen (as true-colour black is).
    assert [e.dxf.color for e in by_layer["P001_RGB_000_000_000"]] == [7]
    assert doc.layers.get("P001_RGB_000_000_000").dxf.color == 7
    # Red line, red round-dot footprint and its retained centerline: all ACI 1.
    red = by_layer["P001_RGB_255_000_000"]
    assert sorted(e.dxftype() for e in red) == ["HATCH", "LINE", "LINE"]
    assert all(e.dxf.color == RED_ACI for e in red)
    assert doc.layers.get("P001_RGB_255_000_000").dxf.color == RED_ACI
    # The blue fill keeps its colour.
    fills = by_layer["P001_RGB_000_000_255"]
    assert [e.dxftype() for e in fills] == ["HATCH"]
    assert fills[0].dxf.color == 5

    items = report["extra"]["text_representation_delivery"]["items"]
    assert len(items) == 2
    assert all(item["final_representation"] not in (None, "raster") and item["verified"] is True
               for item in items)
    glyph_colors = sorted(e.dxf.color for e in msp.query("INSERT") if e.dxf.layer == "P001_TEXT")
    assert glyph_colors == [RED_ACI, 7]
    assert "raster" not in err


def test_pre_r2004_aci_rule() -> None:
    assert not ink_color.dxf_stores_true_color("AC1009")  # R12
    assert not ink_color.dxf_stores_true_color("AC1015")  # R2000
    assert ink_color.dxf_stores_true_color("AC1018")  # R2004
    assert ink_color.dxf_stores_true_color("AC1032")  # R2018
    assert ink_color.pre_r2004_aci(0, 0, 0) == 7
    assert ink_color.pre_r2004_aci(255, 0, 0) == 1
    # Fixed paint never becomes ACI 7, which swaps with the background.
    assert ink_color.pre_r2004_aci(1, 1, 1) != 7
    assert ink_color.pre_r2004_aci(254, 254, 254) != 7
    assert ink_color.pre_r2004_aci(255, 255, 255) != 7
    # A resumed R2000 job never mixes pages made under the old colour rule.
    assert ink_color.rule_identity()["pre_r2004_aci_rule"] == ink_color.ACI_RULE_PRE_R2004
