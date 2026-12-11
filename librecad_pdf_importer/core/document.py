"""Host-neutral document extraction for PDF importer adapters."""
from __future__ import annotations

import base64
from dataclasses import dataclass, field
import hashlib
import math
from pathlib import Path
import tempfile
from typing import Callable, Iterable, List, Optional, Sequence, Tuple

import numpy as np

try:
    import pymupdf as fitz  # PyMuPDF >= 1.24 preferred name
except ImportError:
    import fitz  # Legacy fallback

from pdfcadcore.document_profiler import profile as profile_page
from pdfcadcore.drawing_clips import (
    clip_fill_issues,
    summarize_clip_fill_issues,
)
from pdfcadcore.fitz_loader import DAMAGED_PDF_WARNING, safe_open, was_repaired
from pdfcadcore.geometry_cleanup import _dxf_arc_angles, circle_fit
from pdfcadcore.glyph_code_recovery import (
    glyph_code_delivery_block,
    glyph_code_issues as core_glyph_code_issues,
    merge_glyph_code_blocks,
    summarize_glyph_code_block,
    summarize_glyph_code_issues,
)
from pdfcadcore.auto_mode import drawings_need_text_counts
from pdfcadcore.primitive_extractor import (
    _page_rotation_transform,
    _transform_pdf_point,
    _transform_pdf_vector,
    extract_page,
)
from pdfcadcore.primitives import PageData
from conversion_control import ActivePageCancelled, check_cancel, report_progress
from .image_soft_mask import align_image_soft_mask

MM_PER_PT = 25.4 / 72.0

# The import report lists only the clipped fills the operator has to hear about,
# and only this many of them; every other outcome is a count.
CLIP_FILL_REPORT_ISSUE_CAP = 200
# Where the operator line sends the reader; a caller with another report names it.
CLIP_FILL_SEE_IMPORT_REPORT = "See clip_fill_delivery in the import report."
GLYPH_CODE_SEE_IMPORT_REPORT = "See text_glyph_codes in the import report."

# Auto-mode visual-fidelity heuristics (ported from host importers).
AUTO_GLYPH_DRAWING_THRESHOLD = 1500
AUTO_GLYPH_FILL_RATIO = 0.75
AUTO_GLYPH_TINY_RECT_RATIO = 0.45
AUTO_GLYPH_TEXT_BLOCK_THRESHOLD = 50
AUTO_GLYPH_WORD_THRESHOLD = 400
AUTO_GLYPH_STROKE_SPARSE_RATIO = 0.05

AUTO_FILL_DRAWING_THRESHOLD = 400
AUTO_FILL_HEAVY_RATIO = 0.60
AUTO_FILL_STROKE_MAX = 0.22
AUTO_FILL_PURE_RATIO = 0.95
AUTO_FILL_PURE_STROKE_MAX = 0.02
AUTO_FILL_PURE_MIN_GROUPS = 12
AUTO_FILL_PURE_MIN_ITEMS = 24
AUTO_FILL_PURE_LARGE_RECT_RATIO = 0.03

# Dense inline-image PDFs (BI / ID / EI operators) must not create tens of
# thousands of host IMAGE entities. Smaller rectilinear sets remain editable.
INLINE_IMAGE_COMPOSITE_THRESHOLD = 256
INLINE_IMAGE_COMPOSITE_MAX_PIXELS = 16_000_000
XOBJECT_IMAGE_COMPOSITE_THRESHOLD = 256
PAGE_RASTER_MAX_PIXELS = 16_000_000
PAGE_RASTER_MAX_DIMENSION = 8_192
PAGE_RASTER_MAX_JOB_PIXELS = 134_217_728
PAGE_RASTER_MIN_DPI = 36.0


@dataclass
class ImagePlacement:
    page_number: int
    x_mm: float
    y_mm: float
    width_mm: float
    height_mm: float
    path: str
    xref: int
    source_kind: str = "xobject_image"
    source_instance_count: int = 1
    source_bbox_pdf: Optional[Tuple[float, float, float, float]] = None
    source_number: Optional[int] = None
    source_digest: str = ""
    pixel_size: Optional[Tuple[int, int]] = None
    alpha_kind: str = "unknown"
    alpha_bbox_px: Optional[Tuple[int, int, int, int]] = None
    alpha_present: Optional[bool] = None
    affine_pdf: Optional[Tuple[float, float, float, float, float, float]] = None
    affine_model: Optional[Tuple[float, float, float, float, float, float]] = None
    masked_text_bboxes_pdf: Tuple[Tuple[float, float, float, float], ...] = ()


@dataclass
class ExtractedPage:
    page_data: PageData
    profile: object
    images: List[ImagePlacement] = field(default_factory=list)
    resolved_mode: Optional[str] = None       # "vector" | "raster" | "hybrid"
    resolved_reason: Optional[str] = None     # human-readable
    raster_fallback_failed: bool = False       # raster delivery failed; vector/text was retained
    image_paint_order: object = None  # exact source intervals around individual images
    source_line_dashes: dict = field(default_factory=dict)
    final_rect_paints: list = field(default_factory=list)
    source_capsules: list = field(default_factory=list)
    nontext_composites: list = field(default_factory=list)
    capsule_paint_order: object = None
    capsule_vector_paint_order: object = None
    display_to_model: Optional[Tuple[float, float, float, float, float, float]] = None
    # What happened to every clipped fill that needed care, tagged with its page:
    # the resolver's records plus fills extraction could not read, then the fills
    # the DXF exporter could not build (its own list, rewritten by every export).
    clip_fill_issues: list = field(default_factory=list)
    clip_fill_build_drops: list = field(default_factory=list)
    # Text spans a font delivered as raw glyph codes: what the shared core
    # proved and by which route, and what stayed exactly as the PDF gave it.
    glyph_code_issues: list = field(default_factory=list)
    unpainted_text: list = field(default_factory=list)


def host_clip_fill_issue(page_number: int, row: Optional[dict], error: BaseException,
                         seqno: Optional[int] = None) -> dict:
    """Record one clipped fill this host left out because it could not build it.

    Same keys as the core resolver's records, plus ``stage`` and ``page``.
    """
    row = row or {}
    try:
        paint_rect = [float(value) for value in row.get("rect") or ()]
    except (TypeError, ValueError):
        paint_rect = []
    fill = row.get("fill")
    return {
        "seqno": row.get("seqno", seqno),
        "reason": "host-build-error",
        "action": "dropped-unsupported",
        "exact": False,
        "severity": "warning",
        "dropped": True,
        "detail": f"{type(error).__name__}: {error}",
        "paint_rect": paint_rect if len(paint_rect) == 4 and all(map(math.isfinite, paint_rect)) else [],
        "fill": list(fill) if isinstance(fill, (tuple, list)) else None,
        "fill_opacity": row.get("fill_opacity", 1.0),
        "stage": "host-build",
        "page": int(page_number),
    }


def merge_clip_fill_deliveries(deliveries: Iterable[dict]) -> dict:
    """One clip_fill_delivery block for a document that was imported page by page."""
    counts = {"resolved_exactly": 0, "dropped_invisible": 0, "approximated": 0, "dropped": 0}
    by_action: dict[str, int] = {}
    issues: list = []
    truncated = False
    for delivery in deliveries:
        for key in counts:
            counts[key] += int(delivery.get(key) or 0)
        for action, count in (delivery.get("by_action") or {}).items():
            by_action[action] = by_action.get(action, 0) + int(count)
        issues += list(delivery.get("issues") or ())
        truncated = truncated or bool(delivery.get("issues_truncated"))
    return {
        **counts,
        "by_action": by_action,
        "issues": issues[:CLIP_FILL_REPORT_ISSUE_CAP],
        "issues_truncated": truncated or len(issues) > CLIP_FILL_REPORT_ISSUE_CAP,
    }


def merge_glyph_code_deliveries(deliveries: Iterable[dict]) -> dict:
    """One text_glyph_codes block for a document that was imported page by page."""
    return merge_glyph_code_blocks(deliveries)


def glyph_code_warning_line(deliveries: Iterable[dict],
                            see: str = GLYPH_CODE_SEE_IMPORT_REPORT) -> str:
    """One operator line over a document's text_glyph_codes blocks (one per
    separately imported page); '' when no span was delivered as glyph codes."""
    return summarize_glyph_code_block(merge_glyph_code_deliveries(deliveries), see)


def pdf_repair_warning_line(extraction: object) -> str:
    """One operator line when the PDF was damaged and MuPDF had to repair it.

    '' for an intact PDF, and for any extraction that does not say it was
    repaired (older callers and test doubles).
    """
    return DAMAGED_PDF_WARNING if getattr(extraction, "pdf_repaired", False) is True else ""


def clip_fill_warning_line(deliveries: Iterable[dict], see: str = CLIP_FILL_SEE_IMPORT_REPORT) -> str:
    """One operator line over a document's clip_fill_delivery blocks (one block per
    separately imported page); '' when no visible fill was lost."""
    listed: list = []
    only_counted: list = []
    for delivery in deliveries:
        issues = list(delivery.get("issues") or ())
        listed += issues
        # Past the report cap a fill is only a count; the sentence still counts it.
        for dropped, key in ((True, "dropped"), (False, "approximated")):
            shown = sum(1 for issue in issues if bool(issue.get("dropped")) is dropped)
            only_counted += [{"seqno": "...", "severity": "warning", "dropped": dropped}] * (
                int(delivery.get(key) or 0) - shown)
    sentence = summarize_clip_fill_issues(listed + only_counted)
    if not sentence:
        return ""
    pages = sorted({int(issue.get("page") or 0) for issue in listed})
    named = ", ".join(str(number) for number in pages[:12])
    if len(pages) > 12:
        named += f" and {len(pages) - 12} more"
    return f"WARNING: page(s) {named}: {sentence}. {see}"


@dataclass
class DocumentExtraction:
    pdf_path: str
    pages: List[ExtractedPage] = field(default_factory=list)
    requested_mode: str = "auto"              # BCS-ARCH-001 user request
    # MuPDF had to rebuild a damaged (often cut-off) PDF to read it: the
    # drawing is delivered, but part of it may be missing.
    pdf_repaired: bool = False
    _temporary_image_workspace: Optional[tempfile.TemporaryDirectory] = field(
        default=None,
        repr=False,
        compare=False,
    )

    def cleanup_temporary_assets(self) -> None:
        """Reclaim importer-owned source assets without touching caller-owned paths."""
        workspace = self._temporary_image_workspace
        self._temporary_image_workspace = None
        if workspace is not None:
            workspace.cleanup()

    def __enter__(self) -> "DocumentExtraction":
        return self

    def __exit__(self, _exc_type, _exc, _traceback) -> None:
        self.cleanup_temporary_assets()

    @property
    def primitive_count(self) -> int:
        return sum(len(p.page_data.primitives) for p in self.pages)

    @property
    def text_count(self) -> int:
        return sum(len(p.page_data.text_items) for p in self.pages)

    @property
    def image_count(self) -> int:
        return sum(len(p.images) for p in self.pages)

    def _delivered_clip_fill_issues(self) -> Iterable[dict]:
        for page in self.pages:
            # A raster page discards its vectors: a fill missing from them is no
            # loss. A fill the exporter dropped was being built, whatever the mode.
            vectors_built = (page.resolved_mode or "vector") in {"vector", "hybrid"}
            issues = (list(page.clip_fill_issues) if vectors_built else []) + list(page.clip_fill_build_drops)
            lost_here = {issue.get("seqno") for issue in issues if issue.get("stage") == "host-build"}
            for issue in issues:
                # A fill the resolver delivered and this host then lost is a lost fill.
                if issue.get("stage") == "host-build" or issue.get("seqno") not in lost_here:
                    yield issue

    def clip_fill_delivery(self) -> dict:
        """Counts for every clipped fill that needed care; records only for the
        ones the operator must hear about (left out while visible, or flattened)."""
        counts = {"resolved_exactly": 0, "dropped_invisible": 0, "approximated": 0, "dropped": 0}
        by_action: dict[str, int] = {}
        reportable = []
        for issue in self._delivered_clip_fill_issues():
            action = str(issue.get("action"))
            by_action[action] = by_action.get(action, 0) + 1
            if issue.get("severity") == "warning":
                counts["dropped" if issue.get("dropped") else "approximated"] += 1
                reportable.append(issue)
            elif issue.get("dropped"):
                counts["dropped_invisible"] += 1
            else:
                counts["resolved_exactly"] += 1
        return {
            **counts,
            "by_action": by_action,
            "issues": reportable[:CLIP_FILL_REPORT_ISSUE_CAP],
            "issues_truncated": len(reportable) > CLIP_FILL_REPORT_ISSUE_CAP,
        }

    def glyph_code_delivery(self) -> dict:
        """Counts and records for every span a font delivered as glyph codes."""
        issues = [issue for page in self.pages for issue in page.glyph_code_issues]
        return glyph_code_delivery_block(issues)

    def glyph_code_warning(self, see: str = GLYPH_CODE_SEE_IMPORT_REPORT) -> str:
        """One operator line for the whole import; '' when no span was affected."""
        issues = [issue for page in self.pages for issue in page.glyph_code_issues]
        return summarize_glyph_code_issues(issues, see)

    def clip_fill_warning(self, see: str = CLIP_FILL_SEE_IMPORT_REPORT) -> str:
        """One operator line for the whole import; '' when no visible fill was lost."""
        # Every record, not the report's capped list: each page has to be named.
        return clip_fill_warning_line([{"issues": [
            issue for issue in self._delivered_clip_fill_issues()
            if issue.get("severity") == "warning"
        ]}], see)

    def summary(self) -> dict:
        per_page_auto = [
            {
                "page": p.page_data.page_number,
                "resolved": p.resolved_mode or "vector",
                "reason": p.resolved_reason or "",
            }
            for p in self.pages
        ]
        counts: dict[str, int] = {}
        for entry in per_page_auto:
            counts[entry["resolved"]] = counts.get(entry["resolved"], 0) + 1
        parts = [f"{n} {k}" for k, n in sorted(counts.items())]
        auto_summary = f"{len(self.pages)} pages: " + ", ".join(parts) if parts else f"{len(self.pages)} pages"
        image_delivery_pages = []
        image_source_kinds: dict[str, int] = {}
        image_source_instances = 0
        for page in self.pages:
            page_source_kinds: dict[str, int] = {}
            page_source_instances = 0
            for placement in page.images:
                source_kind = str(placement.source_kind or "xobject_image")
                source_count = max(1, int(placement.source_instance_count or 1))
                page_source_kinds[source_kind] = (
                    page_source_kinds.get(source_kind, 0) + source_count
                )
                image_source_kinds[source_kind] = (
                    image_source_kinds.get(source_kind, 0) + source_count
                )
                page_source_instances += source_count
                image_source_instances += source_count
            image_delivery_pages.append(
                {
                    "page": page.page_data.page_number,
                    "placements": len(page.images),
                    "source_instances": page_source_instances,
                    "source_kinds": page_source_kinds,
                }
            )
        return {
            "pdf_path": self.pdf_path,
            "pages": len(self.pages),
            "primitives": self.primitive_count,
            "text_items": self.text_count,
            "images": self.image_count,
            "source_stroke_ink_plan": {
                "scope": "Only source-bound solid, short, round-cap strokes with complete clip and uniform-transform evidence qualify. Other strokes retain existing native lineweight behavior.",
                "display_limit": "Local Multiply display uses exact original pixels at 600 DPI above retained editable geometry; hide SOURCE_BLEND_DISPLAY to edit underlying paint. It is not a general PDF compositor.",
                "per_page": [
                    {"page": p.page_data.page_number,
                     "qualified_source_orders": [row['source_seqno'] for row in p.source_capsules],
                     "composite_source_orders": [row['recipe']['source_paint_order'] for row in p.nontext_composites],
                     "unsupported_blend_source_orders": [row['source_seqno'] for row in p.source_capsules
                         if any(mode != 'Normal' for mode in row['source_proof']['source_blend_modes'])
                         and row['source_seqno'] not in {item['recipe']['source_paint_order'] for item in p.nontext_composites}]}
                    for p in self.pages],
            },
            "source_dash_delivery": {
                "scope": "Source qualification for dash mapping: renderer-bound single straight strokes use exact editable dash intervals. Qualified full round-dot strokes add analytic circles in modern DXF; legacy R12 retains their native linetype approximation. Other strokes also retain native linetype approximations; native LINE weight/cap display is separate.",
                "per_page": [
                    {"page": p.page_data.page_number,
                     "exact_straight_source_ids": sorted(p.source_line_dashes),
                     "modern_dxf_round_dot_source_ids": sorted(key for key, proof in p.source_line_dashes.items() if proof.dots_model),
                     "native_linetype_source_ids": [
                         item.id for item in p.page_data.primitives
                         if item.dash_pattern and item.id not in p.source_line_dashes
                     ]}
                    for p in self.pages
                ],
            },
            "image_delivery": {
                "placements": self.image_count,
                "source_instances": image_source_instances,
                "source_kinds": image_source_kinds,
                "per_page": image_delivery_pages,
            },
            "clip_fill_delivery": self.clip_fill_delivery(),
            # Both entry points publish the same blocks: a caller driving the
            # CLI must not have to read a free-text stderr line to learn that
            # text was recovered rather than read.
            "text_glyph_codes": self.glyph_code_delivery(),
            "profiles": [
                {
                    "page": p.page_data.page_number,
                    "primary_type": getattr(p.profile, "primary_type", "unknown"),
                    "scores": getattr(p.profile, "scores", {}),
                }
                for p in self.pages
            ],
            "auto_mode": {
                "requested": self.requested_mode,
                "per_page": per_page_auto,
                "summary": auto_summary,
            },
        }


def _classify_pixmap_alpha(
    pixmap,
    *,
    rows_per_chunk: int = 256,
) -> Tuple[str, Tuple[int, int, int, int]]:
    """Classify visible support without allocating a second full-size raster."""

    width = int(pixmap.width)
    height = int(pixmap.height)
    if width <= 0 or height <= 0:
        raise ValueError("image pixmap dimensions are invalid")
    full_box = (0, 0, width, height)
    if not bool(pixmap.alpha):
        return "opaque", full_box

    channels = int(pixmap.n)
    stride = int(getattr(pixmap, "stride", width * channels))
    raw_samples = getattr(pixmap, "samples_mv", None)
    if raw_samples is None:
        raw_samples = pixmap.samples
    rows = np.frombuffer(raw_samples, dtype=np.uint8).reshape(height, stride)
    pixels = rows[:, : width * channels].reshape(height, width, channels)
    alpha = pixels[:, :, channels - 1]
    nonzero_count = 0
    partial = False
    left = width
    top = height
    right = 0
    bottom = 0
    chunk_rows = max(1, int(rows_per_chunk))
    for start in range(0, height, chunk_rows):
        block = alpha[start : min(height, start + chunk_rows)]
        visible = block != 0
        count = int(np.count_nonzero(visible))
        if count == 0:
            continue
        nonzero_count += count
        partial = partial or bool(np.any((block > 0) & (block < 255)))
        visible_rows = np.flatnonzero(np.any(visible, axis=1))
        visible_columns = np.flatnonzero(np.any(visible, axis=0))
        top = min(top, start + int(visible_rows[0]))
        bottom = max(bottom, start + int(visible_rows[-1]) + 1)
        left = min(left, int(visible_columns[0]))
        right = max(right, int(visible_columns[-1]) + 1)

    if nonzero_count == 0:
        return "zero", (0, 0, 0, 0)
    bbox = (left, top, right, bottom)
    if partial:
        return "compositing_required", bbox
    bbox_area = (right - left) * (bottom - top)
    if nonzero_count == bbox_area:
        if bbox == full_box:
            return "opaque", full_box
        return "rectangular_opaque", bbox
    return "binary_mask", bbox


@dataclass
class ExtractionOptions:
    pages: Optional[Iterable[int] | str] = None
    scale: float = 1.0
    flip_y: bool = True
    import_text: bool = True
    requested_text_representation: str = "text"
    import_images: bool = True
    import_mode: str = "auto"
    raster_fallback: bool = True
    raster_dpi: int = 200
    detect_arcs: bool = True
    arc_fit_tol_mm: float = 0.20
    arc_sampling_pts: int = 7
    min_arc_span_deg: float = 8.0
    min_segment_mm: float = 0.0
    max_text_items_per_page: Optional[int] = None
    image_dir: Optional[str] = None
    cancel_requested: Optional[Callable[[], bool]] = None
    progress_callback: Optional[Callable[[str], None]] = None
    # False when the target file cannot hold pictures (DXF R12): Auto then
    # keeps a page's lines instead of sending the page to a picture alone.
    pictures_supported: bool = True


def _prepare_vector_page_data(page_data: PageData, options: ExtractionOptions) -> None:
    """Apply the existing vector controls without changing text sizing."""
    if options.min_segment_mm > 0:
        _prune_micro_segments(page_data, options.min_segment_mm)
    if not options.import_text:
        page_data.text_items = []
    elif options.max_text_items_per_page is not None:
        cap = int(max(0, options.max_text_items_per_page))
        if len(page_data.text_items) > cap:
            page_data.text_items = page_data.text_items[:cap]
    if options.detect_arcs:
        _promote_arcs(page_data, options.arc_fit_tol_mm, options.min_arc_span_deg)


def _has_viable_vector_content(page_data: PageData) -> bool:
    return bool(page_data.primitives or page_data.text_items)


def _restore_viable_vector_content(
    page_data: PageData,
    retained_content,
    *,
    content_prepared: bool,
    options: ExtractionOptions,
) -> bool:
    if retained_content is None:
        return False
    primitives, text_items = retained_content
    page_data.primitives = list(primitives)
    page_data.text_items = list(text_items)
    if not content_prepared:
        _prepare_vector_page_data(page_data, options)
    return _has_viable_vector_content(page_data)


def _render_page_raster_safely(page, page_number: int, options: ExtractionOptions,
                               image_dir: Optional[Path],
                               masked_text_items: Sequence[object] = ()):
    """Return a page raster or a delivery-failure detail for recovery/reporting."""
    try:
        rendered = _render_page_raster(
            page,
            page_number,
            options,
            image_dir,
            masked_text_items=masked_text_items,
        )
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        return None, f"{type(exc).__name__}: {exc}"
    if rendered is None:
        return None, "renderer returned no placement"
    return rendered, ""


def _give_clip_fill_segments_points(rows) -> None:
    """Let the extractor read a compound clip fill cut from a re/qu-only clip path.

    With no source point to copy, the resolver writes those segments as plain
    ``(x, y)`` pairs, and extract_page reads an ``l`` item only through ``.x``
    and ``.y``. The coordinates are not changed.
    """
    for row in rows:
        if not row.get("bcs_compound_clip_fill"):
            continue
        items = row.get("items") or []
        if any(item[0] == "l" and not hasattr(item[1], "x") for item in items):
            row["items"] = [
                ("l", fitz.Point(*item[1]), fitz.Point(*item[2]))
                if item[0] == "l" and not hasattr(item[1], "x") else item
                for item in items
            ]


def _equivalent_clip_rectangle(items):
    """Recognize a single closed, axis-aligned boundary, never its bounding box alone."""
    if len(items) == 1 and items[0][0] == "qu" and isinstance(items[0][1], fitz.Quad):
        quad = items[0][1]
        points = (quad.ul, quad.ur, quad.lr, quad.ll)
    elif len(items) == 4 and all(item[0] == "l" and len(item) == 3 for item in items):
        if any(item[2] != items[(i + 1) % 4][1] for i, item in enumerate(items)):
            return None
        points = tuple(fitz.Point(item[1]) for item in items)
    else:
        return None
    xs = {p.x for p in points}
    ys = {p.y for p in points}
    if (len(xs) != 2 or len(ys) != 2 or len({tuple(p) for p in points}) != 4
            or not all(math.isfinite(v) for v in (*xs, *ys))):
        return None
    if any(a.x != b.x and a.y != b.y for a, b in zip(points, points[1:] + points[:1], strict=True)):
        return None
    return fitz.Rect(min(xs), min(ys), max(xs), max(ys))


class _RectangularClipPage:
    """Expose equivalent rectangular clip operators to the shared clip resolver."""

    def __init__(self, page):
        self._page = page
        self.pattern_rows = []
        self.pattern_issues = []

    def __getattr__(self, name):
        return getattr(self._page, name)

    def get_drawings(self, *args, **kwargs):
        rows = self._page.get_drawings(*args, **kwargs)
        if kwargs.get("extended") and any(row.get("type") == "clip" for row in rows):
            from .tiling_patterns import pattern_paints
            ranges, self.pattern_rows, self.pattern_issues = pattern_paints(self._page, rows)
            if ranges:
                cell_paints = {seq for interval in ranges for seq in interval}
                rows = [row for row in rows if row.get("seqno") not in cell_paints]
        for index, row in enumerate(rows):
            if row.get("type") == "clip":
                rectangle = _equivalent_clip_rectangle(row.get("items", ()))
                if rectangle is not None:
                    rows[index] = dict(row, items=[("re", rectangle, 1)])
        return rows


def get_clip_aware_drawings(page):
    from pdfcadcore.drawing_clips import get_clip_aware_drawings as resolve

    adapter = _RectangularClipPage(page)
    drawings = resolve(adapter)
    # The bounds log describes the unplaced cell. Apply the regular page clip
    # resolver to ordinary paint, then insert the already-clipped repetitions.
    if adapter.pattern_rows:
        # Count a repeated PDF paint once for Auto's fill-art heuristics.
        representatives = {row["seqno"]: row for row in adapter.pattern_rows}
        drawings.classifier_rows = [*drawings, *representatives.values()]
        drawings.extend(adapter.pattern_rows)
        drawings.sort(key=lambda row: row.get("seqno", 0))
    drawings.clip_fill_issues.extend(adapter.pattern_issues)
    return drawings


def _extract_page_keeping_the_rest(page, page_number: int, opts: ExtractionOptions, drawings):
    """extract_page that loses clipped fills, never the page, to a fill it cannot read.

    Returns the page data and a host-side record for every fill left out.
    """
    def extract():
        return extract_page(
            page,
            page_number,
            scale=opts.scale,
            flip_y=opts.flip_y,
            arc_min_pts=max(3, int(opts.arc_sampling_pts)),
            drawings=drawings,
        )

    try:
        _give_clip_fill_segments_points(drawings)
        return extract(), []
    except ActivePageCancelled:
        raise
    except Exception as exc:
        compound = [row for row in drawings if row.get("bcs_compound_clip_fill")]
        if not compound:
            raise
        # The extractor does not say which row stopped it, so every compound clip
        # fill of this page is left out and reported. In place: the resolver's
        # own records ride on this list object.
        drawings[:] = [row for row in drawings if not row.get("bcs_compound_clip_fill")]
        return extract(), [host_clip_fill_issue(page_number, row, exc) for row in compound]


def parse_pages_spec(spec: Optional[Iterable[int] | str], page_count: int) -> List[int]:
    from page_selection import parse_page_selection, validate_page_indices

    if spec is None:
        return list(range(1, page_count + 1))
    if isinstance(spec, str):
        value = spec.strip().lower()
        if not value or value in {"1", "first"}:
            return [1]
        if value in {"all", "*", "a"}:
            return list(range(1, page_count + 1))
        indices = parse_page_selection(value, page_count)
    else:
        indices = validate_page_indices(spec, page_count)
    # ImportConfig.pages stores zero-based indices; translate exactly once at
    # the extraction boundary, after validating the complete request.
    return [index + 1 for index in indices]


def extract_document(
    pdf_path: str,
    options: Optional[ExtractionOptions] = None,
) -> DocumentExtraction:
    workspaces: list[tempfile.TemporaryDirectory] = []
    try:
        return _extract_document_impl(pdf_path, options, workspaces)
    except BaseException:
        for workspace in workspaces:
            workspace.cleanup()
        raise


def _extract_document_impl(
    pdf_path: str,
    options: Optional[ExtractionOptions],
    workspaces: list[tempfile.TemporaryDirectory],
) -> DocumentExtraction:
    opts = options or ExtractionOptions()
    pdf_path = str(Path(pdf_path).expanduser().resolve())

    image_workspace = None
    image_dir = Path(opts.image_dir).expanduser().resolve() if opts.image_dir else None
    if opts.import_images and image_dir is None:
        image_workspace = tempfile.TemporaryDirectory(prefix="bc_lc_pdf_images_")
        workspaces.append(image_workspace)
        image_dir = Path(image_workspace.name)
    if image_dir is not None:
        image_dir.mkdir(parents=True, exist_ok=True)

    mode = _normalize_import_mode(opts.import_mode)
    extracted: list[ExtractedPage] = []
    page_raster_job_pixels = 0
    local_composite_job_pixels = 0

    with safe_open(pdf_path) as doc:
        pages = parse_pages_spec(opts.pages, len(doc))
        for page_position, page_number in enumerate(pages, start=1):
            check_cancel(opts.cancel_requested, f"before extracting page {page_number}")
            report_progress(
                opts.progress_callback,
                f"Extracting source page {page_number} ({page_position}/{len(pages)})",
            )
            try:
                page = doc.load_page(page_number - 1)
            except Exception as exc:
                if "cycle in page tree" in str(exc).lower():
                    # MuPDF's failed load_page traceback retains a native
                    # document wrapper (including its Windows file handle),
                    # even after the surrounding Document context closes.
                    # Keep the cause's type/message while dropping those
                    # native frames from this deliberately normalized error.
                    raise ValueError(
                        "This PDF's page list refers to itself in a loop, "
                        f"so page {page_number} cannot be read."
                    ) from exc.with_traceback(None)
                raise
            effective_mode = mode
            resolved_reason = ""
            # Every mode fetches the rows here (still once per page), so a clipped
            # fill the extractor cannot read costs that fill and not the page.
            drawings = get_clip_aware_drawings(page)
            # Read before anything rebuilds the list: the records ride on it.
            page_clip_fill_issues = clip_fill_issues(drawings)

            if mode == "auto":
                classifier_rows = getattr(drawings, "classifier_rows", drawings)
                if drawings_need_text_counts(classifier_rows):
                    text_blocks = page.get_text("blocks") or []
                    text_words = page.get_text("words") or []
                else:
                    text_blocks = []
                    text_words = []
                auto_decision = _classify_auto_page(
                    classifier_rows,
                    text_blocks_count=len(text_blocks),
                    text_words_count=len(text_words),
                    page_area=_rect_area(page.rect),
                )
                auto_type = auto_decision.get("type", "vectors")
                if auto_type in {"glyph_flood", "fill_art", "raster_candidate"}:
                    effective_mode = "raster"
                    resolved_reason = f"{auto_type}: {auto_decision.get('reason','')}"
                else:
                    effective_mode = "vector"
                    resolved_reason = auto_decision.get("reason") or "Standard vector content"
            elif mode == "vector":
                resolved_reason = "User forced vector mode"
            elif mode == "raster":
                resolved_reason = "User forced raster mode"
            elif mode == "hybrid":
                resolved_reason = "User forced hybrid mode"

            page_data, unreadable_clip_fills = _extract_page_keeping_the_rest(
                page, page_number, opts, drawings
            )
            # Arc fitting partitions its candidates from straight paths. Restore
            # source paint order before any editable fills or strokes are emitted.
            if all(p.source_draw_order is not None for p in page_data.primitives):
                page_data.primitives.sort(key=lambda p: p.source_draw_order)
            from .unpainted_text import separate_unpainted_text
            source_text_items = page_data.text_items
            page_data.text_items, unpainted_text = separate_unpainted_text(page, source_text_items)
            page_clip_fill_issues += unreadable_clip_fills
            check_cancel(opts.cancel_requested, f"after vectors on page {page_number}")

            requested_text_representation = str(
                opts.requested_text_representation or "text"
            ).strip().lower()
            if requested_text_representation == "text3d":
                requested_text_representation = "3d_text"
            preserve_requested_text = bool(
                opts.import_text
                and requested_text_representation
                in {"text", "labels", "glyphs", "geometry", "3d_text", "raster"}
                and page_data.text_items
            )
            if preserve_requested_text and effective_mode == "raster":
                if mode == "auto":
                    effective_mode = "vector"
                    resolved_reason = (
                        f"Requested {requested_text_representation} text representation "
                        "retained; auto raster preemption disabled."
                    )
                else:
                    effective_mode = "hybrid"
                    resolved_reason = (
                        "User-forced raster page retained together with requested "
                        f"{requested_text_representation} text representation."
                    )

            include_vectors = effective_mode in {"vector", "hybrid"}
            retained_content = None
            retained_content_prepared = False
            if include_vectors:
                _prepare_vector_page_data(page_data, opts)
                if _has_viable_vector_content(page_data):
                    retained_content = (list(page_data.primitives), list(page_data.text_items))
                    retained_content_prepared = True
            else:
                if _has_viable_vector_content(page_data):
                    retained_content = (list(page_data.primitives), list(page_data.text_items))
                page_data.primitives = []
                page_data.text_items = []

            if (
                mode == "auto"
                and effective_mode != "raster"
                and opts.raster_fallback
                and not preserve_requested_text
            ):
                if _looks_like_text_cloud_page(len(page_data.primitives), len(page_data.text_items)):
                    if opts.pictures_supported:
                        effective_mode = "raster"
                        resolved_reason = "Text-cloud page -- fallback to raster"
                    else:
                        # The target (DXF R12) cannot hold the page picture,
                        # so a picture-only page would arrive as an empty
                        # outline. Keep its lines; the picture is still
                        # offered, and the exporter outlines and reports it.
                        effective_mode = "hybrid"
                        resolved_reason = (
                            "Text-cloud page -- fallback: the target cannot hold a "
                            "page picture, so the page's lines are kept"
                        )
                elif _looks_like_page_frame_only(page_data) and _page_paints_smooth_shading(page):
                    # A smooth shading is not delivered as lines yet, and a
                    # vector page holding one cannot be written today: keep
                    # the picture route such a page always had. Any other
                    # frame page stays lines (and text); the vector branch
                    # below lays a page picture under them only on evidence
                    # that the extractor missed ink.
                    effective_mode = "raster"
                    resolved_reason = "Page frame with a smooth shading -- fallback to raster"
                if effective_mode == "raster":
                    if _has_viable_vector_content(page_data):
                        retained_content = (list(page_data.primitives), list(page_data.text_items))
                        retained_content_prepared = True
                    page_data.primitives = []
                    page_data.text_items = []

            profile = profile_page(page_data)
            images = []
            raster_failure_detail = ""
            check_cancel(opts.cancel_requested, f"before images on page {page_number}")
            if opts.import_images:
                if effective_mode in {"raster", "hybrid"}:
                    rendered, raster_failure_detail = _render_page_raster_safely(
                        page,
                        page_number,
                        opts,
                        image_dir,
                        masked_text_items=(
                            page_data.text_items if preserve_requested_text else ()
                        ),
                    )
                    if rendered is not None:
                        rendered_pixels = int(rendered.pixel_size[0]) * int(
                            rendered.pixel_size[1]
                        )
                        if (
                            page_raster_job_pixels + rendered_pixels
                            > PAGE_RASTER_MAX_JOB_PIXELS
                        ):
                            try:
                                Path(rendered.path).unlink(missing_ok=True)
                            except OSError:
                                pass
                            rendered = None
                            raster_failure_detail = (
                                "document raster budget exceeded; import fewer pages "
                                "per job"
                            )
                        else:
                            page_raster_job_pixels += rendered_pixels
                            images.append(rendered)
                            raster_failure_detail = ""
                elif effective_mode == "vector":
                    images = _extract_images(doc, page, page_number, opts, image_dir)
                    inline_placements = [
                        placement
                        for placement in images
                        if str(placement.source_kind).startswith("inline_image")
                    ]
                    inline_source_count = sum(
                        max(1, int(placement.source_instance_count or 1))
                        for placement in inline_placements
                    )
                    if inline_source_count:
                        if any(
                            placement.source_kind == "inline_image_page_fidelity_required"
                            for placement in inline_placements
                        ):
                            delivery_detail = (
                                "one exact page-fidelity image surface"
                            )
                        elif any(
                            placement.source_kind == "inline_image_composite"
                            for placement in inline_placements
                        ):
                            delivery_detail = "one images-only composite"
                        else:
                            delivery_detail = (
                                f"{len(inline_placements)} individual image placements"
                            )
                        prior_reason = resolved_reason or "Vector content retained"
                        resolved_reason = (
                            f"{prior_reason}; preserved {inline_source_count} inline image "
                            f"instances as {delivery_detail} while retaining vector/text content"
                        )
                    has_text = bool(page_data.text_items)
                    vector_empty = not page_data.primitives and not has_text
                    # A page picture here goes to an empty page, or under the
                    # lines and text of a frame page (a border near the paper
                    # edge plus a few items) that shows ink the extractor
                    # missed -- e.g. a pattern fill: a cheap coarse render is
                    # the evidence. Otherwise it would just duplicate them.
                    missed_ink = 0.0
                    if (
                        opts.raster_fallback
                        and not vector_empty
                        and not images
                        and _looks_like_page_frame_only(page_data)
                    ):
                        missed_ink = _frame_page_unextracted_ink_ratio(page, page_data, opts)
                    frame_missed_ink = missed_ink > FRAME_PAGE_MISSED_INK_RATIO
                    if opts.raster_fallback and (vector_empty or frame_missed_ink) and not images:
                        rendered, raster_failure_detail = _render_page_raster_safely(
                            page,
                            page_number,
                            opts,
                            image_dir,
                            masked_text_items=(
                                page_data.text_items if preserve_requested_text else ()
                            ),
                        )
                        if rendered is not None:
                            rendered_pixels = int(rendered.pixel_size[0]) * int(
                                rendered.pixel_size[1]
                            )
                            if (
                                page_raster_job_pixels + rendered_pixels
                                > PAGE_RASTER_MAX_JOB_PIXELS
                            ):
                                try:
                                    Path(rendered.path).unlink(missing_ok=True)
                                except OSError:
                                    pass
                                rendered = None
                                raster_failure_detail = (
                                    "document raster budget exceeded; import fewer "
                                    "pages per job"
                                )
                            else:
                                page_raster_job_pixels += rendered_pixels
                                images.append(rendered)
                                raster_failure_detail = ""
                                if vector_empty:
                                    effective_mode = "raster"
                                    resolved_reason = "Vector empty -- raster fallback"
                                else:
                                    # The lines and text stay editable; the
                                    # picture under them carries what they miss.
                                    # "fallback" in the reason marks the step-down
                                    # for the import report.
                                    effective_mode = "hybrid"
                                    resolved_reason = (
                                        "Page frame with unextracted ink "
                                        f"({missed_ink:.1%} of the page) -- fallback: "
                                        "page picture kept under the lines and text"
                                    )
            elif effective_mode in {"raster", "hybrid"}:
                raster_failure_detail = "image delivery disabled"

            raster_fallback_failed = False
            if raster_failure_detail:
                if not _restore_viable_vector_content(
                    page_data,
                    retained_content,
                    content_prepared=retained_content_prepared,
                    options=opts,
                ):
                    raise RuntimeError(
                        f"Page {page_number}: raster render failed ({raster_failure_detail}); "
                        "no viable vector/text representation remains."
                    )
                profile = profile_page(page_data)
                if effective_mode == "raster":
                    effective_mode = "vector"
                prior_reason = resolved_reason or "Raster representation requested"
                resolved_reason = (
                    f"{prior_reason}; raster render failed ({raster_failure_detail}); "
                    "retained vector/text representation"
                )
                raster_fallback_failed = True

            from .image_paint_order import bind_image_paint_order
            from .source_line_dashes import bind_source_line_dashes

            image_paint_order = bind_image_paint_order(page, page_data, images)
            source_line_dashes = bind_source_line_dashes(page, page_data, opts.scale, opts.flip_y)
            from librecad_pdf_importer.raster_geometry import display_to_model_matrix
            from .final_rect_paint import bind_final_rect_paints
            display_to_model = display_to_model_matrix(page.rect, opts.scale, opts.flip_y)
            from .stroke_footprint import bind_source_capsules
            source_capsules = bind_source_capsules(page, page_data, display_to_model)
            nontext_composites = []
            from .nontext_composite import multiply_modes, qualify_recipes, render_recipes, pixel_count
            if any(multiply_modes(row['source_proof']['source_blend_modes']) for row in source_capsules):
                capsule_proofs = {row['source_seqno']: row['source_proof'] for row in source_capsules}
                capsule_source_hash = source_capsules[0]['source_pdf_sha256']
                recipes = qualify_recipes(page, capsule_proofs, source_sha256=capsule_source_hash,
                                          page_number=page_number, dpi=600)
                recipe_pixels = sum(pixel_count(recipe) for recipe in recipes)
                if local_composite_job_pixels + recipe_pixels > 64_000_000:
                    recipes, recipe_pixels = [], 0
                local_composite_job_pixels += recipe_pixels
                rendered = render_recipes(page, recipes, fitz)
                nontext_composites = [dict(recipe=recipe, png=png, pixels=evidence)
                                      for recipe, (png, evidence) in zip(recipes, rendered, strict=True)]
                with Path(pdf_path).open('rb') as source_stream:
                    if hashlib.file_digest(source_stream, 'sha256').hexdigest() != capsule_source_hash:
                        raise RuntimeError('Original PDF changed while preparing source blend display')
            composite_seqnos = {row['recipe']['source_paint_order'] for row in nontext_composites}
            capsule_seqnos = [row['source_seqno'] for row in source_capsules
                             if row['source_seqno'] in composite_seqnos or
                             all(mode == 'Normal' for mode in row['source_proof']['source_blend_modes'])]
            capsule_vector_order = bind_image_paint_order(page, page_data, [], capsule_seqnos) if capsule_seqnos else None
            capsule_order = (bind_image_paint_order(page, page_data, images, capsule_seqnos)
                             if images and capsule_seqnos else capsule_vector_order)
            final_rect_paints = bind_final_rect_paints(page, page_data)
            rotation = _page_rotation_transform(page.rect, getattr(page, "rotation_matrix", None))
            a, b, c, d, e, f = display_to_model
            for paint in final_rect_paints:
                x0, y0, x1, y1 = paint["source_bbox_pdf"]
                display = [_transform_pdf_point(x, y, rotation) for x, y in
                           ((x0, y0), (x1, y0), (x1, y1), (x0, y1))]
                model = [(a*x+c*y+e, b*x+d*y+f) for x, y in display]
                expected_bounds = (min(p[0] for p in model), min(p[1] for p in model),
                                   max(p[0] for p in model), max(p[1] for p in model))
                tolerance = max(1e-6, max(page.rect.width, page.rect.height)*a*1e-7)
                if not all(math.isclose(x, y, abs_tol=tolerance, rel_tol=0.0)
                           for x, y in zip(expected_bounds, paint["model_bounds"], strict=True)):
                    raise RuntimeError("Final source paint rectangle does not match its page transform")
                if not math.isclose(paint["stroke_width_model"], paint["stroke_width_pdf"]*a,
                                    abs_tol=tolerance, rel_tol=0.0):
                    raise RuntimeError("Final source paint stroke width does not match its page scale")
                paint["proof"] = {**paint["proof"], "display_to_model": list(display_to_model),
                                  "source_to_display_rotation": list(rotation),
                                  "source_model_bounds_verified": True}
            # Keep search-only spans in the public source inventory and in
            # per-item export accounting, without treating them as page ink.
            if opts.import_text and unpainted_text:
                kept = {item.id for item in page_data.text_items}
                if opts.max_text_items_per_page is not None:
                    room = max(0, opts.max_text_items_per_page - len(kept))
                    unpainted_text = unpainted_text[:room]
                kept.update(item.id for item, _ in unpainted_text)
                page_data.text_items = [item for item in source_text_items if item.id in kept]
            extracted.append(ExtractedPage(
                page_data=page_data,
                profile=profile,
                images=images,
                resolved_mode=effective_mode,
                resolved_reason=resolved_reason,
                raster_fallback_failed=raster_fallback_failed,
                image_paint_order=image_paint_order,
                source_line_dashes=source_line_dashes,
                display_to_model=display_to_model,
                final_rect_paints=final_rect_paints,
                source_capsules=source_capsules,
                nontext_composites=nontext_composites,
                capsule_paint_order=capsule_order,
                capsule_vector_paint_order=capsule_vector_order,
                clip_fill_issues=[
                    dict(issue, page=page_number) for issue in page_clip_fill_issues
                ],
                glyph_code_issues=core_glyph_code_issues(page),
                unpainted_text=unpainted_text if opts.import_text else [],
            ))
            report_progress(
                opts.progress_callback,
                f"Extracted source page {page_number} ({page_position}/{len(pages)})",
            )
        # Read after the pages: MuPDF may also repair while it loads a page.
        pdf_repaired = was_repaired(doc)

    return DocumentExtraction(
        pdf_path=pdf_path,
        pages=extracted,
        requested_mode=mode,
        pdf_repaired=pdf_repaired,
        _temporary_image_workspace=image_workspace,
    )


def _normalize_import_mode(raw: str | None) -> str:
    """Normalize a mode string to BCS-ARCH-001: auto | vector | raster | hybrid."""
    mode = (raw or "auto").strip().lower()
    if mode == "vector":
        return "vector"
    if mode == "raster":
        return "raster"
    if mode == "hybrid":
        return "hybrid"
    return "auto"


def _promote_arcs(page_data: PageData, arc_fit_tol_mm: float, min_arc_span_deg: float) -> None:
    for primitive in page_data.primitives:
        if primitive.type not in {"polyline", "closed_loop"}:
            continue
        pts = primitive.points or []
        if len(pts) < 6:
            continue
        fit = circle_fit(pts)
        if not fit:
            continue
        cx, cy, radius, rms = fit
        if rms > arc_fit_tol_mm or radius <= 0:
            continue

        angles = [math.degrees(math.atan2(y - cy, x - cx)) for x, y in pts]
        unwrapped = _unwrap_angles(angles)
        span = max(unwrapped) - min(unwrapped)

        if primitive.closed and span >= 330.0:
            primitive.type = "circle"
            primitive.center = (cx, cy)
            primitive.radius = radius
            primitive.start_angle = 0.0
            primitive.end_angle = 360.0
            continue

        if span < min_arc_span_deg or (primitive.closed and primitive.fill_color is not None):
            continue

        # DXF arcs always sweep counter-clockwise from start to end. A polyline
        # traversed clockwise (unwrapped angles decreasing) must therefore be
        # emitted as (last, first), or the ARC becomes the complementary half:
        # the visual oracle found 34 bolt/weld circles on 1011 drawn as two
        # identical left halves ("C") because both halves were emitted this way.
        start, end = _dxf_arc_angles(unwrapped[0], unwrapped[-1])
        primitive.type = "arc"
        primitive.center = (cx, cy)
        primitive.radius = radius
        primitive.start_angle = start
        primitive.end_angle = end
        primitive.closed = False


def _prune_micro_segments(page_data: PageData, min_segment_mm: float) -> None:
    if min_segment_mm <= 0:
        return
    kept = []
    for primitive in page_data.primitives:
        if primitive.type == "line" and len(primitive.points or []) == 2:
            (x0, y0), (x1, y1) = primitive.points
            if math.hypot(x1 - x0, y1 - y0) < min_segment_mm:
                continue
        kept.append(primitive)
    page_data.primitives = kept


def _wrap_angle(value: float) -> float:
    while value < 0.0:
        value += 360.0
    while value >= 360.0:
        value -= 360.0
    return value


def _unwrap_angles(values: list[float]) -> list[float]:
    if not values:
        return []
    unwrapped = [values[0]]
    for angle in values[1:]:
        prev = unwrapped[-1]
        candidate = angle
        while candidate - prev > 180.0:
            candidate -= 360.0
        while candidate - prev < -180.0:
            candidate += 360.0
        unwrapped.append(candidate)
    return unwrapped


def _rect_area(rect) -> float:
    try:
        if rect is None:
            return 0.0
        if hasattr(rect, "width") and hasattr(rect, "height"):
            return max(0.0, float(rect.width) * float(rect.height))
        if len(rect) >= 4:
            return max(0.0, abs(float(rect[2]) - float(rect[0])) * abs(float(rect[3]) - float(rect[1])))
    except (TypeError, ValueError):
        return 0.0
    return 0.0


def _classify_auto_page(
    drawings: list[dict],
    *,
    text_blocks_count: int,
    text_words_count: int,
    page_area: float,
) -> dict:
    if not drawings:
        if text_blocks_count > 0 or text_words_count > 0:
            return {"type": "text_only", "reason": "No vector drawings; preserving extractable text."}
        return {"type": "raster_candidate", "reason": "No vector drawings."}

    total = len(drawings)
    has_fill = 0
    has_stroke = 0
    fill_only = 0
    tiny_rects = 0
    total_items = 0
    max_rect_ratio = 0.0

    for d in drawings:
        f = d.get("fill")
        s = d.get("color") or d.get("stroke")
        if f is not None:
            has_fill += 1
        if s is not None:
            has_stroke += 1
        if f is not None and s is None:
            fill_only += 1

        items = d.get("items", []) or []
        total_items += len(items)

        rect = d.get("rect")
        rect_area = _rect_area(rect)
        if rect_area > 0 and page_area > 0:
            max_rect_ratio = max(max_rect_ratio, rect_area / page_area)
        if len(items) == 1 and items[0][0] == "re":
            if rect_area <= 36.0:
                tiny_rects += 1

    fill_ratio = has_fill / float(max(total, 1))
    stroke_ratio = has_stroke / float(max(total, 1))
    fill_only_ratio = fill_only / float(max(total, 1))
    tiny_rect_ratio = tiny_rects / float(max(total, 1))

    if (
        total >= AUTO_GLYPH_DRAWING_THRESHOLD
        and fill_ratio >= AUTO_GLYPH_FILL_RATIO
        and tiny_rect_ratio >= AUTO_GLYPH_TINY_RECT_RATIO
        and stroke_ratio <= AUTO_GLYPH_STROKE_SPARSE_RATIO
    ):
        return {"type": "glyph_flood", "reason": "Dense filled glyph-like vectors."}

    # Average items per drawing — glyph vectors typically have 1-3 items each,
    # while real drawings (garden plans, floor plans) have many more
    avg_items = total_items / float(max(total, 1))

    if (
        total >= AUTO_GLYPH_DRAWING_THRESHOLD
        and (text_blocks_count >= AUTO_GLYPH_TEXT_BLOCK_THRESHOLD or text_words_count >= AUTO_GLYPH_WORD_THRESHOLD)
        and stroke_ratio <= AUTO_GLYPH_STROKE_SPARSE_RATIO
        and fill_ratio >= AUTO_GLYPH_FILL_RATIO
        and tiny_rect_ratio >= 0.10
        and avg_items <= 8.0
    ):
        return {"type": "glyph_flood", "reason": "Text-dense glyph vector flood."}

    if (
        total >= AUTO_FILL_DRAWING_THRESHOLD
        and fill_only_ratio >= AUTO_FILL_HEAVY_RATIO
        and stroke_ratio <= AUTO_FILL_STROKE_MAX
        and avg_items <= 5.0
    ):
        return {"type": "fill_art", "reason": "Fill-dominant decorative vectors."}

    if (
        fill_only_ratio >= AUTO_FILL_PURE_RATIO
        and stroke_ratio <= AUTO_FILL_PURE_STROKE_MAX
        and total >= AUTO_FILL_PURE_MIN_GROUPS
        and (total_items >= AUTO_FILL_PURE_MIN_ITEMS or max_rect_ratio >= AUTO_FILL_PURE_LARGE_RECT_RATIO)
        and avg_items <= 5.0
    ):
        return {"type": "fill_art", "reason": "Pure-fill decorative vectors."}

    return {"type": "vectors", "reason": "Normal vector content."}


def _looks_like_text_cloud_page(primitives_count: int, text_count: int) -> bool:
    if primitives_count == 0:
        return False
    if text_count < 180:
        return False
    return (text_count / float(max(primitives_count, 1))) >= 2.5


# A frame page goes to a picture only when ink the extractor did not deliver
# covers more than this share of the page (coarse render, dilated cover).
FRAME_PAGE_MISSED_INK_RATIO = 0.005
_FRAME_PAGE_PROBE_DPI = 36
_FRAME_PAGE_INK_LEVEL = 200      # 8-bit grey below this is ink
_FRAME_PAGE_COVER_PT = 4.0       # dilation around delivered content, in points


def _page_paints_smooth_shading(page) -> bool:
    """True when the page paints a smooth shading (PDF ``sh``) anywhere.

    If the paint log cannot be read, answer True: that keeps the previous
    picture route for a frame page.
    """

    try:
        return any(row[0] == "fill-shade" for row in page.get_bboxlog())
    except Exception:  # noqa: BLE001 - no evidence: keep the previous picture route
        return True


def _frame_page_unextracted_ink_ratio(page, page_data: PageData, opts) -> float:
    """Share of the page showing ink that no delivered item accounts for.

    Renders the page coarsely, then paints a cover of everything the importer
    will deliver -- each vector primitive (stroked wide, closed shapes filled),
    every text box (delivered or not: text is never "missed" content) and every
    picture's box -- and counts ink pixels the cover leaves bare. Any failure
    returns 1.0, which keeps the previous picture route.
    """

    try:
        from librecad_pdf_importer.raster_geometry import display_to_model_matrix

        rect = page.rect
        a, _b, _c, d, _e, f = display_to_model_matrix(rect, opts.scale, opts.flip_y)

        def to_display(point):
            return (float(point[0]) / a, (float(point[1]) - f) / d)

        zoom = _FRAME_PAGE_PROBE_DPI / 72.0
        matrix = fitz.Matrix(zoom, zoom)
        source = page.get_pixmap(matrix=matrix, colorspace=fitz.csGRAY, alpha=False)
        cover_doc = fitz.open()
        try:
            cover_page = cover_doc.new_page(width=rect.width, height=rect.height)
            shape = cover_page.new_shape()
            pad = _FRAME_PAGE_COVER_PT
            for prim in list(page_data.primitives or ()):
                points = [to_display(point) for point in list(prim.points or ())]
                if not points and prim.center is not None and prim.radius:
                    cx, cy = to_display(prim.center)
                    radius = abs(float(prim.radius) / a)
                    shape.draw_circle((cx, cy), radius)
                    shape.finish(color=(0, 0, 0), width=2 * pad)
                    continue
                if len(points) == 1:
                    points = points * 2
                if len(points) < 2:
                    continue
                closed = bool(prim.closed or prim.fill_color is not None)
                width_pt = abs(float(prim.line_width or 0.0) / a)
                shape.draw_polyline(points + ([points[0]] if closed else []))
                shape.finish(
                    color=(0, 0, 0),
                    fill=(0, 0, 0) if prim.fill_color is not None else None,
                    width=width_pt + 2 * pad,
                    closePath=closed,
                )
            boxes = [
                fitz.Rect(word[:4]) * page.rotation_matrix
                for word in page.get_text("words")
            ]
            boxes.extend(
                fitz.Rect(info["bbox"]) * page.rotation_matrix
                for info in page.get_image_info()
            )
            for item in list(page_data.text_items or ()):
                bbox = getattr(item, "bbox", None)
                if bbox:
                    (x0, y0), (x1, y1) = to_display(bbox[:2]), to_display(bbox[2:4])
                    boxes.append(fitz.Rect(x0, y0, x1, y1).normalize())
            for box in boxes:
                if box.is_infinite:
                    continue
                shape.draw_rect(fitz.Rect(box.x0 - pad, box.y0 - pad, box.x1 + pad, box.y1 + pad))
                shape.finish(color=None, fill=(0, 0, 0), width=0)
            shape.commit()
            cover = cover_page.get_pixmap(matrix=matrix, colorspace=fitz.csGRAY, alpha=False)
        finally:
            cover_doc.close()
        if (source.width, source.height) != (cover.width, cover.height):
            return 1.0
        ink = _FRAME_PAGE_INK_LEVEL
        bare = sum(
            1
            for page_value, cover_value in zip(source.samples, cover.samples, strict=True)
            if page_value < ink and cover_value == 255
        )
        return bare / float(max(1, source.width * source.height))
    except Exception:  # noqa: BLE001 - no evidence: keep the previous picture route
        return 1.0


def _primitive_bbox_area_ratio(prim, page_area_mm2: float) -> float:
    if page_area_mm2 <= 1e-9:
        return 0.0
    try:
        if getattr(prim, "bbox", None):
            x0, y0, x1, y1 = prim.bbox
            return max(0.0, (abs(float(x1) - float(x0)) * abs(float(y1) - float(y0))) / page_area_mm2)
    except (TypeError, ValueError):
        return 0.0
    try:
        pts = list(getattr(prim, "points", []) or [])
        if len(pts) >= 3:
            xs = [float(p[0]) for p in pts]
            ys = [float(p[1]) for p in pts]
            return max(0.0, ((max(xs) - min(xs)) * (max(ys) - min(ys))) / page_area_mm2)
    except (TypeError, ValueError):
        return 0.0
    return 0.0


def _looks_like_page_frame_only(page_data: PageData) -> bool:
    prims = list(getattr(page_data, "primitives", []) or [])
    if not prims or len(prims) > 12:
        return False
    text_count = len(list(getattr(page_data, "text_items", []) or []))
    if text_count > 12:
        return False
    page_area = max(float(getattr(page_data, "width", 0.0) or 0.0) * float(getattr(page_data, "height", 0.0) or 0.0), 1.0)
    big_frames = 0
    for prim in prims:
        ratio = _primitive_bbox_area_ratio(prim, page_area)
        if ratio >= 0.88:
            big_frames += 1
    return big_frames >= 1


def _svg_number(value: object) -> str:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("inline image transform contains a non-finite value")
    return format(number, ".17g")


class _InlineImageDecodeIncomplete(RuntimeError):
    """One or more inventoried inline images lack individual decoded bytes."""

    def __init__(self, message: str, image_info: Sequence[dict]) -> None:
        super().__init__(message)
        self.image_info = tuple(dict(info) for info in image_info)


def _inline_image_blocks(page: fitz.Page) -> list[tuple[dict, dict]]:
    """Return every displayed inline-image instance paired with decoded bytes."""

    get_image_info = getattr(page, "get_image_info", None)
    if not callable(get_image_info):
        # Test doubles and unsupported legacy bindings cannot claim inline-image
        # completeness; real supported PyMuPDF pages always provide this API.
        return []
    try:
        image_info = list(get_image_info(hashes=True, xrefs=True) or [])
    except (RuntimeError, TypeError, ValueError) as exc:
        raise RuntimeError(f"inline image inventory failed: {exc}") from exc
    inline_info = [info for info in image_info if int(info.get("xref") or 0) == 0]
    if not inline_info:
        return []

    try:
        text_dictionary = page.get_text("dict") or {}
    except (RuntimeError, TypeError, ValueError) as exc:
        raise _InlineImageDecodeIncomplete(
            f"inline image byte extraction failed: {exc}", inline_info
        ) from exc
    # The image-info and structured-text devices do not share block numbers.
    # In particular, an image inside an annotation appearance can be numbered
    # differently. Bind each occurrence to its exact decoded pixels and affine.
    blocks_by_paint = {}
    def paint_key(row, digest):
        transform = tuple(float(value) for value in row.get("transform", ()))
        if len(transform) != 6 or not all(math.isfinite(value) for value in transform):
            raise ValueError("inline image has no finite affine transform")
        return (int(row.get("width", 0)), int(row.get("height", 0)), transform, bytes(digest))
    try:
        for block in text_dictionary.get("blocks", ()):
            if int(block.get("type", -1)) != 1:
                continue
            pixels = fitz.Pixmap(bytes(block["image"]))
            if (pixels.width, pixels.height) != (block.get("width"), block.get("height")):
                raise ValueError("decoded image dimensions disagree with the source block")
            blocks_by_paint.setdefault(paint_key(block, pixels.digest), []).append(block)
    except Exception as exc:
        # MuPDF's FzErrorFormat is not a RuntimeError in all supported engines.
        # A decoding failure must retain the existing page-fidelity route.
        raise _InlineImageDecodeIncomplete(f"inline image pixels cannot be bound: {exc}", inline_info) from exc
    paired: list[tuple[dict, dict]] = []
    for info in image_info:
        number = int(info.get("number", -1))
        try:
            matches = blocks_by_paint.get(paint_key(info, info.get("digest")), [])
        except (RuntimeError, TypeError, ValueError) as exc:
            raise _InlineImageDecodeIncomplete(f"inline image identity is invalid: {exc}", inline_info) from exc
        if not matches:
            raise _InlineImageDecodeIncomplete(
                f"inline image instance {number} has no pixel-and-transform matched block",
                inline_info,
            )
        block = matches.pop(0)
        if int(info.get("xref") or 0) != 0:
            continue  # Consume earlier XObject occurrences before inline peers.
        image_bytes = block.get("image")
        transform = block.get("transform")
        if not isinstance(image_bytes, (bytes, bytearray)) or not image_bytes:
            raise _InlineImageDecodeIncomplete(
                f"inline image instance {number} has no image bytes", inline_info
            )
        if not isinstance(transform, (list, tuple)) or len(transform) != 6:
            raise _InlineImageDecodeIncomplete(
                f"inline image instance {number} has no affine transform", inline_info
            )
        paired.append((info, block))
    return paired


def _inline_block_is_rectilinear(block: dict) -> bool:
    a, b, c, d, _e, _f = [float(value) for value in block["transform"]]
    tolerance = max(abs(a), abs(d), 1.0) * 1e-10
    return a > 0.0 and d > 0.0 and abs(b) <= tolerance and abs(c) <= tolerance


def _inline_delivery_image_bytes(block: dict) -> bytes:
    cached = block.get("_bcs_delivery_image_bytes")
    if isinstance(cached, bytes) and cached:
        return cached
    image_bytes = bytes(block["image"])
    mask_bytes = block.get("mask")
    if isinstance(mask_bytes, (bytes, bytearray)) and mask_bytes:
        try:
            base_pixmap = fitz.Pixmap(image_bytes)
            if not base_pixmap.alpha:
                mask_pixmap = fitz.Pixmap(bytes(mask_bytes))
                if (
                    int(base_pixmap.width) != int(mask_pixmap.width)
                    or int(base_pixmap.height) != int(mask_pixmap.height)
                ):
                    raise ValueError("inline image mask dimensions do not match")
                image_bytes = bytes(fitz.Pixmap(base_pixmap, mask_pixmap).tobytes("png"))
        except (RuntimeError, TypeError, ValueError) as exc:
            raise RuntimeError(f"inline image mask cannot be applied: {exc}") from exc
    block["_bcs_delivery_image_bytes"] = image_bytes
    return image_bytes


def _inline_source_digest(info: dict, block: dict) -> str:
    if block.get("mask"):
        return hashlib.sha256(_inline_delivery_image_bytes(block)).hexdigest()
    digest = info.get("digest")
    if isinstance(digest, (bytes, bytearray)) and digest:
        return bytes(digest).hex()
    return hashlib.sha256(_inline_delivery_image_bytes(block)).hexdigest()


def _extract_inline_images_individually(
    inline_blocks: list[tuple[dict, dict]],
    *,
    page: fitz.Page,
    page_number: int,
    options: ExtractionOptions,
    image_dir: Path,
) -> List[ImagePlacement]:
    """Deliver a tractable rectilinear inline set as reusable source assets."""

    placements: list[ImagePlacement] = []
    written_assets: dict[str, Path] = {}
    asset_profiles: dict[
        str,
        tuple[Tuple[int, int], str, Tuple[int, int, int, int], bool],
    ] = {}
    page_height = float(page.rect.height)
    for info, block in inline_blocks:
        number = int(info.get("number", -1))
        image_bytes = _inline_delivery_image_bytes(block)
        asset_digest = hashlib.sha256(image_bytes).hexdigest()
        asset_path = written_assets.get(asset_digest)
        if asset_path is None:
            extension = (
                "png"
                if block.get("mask")
                else str(block.get("ext") or "png").lower().lstrip(".")
            )
            if extension not in {"png", "jpg", "jpeg", "bmp", "gif", "tif", "tiff"}:
                extension = "png"
            try:
                decoded = fitz.Pixmap(image_bytes)
            except (RuntimeError, TypeError, ValueError) as exc:
                raise RuntimeError(
                    f"inline image instance {number} cannot be decoded: {exc}"
                ) from exc
            if int(decoded.width) <= 0 or int(decoded.height) <= 0:
                raise RuntimeError(f"inline image instance {number} has invalid dimensions")
            alpha_kind, alpha_bbox = _classify_pixmap_alpha(decoded)
            asset_path = image_dir / f"page_{page_number:03d}_inline_{asset_digest}.{extension}"
            asset_path.write_bytes(image_bytes)
            written_assets[asset_digest] = asset_path
            asset_profiles[asset_digest] = (
                (int(decoded.width), int(decoded.height)),
                alpha_kind,
                alpha_bbox,
                bool(decoded.alpha),
            )

        pixel_size, alpha_kind, alpha_bbox, alpha_present = asset_profiles[asset_digest]

        bbox = fitz.Rect(info.get("bbox") or block.get("bbox"))
        if bbox.is_empty or bbox.is_infinite:
            raise RuntimeError(f"inline image instance {number} has an invalid bbox")
        left = min(float(bbox.x0), float(bbox.x1))
        right = max(float(bbox.x0), float(bbox.x1))
        if options.flip_y:
            bottom = page_height - max(float(bbox.y0), float(bbox.y1))
            top = page_height - min(float(bbox.y0), float(bbox.y1))
        else:
            bottom = min(float(bbox.y0), float(bbox.y1))
            top = max(float(bbox.y0), float(bbox.y1))
        placements.append(
            ImagePlacement(
                page_number=page_number,
                x_mm=left * MM_PER_PT * options.scale,
                y_mm=bottom * MM_PER_PT * options.scale,
                width_mm=(right - left) * MM_PER_PT * options.scale,
                height_mm=(top - bottom) * MM_PER_PT * options.scale,
                path=str(asset_path),
                xref=0,
                source_kind="inline_image",
                source_instance_count=1,
                source_bbox_pdf=(
                    float(bbox.x0),
                    float(bbox.y0),
                    float(bbox.x1),
                    float(bbox.y1),
                ),
                source_number=number,
                source_digest=_inline_source_digest(info, block),
                pixel_size=pixel_size,
                alpha_kind=alpha_kind,
                alpha_bbox_px=alpha_bbox,
                alpha_present=alpha_present,
            )
        )
    return placements


def _images_only_composite_dpi(page: fitz.Page, options: ExtractionOptions) -> int:
    """DPI for an images-only composite that stays inside the pixel budget.

    A full-page vector bake is not used when the requested DPI would allocate
    a sheet-sized raster. The floor is 36 DPI even if a caller sets the budget
    below that, so a vector page still receives the image cluster.
    """

    requested = max(36, int(getattr(options, "raster_dpi", None) or 200))
    width = float(page.rect.width)
    height = float(page.rect.height)
    if width <= 0.0 or height <= 0.0:
        return requested

    def pixels(dpi: int) -> int:
        return (
            max(1, int(math.ceil(width * dpi / 72.0)))
            * max(1, int(math.ceil(height * dpi / 72.0)))
        )

    if pixels(requested) <= INLINE_IMAGE_COMPOSITE_MAX_PIXELS:
        return requested
    best = 36
    low = 36
    high = requested
    while low <= high:
        mid = (low + high) // 2
        if pixels(mid) <= INLINE_IMAGE_COMPOSITE_MAX_PIXELS:
            best = mid
            low = mid + 1
        else:
            high = mid - 1
    return best


def _render_inline_image_composite(
    inline_blocks: list[tuple[dict, dict]],
    *,
    page: fitz.Page,
    page_number: int,
    options: ExtractionOptions,
    image_dir: Path,
    dpi: Optional[int] = None,
) -> ImagePlacement:
    """Render only inline images through one transparent MuPDF SVG page."""

    definitions: list[str] = []
    uses: list[str] = []
    asset_ids: dict[str, str] = {}
    for _info, block in inline_blocks:
        image_bytes = _inline_delivery_image_bytes(block)
        asset_digest = hashlib.sha256(image_bytes).hexdigest()
        asset_id = asset_ids.get(asset_digest)
        if asset_id is None:
            asset_id = f"img{len(asset_ids)}"
            asset_ids[asset_digest] = asset_id
            extension = (
                "png"
                if block.get("mask")
                else str(block.get("ext") or "png").lower().lstrip(".")
            )
            mime_subtype = "jpeg" if extension in {"jpg", "jpeg"} else extension
            if mime_subtype not in {"png", "jpeg", "bmp", "gif", "tiff"}:
                mime_subtype = "png"
            encoded = base64.b64encode(image_bytes).decode("ascii")
            definitions.append(
                f'<image id="{asset_id}" width="1" height="1" '
                'preserveAspectRatio="none" '
                f'href="data:image/{mime_subtype};base64,{encoded}"/>'
            )
        transform = " ".join(_svg_number(value) for value in block["transform"])
        uses.append(f'<use href="#{asset_id}" transform="matrix({transform})"/>')

    page_rect = page.rect
    width = float(page_rect.width)
    height = float(page_rect.height)
    if width <= 0.0 or height <= 0.0:
        raise RuntimeError("inline image composite source page is empty")
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" '
        f'width="{_svg_number(width)}" height="{_svg_number(height)}" '
        f'viewBox="{_svg_number(page_rect.x0)} {_svg_number(page_rect.y0)} '
        f'{_svg_number(width)} {_svg_number(height)}">'
        f'<defs>{"".join(definitions)}</defs>{"".join(uses)}</svg>'
    ).encode("ascii")
    if dpi is None:
        dpi = _images_only_composite_dpi(page, options)
    dpi = max(36, int(dpi))
    try:
        with fitz.open("svg", svg) as image_document:
            pixmap = image_document[0].get_pixmap(
                matrix=fitz.Matrix(dpi / 72.0, dpi / 72.0),
                alpha=True,
            )
            if not pixmap.alpha:
                raise RuntimeError("inline image composite lost transparency")
            alpha_kind, alpha_bbox = _classify_pixmap_alpha(pixmap)
            asset_path = image_dir / (
                f"page_{page_number:03d}_inline_composite_"
                f"{len(inline_blocks)}_{dpi}dpi.png"
            )
            pixmap.save(str(asset_path))
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        raise RuntimeError(f"inline image composite render failed: {exc}") from exc

    return ImagePlacement(
        page_number=page_number,
        x_mm=0.0,
        y_mm=0.0,
        width_mm=width * MM_PER_PT * options.scale,
        height_mm=height * MM_PER_PT * options.scale,
        path=str(asset_path),
        xref=0,
        source_kind="inline_image_composite",
        source_instance_count=len(inline_blocks),
        source_bbox_pdf=(
            float(page_rect.x0),
            float(page_rect.y0),
            float(page_rect.x1),
            float(page_rect.y1),
        ),
        source_digest=_inline_composite_source_digest(inline_blocks),
        pixel_size=(int(pixmap.width), int(pixmap.height)),
        alpha_kind=alpha_kind,
        alpha_bbox_px=alpha_bbox,
        alpha_present=bool(pixmap.alpha),
    )


def _inline_composite_source_digest(
    inline_blocks: list[tuple[dict, dict]],
) -> str:
    digest = hashlib.sha256()
    for info, block in inline_blocks:
        digest.update(bytes.fromhex(_inline_source_digest(info, block)))
        transform = " ".join(_svg_number(value) for value in block["transform"])
        digest.update(transform.encode("ascii"))
    return digest.hexdigest()


def _inline_inventory_source_digest(image_info: Sequence[dict]) -> str:
    """Hash source identity for an inventory that cannot be decoded item-wise."""

    digest = hashlib.sha256()
    for info in image_info:
        digest.update(str(int(info.get("number", -1))).encode("ascii"))
        for key in ("bbox", "transform"):
            values = info.get(key) or ()
            digest.update(
                " ".join(_svg_number(value) for value in values).encode("ascii")
            )
        source_digest = info.get("digest")
        if isinstance(source_digest, (bytes, bytearray)):
            digest.update(bytes(source_digest))
        else:
            digest.update(str(source_digest or "").encode("utf-8"))
    return digest.hexdigest()


def _inline_page_fidelity_marker(
    *,
    source_instance_count: int,
    source_digest: str,
    page: fitz.Page,
    page_number: int,
    options: ExtractionOptions,
) -> ImagePlacement:
    page_rect = page.rect
    width = float(page_rect.width)
    height = float(page_rect.height)
    dpi = max(36, int(options.raster_dpi or 200))
    pixel_size = (
        max(1, int(math.ceil(width * dpi / 72.0))),
        max(1, int(math.ceil(height * dpi / 72.0))),
    )
    return ImagePlacement(
        page_number=page_number,
        x_mm=0.0,
        y_mm=0.0,
        width_mm=width * MM_PER_PT * options.scale,
        height_mm=height * MM_PER_PT * options.scale,
        path="",
        xref=0,
        source_kind="inline_image_page_fidelity_required",
        source_instance_count=int(source_instance_count),
        source_bbox_pdf=(
            float(page_rect.x0),
            float(page_rect.y0),
            float(page_rect.x1),
            float(page_rect.y1),
        ),
        source_digest=str(source_digest),
        pixel_size=pixel_size,
        alpha_kind="compositing_required",
        alpha_bbox_px=(0, 0, pixel_size[0], pixel_size[1]),
        alpha_present=True,
    )


def _inline_image_page_fidelity_marker(
    inline_blocks: list[tuple[dict, dict]],
    *,
    page: fitz.Page,
    page_number: int,
    options: ExtractionOptions,
) -> ImagePlacement:
    """Record compositing need without allocating a large transparent page raster."""

    return _inline_page_fidelity_marker(
        source_instance_count=len(inline_blocks),
        source_digest=_inline_composite_source_digest(inline_blocks),
        page=page,
        page_number=page_number,
        options=options,
    )


def _image_mask_rgba(gray):
    """Turn a decoded image mask into black ink with a transparent background.

    PDF image masks paint where the sample is 0 and leave the page alone
    otherwise. Hosts that cannot stencil still get a transparent picture,
    and a binary mask sends the page through the existing page-picture path.
    """
    width, height = int(gray.width), int(gray.height)
    stride = int(getattr(gray, "stride", width) or width)
    raw = memoryview(gray.samples)
    out = bytearray(width * height * 4)
    for y in range(height):
        row = raw[y * stride: y * stride + width]
        for x, sample in enumerate(row):
            if sample == 0:
                out[(y * width + x) * 4 + 3] = 255
    return fitz.Pixmap(fitz.csRGB, width, height, bytes(out), True)


def _pixmap_for_xobject(doc: fitz.Document, xref: int):
    """Load one image, including a stencil whose pixmap has no color space."""
    pixmap = fitz.Pixmap(doc, xref)
    if getattr(pixmap, "colorspace", None) is not None:
        return pixmap
    extracted = doc.extract_image(xref)
    image_bytes = extracted.get("image") if isinstance(extracted, dict) else None
    if not image_bytes:
        raise RuntimeError("image has no colorspace and no decoded bytes")
    decoded = fitz.Pixmap(bytes(image_bytes))
    if (
        int(decoded.n) == 1
        and not decoded.alpha
        and getattr(decoded, "colorspace", None) is not None
    ):
        return _image_mask_rgba(decoded)
    return decoded


def _extract_images(doc: fitz.Document, page: fitz.Page, page_number: int,
                    options: ExtractionOptions, image_dir: Optional[Path]) -> List[ImagePlacement]:
    placements: list[ImagePlacement] = []
    if image_dir is None:
        return placements

    unresolved_inline_marker = None
    try:
        inline_blocks = _inline_image_blocks(page)
    except _InlineImageDecodeIncomplete as exc:
        inline_blocks = []
        unresolved_inline_marker = _inline_page_fidelity_marker(
            source_instance_count=len(exc.image_info),
            source_digest=_inline_inventory_source_digest(exc.image_info),
            page=page,
            page_number=page_number,
            options=options,
        )
    page_rect = page.rect
    page_height = float(page_rect.height)
    rotation_matrix = _page_rotation_transform(
        page_rect,
        getattr(page, "rotation_matrix", None),
    )
    seen: set[tuple[int, int]] = set()
    for img_info in page.get_images(full=True):
        xref = int(img_info[0])
        smask = int(img_info[1] or 0)
        image_key = (xref, smask)
        if image_key in seen:
            continue
        seen.add(image_key)

        try:
            base_pix = _pixmap_for_xobject(doc, xref)
            pix = base_pix
            if smask > 0 and not base_pix.alpha:
                # Only merge when PyMuPDF handed back an opaque image. When the
                # base pixmap already carries alpha, PyMuPDF has applied the
                # soft mask itself -- verified on a representative source where
                # the base alpha channel was byte-identical to the soft mask's
                # samples for every page image. Merging again is not
                # merely redundant: fz_new_pixmap_from_color_and_mask rejects a
                # colour pixmap that has an alpha channel, which aborted the
                # whole import for every text mode, not just raster.
                mask_pix = fitz.Pixmap(doc, smask)
                base_pix, mask_pix = align_image_soft_mask(doc, xref, smask, base_pix, mask_pix)
                pix = fitz.Pixmap(base_pix, mask_pix)

            color_space_n = None
            try:
                color_space_n = int(getattr(getattr(pix, "colorspace", None), "n", 0))
            except (TypeError, ValueError):
                color_space_n = None

            needs_rgb = (
                pix.n not in {3, 4}
                or (color_space_n is not None and color_space_n != 3)
            )
            if needs_rgb:
                pix = fitz.Pixmap(fitz.csRGB, pix)

            alpha_kind, alpha_bbox = _classify_pixmap_alpha(pix)
            if alpha_kind == "zero":
                # A fully transparent source image has no visible PDF
                # contribution. Emitting an IMAGE entity can expose its
                # otherwise invisible boundary in CAD hosts.
                continue

            mask_suffix = f"_smask_{smask}" if smask > 0 else ""
            img_path = image_dir / (
                f"page_{page_number:03d}_xref_{xref}{mask_suffix}.png"
            )
            pix.save(str(img_path))
            rects = page.get_image_rects(img_info, transform=True)
        except (RuntimeError, OSError, ValueError, TypeError) as exc:
            raise RuntimeError(
                f"page {page_number} image xref {xref} soft-mask {smask} "
                f"could not be extracted faithfully: {exc}"
            ) from exc

        for rect, image_matrix in rects:
            x0, y0, x1, y1 = float(rect.x0), float(rect.y0), float(rect.x1), float(rect.y1)
            a, b, c, d, e, f = (float(value) for value in image_matrix)
            model_scale = MM_PER_PT * options.scale

            # ``get_image_rects(..., transform=True)`` returns the image CTM
            # in crop-local, unrotated PDF coordinates. Compose it with the
            # visible page /Rotate transform before the model Y flip so IMAGE
            # entities stay registered with vectors and text on rotated pages.
            display_e, display_f = _transform_pdf_point(e, f, rotation_matrix)
            display_a, display_b = _transform_pdf_vector(a, b, rotation_matrix)
            display_c, display_d = _transform_pdf_vector(c, d, rotation_matrix)
            display_corners = (
                (display_e, display_f),
                (display_e + display_a, display_f + display_b),
                (display_e + display_c, display_f + display_d),
                (
                    display_e + display_a + display_c,
                    display_f + display_b + display_d,
                ),
            )

            if options.flip_y:
                model_corners = tuple(
                    (x * model_scale, (page_height - y) * model_scale)
                    for x, y in display_corners
                )
                affine_model = (
                    (display_c + display_e) * model_scale,
                    (page_height - (display_d + display_f)) * model_scale,
                    display_a * model_scale,
                    -display_b * model_scale,
                    -display_c * model_scale,
                    display_d * model_scale,
                )
            else:
                model_corners = tuple(
                    (x * model_scale, y * model_scale)
                    for x, y in display_corners
                )
                affine_model = (
                    (display_c + display_e) * model_scale,
                    (display_d + display_f) * model_scale,
                    display_a * model_scale,
                    display_b * model_scale,
                    -display_c * model_scale,
                    -display_d * model_scale,
                )

            left = min(point[0] for point in model_corners)
            right = max(point[0] for point in model_corners)
            bottom = min(point[1] for point in model_corners)
            top = max(point[1] for point in model_corners)

            placements.append(
                ImagePlacement(
                    page_number=page_number,
                    x_mm=left,
                    y_mm=bottom,
                    width_mm=right - left,
                    height_mm=top - bottom,
                    path=str(img_path),
                    xref=xref,
                    source_kind="xobject_image",
                    source_instance_count=1,
                    source_bbox_pdf=(x0, y0, x1, y1),
                    pixel_size=(int(pix.width), int(pix.height)),
                    alpha_kind=alpha_kind,
                    alpha_bbox_px=alpha_bbox,
                    alpha_present=bool(pix.alpha),
                    affine_pdf=tuple(float(value) for value in image_matrix),
                    affine_model=affine_model,
                )
            )

    xobject_placements = [
        placement
        for placement in placements
        if placement.source_kind == "xobject_image"
    ]
    if len(xobject_placements) > XOBJECT_IMAGE_COMPOSITE_THRESHOLD:
        digest = hashlib.sha256()
        for placement in xobject_placements:
            digest.update(str(int(placement.xref)).encode("ascii"))
            digest.update(repr(tuple(placement.affine_pdf or ())).encode("ascii"))
        page_rect = page.rect
        dpi = max(36, int(options.raster_dpi or 200))
        pixel_size = (
            max(1, int(math.ceil(float(page_rect.width) * dpi / 72.0))),
            max(1, int(math.ceil(float(page_rect.height) * dpi / 72.0))),
        )
        placements = [
            placement
            for placement in placements
            if placement.source_kind != "xobject_image"
        ]
        placements.append(
            ImagePlacement(
                page_number=page_number,
                x_mm=0.0,
                y_mm=0.0,
                width_mm=float(page_rect.width) * MM_PER_PT * options.scale,
                height_mm=float(page_rect.height) * MM_PER_PT * options.scale,
                path="",
                xref=0,
                source_kind="xobject_image_page_fidelity_required",
                source_instance_count=len(xobject_placements),
                source_bbox_pdf=(
                    float(page_rect.x0),
                    float(page_rect.y0),
                    float(page_rect.x1),
                    float(page_rect.y1),
                ),
                source_digest=digest.hexdigest(),
                pixel_size=pixel_size,
                alpha_kind="compositing_required",
                alpha_bbox_px=(0, 0, pixel_size[0], pixel_size[1]),
                alpha_present=True,
            )
        )

    if unresolved_inline_marker is not None:
        placements.append(unresolved_inline_marker)

    if inline_blocks:
        use_composite = (
            len(inline_blocks) > INLINE_IMAGE_COMPOSITE_THRESHOLD
            or not all(
                _inline_block_is_rectilinear(block) for _info, block in inline_blocks
            )
        )
        if use_composite:
            placements.append(
                _render_inline_image_composite(
                    inline_blocks,
                    page=page,
                    page_number=page_number,
                    options=options,
                    image_dir=image_dir,
                    dpi=_images_only_composite_dpi(page, options),
                )
            )
        else:
            placements.extend(
                _extract_inline_images_individually(
                    inline_blocks,
                    page=page,
                    page_number=page_number,
                    options=options,
                    image_dir=image_dir,
                )
            )

    return placements


def _render_page_raster(
    page: fitz.Page,
    page_number: int,
    options: ExtractionOptions,
    image_dir: Optional[Path],
    *,
    masked_text_items: Sequence[object] = (),
) -> Optional[ImagePlacement]:
    if image_dir is None:
        return None

    requested_dpi = max(PAGE_RASTER_MIN_DPI, float(options.raster_dpi or 200))
    width = float(page.rect.width)
    height = float(page.rect.height)
    if width <= 0.0 or height <= 0.0:
        raise ValueError("page raster has invalid physical dimensions")
    requested_zoom = requested_dpi / 72.0
    pixel_budget_zoom = math.sqrt(PAGE_RASTER_MAX_PIXELS / (width * height))
    dimension_budget_zoom = min(
        PAGE_RASTER_MAX_DIMENSION / width,
        PAGE_RASTER_MAX_DIMENSION / height,
    )
    zoom = min(requested_zoom, pixel_budget_zoom, dimension_budget_zoom)
    effective_dpi = zoom * 72.0
    if effective_dpi + 1e-9 < PAGE_RASTER_MIN_DPI:
        raise RuntimeError(
            "page exceeds the safe raster resource budget even at "
            f"{PAGE_RASTER_MIN_DPI:g} DPI"
        )
    dpi = int(round(effective_dpi))
    matrix = fitz.Matrix(zoom, zoom)

    filtered_document = None
    try:
        render_page = page
        if masked_text_items:
            parent = getattr(page, "parent", None)
            source_page_number = getattr(page, "number", None)
            if parent is None or source_page_number is None:
                raise ValueError("cannot isolate source text from a detached PDF page")
            filtered_document = fitz.open()
            filtered_document.insert_pdf(
                parent,
                from_page=int(source_page_number),
                to_page=int(source_page_number),
            )
            render_page = filtered_document[0]
            for item in masked_text_items:
                source_bbox = getattr(item, "source_bbox_pdf", None)
                if not source_bbox or len(source_bbox) < 4:
                    raise ValueError(
                        "cannot remove duplicate page-raster text without an exact source bbox"
                    )
                source_rect = fitz.Rect(
                    *[float(value) for value in source_bbox[:4]]
                )
                if source_rect.is_empty or source_rect.is_infinite:
                    raise ValueError("source text bbox is invalid for text isolation")
                render_page.add_redact_annot(
                    source_rect,
                    fill=False,
                    cross_out=False,
                )
            applied = render_page.apply_redactions(
                images=fitz.PDF_REDACT_IMAGE_NONE,
                graphics=fitz.PDF_REDACT_LINE_ART_NONE,
                text=fitz.PDF_REDACT_TEXT_REMOVE,
            )
            if not applied:
                raise RuntimeError("source text isolation did not apply")

        pix = render_page.get_pixmap(matrix=matrix, alpha=bool(masked_text_items))
        alpha_kind, alpha_bbox = _classify_pixmap_alpha(pix)
        img_path = image_dir / f"page_{page_number:03d}_raster_{dpi}dpi.png"
        pix.save(str(img_path))
    except (MemoryError, RuntimeError, OSError, ValueError, TypeError):
        return None
    finally:
        if filtered_document is not None:
            filtered_document.close()

    width_mm = float(page.rect.width) * MM_PER_PT * options.scale
    height_mm = float(page.rect.height) * MM_PER_PT * options.scale
    return ImagePlacement(
        page_number=page_number,
        x_mm=0.0,
        y_mm=0.0,
        width_mm=width_mm,
        height_mm=height_mm,
        path=str(img_path),
        xref=-1,
        source_kind="page_raster",
        source_instance_count=1,
        source_bbox_pdf=(
            float(page.rect.x0),
            float(page.rect.y0),
            float(page.rect.x1),
            float(page.rect.y1),
        ),
        pixel_size=(int(pix.width), int(pix.height)),
        alpha_kind=alpha_kind,
        alpha_bbox_px=alpha_bbox,
        alpha_present=bool(pix.alpha),
        masked_text_bboxes_pdf=tuple(
            tuple(float(value) for value in item.source_bbox_pdf[:4])
            for item in masked_text_items
            if getattr(item, "source_bbox_pdf", None)
        ),
    )
