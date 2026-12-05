"""Regression tests for L10: streaming DXF verification and bounded-memory reports."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import ezdxf
import pytest

from librecad_pdf_importer.core.document import DocumentExtraction, ExtractedPage
from librecad_pdf_importer.exporters import dxf_exporter as exporter
from librecad_pdf_importer.importer import (
    ImportRun,
    _LARGE_REPORT_COMPACT_ITEM_THRESHOLD,
    _write_import_report_json_streaming,
    write_import_report,
)
from pdfcadcore.import_config import ImportConfig
from pdfcadcore.import_report import ImportReport
from pdfcadcore.primitives import NormalizedText, PageData

try:
    import pymupdf as fitz
except ImportError:
    import fitz


def _make_dxf(path: Path, line_count: int = 120) -> tuple[str, list[str], int]:
    doc = ezdxf.new("R2010")
    doc.styles.new("BCS Test", dxfattribs={"font": "assets/00112233445566778899aabbccddeeff/fonts/a.ttf"})
    msp = doc.modelspace()
    keep: list[str] = []
    for i in range(line_count):
        ent = msp.add_line((float(i), 0.0), (float(i), 5.0), dxfattribs={"layer": "0"})
        if i == 0:
            keep.append(str(ent.dxf.handle))
    txt = msp.add_text("A", dxfattribs={"layer": "0", "height": 2.5})
    keep.append(str(txt.dxf.handle))
    doc.add_image_def(
        filename="assets/00112233445566778899aabbccddeeff/images/tile.png",
        size_in_pixel=(8, 8),
    )
    owner = str(msp.block_record.dxf.handle)
    written = len(msp)
    doc.saveas(str(path))
    return owner, keep, written


def test_reduced_copy_and_asset_scan_stream_without_read_bytes(tmp_path: Path) -> None:
    dxf_path = tmp_path / "candidate.dxf"
    owner, keep, written = _make_dxf(dxf_path, line_count=120)

    def _forbid_whole_file_read(self: Path, *args, **kwargs):
        raise AssertionError(f"must stream instead of loading whole file {self}")

    with patch.object(Path, "read_bytes", _forbid_whole_file_read), patch.object(
        Path, "read_text", _forbid_whole_file_read
    ):
        images, fonts = exporter._scan_asset_reference_paths(dxf_path)
        reduced, dropped = exporter._reduced_verification_copy(dxf_path, set(keep), owner)

    try:
        assert len(images) == 1 and images[0].endswith("tile.png")
        assert any(f.endswith("a.ttf") for f in fonts)
        assert dropped == 119
        reopened = ezdxf.readfile(str(reduced))
        assert len(reopened.modelspace()) + dropped == written
        assert not reopened.audit().has_errors
    finally:
        reduced.unlink(missing_ok=True)


def test_streaming_report_writer_hashes_without_read_bytes_and_rejects_nonfinite(tmp_path: Path) -> None:
    report_path = tmp_path / "report.json"
    report = ImportReport(
        host={"app": "librecad", "version": "2.2"},
        extra={"count": 42, "nested": [1, 2, 3]},
    )

    def _forbid_read_bytes(self: Path, *args, **kwargs):
        raise AssertionError(f"must hash via streaming instead of read_bytes on {self}")

    with patch.object(Path, "read_bytes", _forbid_read_bytes):
        digest = _write_import_report_json_streaming(report, report_path, compact=True)

    raw_bytes = report_path.read_bytes()
    assert hashlib.sha256(raw_bytes).hexdigest() == digest
    assert b"\n  " not in raw_bytes
    assert json.loads(raw_bytes.decode("utf-8"))["extra"]["count"] == 42

    bad = ImportReport(extra={"bad": float("nan")})
    with pytest.raises(ValueError, match="non-finite"):
        _write_import_report_json_streaming(bad, tmp_path / "bad.json", compact=True)


def test_large_report_compacts_verified_per_char_arrays_and_preserves_unverified(tmp_path: Path) -> None:
    pdf_path = tmp_path / "sample.pdf"
    pdf = fitz.open()
    pdf.new_page(width=200, height=120)
    pdf.save(str(pdf_path))
    pdf.close()

    total = _LARGE_REPORT_COMPACT_ITEM_THRESHOLD + 5
    text_items = [
        NormalizedText(i + 1, f"T{i}", f"T{i}", page_number=1) for i in range(total)
    ]
    deliveries = []
    for i in range(total):
        is_failed = i == total - 1
        deliveries.append(
            {
                "source_id": f"text_span:1:{i + 1}",
                "requested_representation": "text",
                "final_representation": "raster" if is_failed else "glyphs",
                "verified": not is_failed,
                "fallback_used": True,
                "failure_reason": "synthetic_test_unverified" if is_failed else "",
                "entity_handles": [f"{i + 100:X}"],
                "attempts": [
                    {
                        "attempted_representation": "text",
                        "outcome": "impossible",
                        "reason": "font_substituted",
                        "evidence": {
                            "font_exact_match": False,
                            "native_lff_estimated_pen_envelope": [0, 0, 1, 1],
                            "local_only_diagnostics": {"bulk": "x" * 200},
                            "host_limit": True,
                        },
                    },
                    {
                        "attempted_representation": "raster" if is_failed else "glyphs",
                        "outcome": "failed" if is_failed else "delivered",
                        "reason": "synthetic_test_unverified" if is_failed else "",
                        "evidence": {
                            "font_exact_match": True,
                            "font_source_sha256": "a" * 64,
                            "positioned_layout_sha256": "b" * 64,
                            "positioned_character_count": 3,
                            "font_source_character_bindings": [{"c": "T", "program_sha256": "a" * 64}] * 3,
                            "positioned_character_quads": [[[0, 0], [1, 0], [1, 1], [0, 1]]] * 3,
                            "positioned_pretranslation_character_quads": [[[0, 0], [1, 0], [1, 1], [0, 1]]] * 3,
                            "source_character_affine_metrics": [[12.0, 1.0, -0.2, 0]] * 3,
                        },
                    },
                ],
            }
        )

    page = ExtractedPage(
        page_data=PageData(page_number=1, width=200, height=120, text_items=text_items),
        profile=SimpleNamespace(titleblock_likely=False),
        resolved_mode="vector",
    )
    config = ImportConfig.vector()
    config.import_text = True
    config.text_mode = "text"
    config._text_representation_deliveries = deliveries  # noqa: SLF001
    run = ImportRun(
        extraction=DocumentExtraction(str(pdf_path), pages=[page], requested_mode="vector"),
        config=config,
    )
    report_path = tmp_path / "large_import_report.json"
    write_import_report(run, str(report_path), elapsed_ms=10.0)

    # In-memory deliveries on config were not mutated.
    assert "positioned_character_quads" in deliveries[0]["attempts"][-1]["evidence"]

    raw_bytes = report_path.read_bytes()
    assert b"\n  " not in raw_bytes  # compact JSON for large reports
    payload = json.loads(raw_bytes.decode("utf-8"))
    td = payload["extra"]["text_representation_delivery"]
    assert td["large_report_compacted"] is True
    assert len(td["items"]) == total

    verified_item = td["items"][0]
    assert verified_item["verified"] is True
    assert verified_item["final_representation"] == "glyphs"
    assert verified_item["attempts"][0]["evidence"]["evidence_compacted"] is True
    assert "native_lff_estimated_pen_envelope" not in verified_item["attempts"][0]["evidence"]
    assert verified_item["attempts"][0]["evidence"]["host_limit"] is True
    final_ev = verified_item["attempts"][-1]["evidence"]
    assert final_ev["per_character_evidence_compacted"] is True
    assert final_ev["font_source_sha256"] == "a" * 64
    assert final_ev["positioned_layout_sha256"] == "b" * 64
    assert "positioned_character_quads" not in final_ev

    # Unverified/raster item keeps 100% raw diagnostic evidence.
    failed_item = td["items"][-1]
    assert failed_item["verified"] is False
    assert "positioned_character_quads" in failed_item["attempts"][-1]["evidence"]
    assert "native_lff_estimated_pen_envelope" in failed_item["attempts"][0]["evidence"]
