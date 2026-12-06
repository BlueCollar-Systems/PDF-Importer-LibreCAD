from pdfcadcore.import_report import (
    ImportReport,
    build_human_summary,
    build_import_contract_ready,
)


def test_incomplete_summary_uses_recorded_omissions_without_a_fidelity_grade():
    for status in ("error", "failed", "cancelled", "partial", "incomplete", "pending", "pending_export"):
        for count, phrase in ((1, "1 source text item was"), (3, "3 source text items were")):
            summary = build_human_summary({
                "result": {"status": status, "primitives": 2},
                "extra": {
                    "diagnostics": {"quality_level": "high"},
                    "text_delivery": {"summary": {"failed_items": count}},
                },
            })
            assert "Import failed" in summary or "Import is incomplete" in summary
            assert f"{phrase} not delivered" in summary
            assert "Overall fidelity:" not in summary
            assert "Vector extraction completed" not in summary


def test_unrecorded_omissions_are_not_inferred_from_fallback():
    for delivery in ({}, {"summary": {"failed_items": 0}}, {"summary": {"failed_items": True}}, None):
        summary = build_human_summary({
            "extra": {"result_status": "partial", "text_delivery": delivery},
            "fallback": {"used": True, "reason": "raster"},
        })
        assert "Import is incomplete" in summary
        assert "not delivered" not in summary


def test_human_summary_reads_large_reports_without_serializing_them(monkeypatch):
    report = ImportReport()

    def unexpected_copy():
        raise AssertionError("human summary serialized the full report")

    monkeypatch.setattr(report, "to_dict", unexpected_copy)
    assert build_human_summary(report).startswith("Imported")


def test_partial_report_cannot_claim_success_in_the_readiness_check():
    report = ImportReport()
    report.result["status"] = "partial"
    checks = build_import_contract_ready(report)
    assert checks["checks"]["result_succeeded"] is False
    assert checks["ready"] is False
