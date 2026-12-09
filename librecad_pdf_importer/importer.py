"""Mode-driven import orchestration for LibreCAD PDF importer (BCS-ARCH-001)."""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sys
from collections.abc import Iterable, Mapping
from dataclasses import asdict as dataclass_asdict, dataclass, fields as dataclass_fields, is_dataclass, replace
from pathlib import Path
from typing import Any, Dict, Optional

from pdfcadcore.atomic_io import AtomicWriteError, _extended_path, _temporary_name
from pdfcadcore.import_bounds import compute_import_bounds
from pdfcadcore.import_config import ImportConfig
from pdfcadcore.import_report import (
    _require_finite_json_numbers,
    build_actual_text_entity_types,
    build_human_summary,
    build_import_report,
)
from pdfcadcore.model3d_intent import analyze_model3d_intent

from .core.document import DocumentExtraction, ExtractionOptions, extract_document


@dataclass
class ImportRun:
    extraction: DocumentExtraction
    config: ImportConfig
    import_report_path: Optional[str] = None

    def close(self) -> None:
        """Release importer-owned temporary assets; safe to call repeatedly."""
        self.extraction.cleanup_temporary_assets()

    def __enter__(self) -> "ImportRun":
        return self

    def __exit__(self, _exc_type, _exc, _traceback) -> None:
        self.close()


_LARGE_REPORT_COMPACT_ITEM_THRESHOLD = 1000
_BULK_PER_CHAR_EVIDENCE_KEYS = frozenset(
    {
        "font_source_character_bindings",
        "positioned_character_quads",
        "positioned_pretranslation_character_quads",
        "positioned_character_origins",
        "positioned_pretranslation_character_origins",
        "positioned_character_local_bboxes",
        "positioned_character_rotations",
        "positioned_character_text",
        "positioned_source_glyph_ids",
        "positioned_source_glyph_names",
        "source_character_affine_metrics",
        "glyph_definition_names",
        "glyph_definition_geometry_sha256",
        "local_only_diagnostics",
    }
)
_SUPERSEDED_ATTEMPT_KEEP_EVIDENCE_KEYS = frozenset(
    {
        "source_font_name",
        "resolved_font_family",
        "font_exact_match",
        "font_resolution_source",
        "font_resolution_reason",
        "font_source_sha256",
        "font_asset_sha256",
        "font_item_impossibility_proven",
        "font_failure_proof_category",
        "item_specific_proven_impossible",
        "host_limit",
        "page_number",
        "importer_identity",
        "fallback_authorized_for_this_item",
        "parent_native_font_substituted",
    }
)


def _compact_verified_text_delivery_item(item: Any) -> Any:
    """Compact bulk per-character coordinate arrays on an already-verified item.

    Only called on large multi-sheet reports for successful exports
    (``terminal_failure is None`` and ``_result_status == "success"``) after
    the DXF verification pass has already proved every serialized entity.
    Unverified, failed, or raster items are returned untouched so full
    diagnostic evidence is always preserved.
    """
    if (
        not isinstance(item, dict)
        or item.get("verified") is not True
        or item.get("failure_reason")
        or str(item.get("final_representation") or "").strip().lower() == "raster"
    ):
        return item
    attempts = item.get("attempts")
    if not isinstance(attempts, list) or not attempts:
        return item
    last_index = len(attempts) - 1
    compacted_attempts = []
    for index, attempt in enumerate(attempts):
        if not isinstance(attempt, dict):
            compacted_attempts.append(attempt)
            continue
        evidence = attempt.get("evidence")
        if not isinstance(evidence, dict):
            compacted_attempts.append(attempt)
            continue
        if index < last_index:
            slim_evidence = {
                k: v for k, v in evidence.items() if k in _SUPERSEDED_ATTEMPT_KEEP_EVIDENCE_KEYS
            }
            slim_evidence["evidence_compacted"] = True
        else:
            slim_evidence = {
                k: v for k, v in evidence.items() if k not in _BULK_PER_CHAR_EVIDENCE_KEYS
            }
            if len(slim_evidence) < len(evidence):
                slim_evidence["per_character_evidence_compacted"] = True
        compacted_attempt = dict(attempt)
        for dup_handle_key in (
            "created_entity_handles",
            "support_entity_handles",
            "referenced_entity_handles",
        ):
            if isinstance(compacted_attempt.get(dup_handle_key), list):
                compacted_attempt[f"{dup_handle_key}_count"] = len(
                    compacted_attempt.pop(dup_handle_key)
                )
        compacted_attempt["evidence"] = slim_evidence
        compacted_attempts.append(compacted_attempt)
    compacted = dict(item)
    compacted["attempts"] = compacted_attempts
    search_text = compacted.get("search_text")
    if isinstance(search_text, dict) and search_text.get("status") == "written":
        compacted["search_text"] = {
            k: search_text[k]
            for k in ("status", "handle", "layer", "content", "verified")
            if k in search_text
        }
    return compacted


def _json_report_default(obj: Any) -> Any:
    if is_dataclass(obj) and not isinstance(obj, type):
        return dataclass_asdict(obj)
    raise TypeError(f"Object of type {type(obj).__name__} is not JSON serializable")


def _write_import_report_json_streaming(
    report: Any,
    output_path: str | Path,
    *,
    compact: bool = False,
) -> str:
    """Stream-serialize ``report`` atomically with bounded memory and verify SHA-256."""
    payload = {f.name: getattr(report, f.name) for f in dataclass_fields(report)}
    _require_finite_json_numbers(payload)

    encoder = json.JSONEncoder(
        indent=None if compact else 2,
        sort_keys=False,
        allow_nan=False,
        separators=(",", ":") if compact else None,
        default=_json_report_default,
    )

    logical = Path(output_path)
    target = _extended_path(logical)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise AtomicWriteError(
            f"could not create directory for {logical}: {exc}"
        ) from exc

    temporary = target.with_name(_temporary_name(logical.name))
    write_hash = hashlib.sha256()
    try:
        try:
            with temporary.open("xb", buffering=1024 * 1024) as stream:
                buf: list[bytes] = []
                buffered_bytes = 0
                for chunk in encoder.iterencode(payload):
                    encoded = chunk.encode("utf-8")
                    write_hash.update(encoded)
                    buf.append(encoded)
                    buffered_bytes += len(encoded)
                    if buffered_bytes >= 262_144:
                        stream.write(b"".join(buf))
                        buf.clear()
                        buffered_bytes = 0
                buf.append(b"\n")
                write_hash.update(b"\n")
                stream.write(b"".join(buf))
                buf.clear()
                stream.flush()
                os.fsync(stream.fileno())
            expected_digest = write_hash.hexdigest()
            verify_hash = hashlib.sha256()
            with temporary.open("rb", buffering=1024 * 1024) as verify_stream:
                for block in iter(lambda: verify_stream.read(1024 * 1024), b""):
                    verify_hash.update(block)
            if verify_hash.hexdigest() != expected_digest:
                raise OSError(f"atomic write byte verification failed: {logical}")
            temporary.replace(target)
            return expected_digest
        except OSError as exc:
            raise AtomicWriteError(f"could not publish {logical}: {exc}") from exc
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass


def _pymupdf_version() -> str:
    try:
        import pymupdf as fitz  # type: ignore
    except ImportError:
        import fitz  # type: ignore
    return str(getattr(fitz, "__version__", "") or "")


def _importer_version() -> str:
    try:
        from pdf2dxf import __version__

        return str(__version__ or "")
    except (ImportError, AttributeError):
        return ""


def _normalized_text_mode(text_mode: Any) -> str:
    mode = str(text_mode or "text").strip().lower()
    return "3d_text" if mode == "text3d" else mode


def _delivery_item_has_persisted_output(item: Any) -> bool:
    """Accept an entity or an exact, verified Raster zero-ink omission."""

    if not isinstance(item, dict) or item.get("verified") is not True:
        return False
    if any(str(handle) for handle in list(item.get("entity_handles") or [])):
        return True
    if _normalized_text_mode(item.get("final_representation")) != "raster":
        return False
    attempts = item.get("attempts")
    if not isinstance(attempts, list) or not attempts:
        return False
    terminal = attempts[-1]
    if not isinstance(terminal, dict):
        return False
    evidence = terminal.get("evidence")
    return bool(
        terminal.get("attempted_representation") == "raster"
        and terminal.get("outcome") == "verified"
        and terminal.get("type_verified") is True
        and terminal.get("visual_verified") is True
        and terminal.get("cleanup_verified") is True
        and isinstance(evidence, dict)
        and evidence.get("visible_ink_expected") is False
        and evidence.get("zero_ink_verified") is True
        and evidence.get("zero_ink_omitted") is True
    )


def _text_mode_fallback_for_report(config: ImportConfig, text_source_spans: int) -> Optional[Dict[str, Any]]:
    """Return the real text substitution record accumulated during export.

    Delivery must come from exporter evidence. Requested-mode strings and a
    generic host capability statement are never sufficient to manufacture a
    fallback claim.
    """
    if not bool(getattr(config, "import_text", False)):
        return None
    requested = _normalized_text_mode(
        getattr(
            config,
            "_export_requested_text_mode",
            getattr(config, "text_mode", "text"),
        )
    )

    deliveries = list(
        getattr(config, "_text_representation_deliveries", []) or []
    )
    fallbacks = [
        item
        for item in deliveries
        if isinstance(item, dict)
        and item.get("verified") is True
        and item.get("fallback_used") is True
        and _normalized_text_mode(item.get("requested_representation")) == requested
        and str(item.get("final_representation") or "").strip()
    ]
    if fallbacks:
        # The report describes the complete delivered drawing. A zero-ink
        # whitespace item may use TEXT while every visible item stays in the
        # requested outline mode; reporting only the fallback subset wrongly
        # claims that the whole drawing was converted to editable text.
        delivered_types = {
            str(item.get("final_representation") or "").strip()
            for item in deliveries
            if isinstance(item, dict)
            and item.get("verified") is True
            and _normalized_text_mode(item.get("requested_representation")) == requested
            and str(item.get("final_representation") or "").strip()
        }
        delivered = (
            next(iter(delivered_types))
            if len(delivered_types) == 1
            else "mixed"
        )
        reason = (
            "structural_representations_failed_verification"
            if delivered == "raster"
            else (
                "text2path_failed"
                if requested in {"glyphs", "geometry", "outlines"}
                and delivered == "labels"
                else "requested_representation_failed_verification"
            )
        )
        return {
            "requested": requested,
            "delivered": delivered,
            "reason": reason,
            "count": len(fallbacks),
        }

    records = list(getattr(config, "_text_mode_fallbacks", []) or [])
    matching = [
        record
        for record in records
        if isinstance(record, dict)
        and _normalized_text_mode(record.get("requested")) == requested
        and str(record.get("delivered") or "").strip()
        and str(record.get("reason") or "").strip()
    ]
    if not matching:
        return None

    first = matching[0]
    return {
        "requested": requested,
        "delivered": str(first.get("delivered") or "").strip(),
        "reason": str(first.get("reason") or "").strip(),
        "count": sum(max(0, int(record.get("count", 0) or 0)) for record in matching),
    }


def _resolved_scale_record(rs: Any) -> Optional[Dict[str, Any]]:
    if not rs:
        return None
    return {
        "factor": rs.factor,
        "notation": rs.notation,
        "source": rs.source,
        "confidence": rs.confidence,
        "fallback_reason": rs.fallback_reason,
    }


def most_confident_scale(candidates: Iterable[Any]) -> Optional[Dict[str, Any]]:
    """The first, most confident resolved-scale record (confidence > 0), or None.

    Records that are missing or malformed (for example a page record written
    before the scale was kept) are skipped.
    """
    best: Optional[Dict[str, Any]] = None
    for candidate in candidates:
        if not isinstance(candidate, Mapping):
            continue
        try:
            confidence = float(candidate.get("confidence") or 0)
        except (TypeError, ValueError):
            continue
        if confidence > 0 and (
            best is None or confidence > float(best.get("confidence", 0) or 0)
        ):
            best = dict(candidate)
    return best


def best_resolved_scale(pages: Iterable[Any]) -> Optional[Dict[str, Any]]:
    """The scale the import report carries: the most confident page's."""
    return most_confident_scale(
        _resolved_scale_record(page.page_data.resolved_scale) for page in pages
    )


def page_resolved_scales(pages: Iterable[Any]) -> list[Dict[str, Any]]:
    """Each extracted page's one-based number and its scale record (None when none).

    A set often mixes scales from sheet to sheet, so one "best" scale cannot
    say which sheets a Scale value draws at real size; this list can.
    """
    return [
        {
            "page": int(page.page_data.page_number),
            "resolved_scale": _resolved_scale_record(page.page_data.resolved_scale),
        }
        for page in pages
    ]


def image_delivery_after_r12(
    image_delivery: Any, r12_pictures_omitted: Iterable[Mapping[str, Any]]
) -> Any:
    """``image_delivery`` with the pictures DXF R12 left out taken off "placements".

    The extraction counts every picture it hands the exporter. DXF R12 cannot
    hold one, so each is left out and only its outline is drawn; counting it as
    placed would say the DXF holds a picture it does not. The left-out count is
    kept beside it as ``omitted_r12`` (per page and in total).
    """
    omitted_by_page: Dict[int, int] = {}
    for row in r12_pictures_omitted or ():
        page = int(row.get("source_page_number") or 0)
        omitted_by_page[page] = omitted_by_page.get(page, 0) + int(row.get("pictures") or 0)
    total_omitted = sum(omitted_by_page.values())
    if not total_omitted or not isinstance(image_delivery, Mapping):
        return image_delivery
    per_page = []
    for entry in list(image_delivery.get("per_page") or ()):
        entry = dict(entry)
        omitted = omitted_by_page.get(int(entry.get("page") or 0), 0)
        if omitted:
            entry["placements"] = max(0, int(entry.get("placements") or 0) - omitted)
            entry["omitted_r12"] = omitted
        per_page.append(entry)
    result = dict(image_delivery)
    result["placements"] = max(0, int(image_delivery.get("placements") or 0) - total_omitted)
    result["omitted_r12"] = total_omitted
    result["per_page"] = per_page
    return result


# Below this the scale is reported but not offered to the user (README rule).
SCALE_TRUST_CONFIDENCE = 0.70
_SCALE_LABEL_PREFIX = re.compile(r"^\s*(?:SCALE|SCL\.?|SC\.?)\s*[:=]?\s*", re.I)
# How to draw each scale's sheets at real size when the sheets differ.
SPLIT_BY_SCALE_GUI = (
    "convert each scale's pages on their own: put those pages in the Pages box "
    "and that number in Scale, and pick a new Output DXF name"
)
SPLIT_BY_SCALE_CLI = (
    "convert each scale's pages on their own with --pages and that --scale "
    "number, into a new output file"
)
# Page ranges named in one scale line; the rest are counted (each page report has its scale).
_MAX_PAGE_RANGES = 12


def _trusted_scale(resolved_scale: Any) -> Optional[tuple[float, float, str]]:
    """(factor, confidence, notation) of a scale worth telling the user, else None.

    Trusted means confidence >= 0.70, a real scale (not 1:1) and not the
    no-scale fallback.
    """
    if not isinstance(resolved_scale, Mapping):
        return None
    try:
        factor = float(resolved_scale.get("factor") or 0)
        confidence = float(resolved_scale.get("confidence") or 0)
    except (TypeError, ValueError):
        return None
    if (
        not math.isfinite(confidence)
        or confidence < SCALE_TRUST_CONFIDENCE
        or str(resolved_scale.get("fallback_reason") or "") == "no_scale_detected"
        or not math.isfinite(factor)
        or factor <= 0
        or math.isclose(factor, 1.0, rel_tol=1e-9)
    ):
        return None
    notation = _SCALE_LABEL_PREFIX.sub("", str(resolved_scale.get("notation") or "")).strip()
    return factor, min(confidence, 1.0), notation or f"1:{factor:g}"


def _page_list(pages: list[int]) -> str:
    """'page 3' or 'pages 1-3, 5', written the way the Pages box takes them."""
    ranges: list[list[int]] = []
    for page in sorted(set(pages)):
        if ranges and page == ranges[-1][1] + 1:
            ranges[-1][1] = page
        else:
            ranges.append([page, page])
    parts = [str(first) if first == last else f"{first}-{last}" for first, last in ranges]
    text = ", ".join(parts[:_MAX_PAGE_RANGES])
    if len(parts) > _MAX_PAGE_RANGES:
        shown = sum(last - first + 1 for first, last in ranges[:_MAX_PAGE_RANGES])
        text += f" and {len(set(pages)) - shown} more"
    return ("page " if len(set(pages)) == 1 else "pages ") + text


def _is_or_are(pages: list[int]) -> str:
    return "is" if len(set(pages)) == 1 else "are"


def _scale_groups(entries: list[tuple[Any, Any]]) -> tuple[list[Dict[str, Any]], bool]:
    """Trusted scales grouped by factor (first page first), and whether every page has one."""
    groups: list[Dict[str, Any]] = []
    trusted_pages = 0
    for page, record in entries:
        trusted = _trusted_scale(record)
        if trusted is None:
            continue
        trusted_pages += 1
        factor, confidence, notation = trusted
        group = next(
            (item for item in groups if math.isclose(item["factor"], factor, rel_tol=1e-6)),
            None,
        )
        if group is None:
            group = {"factor": factor, "confidence": 0.0, "notation": notation, "pages": []}
            groups.append(group)
        if confidence > group["confidence"]:
            group["confidence"], group["notation"] = confidence, notation
        if isinstance(page, int) and not isinstance(page, bool):
            group["pages"].append(page)
    return groups, trusted_pages == len(entries)


def drawing_scale_line(
    resolved_scale: Any,
    user_scale: float,
    how_to_rescale: str = "put {factor} in Scale and convert again",
    page_scales: Optional[Iterable[Any]] = None,
    how_to_split: str = SPLIT_BY_SCALE_GUI,
) -> str:
    """One plain line about the drawing scale found on the sheets, or ''.

    Said only for a trusted scale (confidence >= 0.70) that is not 1:1. The DXF
    is drawn in millimetres at paper size times *user_scale*, the same for
    every page. *page_scales* (``{"page", "resolved_scale"}`` per converted
    page) lets the line name the pages a scale was found on, and say so
    plainly when the sheets differ: then no single Scale draws the whole DXF
    at real size, and the line never claims it does. Without it,
    *resolved_scale* is taken to be every page's scale.
    """
    try:
        user = float(user_scale)
    except (TypeError, ValueError):
        return ""
    if page_scales is None:
        entries: list[tuple[Any, Any]] = [(None, resolved_scale)]
    else:
        entries = [
            (entry.get("page"), entry.get("resolved_scale"))
            for entry in page_scales
            if isinstance(entry, Mapping)
        ]
    groups, every_page_trusted = _scale_groups(entries)
    if not groups:
        return ""
    if math.isclose(user, 1.0, rel_tol=1e-9):
        size = "paper size"
    else:
        size = f"{user:g} times paper size"

    if len(groups) == 1:
        group = groups[0]
        factor, pages = group["factor"], group["pages"]
        # Name the pages when some converted pages have no trusted scale.
        named = not every_page_trusted and bool(pages)
        where = f" on {_page_list(pages)}" if named else ""
        found = (
            f"Drawing scale found{where}: {group['notation']} "
            f"({group['confidence'] * 100:.0f}% sure)."
        )
        if math.isclose(user, factor, rel_tol=1e-6):
            subject = f"{_page_list(pages)} {_is_or_are(pages)}" if named else "this DXF is"
            return f"{found} Scale is {user:g}, so {subject} at real size (millimetres)."
        advice = how_to_rescale.format(factor=f"{factor:g}")
        target = f"to draw {_page_list(pages)} at real size" if named else "to draw at real size"
        return f"{found} This DXF is at {size} (millimetres); {target} {advice}."

    # Sheets at different scales: one Scale value cannot fit them all.
    found = "; ".join(
        f"{group['notation']}"
        + (f" on {_page_list(group['pages'])}" if group["pages"] else "")
        + f" (Scale {group['factor']:g})"
        for group in groups
    )
    head = f"Drawing scales differ by sheet: {found}."
    matching = next(
        (group for group in groups if math.isclose(user, group["factor"], rel_tol=1e-6)),
        None,
    )
    if matching is not None:
        pages = matching["pages"]
        which = (
            f"{_page_list(pages)} {_is_or_are(pages)}"
            if pages
            else f"the {matching['notation']} sheets are"
        )
        return (
            f"{head} Scale is {user:g}, so only {which} at real size (millimetres). "
            f"To draw the other sheets at real size, {how_to_split}."
        )
    return (
        f"{head} This DXF is at {size} (millimetres). "
        f"To draw the sheets at real size, {how_to_split}."
    )


def _source_dash_report(qualification: dict, verified_export: Optional[tuple]) -> dict:
    if verified_export is None:
        return {**qualification, "status": "source_qualification_only"}

    mapped, exact_by_page = verified_export
    totals = {"exact": 0, "approximate": 0, "mapping_disabled": 0}
    pages = []
    for page in qualification["per_page"]:
        number = page["page"]
        candidates = set(page["exact_straight_source_ids"]) | set(page["native_linetype_source_ids"])
        exact = sorted(exact_by_page.get(number, ()))
        remaining = sorted(candidates.difference(exact))
        counts = {
            "exact": len(exact),
            "approximate": len(remaining) if mapped else 0,
            "mapping_disabled": 0 if mapped else len(remaining),
        }
        for key, count in counts.items():
            totals[key] += count
        pages.append({
            "page": number,
            "counts": counts,
            "exact_straight_source_ids": exact,
            "native_linetype_source_ids": remaining if mapped else [],
            "mapping_disabled_source_ids": [] if mapped else remaining,
        })
    return {
        "status": "verified_export",
        "mapping_enabled": mapped,
        "counts": totals,
        "per_page": pages,
        "scope": "Exact counts cover source-phased dash intervals verified in the saved DXF. "
                 "Approximate strokes use the host linetype fallback. The mapping-disabled count "
                 "covers source dashes exported with dash mapping turned off.",
    }


def write_import_report(
    run: ImportRun,
    output_path: str,
    *,
    importer_version: Optional[str] = None,
    host_version: str = "",
    elapsed_ms: float = 0.0,
    performance_phases: Optional[Dict[str, float]] = None,
    helper_timings_ms: Optional[Dict[str, float]] = None,
    terminal_failure: Optional[Dict[str, Any]] = None,
    source_dash_counts: Optional[dict[str, int]] = None,
) -> str:
    """Emit bcs.import_report/1.1 JSON for one import run.

    ``terminal_failure`` (see :func:`terminal_failure_record`) is what stopped a
    failed export; a failure report without it says "failed" and never why.
    """
    extraction = run.extraction
    report_path = Path(output_path)
    artifact_stem = report_path.stem
    pages = extraction.pages
    layer_names: set[str] = set()
    resolved_scale = best_resolved_scale(pages)
    scale_hints = {
        "title_block_detected": False,
        "dimension_count": 0,
        "alternate_scale_factors": [],
    }
    alternate_factors: set[float] = set()
    for page in pages:
        layer_names.update(page.page_data.layers or [])
        rs = page.page_data.resolved_scale
        if rs and rs.factor and rs.confidence > 0:
            alternate_factors.add(float(rs.factor))
        profile = getattr(page, "profile", None)
        if profile and getattr(profile, "titleblock_likely", False):
            scale_hints["title_block_detected"] = True

    bounds = None
    page_data = [p.page_data for p in pages]
    if page_data:
        bounds_obj = compute_import_bounds(page_data)
        if bounds_obj is not None:
            bounds = [round(v, 1) for v in bounds_obj.as_tuple()]

    text_items = [
        txt
        for page in pages
        for txt in (page.page_data.text_items or [])
    ]
    text_source_spans = len(text_items)
    text_glyph_estimate = sum(len(str(getattr(txt, "text", "") or "")) for txt in text_items)

    raster_delivery_failure = next(
        (page for page in pages if bool(getattr(page, "raster_fallback_failed", False))),
        None,
    )
    raster_fallback_pages = [
        page
        for page in pages
        if (page.resolved_mode or "") in {"raster", "hybrid"}
        and "fallback" in str(page.resolved_reason or "").lower()
    ]
    # Raster is an exact outcome when the user requested Raster or Auto chose
    # it as the appropriate page strategy. It is a fallback only when the
    # extraction record identifies a real failed/secondary transition. A
    # hybrid page counts too when a page picture was laid under its lines
    # because the extractor missed ink (its reason says "fallback").
    fallback_used = bool(raster_fallback_pages) or raster_delivery_failure is not None
    fallback_reason = (
        getattr(raster_delivery_failure, "resolved_reason", None)
        if raster_delivery_failure is not None
        else None
    ) or next((p.resolved_reason for p in raster_fallback_pages), None)
    # DXF R12 cannot hold pictures. Each one was left out (its outline drawn on
    # P###_PICTURES_OMITTED_R12) instead of losing the whole file: a step-down,
    # so it is a fallback, a warning, and named in the human summary.
    r12_pictures_omitted = [
        dict(row) for row in getattr(run.config, "_r12_pictures_omitted", ()) or ()
    ]
    r12_picture_count = sum(int(row.get("pictures") or 0) for row in r12_pictures_omitted)
    if r12_picture_count:
        from .exporters.dxf_exporter import r12_picture_warning_line

        fallback_used = True
        r12_reason = "pictures_omitted_r12: " + r12_picture_warning_line(
            r12_pictures_omitted
        )
        fallback_reason = f"{fallback_reason}; {r12_reason}" if fallback_reason else r12_reason

    from pdfcadcore.fitz_loader import sample_process_mb

    phases = dict(performance_phases or {})
    if elapsed_ms > 0 and "total_ms" not in phases:
        phases["total_ms"] = float(elapsed_ms)

    clip_fill_delivery = extraction.clip_fill_delivery()
    clip_fill_warnings = clip_fill_delivery["dropped"] + clip_fill_delivery["approximated"]
    # Text spans a font delivered as raw glyph codes. A span whose characters
    # were proven is a clean delivery; only an unproven one warns.
    glyph_code_delivery = extraction.glyph_code_delivery()
    glyph_code_warnings = int(glyph_code_delivery["unproven"])
    extraction_summary = extraction.summary()
    result_status = str(getattr(run.config, "_result_status", "pending_export"))
    dash_export = None
    if result_status == "success" and not terminal_failure:
        dash_export = getattr(run.config, "_source_dash_export", None)
    extra = {
        "result_status": result_status,
        "resolved_scale": resolved_scale,
        "scale_hints": {
            **scale_hints,
            "alternate_scale_factors": sorted(alternate_factors),
        },
        "auto_mode": extraction_summary.get("auto_mode"),
        # Pictures DXF R12 left out are not placed: never counted as placements.
        "image_delivery": image_delivery_after_r12(
            extraction_summary.get("image_delivery"), r12_pictures_omitted
        ),
        "final_rect_paint_delivery": list(getattr(run.config, "_final_rect_paint_deliveries", ()) or ()),
        "source_unpainted_text": list(getattr(run.config, "_source_unpainted_text", ()) or ()),
        "clip_fill_delivery": clip_fill_delivery,
        "source_dash_delivery": _source_dash_report(extraction_summary["source_dash_delivery"], dash_export),
        "source_stroke_ink_delivery": list(getattr(run.config, "_source_capsule_deliveries", ()) or ()),
        "source_blend_display_delivery": list(getattr(run.config, "_nontext_composite_deliveries", ()) or ()),
        # Source colours the exporter delivered as exact black (LibreCAD draws
        # only exact black in its foreground colour), with counts per page.
        "ink_color_delivery": list(getattr(run.config, "_ink_color_deliveries", ()) or ()),
        "source_stroke_ink_plan": extraction_summary.get("source_stroke_ink_plan"),
        "model_3d_intent": analyze_model3d_intent(
            text_items,
            host_supports_3d=False,
        ).to_dict(),
        "model_3d": {
            "supported": False,
            "enabled": False,
            "mode": "off",
            "solids_created": 0,
            "skipped_reason": (
                "LibreCAD is a 2D DXF host and cannot verify generated solid "
                "geometry; the item representation ladder remains responsible "
                "for the closest verified LibreCAD outcome."
            ),
        },
    }
    requested_text_mode = _normalized_text_mode(
        getattr(run.config, "_export_requested_text_mode", run.config.text_mode)
    )
    delivered_text_entity_counts = dict(
        getattr(run.config, "_delivered_text_entity_counts", {}) or {}
    )
    delivered_image_count = int(
        getattr(run.config, "_delivered_image_count", 0) or 0
    )
    text_representation_deliveries = list(
        getattr(run.config, "_text_representation_deliveries", []) or []
    )
    # One unverifiable text item no longer costs the sheet, so it must be loud
    # here instead: listed (bounded), counted, and counted as a warning.
    from .exporters.dxf_exporter import degraded_text_items, searchable_text_companions

    degraded_text = degraded_text_items(text_representation_deliveries)
    text_degrade_warnings = int(degraded_text["total"])
    # Hidden search-text companions certify nothing; one that failed or did not
    # reach the file as written is a warning, never the item's verified flag.
    search_text = dict(
        getattr(run.config, "_searchable_text_companions", None)
        or searchable_text_companions(text_representation_deliveries, enabled=False)
    )
    search_text_warnings = int(search_text["failed"]) + int(search_text["mismatch"])
    # A dropped item is in the report, not in the drawing: never a text entity.
    delivered_text_count = max(0, extraction.text_count - int(degraded_text["dropped"]))
    expected_text_source_ids = {
        f"text_span:{int(getattr(item, 'page_number', 0) or 0)}:"
        f"{getattr(item, 'id', '')}"
        for item in text_items
        if str(getattr(item, "id", "") or "").strip()
    }
    delivery_records_well_formed = bool(text_representation_deliveries) and all(
        isinstance(item, dict) for item in text_representation_deliveries
    )
    delivered_source_ids_for_gate = [
        str(item.get("source_id") or "")
        for item in text_representation_deliveries
        if isinstance(item, dict)
    ]
    delivered_handles_for_gate = [
        str(handle)
        for item in text_representation_deliveries
        if isinstance(item, dict)
        for handle in list(item.get("entity_handles") or [])
        if str(handle)
    ]
    text_delivery_verified = bool(
        delivery_records_well_formed
        and len(text_representation_deliveries) == text_source_spans
        and len(delivered_source_ids_for_gate)
        == len(set(delivered_source_ids_for_gate))
        and set(delivered_source_ids_for_gate) == expected_text_source_ids
        and len(delivered_handles_for_gate) == len(set(delivered_handles_for_gate))
        and all(
            item.get("verified") is True
            and bool(item.get("final_representation"))
            and _delivery_item_has_persisted_output(item)
            for item in text_representation_deliveries
        )
    )
    delivered_font_rendered = None
    if delivered_text_entity_counts:
        try:
            delivered_font_rendered = bool(
                int(delivered_text_entity_counts.get("dxf_text", 0) or 0)
            )
        except (TypeError, ValueError):
            delivered_font_rendered = None
    if run.config.import_text and requested_text_mode != "none":
        extra["actual_text_entity_types"] = build_actual_text_entity_types(
            host_app="librecad",
            text_mode=requested_text_mode,
            count=delivered_text_count,
            font_rendered=delivered_font_rendered,
            examples=[
                str(getattr(txt, "text", "") or "")[:20]
                for txt in text_items[:3]
                if str(getattr(txt, "text", "") or "").strip()
            ],
            # Supplying an empty mapping is intentional and fail-closed: no
            # exporter evidence means no actual entity may be inferred.
            delivered_counts=delivered_text_entity_counts,
        )
        verified_final_modes = {
            _normalized_text_mode(item.get("final_representation"))
            for item in text_representation_deliveries
            if isinstance(item, dict)
            and item.get("verified") is True
            and item.get("final_representation")
        }
        if len(verified_final_modes) == 1:
            extra["actual_text_entity_types"]["entity_type"] = next(
                iter(verified_final_modes)
            )
        elif len(verified_final_modes) > 1:
            extra["actual_text_entity_types"]["entity_type"] = "mixed"
        source_ids = [
            str(item.get("source_id") or "")
            for item in text_representation_deliveries
            if isinstance(item, dict) and str(item.get("source_id") or "")
        ]
        entity_handles = [
            str(handle)
            for item in text_representation_deliveries
            if isinstance(item, dict)
            for handle in list(item.get("entity_handles") or [])
            if str(handle)
        ]
        support_entity_handles = [
            str(handle)
            for item in text_representation_deliveries
            if isinstance(item, dict)
            for handle in list(item.get("support_entity_handles") or [])
            if str(handle)
        ]
        referenced_entity_handles = [
            str(handle)
            for item in text_representation_deliveries
            if isinstance(item, dict)
            for handle in list(item.get("referenced_entity_handles") or [])
            if str(handle)
        ]
        extra["text_representation_delivery"] = {
            "schema": "bcs.text_representation_delivery/1.0",
            "requested_representation": requested_text_mode,
            "verified": text_delivery_verified,
            "source_ids": source_ids,
            "entity_handles": entity_handles,
            "support_entity_handles": support_entity_handles,
            "referenced_entity_handles": referenced_entity_handles,
            "items": text_representation_deliveries,
        }

    text_fallback = _text_mode_fallback_for_report(run.config, text_source_spans)

    extra["text_items_degraded"] = degraded_text["items"]
    extra["text_items_degraded_total"] = degraded_text["total"]
    extra["text_items_degraded_truncated"] = degraded_text["truncated"]
    extra["searchable_text_companions"] = search_text
    if r12_picture_count:
        extra["pictures_omitted_r12"] = r12_pictures_omitted
    if getattr(run.config, "_librecad_editable_text", False):
        # The operator chose "Editable text (LibreCAD font)": say how many
        # words came in editable and that their letter shapes are LibreCAD's.
        from .exporters.dxf_exporter import (
            editable_text_item_count,
            editable_text_pen_sources,
        )

        extra["editable_text"] = {
            "chosen": True,
            "item_count": editable_text_item_count(text_representation_deliveries),
            "font": "LibreCAD native LFF",
            # Where each editable word's approximate pen weight came from.
            "pen_sources": editable_text_pen_sources(text_representation_deliveries),
            "note": (
                "Words delivered as editable text use LibreCAD's own font, so "
                "letter shapes differ from the PDF; their pen weight approximates the "
                "stems of the font program the PDF text uses (see pen_sources). Any other word "
                "came in as outlines or a picture, for example when the font lacks "
                "a character, is a symbol font recognized by its name or by its own "
                "OS/2 table (GD&T, Symbol, Wingdings, pi fonts), or has no stem the "
                "importer can measure, and is listed per item with the reason. A "
                "symbol font that neither has a known name nor marks itself in "
                "OS/2 (some PDF printers strip that table) is not recognized: check "
                "symbol callouts that came in as editable text."
            ),
        }
    if glyph_code_delivery["spans_examined"]:
        extra["text_glyph_codes"] = glyph_code_delivery
    if terminal_failure:
        extra["terminal_failure"] = dict(terminal_failure)

    report = build_import_report(
        host_app="librecad",
        host_version=host_version,
        runtime_lang="python",
        runtime_version=f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
        importer_version=importer_version or _importer_version(),
        pdf_path=extraction.pdf_path,
        mode=run.config.import_mode,
        pages=len(pages),
        primitive_count=extraction.primitive_count,
        text_count=delivered_text_count,
        image_count=delivered_image_count,
        layer_count=len(layer_names),
        bbox=bounds,
        elapsed_ms=elapsed_ms,
        performance_phases=phases or None,
        helper_timings_ms=helper_timings_ms,
        peak_mb=sample_process_mb(),
        # A degraded or dropped text item is a fallback even when nothing else is.
        fallback_used=fallback_used or bool(degraded_text["total"]),
        fallback_reason=fallback_reason,
        pdf_engine_version=_pymupdf_version(),
        import_text=bool(run.config.import_text),
        text_mode=requested_text_mode,
        text_source_spans=text_source_spans,
        text_glyph_estimate=text_glyph_estimate,
        text_fallback=text_fallback,
        # Clipped fills left out while visible or approximate, text items that
        # were degraded or dropped, search-text companions that were lost, and
        # text spans whose raw glyph codes nothing in this document proved.
        warnings=(
            clip_fill_warnings
            + text_degrade_warnings
            + search_text_warnings
            + glyph_code_warnings
            + r12_picture_count
        ),
        extra=extra,
    )
    if degraded_text["total"]:
        # fallback.text names ONE substitution and prefers the verified ones, so
        # the rescue reason codes get a block of their own beside it.
        report.fallback["text_items_degraded"] = degraded_text["fallbacks"]
        # The one-sentence reason and the human summary say it too. APPENDED: in
        # this host's default Text mode the sheet always has verified fallbacks as
        # well, and their wording alone would never mention a rescue or a drop.
        degraded_reason = "text_items_degraded: " + ", ".join(
            f"{row['count']} x {row['requested']} -> {row['delivered']} ({row['reason']})"
            for row in degraded_text["fallbacks"]
        )
        if degraded_text["dropped"]:
            degraded_reason += f"; {degraded_text['dropped']} dropped from the drawing"
        prior_reason = str(report.fallback.get("reason") or "")
        report.fallback["reason"] = (
            f"{prior_reason}; {degraded_reason}" if prior_reason else degraded_reason
        )
        report.extra["human_summary"] = build_human_summary(report)
    if r12_picture_count:
        # The shared summary writes each "_" of a reason as a space. Put the
        # layer name back as LibreCAD's layer list shows it, so it can be found.
        from .exporters.dxf_exporter import R12_PICTURES_OMITTED_LAYER

        layer = f"P###_{R12_PICTURES_OMITTED_LAYER}"
        report.extra["human_summary"] = str(report.extra.get("human_summary") or "").replace(
            layer.replace("_", " "), layer
        )

    dash_counts = extra["source_dash_delivery"].get("counts", {})
    if dash_counts.get("approximate"):
        report.extra["human_summary"] += (
            f" Source dash spacing was preserved on {dash_counts['exact']} strokes and approximated "
            f"on {dash_counts['approximate']}. See source_dash_delivery for sheets and source IDs."
        )
    if dash_counts.get("mapping_disabled"):
        report.extra["human_summary"] += (
            f" Dash mapping was disabled for {dash_counts['mapping_disabled']} source strokes."
        )

    provenance_objects = list(getattr(run.config, "_source_provenance_objects", []) or [])
    if provenance_objects:
        from pdfcadcore.source_provenance import (
            SCHEMA,
            ensure_import_session_id,
            write_source_provenance_sidecar,
        )

        session_id = ensure_import_session_id(run.config)
        sidecar_path = str(
            report_path.with_name(f"{artifact_stem}_source_provenance.json")
        )
        build_stamp = str((report.report_meta or {}).get("build_stamp") or "")
        write_source_provenance_sidecar(
            output_path=sidecar_path,
            import_session_id=session_id,
            pdf_path=extraction.pdf_path,
            objects=provenance_objects,
            host_app="librecad",
            importer_version=importer_version or _importer_version(),
            build_stamp=build_stamp,
            page_count=len(pages) or None,
        )
        report.extra["source_provenance_path"] = Path(sidecar_path).name
        report.extra["source_provenance"] = {
            "schema": SCHEMA,
            "import_session_id": session_id,
            "object_count": len(provenance_objects),
        }

    from pdfcadcore.parts_bootstrap import extract_bootstrap_rows, write_parts_bootstrap_sidecar

    bootstrap_path = str(
        report_path.with_name(f"{artifact_stem}_parts_bootstrap.json")
    )
    bootstrap_rows = extract_bootstrap_rows(text_items)
    build_stamp = str((report.report_meta or {}).get("build_stamp") or "")
    import_build_stamp = {
        "host": "librecad",
        "semver": importer_version or _importer_version(),
    }
    if build_stamp:
        import_build_stamp["build_stamp"] = build_stamp
    write_parts_bootstrap_sidecar(
        bootstrap_path,
        extraction.pdf_path,
        page_count=len(pages) or 0,
        rows=bootstrap_rows,
        import_build_stamp=import_build_stamp,
    )
    report.extra["parts_bootstrap"] = {
        "schema": "bcs.parts_bootstrap/1.0",
        "sidecar_path": Path(bootstrap_path).name,
        "row_count": len(bootstrap_rows),
        "note": "BOM row extraction from drawing text" if bootstrap_rows else "no BOM rows detected",
    }

    delivery_block = report.extra.get("text_representation_delivery")
    compact_report = (
        terminal_failure is None
        and getattr(run.config, "_result_status", None) == "success"
        and isinstance(delivery_block, dict)
        and isinstance(delivery_block.get("items"), list)
        and len(delivery_block["items"]) > _LARGE_REPORT_COMPACT_ITEM_THRESHOLD
    )
    if compact_report:
        delivery_block = dict(delivery_block)
        delivery_block["items"] = [
            _compact_verified_text_delivery_item(item)
            for item in delivery_block["items"]
        ]
        delivery_block["large_report_compacted"] = True
        report.extra["text_representation_delivery"] = delivery_block

    report_digest = _write_import_report_json_streaming(
        report, output_path, compact=compact_report
    )
    try:
        import_build_stamp["report_sha256"] = report_digest
        write_parts_bootstrap_sidecar(
            bootstrap_path,
            extraction.pdf_path,
            page_count=len(pages) or 0,
            rows=bootstrap_rows,
            import_build_stamp=import_build_stamp,
        )
    except OSError:
        pass
    if source_dash_counts is not None and dash_export is not None:
        source_dash_counts.update(extra["source_dash_delivery"]["counts"])
    return output_path


def _mode_config(mode: str) -> ImportConfig:
    """Dispatch a BCS-ARCH-001 mode name to the matching ImportConfig.

    The four valid modes are: auto, vector, raster, hybrid.
    No preset names are accepted; any other value raises ValueError.
    """
    key = (mode or "auto").strip().lower()
    if key == "auto":
        return ImportConfig.auto()
    if key == "vector":
        return ImportConfig.vector()
    if key == "raster":
        return ImportConfig.raster()
    if key == "hybrid":
        return ImportConfig.hybrid()
    raise ValueError(
        f"Unknown import mode: {mode!r}. "
        "Valid modes: auto, vector, raster, hybrid (BCS-ARCH-001)."
    )


def run_import(pdf_path: str, mode: str = "auto",
               overrides: Optional[Dict[str, Any]] = None) -> ImportRun:
    cfg = _mode_config(mode)
    incoming = overrides or {}
    if "text_mode" not in incoming:
        cfg.text_mode = "text"
    for key, value in incoming.items():
        if hasattr(cfg, key):
            setattr(cfg, key, value)
    cfg._result_status = "pending_export"  # noqa: B010
    cfg._delivered_image_count = 0  # noqa: B010
    cfg._cancel_requested = incoming.get("_cancel_requested")  # noqa: B010
    cfg._progress_callback = incoming.get("_progress_callback")  # noqa: B010
    cfg._output_publication_guard = incoming.get("_output_publication_guard")  # noqa: B010
    cfg._output_must_not_exist = bool(incoming.get("_output_must_not_exist"))  # noqa: B010

    opts = ExtractionOptions(
        pages=cfg.pages,
        scale=cfg.user_scale,
        flip_y=cfg.flip_y,
        import_text=cfg.import_text,
        requested_text_representation=str(cfg.text_mode or "text"),
        import_images=not cfg.ignore_images,
        import_mode=cfg.import_mode,
        raster_fallback=cfg.raster_fallback,
        raster_dpi=cfg.raster_dpi,
        detect_arcs=cfg.detect_arcs,
        arc_fit_tol_mm=cfg.arc_fit_tol_mm,
        arc_sampling_pts=cfg.arc_sampling_pts,
        cancel_requested=cfg._cancel_requested,
        progress_callback=cfg._progress_callback,
        pictures_supported=bool(incoming.get("_pictures_supported", True)),
    )

    extraction = extract_document(pdf_path, opts)
    run = ImportRun(extraction=extraction, config=cfg)
    if cfg.import_text and str(cfg.text_mode or "text") != "none":
        try:
            from pdfcadcore.source_provenance import ensure_import_session_id

            ensure_import_session_id(cfg)
        except ImportError:
            pass

    report_path = incoming.get("import_report_path")
    if report_path:
        # Extraction is not acceptance.  Record the caller's intended report
        # path, but publish evidence only after the DXF candidate is verified.
        run.import_report_path = str(report_path)

    return run


def terminal_failure_record(exc: BaseException) -> Dict[str, Any]:
    """What stopped a failed export, for its failure report.

    The error text, its type and a bounded traceback: a deliberate stop
    (``ImportStopped``) says why it stopped, and an unexpected failure may be
    our bug, whose raise site must stay recoverable without a console.
    """

    from conversion_control import ImportStopped

    from .exporters.dxf_exporter import bounded_traceback

    return {
        "type": type(exc).__name__,
        "message": str(exc)[:2000],
        "deliberate_stop": isinstance(exc, ImportStopped),
        "traceback": bounded_traceback(exc),
    }


def failure_import_report_path(output_path: str, run: ImportRun) -> str:
    """Return a session-scoped report path that cannot replace accepted evidence."""

    from pdfcadcore.source_provenance import ensure_import_session_id

    session_id = ensure_import_session_id(run.config)
    token = "".join(ch for ch in session_id if ch.isalnum())[:16] or "unknown"
    output = Path(output_path).expanduser().resolve()
    return str(
        output.with_name(f"{output.stem}_failed_import_report_{token}.json")
    )


def apply_uniform_scale(extraction: DocumentExtraction, factor: float) -> None:
    if factor <= 0:
        raise ValueError("Scale factor must be positive.")

    for page in extraction.pages:
        data = page.page_data
        data.width *= factor
        data.height *= factor

        for primitive in data.primitives:
            primitive.points = [(x * factor, y * factor) for x, y in (primitive.points or [])]
            if primitive.center:
                primitive.center = (primitive.center[0] * factor, primitive.center[1] * factor)
            if primitive.radius is not None:
                primitive.radius *= factor
            if primitive.bbox:
                x0, y0, x1, y1 = primitive.bbox
                primitive.bbox = (x0 * factor, y0 * factor, x1 * factor, y1 * factor)
            if primitive.line_width is not None:
                primitive.line_width *= factor
            if primitive.area is not None:
                primitive.area *= factor * factor

        for txt in data.text_items:
            tx, ty = txt.insertion
            txt.insertion = (tx * factor, ty * factor)
            if txt.bbox:
                x0, y0, x1, y1 = txt.bbox
                txt.bbox = (x0 * factor, y0 * factor, x1 * factor, y1 * factor)
            txt.font_size *= factor
            if txt.advance_width is not None:
                txt.advance_width *= factor
            if txt.target_quad_model is not None:
                txt.target_quad_model = tuple(
                    (x * factor, y * factor) for x, y in txt.target_quad_model
                )
            txt.glyph_height *= factor
            txt.baseline_descent *= factor
            if txt.source_char_layout:
                txt.source_char_layout = tuple(
                    replace(
                        char,
                        target_origin=(
                            char.target_origin[0] * factor,
                            char.target_origin[1] * factor,
                        ),
                        target_quad=tuple(
                            (x * factor, y * factor) for x, y in char.target_quad
                        ),
                        advance_width=char.advance_width * factor,
                        glyph_height=char.glyph_height * factor,
                    )
                    for char in txt.source_char_layout
                )

        for image in page.images:
            image.x_mm *= factor
            image.y_mm *= factor
            image.width_mm *= factor
            image.height_mm *= factor
