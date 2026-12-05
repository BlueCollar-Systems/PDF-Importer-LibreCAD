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
    config._result_status = "success"  # noqa: SLF001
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


def test_large_failure_report_preserves_full_diagnostic_evidence(tmp_path: Path) -> None:
    pdf_path = tmp_path / "sample_fail.pdf"
    pdf = fitz.open()
    pdf.new_page(width=200, height=120)
    pdf.save(str(pdf_path))
    pdf.close()

    total = _LARGE_REPORT_COMPACT_ITEM_THRESHOLD + 5
    text_items = [
        NormalizedText(i + 1, f"F{i}", f"F{i}", page_number=1) for i in range(total)
    ]
    deliveries = [
        {
            "source_id": f"text_span:1:{i + 1}",
            "requested_representation": "text",
            "final_representation": "glyphs",
            # Mirrors pre-verify in-memory state when a post-write stop fires.
            "verified": True,
            "fallback_used": True,
            "failure_reason": "",
            "entity_handles": [f"{i + 100:X}"],
            "attempts": [
                {
                    "attempted_representation": "text",
                    "outcome": "impossible",
                    "reason": "font_substituted",
                    "evidence": {
                        "font_exact_match": False,
                        "native_lff_estimated_pen_envelope": [0, 0, 1, 1],
                        "local_only_diagnostics": {"bulk": "diag"},
                    },
                },
                {
                    "attempted_representation": "glyphs",
                    "outcome": "delivered",
                    "reason": "",
                    "created_entity_handles": [f"{i + 100:X}"],
                    "support_entity_handles": [f"{i + 200:X}"],
                    "referenced_entity_handles": [f"{i + 300:X}"],
                    "evidence": {
                        "font_exact_match": True,
                        "font_source_sha256": "a" * 64,
                        "positioned_character_quads": [[[0, 0], [1, 0], [1, 1], [0, 1]]],
                    },
                },
            ],
        }
        for i in range(total)
    ]

    page = ExtractedPage(
        page_data=PageData(page_number=1, width=200, height=120, text_items=text_items),
        profile=SimpleNamespace(titleblock_likely=False),
        resolved_mode="vector",
    )

    # Case 1: terminal_failure set (even if _result_status were left stale).
    config_tf = ImportConfig.vector()
    config_tf.import_text = True
    config_tf.text_mode = "text"
    config_tf._result_status = "failed"  # noqa: SLF001
    config_tf._text_representation_deliveries = deliveries  # noqa: SLF001
    run_tf = ImportRun(
        extraction=DocumentExtraction(str(pdf_path), pages=[page], requested_mode="vector"),
        config=config_tf,
    )
    fail_report_path = tmp_path / "large_failure_report.json"
    write_import_report(
        run_tf,
        str(fail_report_path),
        elapsed_ms=10.0,
        terminal_failure={"code": "ImportStopped", "message": "post-write check failed"},
    )
    payload_tf = json.loads(fail_report_path.read_text(encoding="utf-8"))
    td_tf = payload_tf["extra"]["text_representation_delivery"]
    assert "large_report_compacted" not in td_tf
    first_tf = td_tf["items"][0]
    assert "positioned_character_quads" in first_tf["attempts"][-1]["evidence"]
    assert first_tf["attempts"][-1]["created_entity_handles"] == ["64"]
    assert first_tf["attempts"][-1]["support_entity_handles"] == ["C8"]
    assert first_tf["attempts"][-1]["referenced_entity_handles"] == ["12C"]
    assert "native_lff_estimated_pen_envelope" in first_tf["attempts"][0]["evidence"]

    # Case 2: _result_status != "success" (e.g. pending_export) without terminal_failure.
    config_pending = ImportConfig.vector()
    config_pending.import_text = True
    config_pending.text_mode = "text"
    config_pending._result_status = "pending_export"  # noqa: SLF001
    config_pending._text_representation_deliveries = deliveries  # noqa: SLF001
    run_pending = ImportRun(
        extraction=DocumentExtraction(str(pdf_path), pages=[page], requested_mode="vector"),
        config=config_pending,
    )
    pending_report_path = tmp_path / "large_pending_report.json"
    write_import_report(run_pending, str(pending_report_path), elapsed_ms=10.0)
    payload_pending = json.loads(pending_report_path.read_text(encoding="utf-8"))
    td_pending = payload_pending["extra"]["text_representation_delivery"]
    assert "large_report_compacted" not in td_pending
    assert "positioned_character_quads" in td_pending["items"][0]["attempts"][-1]["evidence"]


def test_reduced_copy_unicode_whitespace_group_zero_stays_in_sync(tmp_path: Path) -> None:
    dxf_path = tmp_path / "nbsp_code.dxf"
    owner, keep, written = _make_dxf(dxf_path, line_count=20)
    # Replace one group-0 code prefix with NBSP + "0" so Pass 1 and Pass 2
    # must agree on Unicode whitespace stripping instead of desynchronizing.
    text = dxf_path.read_text(encoding="utf-8")
    target = "\n  0\nLINE\n"
    if target not in text:
        target = "\n0\nLINE\n"
    assert target in text
    dxf_path.write_text(text.replace(target, "\n\u00a00\nLINE\n", 1), encoding="utf-8")

    reduced, dropped = exporter._reduced_verification_copy(dxf_path, set(keep), owner)
    try:
        assert dropped == 19
        reopened = ezdxf.readfile(str(reduced))
        assert len(reopened.modelspace()) + dropped == written
    finally:
        reduced.unlink(missing_ok=True)


def test_export_releases_ezdxf_drawing_before_verification_reopen(tmp_path: Path) -> None:
    import gc
    import weakref

    pdf_path = tmp_path / "release_doc.pdf"
    pdf = fitz.open()
    page = pdf.new_page(width=200, height=120)
    page.draw_line((10, 10), (100, 10))
    page.insert_text((20, 40), "HELLO")
    pix = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 8, 8), 0)
    pix.clear_with(128)
    page.insert_image(fitz.Rect(120, 20, 160, 60), pixmap=pix)
    pdf.save(str(pdf_path))
    pdf.close()

    from librecad_pdf_importer.importer import run_import

    run = run_import(str(pdf_path), mode="vector")
    out_dxf = tmp_path / "release_doc.dxf"
    created_drawings: list[weakref.ReferenceType] = []
    alive_at_reopen: list[int] = []
    real_new = ezdxf.new
    real_reopen = exporter._reopen_candidate_for_verification

    def _spy_new(*args, **kwargs):
        drawing = real_new(*args, **kwargs)
        created_drawings.append(weakref.ref(drawing))
        return drawing

    def _spy_reopen(*args, **kwargs):
        gc.collect()
        alive_at_reopen.append(sum(1 for ref in created_drawings if ref() is not None))
        return real_reopen(*args, **kwargs)

    try:
        with (
            patch.object(ezdxf, "new", side_effect=_spy_new),
            patch.object(exporter, "_reopen_candidate_for_verification", side_effect=_spy_reopen),
        ):
            exporter.export_to_dxf(
                run.extraction,
                str(out_dxf),
                exporter.DxfExportOptions(provenance_opts=run.config),
            )
    finally:
        run.close()

    assert len(created_drawings) >= 1
    assert alive_at_reopen == [0]
