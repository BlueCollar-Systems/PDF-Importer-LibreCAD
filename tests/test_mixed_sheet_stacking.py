"""Regression tests for non-overlapping multi-page DXF stacking of mixed sheet sizes (L9)."""
from __future__ import annotations

import io
from pathlib import Path

import ezdxf
from ezdxf import bbox as ezdxf_bbox
import pymupdf as fitz
import pytest
from PIL import Image

from dxf_builder import build_dxf
from librecad_pdf_importer.exporters.dxf_exporter import DxfExportOptions as ExportOptions, export_to_dxf
from librecad_pdf_importer.importer import run_import
from pdfcadcore.import_config import ImportConfig
from pdfcadcore.primitives import PageData, Primitive

MM_PER_PT = 25.4 / 72.0


def _png_bytes(width: int = 32, height: int = 32, color=(200, 40, 40)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color=color).save(buf, format="PNG")
    return buf.getvalue()


def _page_y_bounds(doc: ezdxf.document.Drawing, page_number: int) -> tuple[float, float]:
    prefix = f"P{page_number:03d}_"
    alt = f"Page_{page_number}"
    ents = [
        e
        for e in doc.modelspace()
        if (str(e.dxf.layer).startswith(prefix) or str(e.dxf.layer) == alt)
        and not str(e.dxf.layer).endswith("TEXT_SEARCH")
    ]
    assert ents, f"no visible entities found for page {page_number}"
    ext = ezdxf_bbox.extents(ents, fast=False)
    assert ext.has_data, f"could not compute extents for page {page_number}"
    return float(ext.extmin.y), float(ext.extmax.y)


def _make_mixed_size_pdf(path: Path, sizes_pt: list[tuple[float, float]], image_pages: set[int] | None = None) -> Path:
    image_pages = image_pages or set()
    img_data = _png_bytes()
    with fitz.open() as doc:
        for idx, (w_pt, h_pt) in enumerate(sizes_pt, start=1):
            page = doc.new_page(width=w_pt, height=h_pt)
            if idx in image_pages:
                page.insert_image(fitz.Rect(w_pt * 0.1, h_pt * 0.1, w_pt * 0.9, h_pt * 0.9), stream=img_data)
            page.draw_rect(fitz.Rect(20, 20, w_pt - 20, h_pt - 20), color=(0, 0, 0), width=1.0)
            page.draw_line((20, 20), (w_pt - 20, h_pt - 20), color=(0, 0, 0), width=1.0)
        doc.save(path)
    return path


def test_export_to_dxf_short_image_sheet_followed_by_tall_vector_sheet_never_overlaps(tmp_path: Path):
    """Reproduces small 17x11 image sheet followed by large 36x24 vector sheet (L9)."""
    pdf = _make_mixed_size_pdf(
        tmp_path / "small_then_large.pdf",
        [(17 * 72, 11 * 72), (36 * 72, 24 * 72)],
        image_pages={1},
    )
    run = run_import(str(pdf), mode="auto", overrides={"import_text": False})
    out = tmp_path / "small_then_large.dxf"
    export_to_dxf(run.extraction, str(out), ExportOptions(dxf_version="R2010", page_arrangement="spread"))

    doc = ezdxf.readfile(out)
    p1_min_y, p1_max_y = _page_y_bounds(doc, 1)
    p2_min_y, p2_max_y = _page_y_bounds(doc, 2)

    assert p2_max_y < p1_min_y, f"page 2 top ({p2_max_y}) overlaps page 1 bottom ({p1_min_y})"
    # Gap between sheet 1 frame bottom (0) and sheet 2 frame top must be ~20% of sheet 1 height.
    sheet1_h = 11 * 25.4
    assert p2_max_y <= -0.2 * sheet1_h + 1e-3


@pytest.mark.parametrize(
    "arrangement,gap_ratio",
    [
        ("spread", 0.02),
        ("compact", 0.05),
        ("touch", 0.0),
    ],
)
def test_export_to_dxf_alternating_mixed_sizes_stay_disjoint(
    tmp_path: Path, arrangement: str, gap_ratio: float
):
    """Short -> tall -> short -> tall sheets remain strictly disjoint in every non-overlay mode."""
    pdf = _make_mixed_size_pdf(
        tmp_path / f"alt_{arrangement}.pdf",
        [(400, 200), (900, 700), (300, 150), (800, 600)],
    )
    run = run_import(str(pdf), mode="vector", overrides={"import_text": False})
    out = tmp_path / f"alt_{arrangement}.dxf"
    export_to_dxf(
        run.extraction,
        str(out),
        ExportOptions(dxf_version="R2010", page_arrangement=arrangement, page_gap_ratio=gap_ratio),
    )

    doc = ezdxf.readfile(out)
    spans = [_page_y_bounds(doc, pno) for pno in (1, 2, 3, 4)]
    for idx in range(len(spans) - 1):
        upper_min, _upper_max = spans[idx]
        _lower_min, lower_max = spans[idx + 1]
        assert lower_max < upper_min, (
            f"page {idx + 2} top ({lower_max}) overlaps page {idx + 1} bottom ({upper_min}) "
            f"in {arrangement} mode"
        )


def test_export_to_dxf_overlay_arrangement_keeps_pages_at_same_origin(tmp_path: Path):
    pdf = _make_mixed_size_pdf(tmp_path / "overlay.pdf", [(400, 200), (800, 600)])
    run = run_import(str(pdf), mode="vector", overrides={"import_text": False})
    out = tmp_path / "overlay.dxf"
    export_to_dxf(run.extraction, str(out), ExportOptions(dxf_version="R2010", page_arrangement="overlay"))

    doc = ezdxf.readfile(out)
    p1_min_y, p1_max_y = _page_y_bounds(doc, 1)
    p2_min_y, p2_max_y = _page_y_bounds(doc, 2)
    assert p1_min_y >= 0.0 and p2_min_y >= 0.0
    assert p2_max_y > p1_max_y


def test_export_to_dxf_equal_height_pages_preserve_exact_legacy_spacing(tmp_path: Path):
    h_pt = 400.0
    h_mm = h_pt * MM_PER_PT
    pdf = _make_mixed_size_pdf(tmp_path / "equal.pdf", [(600, h_pt), (600, h_pt)])
    run = run_import(str(pdf), mode="vector", overrides={"import_text": False})
    out = tmp_path / "equal.dxf"
    export_to_dxf(run.extraction, str(out), ExportOptions(dxf_version="R2010", page_arrangement="spread"))

    doc = ezdxf.readfile(out)
    p1_min_y, p1_max_y = _page_y_bounds(doc, 1)
    p2_min_y, p2_max_y = _page_y_bounds(doc, 2)
    assert (p1_max_y - p2_max_y) == pytest.approx(1.2 * h_mm, abs=1e-4)
    assert (p1_min_y - p2_min_y) == pytest.approx(1.2 * h_mm, abs=1e-4)


def test_build_dxf_mixed_page_heights_never_overlap():
    short_page = PageData(
        page_number=1,
        width=200.0,
        height=100.0,
        primitives=[Primitive(id=1, type="line", points=[(10.0, 10.0), (190.0, 90.0)])],
    )
    tall_page = PageData(
        page_number=2,
        width=400.0,
        height=300.0,
        primitives=[Primitive(id=2, type="line", points=[(10.0, 10.0), (390.0, 290.0)])],
    )
    doc, _ents, _txts = build_dxf([short_page, tall_page], ImportConfig.auto(), dxf_version="R2010")
    p1_min_y, p1_max_y = _page_y_bounds(doc, 1)
    p2_min_y, p2_max_y = _page_y_bounds(doc, 2)
    assert p1_min_y == pytest.approx(10.0)
    assert p1_max_y == pytest.approx(90.0)
    # Sheet 1 bottom is 0 -> 20% gap = -20 -> sheet 2 top (300) placed at -20 => dy = -320.
    assert p2_max_y == pytest.approx(-30.0)
    assert p2_min_y == pytest.approx(-310.0)
    assert p2_max_y < p1_min_y


def test_export_to_dxf_rotated_180_image_extending_above_page_top_never_overlaps(tmp_path: Path):
    """A 180-degree rotated image extending above page 2's top still clears page 1."""
    pdf = tmp_path / "rot180_image.pdf"
    doc_pdf = fitz.open()
    p1 = doc_pdf.new_page(width=400, height=300)
    p1.draw_rect(fitz.Rect(20, 20, 380, 280), color=(0, 0, 0), width=1.0)
    p2 = doc_pdf.new_page(width=400, height=300)
    p2.draw_rect(fitz.Rect(20, 20, 380, 280), color=(0, 0, 0), width=1.0)
    pix = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 16, 16), 0)
    pix.clear_with(200)
    # Place rotated 180° extending 120 pt above the top of page 2 (negative y in PDF top-down coords).
    p2.insert_image(fitz.Rect(40, -120, 160, 80), pixmap=pix, rotate=180)
    doc_pdf.save(str(pdf))
    doc_pdf.close()

    run = run_import(str(pdf), mode="auto", overrides={"import_text": False})
    out = tmp_path / "rot180.dxf"
    export_to_dxf(run.extraction, str(out), ExportOptions(dxf_version="R2010", page_arrangement="spread"))

    doc = ezdxf.readfile(out)
    p1_min_y, _p1_max_y = _page_y_bounds(doc, 1)
    _p2_min_y, p2_max_y = _page_y_bounds(doc, 2)
    assert p2_max_y < p1_min_y, f"page 2 top ({p2_max_y}) overlapped page 1 bottom ({p1_min_y})"
