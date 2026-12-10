# -*- coding: utf-8 -*-
# dxf_text_builder.py -- NormalizedText -> verified DXF representations
# Copyright (c) 2024-2026 BlueCollar Systems -- BUILT. NOT BOUGHT.
# Licensed under the MIT License. See LICENSE for details.
"""Build requested text representations without silently changing their type.

    LibreCAD delivery is item-scoped. This builder classifies every failure
    (proven impossible for the item, failed without proof, invalid positioned
    layout) and never certifies an unverified representation. What an
    unverified item costs is the exporter's decision: since the 2026-09-19
    owner decision it degrades that one item (item raster patch, then the
    visible ``_attempt_degraded_text`` rung below, then a reported drop) and
    the sheet still exports; the item stays ``verified=False`` in the evidence
    so certification gates keep failing. Because DXF exposes no
    native Label entity, Labels record item-scoped impossibility before the
    closest editable Text fallback; a report-only TEXT/MTEXT alias is rejected.
    3D Text first attempts ``TEXT`` with non-zero thickness and +Z extrusion but
    is not accepted until parent renderability also verifies. Glyphs are grouped
    ``INSERT`` block references and Geometry is raw
    modelspace outline edges. Temporary or rejected TEXT entities are
    attempt-owned and removed before another rung can be certified. Every result
    carries the real DXF handles and complete attempt history, so reports never
    infer delivery from the requested mode string.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict, dataclass, field, replace
import hashlib
from io import BytesIO
import math
import os
from pathlib import Path
import re
import statistics
import unicodedata
import weakref
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

import ezdxf
from ezdxf import bbox as ezdxf_bbox
from ezdxf import path as ezdxf_path
from ezdxf.addons import text2path
from ezdxf.fonts import fonts as ezdxf_fonts
from ezdxf.lldxf.encoding import has_dxf_unicode
from ezdxf.lldxf.const import VALID_DXF_LINEWEIGHTS
from ezdxf.math import Matrix44, Vec3, bulge_to_arc
from ezdxf.tools.text import plain_text
from ezdxf.tools.text_size import text_size

from pdfcadcore.import_config import ImportConfig
from pdfcadcore.embedded_fonts import EmbeddedFontFailure
from pdfcadcore.primitives import NormalizedText, TextCharLayout
from librecad_runtime import redacted_local_path, resolve_librecad_installation
from librecad_pdf_importer.core.text_paint import bound_fill_receipt, bound_fill_backed_receipt
from librecad_pdf_importer.ink_color import (
    INK_RULE_NEAR_BLACK, delivered_rgb8, dxf_stores_true_color, pre_r2004_aci, text_ink_rgb8,
)
from librecad_pdf_importer.native_text_styles import native_font_family


_MTEXT_THRESHOLD = 120
# Names that mean "these glyphs are symbols, not letters". unicode.lff would
# draw a different character, so those spans stay outlines.
_SYMBOL_FONT_MARKERS = (
    "symbol",
    "dingbat",
    "wingding",
    "webding",
    "zapfding",
    "defaultmarker",
    "fontawesome",
    "esri",
    "glyphicon",
)
# CAD symbol fonts draw ordinary capitals at some codes and GD&T, math, Greek,
# astronomy, map, weather or music symbols at others ("n" is a diameter sign
# in the GD&T fonts). Their capitals have measurable stems, so only the font's
# name keeps those words out of LibreCAD's font. These markers are matched on
# the name with spaces and punctuation removed.
_CAD_SYMBOL_FONT_MARKERS = (
    "gdt",  # AMGDT, AIGDT, GDT, SWGDT and the Inventor *_IV25/*_IV50 variants
    "symath",
    "swmath",
    "syastro",
    "swastro",
    "symap",
    "swmap",
    "symeteo",
    "swmeteo",
    "symusic",
    "swmusic",
    "swgrek",
    "greekc",
    "greeks",
    "mtextra",
    "universalmath",
    "marlett",
    # AutoCAD's electrical reference font: letters at A-D and a-d, contact
    # symbols at N, O, W, m and x, behind an ordinary (3,1) Unicode cmap.
    "acaderef",
)
# Pi and icon fonts that mark themselves as symbol fonts in OS/2 (see below).
# Some PDF printers strip OS/2 from every subset, so their names are checked
# too. Matched like the CAD markers.
_PI_FONT_MARKERS = (
    "referencespecialty",  # MS Reference Specialty
    "commercialpi",  # CommercialPi BT
    "msoutlook",
    "mdl2assets",  # Segoe MDL2 Assets
    "fluenticons",  # Segoe Fluent Icons
)
# Markers that must start the name (after any subset tag): Monotype text faces
# such as "Gloucester MT Extra Condensed" and "Gill Sans MT ExtraCondensed"
# contain the letters of "MT Extra".
_NAME_START_SYMBOL_FONT_MARKERS = frozenset({"mtextra"})
# A TrueType program can also declare itself a symbol font, whatever its name:
# bit 31 of OS/2 ulCodePageRange1 is the Symbol character set, and PANOSE
# family type 5 is Pictorial. Text fonts (Arial, Times New Roman, ISOCPEUR,
# RomanS, the AutoCAD text fonts) set neither. The PDF's cmap repair drops a
# (3,0) symbol cmap, so the cmap cannot carry this.
_TRUETYPE_SYMBOL_OS2_RULE = "truetype_os2_symbol_code_page_or_panose_pictorial_v1"
_OS2_SYMBOL_CODE_PAGE_BIT = 31
_PANOSE_FAMILY_PICTORIAL = 5
# What a bound program says about itself (its own names and, for TrueType
# outlines, its OS/2 symbol marks), per program digest.
_source_program_identity_cache: Dict[str, Dict[str, Any]] = {}


def _symbol_font_marker(name: Any) -> Optional[str]:
    folded = str(name or "").casefold()
    marker = next((m for m in _SYMBOL_FONT_MARKERS if m in folded), None)
    if marker is None:
        untagged = re.sub(r"^[A-Z]{6}\+", "", str(name or "")).casefold()
        compact = re.sub(r"[^a-z0-9]+", "", untagged)
        marker = next((
            m for m in (*_CAD_SYMBOL_FONT_MARKERS, *_PI_FONT_MARKERS)
            if (compact.startswith(m) if m in _NAME_START_SYMBOL_FONT_MARKERS else m in compact)
        ), None)
    return marker


def _bound_program_identity(resolution: Any) -> Dict[str, Any]:
    """What the bound font program says about itself.

    ``names``: its family, full and PostScript names (name IDs 1, 4, 6 and
    16). A producer may rename a font in the PDF; the embedded program usually
    keeps its own name.

    ``os2``: for a TrueType (``glyf``) program with an OS/2 table, whether it
    declares the Symbol code page and its PANOSE family type; otherwise None.
    Many PDF producers strip OS/2 from TrueType subsets, and an OS/2 table
    without either mark says nothing either way. A CFF program's OS/2 is not
    read: one wrapped from a PDF's bare CFF program is synthesized and
    describes nothing in the source, so CFF delivery is unchanged.

    Unreadable or changed bytes give nothing, so the PDF's font name alone
    decides, as before.
    """
    empty: Dict[str, Any] = {"names": (), "os2": None}
    digest = str(getattr(resolution, "asset_sha256", "") or "")
    filename = str(getattr(resolution, "filename", "") or "")
    if not getattr(resolution, "exact", False) or not digest or not filename:
        return empty
    cached = _source_program_identity_cache.get(digest)
    if cached is not None:
        return cached
    try:
        from fontTools.ttLib import TTFont

        payload = Path(filename).read_bytes()
        if hashlib.sha256(payload).hexdigest() != digest:
            return empty
        with TTFont(BytesIO(payload), lazy=True, recalcTimestamp=False) as program:
            try:
                records = program["name"].names if "name" in program else ()
                names = tuple(sorted({
                    str(record.toUnicode()) for record in records if record.nameID in (1, 4, 6, 16)
                }))
            except Exception:  # an unreadable name table proves nothing either way
                names = ()
            os2 = None
            try:
                if "glyf" in program and "CFF " not in program and "OS/2" in program:
                    table = program["OS/2"]
                    # Version 0 tables carry no code page ranges; PANOSE is in every version.
                    code_pages = int(getattr(table, "ulCodePageRange1", 0) or 0)
                    os2 = {
                        "table_version": int(table.version),
                        "symbol_code_page": bool(code_pages >> _OS2_SYMBOL_CODE_PAGE_BIT & 1),
                        "panose_family_type": int(table.panose.bFamilyType),
                    }
            except Exception:  # an unreadable OS/2 table proves nothing either way
                os2 = None
    except Exception:  # an unreadable program proves nothing either way
        return empty
    identity = {"names": names, "os2": os2}
    if len(_source_program_identity_cache) >= 128:
        _source_program_identity_cache.clear()
    _source_program_identity_cache[digest] = identity
    return identity


def _bound_program_names(resolution: Any) -> Tuple[str, ...]:
    """Names the bound font program gives itself (name IDs 1, 4, 6 and 16)."""
    return _bound_program_identity(resolution)["names"]


def _os2_symbol_marker(os2: Optional[Dict[str, Any]]) -> Optional[str]:
    if not os2:
        return None
    if os2["symbol_code_page"]:
        return "os2_symbol_code_page"
    if os2["panose_family_type"] == _PANOSE_FAMILY_PICTORIAL:
        return "panose_pictorial"
    return None


def _source_font_symbol_evidence(
    text_item: NormalizedText, resolution: Optional[Any] = None,
) -> Optional[Dict[str, Any]]:
    """Why this span's font draws symbols rather than letters, or None.

    The PDF's font names are checked first, then the bound program's own
    name table, then a TrueType program's own OS/2 marks (Symbol code page or
    PANOSE Pictorial), which do not depend on any name. A match keeps the
    span out of LibreCAD's font: unicode.lff would draw the character code,
    not the symbol the source shows. A symbol font that neither has a listed
    name nor marks itself (no OS/2 table, or one with neither mark) is not
    recognized here.
    """
    def candidates():
        yield "pdf_font_name", getattr(text_item, "font_name", "")
        if resolution is not None:
            yield "pdf_base_font_name", getattr(resolution, "family", "")
            yield "pdf_span_font_name", getattr(resolution, "asset_span_font_name", "")
            # Read only when no PDF name already decides.
            for program_name in _bound_program_names(resolution):
                yield "font_program_name_table", program_name

    for origin, name in candidates():
        marker = _symbol_font_marker(name)
        if marker is not None:
            return {
                "source_font_symbolic": True,
                "source_font_symbol_marker": marker,
                "source_font_symbol_name": str(name),
                "source_font_symbol_name_origin": origin,
            }
    if resolution is None:
        return None
    os2 = _bound_program_identity(resolution)["os2"]
    marker = _os2_symbol_marker(os2)
    if marker is None:
        return None
    return {
        "source_font_symbolic": True,
        "source_font_symbol_marker": marker,
        "source_font_symbol_name": str(
            getattr(text_item, "font_name", "") or getattr(resolution, "family", "") or ""),
        "source_font_symbol_name_origin": "font_program_os2_table",
        "source_font_symbol_rule": _TRUETYPE_SYMBOL_OS2_RULE,
        "source_font_symbol_os2": dict(os2),
    }


_POSITIONED_FRACTION_RE = re.compile(r"^[0-9]+/[0-9]+$")
# E2's recovered float32 quads reach 1.45e-5 angular noise. Bound that
# dimensionless error independently of drawing units; retain original quads.
_POSITIONED_FRAME_NOISE = 2e-5
# Shear alone gets a wider dimensionless bound (0.006 degrees): quads rebuilt
# by recover_char_quad reach 1.8e-5 of float32 noise, 11% under the bound above.
# It only picks glyph outlines versus the item raster patch for one span.
_POSITIONED_SHEAR_NOISE = 1e-4
# DXF TEXT height is a cap height; without a verified font program the last
# visible rung approximates it from the source em size.
_DEGRADED_TEXT_CAP_HEIGHT_RATIO = 0.72
# A PDF declares each character's advance in whole 1/1000 em units, and
# producers round or truncate the font's own value. One unit is the bound
# pdfcadcore.glyph_code_recovery uses for a declared width as well.
_INSTALLED_ADVANCE_TOLERANCE_PER_MILLE = 1.0
_INSTALLED_FONT_RULE = "installed_face_bound_by_original_source_program_and_character_frames"
_created_styles: Dict[str, str] = {}
_embedded_cap_height_cache: Dict[str, float] = {}
_source_cff_stem_cache: Dict[str, Tuple[float, float, float]] = {}
# Per font-program digest: a CID-keyed CFF's per-font-dict stems and glyph map,
# or a TrueType program's measured outline stem. A refusal is cached as text.
_source_cid_stem_cache: Dict[str, Union[Tuple[float, Tuple[Any, ...], Dict[str, int]], str]] = {}
_source_truetype_stem_cache: Dict[str, Union[Tuple[float, float, Dict[str, Any]], str]] = {}
# Native Editable TEXT gets a positive pen only from one of these source-bound
# rules; a font none of them can measure keeps its exact-outline fallback.
_NATIVE_PEN_RULE_CFF = "cff_private_dominant_stem_max_observed_frame_v1"
_NATIVE_PEN_RULE_CID = "cff_cid_fdarray_private_dominant_stem_max_observed_frame_v1"
_NATIVE_PEN_RULE_TRUETYPE = "truetype_outline_dominant_vertical_stem_max_observed_frame_v1"
NATIVE_PEN_SOURCE_LABELS = {
    _NATIVE_PEN_RULE_CFF: "pen from CFF dominant-stem hints",
    _NATIVE_PEN_RULE_CID: "pen from CID CFF font-dict stem hints",
    _NATIVE_PEN_RULE_TRUETYPE: "pen from TrueType outline stem",
}
# A TrueType program carries no stem hints, so its dominant vertical stem is
# measured from its own glyph outlines. Reference glyphs are Latin designs with
# a straight vertical stem. "|", "N" and "M" are left out: in a survey of
# common installed faces their verticals measured down to half the letter stem
# (Times New Roman "N" and "|"). Bounds and agreement are explicit; anything
# outside them refuses the pen instead of guessing one.
_TRUETYPE_STEM_REFERENCE_GLYPHS = "lI1HLTEFPBDRKihmnubdpq"
_TRUETYPE_STEM_SCANLINE_FRACTIONS = tuple((2 + index) / 20 for index in range(17))
_TRUETYPE_STEM_MIN_RUN_SCANLINES = 4
_TRUETYPE_STEM_EDGE_TOLERANCE_EM = 0.002
_TRUETYPE_STEM_EM_BOUNDS = (0.015, 0.30)
_TRUETYPE_STEM_AGREEMENT = 0.25
_TRUETYPE_STEM_MIN_GLYPHS = 2
_TRUETYPE_STEM_MIN_AGREEING_SHARE = 2 / 3
_TRUETYPE_CURVE_STEPS = 16
# ezdxf retains loaded fonts across documents. Keep their original file binding
# for the same lifetime so a later import cannot pair stale glyphs with new bytes.
_installed_font_metric_cache: weakref.WeakKeyDictionary[
    Any, Tuple[Any, ...]
] = weakref.WeakKeyDictionary()
_staged_font_verification_cache: Dict[Tuple[str, str, int, int], bool] = {}
_glyph_block_cache: weakref.WeakKeyDictionary[
    Any,
    Dict[Tuple[bool, str], str],
] = weakref.WeakKeyDictionary()
_canonical_glyph_path_cache: Dict[
    Tuple[Tuple[str, ...], str],
    Optional[Any],
] = {}
_missing_cap_reference_cache: Dict[Tuple[str, ...], Optional[float]] = {}
_scaled_glyph_geometry_cache: Dict[
    Tuple[Tuple[str, ...], str, float, bool, Tuple[Tuple[str, str], ...]],
    Tuple[List[Any], str],
] = {}
_source_outline_bbox_cache: Dict[
    Tuple[Any, ...],
    Optional[Tuple[float, float, float, float]],
] = {}
_glyph_definition_fingerprint_cache: weakref.WeakKeyDictionary[
    Any,
    Dict[str, str],
] = weakref.WeakKeyDictionary()
_librecad_lff_cache: Dict[
    Tuple[str, int, int, str],
    "_LibreCadLffResolution",
] = {}
_MAX_LIBRECAD_LFF_BYTES = 16 * 1024 * 1024
_style_counter = 0


class _RepresentationImpossible(ValueError):
    """The exact source item cannot be created in this representation."""


class _R12ColorImpossible(_RepresentationImpossible):
    """A positioned source color has no exact, context-free R12 ACI value."""

    def __init__(self, rgb: Tuple[int, int, int]):
        self.rgb = rgb
        super().__init__(
            f"positioned source RGB {rgb!r} has no exact R12 ACI representation"
        )


@dataclass
class TextDeliveryAttempt:
    """Evidence for one item-scoped representation strategy."""

    source_id: str
    requested_representation: str
    attempted_representation: str
    strategy: str
    outcome: str = "failed"
    reason: str = ""
    type_verified: bool = False
    delivery_verified: bool = False
    visual_verified: bool = False
    created_entity_handles: List[str] = field(default_factory=list)
    removed_entity_handles: List[str] = field(default_factory=list)
    entity_handles: List[str] = field(default_factory=list)
    support_entity_handles: List[str] = field(default_factory=list)
    referenced_entity_handles: List[str] = field(default_factory=list)
    owned_block_names: List[str] = field(default_factory=list)
    cleanup_verified: bool = False
    superseded: bool = False
    evidence: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class TextDeliveryResult:
    """Final verified delivery plus every same-type retry and fallback."""

    source_id: str
    requested_representation: str
    final_representation: Optional[str]
    verified: bool
    entity_handles: List[str] = field(default_factory=list)
    support_entity_handles: List[str] = field(default_factory=list)
    referenced_entity_handles: List[str] = field(default_factory=list)
    attempts: List[TextDeliveryAttempt] = field(default_factory=list)
    terminal_fallback_authorized: bool = False
    failure_reason: str = ""

    @property
    def fallback_used(self) -> bool:
        return bool(
            self.final_representation
            and self.final_representation != self.requested_representation
        )

    @property
    def delivered_kind(self) -> str:
        return {
            "text": "dxf_native_text",
            "labels": "dxf_text",
            "3d_text": "native_3d_text",
            "glyphs": "glyph_block_reference",
            "geometry": "raw_geometry_edges",
            "raster": "raster_image",
        }.get(str(self.final_representation or ""), "none")

    @property
    def count(self) -> int:
        return len(self.entity_handles)

    def to_dict(self) -> Dict[str, Any]:
        for attempt in self.attempts:
            # The one verified attempt that may lack visual proof: native TEXT
            # the operator chose to have drawn in LibreCAD's own font
            # ("Editable text"). Its letter shapes are disclosed as substituted
            # and stay visual_verified=False; every other proof is required.
            substitution_accepted = (
                attempt.evidence.get("parent_native_font_substitution_accepted")
                is True
            )
            if attempt.outcome == "verified" and not all(
                (
                    attempt.type_verified,
                    attempt.delivery_verified,
                    attempt.visual_verified or substitution_accepted,
                    attempt.cleanup_verified,
                )
            ):
                raise RuntimeError(
                    "verified attempt is missing terminal proof: "
                    f"{attempt.source_id}/{attempt.attempted_representation}"
                )
        return {
            "source_id": self.source_id,
            "requested_representation": self.requested_representation,
            "final_representation": self.final_representation,
            "verified": bool(self.verified),
            "fallback_used": self.fallback_used,
            "entity_handles": list(self.entity_handles),
            "support_entity_handles": list(self.support_entity_handles),
            "referenced_entity_handles": list(self.referenced_entity_handles),
            "terminal_fallback_authorized": bool(self.terminal_fallback_authorized),
            "failure_reason": self.failure_reason,
            "attempts": [attempt.to_dict() for attempt in self.attempts],
        }


@dataclass
class _NestedGlyphGeometry:
    """One exact glyph instance backed by a reusable definition block."""

    insertion: Tuple[float, float]
    xscale: float
    yscale: float
    rotation: float
    paths: List[Any]
    attribs: Dict[str, Any]
    fingerprint: str
    outline_visible: bool = True


@dataclass
class _NestedGlyphRun:
    """Reusable definition geometry plus per-span cache-work evidence."""

    geometries: List[_NestedGlyphGeometry]
    canonical_created_count: int = 0
    canonical_reused_count: int = 0


@dataclass(frozen=True)
class _ExactFontResolution:
    source_name: str
    family: str = ""
    style: str = ""
    filename: str = ""
    exact: bool = False
    reason: str = ""
    resolution_source: str = "installed_exact_font"
    asset_id: str = ""
    asset_sha256: str = ""
    source_xref: Optional[int] = None
    source_cap_height_ratio: Optional[float] = None
    source_sha256: str = ""
    source_origin: str = ""
    source_page_number: Optional[int] = None
    asset_span_font_name: str = ""
    usable_format: str = ""
    pdf_font_failure_reason: str = ""
    installed_font_failure_reason: str = ""
    proof_category: str = ""
    item_impossibility_proven: bool = False
    source_binding_method: str = ""
    source_program_candidates: tuple = ()
    source_character_bindings: tuple = ()

    def evidence(self) -> Dict[str, Any]:
        return {
            "source_font_name": self.source_name,
            "resolved_font_family": self.family or None,
            "resolved_font_style": self.style or None,
            "resolved_font_filename": self.filename or None,
            "font_exact_match": bool(self.exact),
            "font_resolution_reason": self.reason,
            "font_resolution_source": self.resolution_source,
            "font_asset_id": self.asset_id or None,
            "font_asset_sha256": self.asset_sha256 or None,
            "font_source_xref": self.source_xref,
            "source_cap_height_ratio": self.source_cap_height_ratio,
            "font_source_sha256": self.source_sha256 or None,
            "font_source_origin": self.source_origin or None,
            "font_source_page_number": self.source_page_number,
            "font_asset_span_font_name": self.asset_span_font_name or None,
            "font_usable_format": self.usable_format or None,
            "pdf_font_failure_reason": self.pdf_font_failure_reason or None,
            "installed_font_failure_reason": (
                self.installed_font_failure_reason or None
            ),
            "font_item_impossibility_proven": bool(
                self.item_impossibility_proven
            ),
            "font_failure_proof_category": self.proof_category or None,
            "font_source_binding_method": self.source_binding_method or None,
            "font_source_program_candidates": [
                {"xref": xref, "resource": resource}
                for xref, resource in self.source_program_candidates
            ],
            "font_source_character_bindings": [
                {"codepoint": codepoint, "origin_pdf": list(origin), "program_sha256": digest}
                for codepoint, origin, digest in self.source_character_bindings
            ],
        }


class _LibreCadLffMetrics:
    """The admitted LFF subset of LibreCAD RS_Font/RS_Text, not TTF metrics.

    Native TEXT advances by each glyph's max X plus letter spacing, retaining
    its bearings; only U+0020 uses word spacing. FIT instead divides by the ink
    box width without rebasing a leading-space offset. Keep those quantities
    separate. Parse the already bound asset bytes, and reject uncertain glyphs
    rather than treating an encoded FIT endpoint as a measurement.
    """

    def __init__(self, content: str):
        self.letter_spacing = 3.0
        self.word_spacing = 6.75
        self.bodies: Dict[int, Tuple[str, ...]] = {}
        self.bounds: Dict[int, Tuple[float, float, float, float]] = {}
        self.arc_radii: Dict[int, float] = {}
        lines = iter(content.splitlines())
        for line in lines:
            if line.startswith("#"):
                parts = [part.strip() for part in line[1:].split(":") if part]
                if len(parts) < 2:
                    continue
                key, value = parts[0].lower(), parts[1]
                if key in {"letterspacing", "wordspacing"}:
                    number = float(value)
                    if not math.isfinite(number) or number < 0.0:
                        raise ValueError("unsupported native LFF spacing")
                    setattr(self, "letter_spacing" if key == "letterspacing" else "word_spacing", number)
                elif key == "encoding" and value.lower().replace("-", "") != "utf8":
                    raise ValueError("native LFF layout requires UTF-8 encoding")
            elif line.startswith("["):
                header = re.fullmatch(r"\[([0-9A-Fa-f]{1,4})\](?:\s.*)?", line)
                body = []
                for raw in lines:
                    if not raw:  # Native readLFF ends a glyph at an empty line.
                        break
                    body.append(raw)
                if header and body:
                    self.bodies.setdefault(int(header.group(1), 16), tuple(body))

    def glyph_bounds(self, codepoint: int, active: Tuple[int, ...] = ()) -> Tuple[float, float, float, float]:
        if codepoint in self.bounds:
            return self.bounds[codepoint]
        if codepoint in active or len(active) >= 64 or codepoint not in self.bodies:
            raise ValueError(f"unsupported native LFF glyph U+{codepoint:04X}")
        points: List[Tuple[float, float]] = []
        max_arc_radius = 0.0
        for line in self.bodies[codepoint]:
            reference = re.fullmatch(r"C([0-9A-Fa-f]{1,4})", line)
            if reference:
                x0, y0, x1, y1 = self.glyph_bounds(int(reference.group(1), 16), (*active, codepoint))
                points.extend(((x0, y0), (x1, y1)))
                max_arc_radius = max(max_arc_radius, self.arc_radii[int(reference.group(1), 16)])
                continue
            vertices = []
            for token in line.split(";"):
                coords = token.split(",")
                if len(coords) not in {2, 3} or (len(coords) == 3 and not coords[2].startswith("A")):
                    raise ValueError("unsupported native LFF polyline")
                vertex = (float(coords[0]), float(coords[1]), float(coords[2][1:]) if len(coords) == 3 else 0.0)
                if not all(math.isfinite(value) for value in vertex):
                    raise ValueError("nonfinite native LFF vertex")
                vertices.append(vertex)
            if len(vertices) < 2 or len(vertices) > 10000:
                raise ValueError("unsupported native LFF polyline size")
            points.extend((x, y) for x, y, _bulge in vertices)
            for start, end in zip(vertices, vertices[1:], strict=False):
                # LFF supplies the preceding segment's bulge at its end vertex.
                if abs(end[2]) < 1e-10 or abs(end[2]) >= 1e10:
                    continue
                if start[:2] == end[:2]:
                    raise ValueError("degenerate native LFF arc")
                center, a0, a1, radius = bulge_to_arc(start[:2], end[:2], end[2])
                if not all(math.isfinite(value) for value in (*center, a0, a1, radius)):
                    raise ValueError("invalid native LFF arc")
                max_arc_radius = max(max_arc_radius, radius)
                sweep = (a1 - a0) % math.tau
                for angle in (0.0, math.pi / 2, math.pi, 3 * math.pi / 2):
                    if (angle - a0) % math.tau <= sweep + 1e-12:
                        points.append((center.x + radius * math.cos(angle), center.y + radius * math.sin(angle)))
            if len(points) > 100000:
                raise ValueError("native LFF glyph exceeds layout budget")
        if not points:
            raise ValueError("native LFF glyph has no measurable ink")
        result = (min(p[0] for p in points), min(p[1] for p in points), max(p[0] for p in points), max(p[1] for p in points))
        self.bounds[codepoint] = result
        self.arc_radii[codepoint] = max_arc_radius
        return result

    def run(self, content: str) -> Tuple[float, Optional[Tuple[float, float, float, float]]]:
        if len(content) > 100000:
            raise ValueError("native LFF text exceeds layout budget")
        cursor = 0.0
        ink = []
        for character in content:
            if character == " ":
                cursor += self.word_spacing
                continue
            codepoint = ord(character)
            if codepoint > 0xFFFF:
                raise ValueError("native LFF layout requires a BMP character")
            x0, y0, x1, y1 = self.glyph_bounds(codepoint)
            ink.extend(((cursor + x0, y0), (cursor + x1, y1)))
            cursor += x1 + self.letter_spacing if x1 >= 0.0 else 0.0
        if not math.isfinite(cursor) or not all(math.isfinite(value) for point in ink for value in point):
            raise ValueError("nonfinite native LFF run")
        bounds = (min(p[0] for p in ink), min(p[1] for p in ink), max(p[0] for p in ink), max(p[1] for p in ink)) if ink else None
        return cursor, bounds


@dataclass(frozen=True)
class _LibreCadLffResolution:
    path: str = ""
    size_bytes: int = 0
    sha256: str = ""
    glyph_codepoints: frozenset[int] = frozenset()
    drawable_codepoints: frozenset[int] = frozenset()
    resolution_source: str = ""
    executable_path: str = ""
    executable_resolution_source: str = ""
    installation_root: str = ""
    executable_binding_verified: bool = False
    parent_installation_verified: bool = False
    verified: bool = False
    reason: str = ""
    layout_metrics: Optional["_LibreCadLffMetrics"] = field(default=None, compare=False, repr=False)

    def evidence(self, content: str) -> Dict[str, Any]:
        required = sorted(
            {ord(character) for character in str(content) if not character.isspace()}
        )
        missing = [value for value in required if value not in self.glyph_codepoints]
        invalid = [
            value
            for value in required
            if value in self.glyph_codepoints
            and value not in self.drawable_codepoints
        ]
        drawable_verified = bool(self.verified and not missing and not invalid)
        local_diagnostics = {
            "classification": "local_sensitive_paths",
            "shareable": False,
            "librecad_executable_path": self.executable_path or None,
            "librecad_installation_root": self.installation_root or None,
            "librecad_lff_path": self.path or None,
        }
        return {
            "librecad_lff_font_family": Path(self.path).stem.lower(),
            "librecad_evidence_sensitivity": (
                "shareable_with_classified_local_diagnostics"
            ),
            "local_only_diagnostics": local_diagnostics,
            "librecad_executable_path": redacted_local_path(self.executable_path),
            "librecad_executable_resolution_source": (
                self.executable_resolution_source or None
            ),
            "librecad_installation_root": redacted_local_path(
                self.installation_root
            ),
            "librecad_parent_installation_verified": bool(
                self.parent_installation_verified
            ),
            "librecad_lff_executable_binding_verified": bool(
                self.executable_binding_verified
            ),
            "librecad_lff_path": redacted_local_path(self.path),
            "librecad_lff_size_bytes": int(self.size_bytes),
            "librecad_lff_sha256": self.sha256 or None,
            "librecad_lff_glyph_count": len(self.glyph_codepoints),
            "librecad_lff_drawable_glyph_count": len(self.drawable_codepoints),
            "librecad_lff_resolution_source": self.resolution_source or None,
            "librecad_lff_asset_verified": bool(self.verified),
            "librecad_lff_required_codepoints": [
                f"U+{value:04X}" for value in required
            ],
            "librecad_lff_missing_codepoints": [
                f"U+{value:04X}" for value in missing
            ],
            "librecad_lff_invalid_codepoints": [
                f"U+{value:04X}" for value in invalid
            ],
            "librecad_lff_required_glyphs_drawable_verified": drawable_verified,
            "librecad_lff_coverage_verified": drawable_verified,
            "librecad_lff_resolution_reason": self.reason,
        }


def _parse_librecad_lff(
    path: Path,
    resolution_source: str,
    *,
    executable_path: str,
    executable_resolution_source: str,
    installation_root: str,
    fresh: bool = False,
) -> _LibreCadLffResolution:
    resolved = path.expanduser().resolve()
    base = {
        "path": str(resolved),
        "resolution_source": resolution_source,
        "executable_path": executable_path,
        "executable_resolution_source": executable_resolution_source,
        "installation_root": installation_root,
        "executable_binding_verified": True,
        "parent_installation_verified": True,
    }
    if not resolved.is_file():
        return _LibreCadLffResolution(
            **base,
            reason=f"LibreCAD {resolved.name} asset is absent",
        )
    try:
        with resolved.open("rb") as stream:
            stat_before = os.fstat(stream.fileno())
            if int(stat_before.st_size) > _MAX_LIBRECAD_LFF_BYTES:
                return _LibreCadLffResolution(
                    **base,
                    size_bytes=int(stat_before.st_size),
                    reason=(
                        f"LibreCAD {resolved.name} exceeds the "
                        f"{_MAX_LIBRECAD_LFF_BYTES}-byte safety limit"
                    ),
                )
            cache_key = (
                str(resolved),
                int(stat_before.st_size),
                int(stat_before.st_mtime_ns),
                executable_path,
            )
            if not fresh:
                cached = _librecad_lff_cache.get(cache_key)
                if cached is not None:
                    return cached
            payload = stream.read(_MAX_LIBRECAD_LFF_BYTES + 1)
            stat_after = os.fstat(stream.fileno())
        path_stat_after = resolved.stat()
        before_signature = (
            int(stat_before.st_dev),
            int(stat_before.st_ino),
            int(stat_before.st_size),
            int(stat_before.st_mtime_ns),
        )
        after_signature = (
            int(stat_after.st_dev),
            int(stat_after.st_ino),
            int(stat_after.st_size),
            int(stat_after.st_mtime_ns),
        )
        path_signature = (
            int(path_stat_after.st_dev),
            int(path_stat_after.st_ino),
            int(path_stat_after.st_size),
            int(path_stat_after.st_mtime_ns),
        )
        if (
            before_signature != after_signature
            or after_signature != path_signature
            or len(payload) != int(stat_after.st_size)
        ):
            return _LibreCadLffResolution(
                **base,
                reason=f"LibreCAD {resolved.name} changed while it was being read",
            )
        cache_key = (
            str(resolved),
            int(stat_after.st_size),
            int(stat_after.st_mtime_ns),
            executable_path,
        )
        # A fresh read still proves the current bytes and file stability above.
        # Identical verified bytes need no second glyph-grammar/coverage parse.
        payload_sha256 = hashlib.sha256(payload).hexdigest()
        parsed = _librecad_lff_cache.get(cache_key)
        if parsed is not None and parsed.sha256 == payload_sha256:
            return replace(parsed, **base)
        content = payload.decode("utf-8-sig")
    except (OSError, UnicodeError) as exc:
        return _LibreCadLffResolution(
            **base,
            reason=(
                f"LibreCAD {resolved.name} asset is unreadable "
                f"({type(exc).__name__})"
            ),
        )
    format_ok = bool(
        re.search(r"(?im)^#\s*Format:\s*LibreCAD\s+Font\s+1\s*$", content)
    )
    glyph_bodies: Dict[int, List[str]] = {}
    current_codepoint: Optional[int] = None
    for raw_line in content.splitlines():
        header = re.match(r"^\[([0-9A-Fa-f]{4,6})\](?:\s.*)?$", raw_line)
        if header:
            current_codepoint = int(header.group(1), 16)
            glyph_bodies.setdefault(current_codepoint, [])
            continue
        if current_codepoint is None:
            continue
        line = raw_line.strip()
        if line and not line.startswith("#"):
            glyph_bodies[current_codepoint].append(line)

    number = r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)"
    vertex = rf"{number}\s*,\s*{number}(?:\s*,\s*A{number})?"
    geometry_pattern = re.compile(
        rf"^{vertex}(?:\s*;\s*{vertex})+$",
        re.IGNORECASE,
    )
    reference_pattern = re.compile(r"^C([0-9A-Fa-f]{4,6})\s*$")
    references: Dict[int, Tuple[int, ...]] = {}
    direct_geometry: set[int] = set()
    invalid_bodies: set[int] = set()
    for codepoint, body in glyph_bodies.items():
        glyph_references = []
        for line in body:
            reference = reference_pattern.match(line)
            if reference:
                glyph_references.append(int(reference.group(1), 16))
            elif geometry_pattern.match(line):
                direct_geometry.add(codepoint)
            else:
                invalid_bodies.add(codepoint)
        references[codepoint] = tuple(glyph_references)

    drawable_cache: Dict[int, bool] = {}

    def glyph_is_drawable(codepoint: int, active: frozenset[int]) -> bool:
        cached = drawable_cache.get(codepoint)
        if cached is not None:
            return cached
        if codepoint in active or codepoint not in glyph_bodies:
            return False
        if codepoint in invalid_bodies:
            drawable_cache[codepoint] = False
            return False
        glyph_references = references.get(codepoint, ())
        has_drawing = codepoint in direct_geometry or bool(glyph_references)
        valid = bool(
            has_drawing
            and all(
                glyph_is_drawable(reference, active | {codepoint})
                for reference in glyph_references
            )
        )
        drawable_cache[codepoint] = valid
        return valid

    codepoints = frozenset(glyph_bodies)
    drawable_codepoints = frozenset(
        codepoint
        for codepoint in codepoints
        if glyph_is_drawable(codepoint, frozenset())
    )
    verified = bool(format_ok and codepoints and drawable_codepoints and payload)
    try:
        layout_metrics = _LibreCadLffMetrics(content)
    except ValueError:
        layout_metrics = None  # Coverage is separate from native layout proof.
    result = _LibreCadLffResolution(
        **base,
        size_bytes=len(payload),
        sha256=payload_sha256,
        glyph_codepoints=codepoints,
        drawable_codepoints=drawable_codepoints,
        layout_metrics=layout_metrics,
        verified=verified,
        reason=(
            f"verified LibreCAD Font 1 {resolved.name} asset"
            if verified
            else "file is not a parseable LibreCAD Font 1 asset"
        ),
    )
    _librecad_lff_cache[cache_key] = result
    return result


def _resolve_librecad_lff(
    executable: Optional[str] = None,
    *,
    font_name: str = "unicode",
    fresh: bool = False,
) -> _LibreCadLffResolution:
    if font_name not in {"unicode", "romans"}:
        raise ValueError("unsupported native LFF family")
    installation = resolve_librecad_installation(executable)
    if installation is None:
        return _LibreCadLffResolution(
            reason=(
                "no resolved LibreCAD executable is available to bind the "
                "unicode.lff asset"
            )
        )
    candidates = [
        (Path(path).with_name(f"{font_name}.lff"), source)
        for path, source in installation.unicode_lff_candidates
    ]
    configured = (str(os.environ.get("BCS_LIBRECAD_UNICODE_LFF", "") or "").strip()
                  if font_name == "unicode" else "")
    if configured:
        configured_path = Path(configured).expanduser().resolve()
        bound_sources = {
            os.path.normcase(str(path.resolve())): source for path, source in candidates
        }
        configured_key = os.path.normcase(str(configured_path))
        if configured_key not in bound_sources:
            return _LibreCadLffResolution(
                path=str(configured_path),
                executable_path=installation.executable_path,
                executable_resolution_source=(
                    installation.executable_resolution_source
                ),
                installation_root=installation.installation_root,
                parent_installation_verified=True,
                reason=(
                    "configured LibreCAD unicode.lff is not bound to the "
                    "resolved LibreCAD executable installation"
                ),
            )
        candidates = [(configured_path, "bound_environment_override")]
    failures: List[str] = []
    for path, source in candidates:
        resolution = _parse_librecad_lff(
            path,
            source,
            executable_path=installation.executable_path,
            executable_resolution_source=(
                installation.executable_resolution_source
            ),
            installation_root=installation.installation_root,
            fresh=fresh,
        )
        if resolution.verified:
            return resolution
        failures.append(
            f"{redacted_local_path(resolution.path)}: {resolution.reason}"
        )
    return _LibreCadLffResolution(
        path=str(candidates[0][0].expanduser().resolve()),
        resolution_source=candidates[0][1],
        executable_path=installation.executable_path,
        executable_resolution_source=installation.executable_resolution_source,
        installation_root=installation.installation_root,
        executable_binding_verified=True,
        parent_installation_verified=True,
        reason="; ".join(failures),
    )


def _resolve_librecad_unicode_lff(executable: Optional[str] = None, *, fresh: bool = False) -> _LibreCadLffResolution:
    return _resolve_librecad_lff(executable, fresh=fresh)


def _native_lff_stroke_safety(resolution: _LibreCadLffResolution, content: str, sx: float, sy: float) -> bool:
    metrics = resolution.layout_metrics
    if (not resolution.verified or metrics is None
            or not all(math.isfinite(value) and value > 1e-6 for value in (sx, sy))):
        return False
    metrics.run(content)  # Populates the admitted glyph/reference closure.
    radius = max((metrics.arc_radii[ord(ch)] for ch in content if ch != " "), default=0.0)
    return bool(math.isfinite(radius) and radius * abs(sx - sy) <= 1e-9)


def _select_librecad_native_lff(content: str, height: float, target_width: Optional[float],
                                executable: Optional[str] = None, *,
                                unicode_font: Optional[_LibreCadLffResolution] = None) -> _LibreCadLffResolution:
    """Keep Unicode unless its native arc scaling would break glyph joins."""
    unicode_font = unicode_font or _resolve_librecad_unicode_lff(executable, fresh=True)
    if not unicode_font.verified or unicode_font.layout_metrics is None:
        return unicode_font
    try:
        advance, _ink = unicode_font.layout_metrics.run(content)
    except ValueError as exc:
        raise _RepresentationImpossible(f"native unicode.lff has no admitted layout: {exc}") from exc
    if target_width is None or advance <= 0.0:
        return unicode_font
    sx, sy = target_width / advance, height / 9.0
    if _native_lff_stroke_safety(unicode_font, content, sx, sy):
        return unicode_font
    linear_font = _resolve_librecad_lff(executable, font_name="romans", fresh=True)
    metrics = linear_font.layout_metrics
    if not linear_font.verified or metrics is None:
        raise _RepresentationImpossible("native Unicode arcs cannot be stretched safely; executable-bound Romans is unavailable")
    try:
        if linear_font.evidence(content)["librecad_lff_coverage_verified"] is not True:
            raise ValueError("required glyph coverage is unavailable")
        if metrics.glyph_bounds(ord("H"))[1::2] != (0.0, 9.0):
            raise ValueError("unsupported cap height or baseline")
        metrics.run(content)
        if any(metrics.arc_radii[ord(ch)] for ch in content if ch != " "):
            raise ValueError("glyph closure contains native arcs")
    except ValueError as exc:
        raise _RepresentationImpossible(f"native Romans has no safe linear layout: {exc}") from exc
    return linear_font


def _source_underline_midline(operations: Sequence[Any]) -> Optional[Tuple[str, List[Tuple[float, float]], List[Tuple[float, float]]]]:
    """Admit one rectangle or a simple monotone six-segment capsule only.

    For the capsule, four disjoint monotone cubic quadrants join two horizontal
    sides. Its boundary meets the shared midline only at the two outer cap
    endpoints; therefore the segment between them is filled interior ink.
    """
    if not operations or operations[0][0] != "moveTo" or operations[-1] != ("closePath", ()):
        return None
    points = [tuple(float(v) for v in point) for _op, pts in operations for point in pts]
    if any(len(p) != 2 or not all(math.isfinite(v) for v in p) for p in points):
        return None
    if len(operations) in {5, 6} and all(op == "lineTo" for op, _pts in operations[1:-1]):
        vertices = [tuple(float(v) for v in pts[0]) for _op, pts in operations[:-1]]
        if len(vertices) == 5 and vertices[-1] == vertices[0]:
            vertices.pop()
        xs, ys = sorted({p[0] for p in vertices}), sorted({p[1] for p in vertices})
        if (len(vertices) != 4 or len(xs) != 2 or len(ys) != 2
                or set(vertices) != {(x, y) for x in xs for y in ys}
                or any(a[0] != b[0] and a[1] != b[1]
                       for a, b in zip(vertices, vertices[1:] + vertices[:1], strict=True))):
            return None
        mid = (ys[0] + ys[1]) / 2
        return "rectangle", vertices, [(xs[0], mid), (xs[1], mid)]
    if ([op for op, _pts in operations] != ["moveTo", "curveTo", "curveTo", "lineTo", "curveTo", "curveTo", "closePath"]
            or [len(pts) for _op, pts in operations] != [1, 3, 3, 1, 3, 3, 0]):
        return None
    a = tuple(operations[0][1][0])
    b, c, d, e, f = (tuple(operations[index][1][-1]) for index in range(1, 6))
    xr, yb = a
    xmax, ym = b
    xl, yt = d
    xmin = e[0]
    if (c != (xr, yt) or e != (xmin, ym) or f != (xl, yb)
            or not xmin < xl < xr < xmax or not yb < ym < yt):
        return None
    for index, start in ((1, a), (2, b), (4, d), (5, e)):
        chain = [start, *operations[index][1]]
        for coordinate in (0, 1):
            values = [p[coordinate] for p in chain]
            if not (values == sorted(values) or values == sorted(values, reverse=True)):
                return None
    return "capsule", [(xmin, yb), (xmax, yb), (xmax, yt), (xmin, yt)], [(xmin, ym), (xmax, ym)]


def _source_continuous_underline(text_item: NormalizedText, resolution: _ExactFontResolution) -> Optional[Dict[str, Any]]:
    """Prove joined source ink, not merely an underscore-looking string/bbox."""
    content = str(text_item.text)
    layout = tuple(text_item.source_char_layout)
    if (len(content) > 10000 or content.count("_") < 2 or set(content) - {" ", "_"}
            or not resolution.exact or len(layout) != len(content)
            or "".join(char.text for char in layout) != content):
        return None
    try:
        from fontTools.pens.recordingPen import DecomposingRecordingPen
        from fontTools.ttLib import TTFont, TTLibError
        names = _positioned_source_glyph_names(layout, resolution)
        payload = Path(resolution.filename).read_bytes()
        digest = hashlib.sha256(payload).hexdigest()
        if not digest or digest != resolution.asset_sha256:
            return None
        with TTFont(BytesIO(payload), lazy=False) as program:
            units = float(program["head"].unitsPerEm)
            if not math.isfinite(units) or units <= 0:
                return None
            glyphs = program.getGlyphSet()
            name = names[content.index("_")]
            if any(names[index] != name for index, char in enumerate(content) if char == "_"):
                return None
            pen = DecomposingRecordingPen(glyphs)
            glyphs[name].draw(pen)
            admitted = _source_underline_midline(pen.value)
            if admitted is None:
                return None
            kind, vertices, midline = admitted
        rectangles = []
        axis = None
        tolerance = 1e-7
        for index, char in enumerate(layout):
            if char.text != "_":
                continue
            x_axis, y_axis = _source_character_affine_axes(char)
            length = math.hypot(*x_axis)
            if not math.isfinite(length) or length <= 0.0:
                return None
            unit = (x_axis[0] / length, x_axis[1] / length)
            if axis is None:
                axis = unit
            if (abs(unit[0] - axis[0]) > 1e-8 or abs(unit[1] - axis[1]) > 1e-8
                    or abs(x_axis[0] * y_axis[0] + x_axis[1] * y_axis[1]) > 1e-8 * length * math.hypot(*y_axis)):
                return None
            normal = (-axis[1], axis[0])
            points = [(char.target_origin[0] + (x * x_axis[0] + y * y_axis[0]) / units,
                       char.target_origin[1] + (x * x_axis[1] + y * y_axis[1]) / units) for x, y in [*vertices, *midline]]
            projected = [(x * axis[0] + y * axis[1], x * normal[0] + y * normal[1]) for x, y in points]
            band, line = projected[:-2], projected[-2:]
            rectangle = (min(p[0] for p in line), min(p[1] for p in band),
                         max(p[0] for p in line), max(p[1] for p in band), line[0][1])
            if not all(math.isfinite(v) for v in rectangle) or rectangle[3] <= rectangle[1]:
                return None
            magnitude = max(abs(v) for point in char.source_quad_pdf for v in point)
            tolerance = max(tolerance, 4 * math.ldexp(1.0, math.frexp(magnitude)[1] - 24)
                            * length / float(char.source_font_size_pdf))
            rectangles.append((index, rectangle))
        pairs = 0
        for (old_index, left), (index, right) in zip(rectangles, rectangles[1:], strict=False):
            if index != old_index + 1:
                continue
            if (abs(left[1] - right[1]) > tolerance or abs(left[3] - right[3]) > tolerance
                    or abs(left[4] - right[4]) > tolerance
                    or right[0] > left[2] + tolerance or right[0] < left[0]):
                return None
            pairs += 1
        if not pairs:
            return None
        return {"rule": ("exact_source_rectangular_underline_join_v1" if kind == "rectangle"
                         else "exact_source_capsule_underline_midline_join_v1"), "font_sha256": digest,
                "connected_pairs": pairs, "frame_tolerance": tolerance}
    except (KeyError, OSError, TypeError, ValueError, TTLibError, _RepresentationImpossible):
        return None


def _source_vertical_pipe_rule_loss(
    text_item: NormalizedText, resolution: _ExactFontResolution,
    native_font: _LibreCadLffResolution, height: float,
) -> Optional[Dict[str, Any]]:
    """Prove a per-span rectangular source rule exceeds native vertical ink.

    Pipe/space content is only an eligibility filter. The actual source program,
    GID, closed contour and character frames supply the filled-interval proof.
    This does not assert that different source spans join one another.
    """
    content = str(text_item.text)
    layout = tuple(text_item.source_char_layout)
    if (len(content) > 10000 or "|" not in content or set(content) - {" ", "|"}
            or not resolution.exact or len(layout) != len(content)
            or "".join(char.text for char in layout) != content
            or not native_font.verified or native_font.layout_metrics is None):
        return None
    try:
        from fontTools.pens.recordingPen import DecomposingRecordingPen
        from fontTools.ttLib import TTFont, TTLibError
        payload = Path(resolution.filename).read_bytes()
        digest = hashlib.sha256(payload).hexdigest()
        native_digest = hashlib.sha256(Path(native_font.path).read_bytes()).hexdigest()
        if digest != resolution.asset_sha256 or native_digest != native_font.sha256:
            return None
        names = _positioned_source_glyph_names(layout, resolution)
        with TTFont(BytesIO(payload), lazy=False) as program:
            units = float(program["head"].unitsPerEm)
            if not math.isfinite(units) or units <= 0:
                return None
            name = names[content.index("|")]
            if any(names[index] != name for index, char in enumerate(content) if char == "|"):
                return None
            glyphs = program.getGlyphSet()
            pen = DecomposingRecordingPen(glyphs)
            glyphs[name].draw(pen)
            admitted = _source_underline_midline(pen.value)
            if admitted is None or admitted[0] != "rectangle":
                return None
            vertices = admitted[1]
            xs, ys = [p[0] for p in vertices], [p[1] for p in vertices]
            if not 0 < max(xs) - min(xs) < max(ys) - min(ys):
                return None
            glyph_id = program.getGlyphID(name)
        sy = float(height) / 9.0
        origin = tuple(float(value) for value in text_item.insertion[:2])
        angle = math.radians(float(text_item.rotation or 0.0))
        base, up = (math.cos(angle), math.sin(angle)), (-math.sin(angle), math.cos(angle))
        if len(origin) != 2 or not all(math.isfinite(v) for v in (*origin, sy)) or sy <= 1e-6:
            return None
        metrics = native_font.layout_metrics
        bounds = metrics.glyph_bounds(ord("|"))
        if metrics.arc_radii[ord("|")] != 0:
            return None
        native_interval = [bounds[1] * sy, bounds[3] * sy]
        intervals = []
        tolerance = 1e-7
        for index, char in enumerate(layout):
            if char.text != "|":
                continue
            x_axis, y_axis = _source_character_affine_axes(char)
            nx, ny = math.hypot(*x_axis), math.hypot(*y_axis)
            if (not all(math.isfinite(v) and v > 0 for v in (nx, ny))
                    or abs(x_axis[0] * up[0] + x_axis[1] * up[1]) > 1e-8 * nx
                    or abs(y_axis[0] * base[0] + y_axis[1] * base[1]) > 1e-8 * ny
                    or x_axis[0] * base[0] + x_axis[1] * base[1] <= 0
                    or y_axis[0] * up[0] + y_axis[1] * up[1] <= 0):
                return None
            placed = [(char.target_origin[0] - origin[0] + (x * x_axis[0] + y * y_axis[0]) / units,
                       char.target_origin[1] - origin[1] + (x * x_axis[1] + y * y_axis[1]) / units)
                      for x, y in vertices]
            projected = [p[0] * up[0] + p[1] * up[1] for p in placed]
            if not all(math.isfinite(v) for v in (*projected, *native_interval)):
                return None
            source_interval = [min(projected), max(projected)]
            magnitude = max(abs(v) for point in char.source_quad_pdf for v in point)
            tolerance = max(tolerance, 4 * math.ldexp(1.0, math.frexp(magnitude)[1] - 24)
                            * max(nx, ny) / float(char.source_font_size_pdf))
            intervals.append({"source_index": index, "source_interval": source_interval,
                              "native_interval": list(native_interval),
                              "loss_below": max(native_interval[0] - source_interval[0], 0.0),
                              "loss_above": max(source_interval[1] - native_interval[1], 0.0)})
        shortened = sum(max(row["loss_below"], row["loss_above"]) > tolerance for row in intervals)
        if not shortened:
            return None
        return {"rule": "exact_source_rectangular_vertical_pipe_interval_v1",
                "font_sha256": digest, "source_glyph_name": name, "source_glyph_id": glyph_id,
                "native_font_sha256": native_digest, "pipe_glyph_count": len(intervals),
                "shortened_pipe_count": shortened, "frame_tolerance": tolerance,
                "max_interval_loss": max(max(row["loss_below"], row["loss_above"]) for row in intervals),
                "interval_frame": "relative to original insertion along native positive-up axis",
                "native_up_axis": list(up), "intervals": intervals,
                "cross_item_connectivity_verified": False}
    except (KeyError, OSError, TypeError, ValueError, TTLibError, _RepresentationImpossible):
        return None


def _librecad_lff_evidence(
    content: str,
    executable: Optional[str] = None,
    *,
    fresh: bool = False,
) -> Dict[str, Any]:
    return _resolve_librecad_unicode_lff(executable, fresh=fresh).evidence(content)


def installed_font_rule_identity() -> Dict[str, Any]:
    """What decides whether an installed face may outline text the PDF does not
    embed a font for; part of a resume session's identity."""

    return {
        "rule": _INSTALLED_FONT_RULE,
        "advance_tolerance_per_mille": _INSTALLED_ADVANCE_TOLERANCE_PER_MILLE,
        "visible_character_advance_required": True,
        "original_character_frames_required": True,
        "exact_contours_require_original_program": True,
        "advance_proof_scope": "source_spacing_only",
    }


def native_text_pen_rule_identity() -> Dict[str, Any]:
    """Which source-bound rules may give Editable native TEXT a positive pen;
    part of a resume session's identity, so pages made under one pen rule are
    never assembled with pages made under another."""

    return {
        "rules": [_NATIVE_PEN_RULE_CFF, _NATIVE_PEN_RULE_CID, _NATIVE_PEN_RULE_TRUETYPE],
        "default_pen_allowed": False,
        "truetype_reference_glyphs": _TRUETYPE_STEM_REFERENCE_GLYPHS,
        "truetype_scanline_fractions": list(_TRUETYPE_STEM_SCANLINE_FRACTIONS),
        "truetype_min_run_scanlines": _TRUETYPE_STEM_MIN_RUN_SCANLINES,
        "truetype_edge_tolerance_em": _TRUETYPE_STEM_EDGE_TOLERANCE_EM,
        "truetype_stem_em_bounds": list(_TRUETYPE_STEM_EM_BOUNDS),
        "truetype_agreement": _TRUETYPE_STEM_AGREEMENT,
        "truetype_min_glyphs": _TRUETYPE_STEM_MIN_GLYPHS,
        "truetype_min_agreeing_share": _TRUETYPE_STEM_MIN_AGREEING_SHARE,
        "truetype_curve_steps": _TRUETYPE_CURVE_STEPS,
        # Which fonts are kept out of LibreCAD's font before any pen is measured.
        "symbol_font_markers": list(_SYMBOL_FONT_MARKERS),
        "cad_symbol_font_markers": list(_CAD_SYMBOL_FONT_MARKERS),
        "pi_font_markers": list(_PI_FONT_MARKERS),
        "truetype_symbol_os2_rule": _TRUETYPE_SYMBOL_OS2_RULE,
    }


def _font_token(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(value or "").lower())


_REGULAR_FACE_STYLES = frozenset({"regular", "normal", "roman", "book"})


def _spaced_family_name(name: str) -> str:
    """Turn a PDF base-font token (ArialRoundedMTBold) into a family name."""
    spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", str(name or ""))
    spaced = re.sub(r"(?<=[A-Z])(?=[A-Z][a-z])", " ", spaced)
    return re.sub(r"[-_,\s]+", " ", spaced).strip()


def _installed_face_is_source_equivalent(
    face: Any, family: str, *, bold: bool, italic: bool,
) -> bool:
    """Same family, same slant, and the weight the source name asks for.

    A name without a bold word asks for the family's regular face. That face
    is heavy when the weight is part of the family itself (Arial Black, whose
    only face is "Regular" at weight 900); it is still the named font, and a
    separate "Bold" face of a lighter family never is.
    """
    face_style = str(face.style or "").lower()
    weight = int(face.weight or 400)
    if _font_token(face.family) != _font_token(family):
        return False
    if bool("italic" in face_style or "oblique" in face_style) != italic:
        return False
    if bold:
        return weight >= 600
    return weight < 600 or _font_token(face_style) in _REGULAR_FACE_STYLES


def _resolve_exact_font(font_name: str) -> _ExactFontResolution:
    """Resolve only a source-equivalent installed font; never substitute.

    PyMuPDF commonly reports PostScript names (for example ``Arial-BoldMT``)
    rather than Windows family names.  We normalize those exact aliases and
    ask ezdxf's system font cache for the matching family/style.  A generic
    fallback face is explicitly rejected.
    """
    source = str(font_name or "").strip()
    if not source:
        return _ExactFontResolution(source_name=source, reason="source font name missing")
    base = re.sub(r"^[A-Z]{6}\+", "", source)
    lower = base.lower()
    bold = "bold" in lower
    italic = "italic" in lower or "oblique" in lower
    style = "Bold Italic" if bold and italic else ("Bold" if bold else ("Italic" if italic else "Regular"))
    # Windows/GDI producers (PDFsharp, Tekla) write "Family,Style"; PostScript
    # names write "Family-Style". Both separate the same style suffix.
    family_part = re.sub(
        r"[-_ ,]*(bolditalic|boldoblique|bold|italic|oblique|regular|roman|medium)(mt)?$",
        "",
        base,
        flags=re.IGNORECASE,
    )
    family_part = re.sub(r"PSMT$", "", family_part, flags=re.IGNORECASE)
    family_part = re.sub(r"MT$", "", family_part, flags=re.IGNORECASE)
    aliases = {
        "arial": "Arial",
        "arialnarrow": "Arial Narrow",
        "timesnewroman": "Times New Roman",
        "timesnewromanps": "Times New Roman",
        "couriernew": "Courier New",
        "couriernewps": "Courier New",
        "wingdings": "Wingdings",
        "webdings": "Webdings",
        "symbol": "Symbol",
    }
    token = _font_token(family_part)
    family = aliases.get(token)
    if family is None:
        family = _spaced_family_name(family_part)
    if not family:
        return _ExactFontResolution(
            source_name=source,
            style=style,
            reason="source font family could not be normalized",
        )
    # (family, style, bold, italic) readings of the one source name. A family
    # whose own name ends in a style word (Arial Rounded MT Bold) has no such
    # style: the whole name is the family and its regular face is the font.
    readings = [(family, style, bold, italic)]
    whole_name = _spaced_family_name(base)
    if whole_name and _font_token(whole_name) != _font_token(family):
        readings.append((whole_name, "Regular", False, False))
    face = None
    exact = False
    filename = ""
    for reading_family, reading_style, reading_bold, reading_italic in readings:
        candidate = ezdxf_fonts.find_best_match(
            family=reading_family,
            style=reading_style,
            weight=700 if reading_bold else 400,
            italic=reading_italic,
        )
        if candidate is None:
            continue
        if face is None:
            face = candidate
        candidate_filename = str(candidate.filename or "")
        if _installed_face_is_source_equivalent(
            candidate, reading_family, bold=reading_bold, italic=reading_italic,
        ) and candidate_filename:
            face, family, style = candidate, reading_family, reading_style
            exact, filename = True, candidate_filename
            break
    if face is None:
        return _ExactFontResolution(
            source_name=source,
            family=family,
            style=style,
            reason="no exact installed source-font family/style match",
        )
    ratio, font_sha256 = (
        _installed_font_metrics(filename) if exact else (None, "")
    )
    if exact:
        # The cache face uses a basename; per-character font inspection needs
        # the same concrete program already verified by _installed_font_metrics.
        font = ezdxf_fonts.font_manager.get_ttf_font(_outline_engine_font_name(filename))
        filename = str(Path(font.reader.file.name).resolve(strict=True))
    return _ExactFontResolution(
        source_name=source,
        family=str(face.family or family),
        style=str(face.style or style),
        filename=filename if exact else "",
        exact=exact,
        reason=("exact installed source-font match" if exact else "font cache match was not source-equivalent"),
        source_cap_height_ratio=ratio,
        asset_sha256=font_sha256,
    )


def _installed_font_metrics(filename: str) -> Tuple[float, str]:
    """Convert PDF em size to the exact outline engine's cap-height units.

    Installed fonts need the same conversion as embedded programs. A default
    ratio of one stretches Arial capitals by about forty percent. Use the
    renderer actually consumed by text2path: its A/x outline measurement can
    differ from the font's OS/2 cap-height field.
    """
    try:
        name = _outline_engine_font_name(filename)
        face = ezdxf_fonts.font_manager.get_font_face(name)
        renderer = text2path.get_font(face).glyph_cache
        font = ezdxf_fonts.font_manager.get_ttf_font(name)
        if renderer.font is not font:
            raise ValueError("outline engine substituted the installed font")
        path = Path(font.reader.file.name).resolve(strict=True)
        if path.name.casefold() != Path(name).name.casefold():
            raise ValueError("loaded installed-font file differs from selected face")
        stat = path.stat()
        signature = (id(font), str(path), stat.st_size, stat.st_mtime_ns)
        cached = _installed_font_metric_cache.get(font)
        if cached is not None:
            if cached[:4] != signature:
                raise ValueError("installed font changed during this import")
            return float(cached[4]), str(cached[5])
        payload = path.read_bytes()
        after = path.stat()
        if (after.st_size, after.st_mtime_ns) != signature[2:]:
            raise ValueError("installed font changed while reading metrics")
        units = float(font["head"].unitsPerEm)
        cap = float(renderer.font_measurements.cap_height)
        if not all(math.isfinite(v) and v > 0 for v in (units, cap)):
            raise ValueError("installed font has invalid cap-height metrics")
        ratio = cap / units
        digest = hashlib.sha256(payload).hexdigest()
        _installed_font_metric_cache[font] = (*signature, ratio, digest)
        return ratio, digest
    except Exception as exc:
        # A load/measurement failure does not establish source impossibility.
        # Keep it terminal rather than authorizing a representation fallback.
        raise ValueError(
            f"exact installed-font metrics could not be verified: {exc}"
        ) from exc


def _staged_font_matches_source(
    path: Path,
    expected_sha256: str,
    expected_bytes: bytes,
) -> bool:
    """Verify immutable staged font bytes once per export document."""

    stat = path.stat()
    cache_key = (
        str(path.resolve()),
        str(expected_sha256),
        int(stat.st_size),
        int(stat.st_mtime_ns),
    )
    if cache_key in _staged_font_verification_cache:
        return _staged_font_verification_cache[cache_key]
    content = path.read_bytes()
    matches = bool(
        hashlib.sha256(content).hexdigest() == str(expected_sha256)
        and content == expected_bytes
    )
    _staged_font_verification_cache[cache_key] = matches
    return matches


def _font_failure_bound_to_item(text_item: NormalizedText) -> bool:
    failure = getattr(text_item, "font_failure", None)
    if not isinstance(failure, EmbeddedFontFailure):
        return False
    source_name = re.sub(r"^[A-Z]{6}\+", "", str(text_item.font_name or ""))
    return bool(
        source_name
        and failure.span_font_name == source_name
        and failure.page_number == text_item.page_number
        and failure.page_number > 0
    )


def _positioned_empty_font_program_proven(text_item: NormalizedText) -> bool:
    """Accept the catalog's observed empty program, never an extraction error."""
    if not _font_failure_bound_to_item(text_item):
        return False
    failure = text_item.font_failure
    return bool(
        failure.proof_category == "source_specific_impossibility"
        and failure.reason == "embedded_font_asset_build_failed"
        and failure.error_type == "ExactFontSourceImpossible"
        and failure.detail == "embedded font stream is empty"
        and isinstance(failure.source_xref, int)
        and not isinstance(failure.source_xref, bool)
        and failure.source_xref > 0
    )


def _installed_font_rejection_bound_to_item(
    text_item: NormalizedText, attempt: TextDeliveryAttempt,
) -> bool:
    """Accept an observed candidate mismatch, not a font lookup/read failure."""
    receipt = attempt.evidence.get("installed_font_rejection")
    if not _positioned_empty_font_program_proven(text_item) or not isinstance(receipt, dict):
        return False
    failure = text_item.font_failure
    digest = receipt.get("font_sha256")
    observed, resolved = receipt.get("observed_glyph_id"), receipt.get("resolved_glyph_id")
    index = receipt.get("character_index")
    if not (
        receipt.get("schema") == "bcs.installed_font_rejection/1"
        and receipt.get("reason") == "source_glyph_id_mismatch"
        and receipt.get("source_id") == attempt.source_id
        and receipt.get("source_xref") == failure.source_xref
        and receipt.get("source_page_number") == failure.page_number
        and receipt.get("span_font_name") == failure.span_font_name
        and isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest)
        and digest == attempt.evidence.get("font_asset_sha256")
        and attempt.evidence.get("font_resolution_source") == "installed_exact_font"
        and all(isinstance(value, int) and not isinstance(value, bool) and value >= 0
                for value in (observed, resolved, index))
        and observed != resolved
    ):
        return False
    try:
        layout = _source_affine_layout(text_item) or _positioned_fraction_layout(text_item)
        return bool(layout and index < len(layout)
                    and layout[index].text == receipt.get("character")
                    and layout[index].glyph_id == observed)
    except (TypeError, ValueError, _RepresentationImpossible):
        return False


def _resolve_item_font(
    text_item: NormalizedText,
    config: ImportConfig,
) -> _ExactFontResolution:
    """Prefer the exact embedded program attached to this source span."""

    source_name = str(getattr(text_item, "font_name", "") or "")
    asset = getattr(text_item, "font_asset", None)
    if asset is not None:
        try:
            cap_height_ratio = _embedded_ezdxf_cap_height_ratio(
                bytes(asset.usable_bytes),
                cache_key=str(asset.usable_sha256),
            )
        except (KeyError, OSError, TypeError, ValueError) as exc:
            return _ExactFontResolution(
                source_name=source_name,
                family=str(asset.base_font_name or source_name),
                exact=False,
                reason=f"embedded font has no certifiable DXF cap-height scale: {exc}",
                resolution_source="embedded_pdf_font",
                asset_id=str(asset.asset_id),
                asset_sha256=str(asset.usable_sha256),
                source_xref=int(asset.source_xref),
            )
        paths = dict(getattr(config, "_embedded_font_asset_paths", {}) or {})
        filename = str(paths.get(str(asset.asset_id), "") or "")
        path = Path(filename) if filename else None
        base = {
            "source_name": source_name,
            "family": str(asset.base_font_name or source_name),
            "filename": filename,
            "resolution_source": str(
                getattr(asset, "source_origin", "embedded_pdf_font")
                or "embedded_pdf_font"
            ),
            "asset_id": str(asset.asset_id),
            "asset_sha256": str(asset.usable_sha256),
            "source_xref": (
                None if len(getattr(asset, "source_program_candidates", ())) > 1
                else int(asset.source_xref)
            ),
            "source_binding_method": getattr(asset, "source_binding_method", ""),
            "source_program_candidates": getattr(asset, "source_program_candidates", ()),
            "source_character_bindings": tuple(
                (char.source_font_character_codepoint, char.source_origin_pdf,
                 char.source_font_program_sha256)
                for char in getattr(text_item, "source_char_layout", ())
                if char.source_font_binding_verified
            ),
            "source_cap_height_ratio": cap_height_ratio,
            "source_sha256": str(getattr(asset, "source_sha256", "") or ""),
            "source_origin": str(
                getattr(asset, "source_origin", "embedded_pdf_font")
                or "embedded_pdf_font"
            ),
            "source_page_number": int(getattr(asset, "page_number", 0) or 0),
            "asset_span_font_name": str(
                getattr(asset, "span_font_name", source_name) or source_name
            ),
            "usable_format": str(getattr(asset, "usable_format", "") or ""),
        }
        restore = getattr(config, "_restore_embedded_font_asset", None)
        if path is not None and not path.is_file() and callable(restore):
            try:
                restored_filename = str(restore(str(asset.asset_id)) or "")
                restored_path = Path(restored_filename) if restored_filename else None
                if (
                    restored_path is None
                    or restored_path.expanduser().resolve() != path.expanduser().resolve()
                ):
                    raise ValueError(
                        "embedded font restager returned a different asset path"
                    )
                path = restored_path
            except (OSError, RuntimeError, TypeError, ValueError) as exc:
                # An observed staging error is diagnostic evidence, not proof
                # that this source item cannot use the requested representation.
                return _ExactFontResolution(
                    **base,
                    exact=False,
                    reason=f"exact embedded font asset could not be restaged: {exc}",
                    proof_category="environment_write_fault",
                    item_impossibility_proven=False,
                )
        if path is None or not path.is_file():
            staging_failed, staging_reason = _staging_fault_for_asset(
                config, str(asset.asset_id)
            )
            if staging_failed:
                return _ExactFontResolution(
                    **base,
                    exact=False,
                    reason=(
                        "exact embedded font could not be written to the output "
                        f"asset directory: {staging_reason}"
                    ),
                    proof_category="environment_write_fault",
                    item_impossibility_proven=False,
                )
            # No recorded fault: an unexplained absence, which must not descend.
            return _ExactFontResolution(
                **base,
                exact=False,
                reason="exact embedded font was not staged for this export",
            )
        try:
            staged_font_matches = _staged_font_matches_source(
                path,
                str(asset.usable_sha256),
                bytes(asset.usable_bytes),
            )
        except OSError as exc:
            return _ExactFontResolution(
                **base,
                exact=False,
                reason=f"exact embedded font asset could not be read: {exc}",
            )
        if not staged_font_matches:
            if callable(restore):
                try:
                    restored_filename = str(restore(str(asset.asset_id)) or "")
                    restored_path = Path(restored_filename) if restored_filename else None
                    if (
                        restored_path is None
                        or restored_path.expanduser().resolve()
                        != path.expanduser().resolve()
                    ):
                        raise ValueError(
                            "embedded font restager returned a different asset path"
                        )
                    path = restored_path
                    staged_font_matches = _staged_font_matches_source(
                        path,
                        str(asset.usable_sha256),
                        bytes(asset.usable_bytes),
                    )
                except (OSError, RuntimeError, TypeError, ValueError) as exc:
                    return _ExactFontResolution(
                        **base,
                        exact=False,
                        reason=f"exact embedded font asset could not be restaged: {exc}",
                    )
        if not staged_font_matches:
            return _ExactFontResolution(
                **base,
                exact=False,
                reason="staged embedded font bytes do not match the source asset",
            )
        return _ExactFontResolution(
            **base,
            exact=True,
            reason="exact embedded source-font program",
        )

    failure = getattr(text_item, "font_failure", None)
    if failure is not None:
        detail = str(getattr(failure, "detail", "") or "")
        failure_code = str(
            getattr(failure, "reason", "") or "embedded_font_unavailable"
        )
        proof_category = str(getattr(failure, "proof_category", "") or "")
        installed = _resolve_exact_font(source_name)
        failure_bound = _font_failure_bound_to_item(text_item)
        installed_may_prove_equivalence = failure_bound and (
            proof_category in {"", "source_font_absent_for_item"}
            or _positioned_empty_font_program_proven(text_item)
        )
        if installed.exact and installed_may_prove_equivalence:
            if _positioned_empty_font_program_proven(text_item):
                return replace(installed, source_xref=failure.source_xref,
                    source_page_number=failure.page_number,
                    asset_span_font_name=failure.span_font_name,
                    pdf_font_failure_reason=failure.detail)
            return installed
        reason = failure_code
        if detail:
            reason = f"{reason}: {detail}"
        source_program_absence_proven = failure_bound and (
            (
                proof_category == "source_font_absent_for_item"
                and failure_code == "no_exact_embedded_font_match"
            )
            or (
                proof_category == "source_specific_impossibility"
                and failure.error_type == "ExactFontSourceImpossible"
            )
        )
        item_impossibility_proven = bool(
            source_name
            and source_program_absence_proven
            and (not installed.exact or not installed_may_prove_equivalence)
        )
        combined_reason = (
            f"source PDF exact font unavailable ({reason}); "
            f"installed exact font unavailable ({installed.reason})"
        )
        return _ExactFontResolution(
            source_name=source_name,
            family=installed.family,
            style=installed.style,
            exact=False,
            reason=combined_reason,
            resolution_source="source_pdf_and_installed_exact_font",
            source_xref=getattr(failure, "source_xref", None),
            source_page_number=getattr(failure, "page_number", None),
            asset_span_font_name=str(getattr(failure, "span_font_name", "") or ""),
            pdf_font_failure_reason=reason,
            installed_font_failure_reason=installed.reason,
            item_impossibility_proven=item_impossibility_proven,
            proof_category=proof_category,
        )
    return _resolve_exact_font(source_name)


def _staging_fault_for_asset(config: Any, asset_id: str) -> Tuple[bool, str]:
    """Did staging this exact font asset fail for an environment reason?

    Record the actionable environment fault without treating it as source
    impossibility. Neither a failed staging write nor an unexplained missing
    asset authorizes switching the requested text representation.
    """
    faults = getattr(config, "_embedded_font_staging_faults", None)
    if not isinstance(faults, dict):
        return (False, "")
    reason = str(faults.get(str(asset_id), "") or "")
    return (bool(reason), reason)


def _raise_for_unusable_font(
    resolution: _ExactFontResolution,
    attempt: TextDeliveryAttempt,
) -> None:
    """Convert a non-exact resolution into the right kind of failure.

    _RepresentationImpossible is item-scoped and lets the ladder descend; a
    plain ValueError is a generic failure that ends this item's ladder without
    proof. The difference is whether the impossibility was actually proven for
    this item. Neither one stops the import any more: the exporter degrades an
    unproven item too (raster patch, visible degraded TEXT, reported drop) and
    reports it as ``unproven_failure`` with ``verified=False``, because a
    failure we cannot pin on the source may be our bug and must stay loud.
    """
    if resolution.item_impossibility_proven:
        raise _RepresentationImpossible(resolution.reason)
    raise ValueError(resolution.reason)


def _require_exact_item_font(
    text_item: NormalizedText,
    config: ImportConfig,
    attempt: TextDeliveryAttempt,
) -> _ExactFontResolution:
    resolution = _resolve_item_font(text_item, config)
    attempt.evidence.update(resolution.evidence())
    if resolution.exact:
        if resolution.resolution_source == "installed_exact_font":
            if not Path(resolution.filename).is_file():
                raise ValueError("verified installed font program is no longer readable")
            layout = tuple(getattr(text_item, "source_char_layout", ()) or ())
            if len(layout) != len(str(text_item.text)):
                raise _RepresentationImpossible(
                    "installed outline font lacks complete original character binding"
                )
            # A matching family, style, numeric glyph ID or /Widths advance
            # cannot certify contour equivalence. Inspect the candidate bytes
            # and bind each character to its verified original font program.
            _positioned_source_glyph_names(layout, resolution, empty_glyph_names=set())
            if (str(text_item.text).strip()
                    and _source_affine_layout(text_item, require_original_frame=True) is None
                    and _positioned_fraction_layout(text_item) is None):
                raise ValueError("installed-font text has no complete original character frames")
        return resolution
    _raise_for_unusable_font(resolution, attempt)


def _embedded_ezdxf_cap_height_ratio(
    font_bytes: bytes,
    *,
    cache_key: str = "",
) -> float:
    """Resolve a certifiable cap-height ratio from a possibly subset font.

    PDF subset programs legitimately omit unused lowercase ``x`` glyphs.
    Prefer the font's explicit OS/2 cap height when present; otherwise derive
    the same baseline-to-cap measurement from available, non-descending Latin
    glyphs.  The hhea ascent is a final font-table metric for symbol/digit-only
    subsets that contain no usable capital outline.
    """

    font_payload = bytes(font_bytes)
    resolved_cache_key = str(cache_key or hashlib.sha256(font_payload).hexdigest())
    cached_ratio = _embedded_cap_height_cache.get(resolved_cache_key)
    if cached_ratio is not None:
        return cached_ratio

    from fontTools.pens.boundsPen import ControlBoundsPen
    from fontTools.ttLib import TTFont

    font = TTFont(BytesIO(font_payload), lazy=False, recalcTimestamp=False)
    try:
        units_per_em = float(font["head"].unitsPerEm)
        if not math.isfinite(units_per_em) or units_per_em <= 0.0:
            raise ValueError("font unitsPerEm is invalid")
        cmap = font.getBestCmap()
        if cmap is None:
            raise ValueError("font has no Unicode character map")
        glyph_set = font.getGlyphSet()

        def control_bounds(
            character: str,
        ) -> Optional[Tuple[float, float, float, float]]:
            glyph_name = cmap.get(ord(character))
            if not glyph_name or glyph_name not in glyph_set:
                return None
            pen = ControlBoundsPen(glyph_set)
            glyph_set[glyph_name].draw(pen)
            if pen.bounds is None:
                return None
            return tuple(float(value) for value in pen.bounds)

        explicit_cap_height = None
        if "OS/2" in font:
            candidate = float(getattr(font["OS/2"], "sCapHeight", 0.0) or 0.0)
            if math.isfinite(candidate) and candidate > 0.0:
                explicit_cap_height = candidate

        if explicit_cap_height is not None:
            cap_height = explicit_cap_height
        else:
            cap_bounds = next(
                (
                    bounds
                    for character in "AHIXMEFLT01"
                    if (bounds := control_bounds(character)) is not None
                ),
                None,
            )
            baseline_bounds = next(
                (
                    bounds
                    for character in "xHIAXMnoe01"
                    if (bounds := control_bounds(character)) is not None
                ),
                None,
            )
            if cap_bounds is not None:
                baseline = (
                    float(baseline_bounds[1])
                    if baseline_bounds is not None
                    else 0.0
                )
                cap_height = float(cap_bounds[3]) - baseline
            elif "hhea" in font:
                cap_height = float(font["hhea"].ascent)
            else:
                raise ValueError(
                    "font has no explicit or outline-derived cap-height metric"
                )
    finally:
        font.close()
    ratio = cap_height / units_per_em
    if not math.isfinite(ratio) or ratio <= 0.0:
        raise ValueError("font cap-height ratio is invalid")
    _embedded_cap_height_cache[resolved_cache_key] = ratio
    return ratio


def _delivery_cap_height(
    source_em_height: float,
    resolution: _ExactFontResolution,
) -> Tuple[float, float]:
    ratio = (
        float(resolution.source_cap_height_ratio)
        if resolution.source_cap_height_ratio is not None
        else 1.0
    )
    height = source_em_height * ratio
    if not math.isfinite(height) or height <= 0.0:
        raise ValueError("resolved DXF cap height is invalid")
    return height, ratio


def _source_pen_program_label(resolution: _ExactFontResolution) -> str:
    """Name the font-program kind a pen refusal is about, for the report."""
    try:
        with open(resolution.filename, "rb") as handle:
            tag = handle.read(4)
    except (OSError, TypeError, ValueError):
        return "CFF or TrueType outline"
    if tag == b"OTTO":
        return "CFF"
    if tag in (b"\x00\x01\x00\x00", b"true"):
        return "TrueType outline"
    return "CFF or TrueType outline"


def _cff_dominant_stems(private: Any, label: str) -> Tuple[float, float]:
    raw = (private.StdVW, private.StdHW)
    if any(type(v) not in (int, float) or not math.isfinite(v) or v <= 0 for v in raw):
        raise ValueError(f"{label} dominant stems must be finite and positive")
    return float(raw[0]), float(raw[1])


def _cff_matrix_matches_units(matrix: Sequence[float], units: float) -> bool:
    return len(matrix) == 6 and all(
        math.isclose(a, b, rel_tol=1e-9, abs_tol=1e-12)
        for a, b in zip(matrix, (1 / units, 0, 0, 1 / units, 0, 0), strict=True))


def _cid_cff_stem_model(top: Any, glyph_order: Sequence[str], units: float):
    """Per-font-dict StdVW/StdHW of a CID-keyed CFF and its glyph -> dict map.

    A font dict without usable stems, or whose effective FontMatrix is not the
    font's own units, records why instead of a value; only a span whose glyphs
    all use usable dicts is refused or admitted on that basis. As in FreeType,
    a font dict's own FontMatrix is concatenated with the top dict's when the
    top dict states one, and otherwise replaces the default.
    """
    top_matrix = tuple(float(v) for v in top.FontMatrix)
    top_explicit = "FontMatrix" in getattr(top, "rawDict", {})
    entries: List[Any] = []
    for index, font_dict in enumerate(top.FDArray):
        matrix = top_matrix
        own = getattr(font_dict, "FontMatrix", None)
        if own is not None and not top_explicit:
            matrix = tuple(float(v) for v in own)
        elif own is not None:
            a1, b1, c1, d1, e1, f1 = (float(v) for v in own)
            a2, b2, c2, d2, e2, f2 = top_matrix
            matrix = (a1 * a2 + b1 * c2, a1 * b2 + b1 * d2, c1 * a2 + d1 * c2,
                      c1 * b2 + d1 * d2, e1 * a2 + f1 * c2 + e2, e1 * b2 + f1 * d2 + f2)
        if not _cff_matrix_matches_units(matrix, units):
            entries.append(f"CID font dict {index} FontMatrix does not match source font units")
            continue
        try:
            entries.append(_cff_dominant_stems(font_dict.Private, f"CID font dict {index}"))
        except (AttributeError, KeyError, TypeError, ValueError):
            entries.append(f"CID font dict {index} has no finite positive StdVW/StdHW")
    select = top.FDSelect
    return tuple(entries), {name: int(select[gid]) for gid, name in enumerate(glyph_order)}


def _flattened_glyph_contours(glyph_set: Any, glyph_name: str) -> List[List[Tuple[float, float]]]:
    """Closed polylines of one glyph; components decomposed, curves flattened."""
    from fontTools.pens.basePen import BasePen

    class _FlatteningPen(BasePen):
        def __init__(self, glyphs):
            super().__init__(glyphs)
            self.contours: List[List[Tuple[float, float]]] = []
            self.current: List[Tuple[float, float]] = []

        def _moveTo(self, point):
            self.current = [(float(point[0]), float(point[1]))]

        def _lineTo(self, point):
            self.current.append((float(point[0]), float(point[1])))

        def _curveToOne(self, p1, p2, p3):
            x0, y0 = self.current[-1]
            for step in range(1, _TRUETYPE_CURVE_STEPS + 1):
                t = step / _TRUETYPE_CURVE_STEPS
                u = 1.0 - t
                self.current.append((
                    u ** 3 * x0 + 3 * u * u * t * p1[0] + 3 * u * t * t * p2[0] + t ** 3 * p3[0],
                    u ** 3 * y0 + 3 * u * u * t * p1[1] + 3 * u * t * t * p2[1] + t ** 3 * p3[1],
                ))

        def _qCurveToOne(self, p1, p2):
            x0, y0 = self.current[-1]
            for step in range(1, _TRUETYPE_CURVE_STEPS + 1):
                t = step / _TRUETYPE_CURVE_STEPS
                u = 1.0 - t
                self.current.append((u * u * x0 + 2 * u * t * p1[0] + t * t * p2[0],
                                     u * u * y0 + 2 * u * t * p1[1] + t * t * p2[1]))

        def _closePath(self):
            if len(self.current) > 2:
                self.contours.append(self.current)
            self.current = []

        _endPath = _closePath

    pen = _FlatteningPen(glyph_set)
    glyph_set[glyph_name].draw(pen)
    return pen.contours


def _scanline_ink_intervals(
    contours: Sequence[Sequence[Tuple[float, float]]], y: float,
) -> List[Tuple[float, float]]:
    """Filled x intervals of a horizontal line under TrueType's nonzero rule."""
    crossings = []
    for contour in contours:
        for (x0, y0), (x1, y1) in zip(contour, [*contour[1:], contour[0]], strict=True):
            if y0 != y1 and min(y0, y1) <= y < max(y0, y1):
                crossings.append((x0 + (y - y0) * (x1 - x0) / (y1 - y0), 1 if y1 > y0 else -1))
    crossings.sort()
    intervals: List[Tuple[float, float]] = []
    winding, start = 0, 0.0
    for x, direction in crossings:
        before, winding = winding, winding + direction
        if before == 0 and winding != 0:
            start = x
        elif before != 0 and winding == 0:
            if intervals and intervals[-1][1] == start:
                intervals[-1] = (intervals[-1][0], x)
            else:
                intervals.append((start, x))
    return intervals


def _truetype_glyph_vertical_stem(
    contours: Sequence[Sequence[Tuple[float, float]]], units: float,
) -> Optional[float]:
    """Narrowest straight vertical stem of one glyph, in font units, or None.

    Seventeen scanlines cross the glyph's ink from 10% to 90% of its height.
    A stem is an ink interval whose two edges stay put (within the edge
    tolerance) on at least four consecutive scanlines, whose straight run is
    at least as tall as the stem is wide, and whose width lies inside the
    admitted em bounds. Bars, bowls and slanted strokes do not qualify.
    """
    ys = [point[1] for contour in contours for point in contour]
    if not ys:
        return None
    low, height = min(ys), max(ys) - min(ys)
    if not math.isfinite(height) or height <= 0.0:
        return None
    tolerance = max(1.0, _TRUETYPE_STEM_EDGE_TOLERANCE_EM * units)
    step = height / 20.0
    rows = [_scanline_ink_intervals(contours, low + fraction * height)
            for fraction in _TRUETYPE_STEM_SCANLINE_FRACTIONS]

    def matching(row, x0, x1):
        return next(((a, b) for a, b in row if abs(a - x0) <= tolerance and abs(b - x1) <= tolerance), None)

    narrowest = None
    for index, row in enumerate(rows):
        for x0, x1 in row:
            if index and matching(rows[index - 1], x0, x1) is not None:
                continue  # inside a run that started on an earlier scanline
            widths = [x1 - x0]
            for later in rows[index + 1:]:
                match = matching(later, x0, x1)
                if match is None:
                    break
                widths.append(match[1] - match[0])
            if len(widths) < _TRUETYPE_STEM_MIN_RUN_SCANLINES:
                continue
            width = math.fsum(widths) / len(widths)
            low_bound, high_bound = (bound * units for bound in _TRUETYPE_STEM_EM_BOUNDS)
            if not low_bound <= width <= high_bound or width > (len(widths) - 1) * step:
                continue
            narrowest = width if narrowest is None else min(narrowest, width)
    return narrowest


def _truetype_dominant_vertical_stem(program: Any) -> Tuple[float, float, Dict[str, Any]]:
    """Measure a TrueType program's dominant vertical stem from its outlines.

    Reference glyphs present in the program are measured one by one; at least
    two must have a stem, and at least two thirds of those (never fewer than
    two) must agree within 25% of their median. The dominant stem is the
    median of the agreeing glyphs: like CFF StdVW it represents the font's
    stems, not every glyph's ink.
    """
    units = float(program["head"].unitsPerEm)
    if not math.isfinite(units) or units <= 0:
        raise ValueError("source TrueType unitsPerEm is invalid")
    cmap = program.getBestCmap() or {}
    glyph_set = program.getGlyphSet()
    measured: Dict[str, float] = {}
    no_stem: List[str] = []
    for character in _TRUETYPE_STEM_REFERENCE_GLYPHS:
        glyph_name = cmap.get(ord(character))
        if not glyph_name or glyph_name not in glyph_set:
            continue
        width = _truetype_glyph_vertical_stem(_flattened_glyph_contours(glyph_set, glyph_name), units)
        if width is None:
            no_stem.append(character)
        else:
            measured[character] = width
    if len(measured) < _TRUETYPE_STEM_MIN_GLYPHS:
        raise ValueError(
            f"source TrueType outlines have fewer than {_TRUETYPE_STEM_MIN_GLYPHS} reference "
            f"glyphs with a measurable vertical stem (measured {sorted(measured)}, "
            f"no stem {no_stem}, reference {_TRUETYPE_STEM_REFERENCE_GLYPHS!r})")
    median = statistics.median(measured.values())
    agreeing = sorted(character for character, width in measured.items()
                      if abs(width - median) <= _TRUETYPE_STEM_AGREEMENT * median)
    if (len(agreeing) < _TRUETYPE_STEM_MIN_GLYPHS
            or len(agreeing) < _TRUETYPE_STEM_MIN_AGREEING_SHARE * len(measured)):
        raise ValueError(
            "source TrueType reference glyph stems disagree: " + ", ".join(
                f"{character}={width / units:.4f} em" for character, width in measured.items()))
    dominant = statistics.median(measured[character] for character in agreeing)
    detail = {
        "method": "nonzero_scanline_straight_vertical_stem_v1",
        "reference_glyphs": _TRUETYPE_STEM_REFERENCE_GLYPHS,
        "measured_units": dict(measured),
        "no_stem_glyphs": no_stem,
        "agreeing_glyphs": agreeing,
        "median_units": median,
        "agreement_tolerance": _TRUETYPE_STEM_AGREEMENT,
        "scanline_fractions": [_TRUETYPE_STEM_SCANLINE_FRACTIONS[0], _TRUETYPE_STEM_SCANLINE_FRACTIONS[-1],
                               len(_TRUETYPE_STEM_SCANLINE_FRACTIONS)],
        "min_run_scanlines": _TRUETYPE_STEM_MIN_RUN_SCANLINES,
        "edge_tolerance_units": max(1.0, _TRUETYPE_STEM_EDGE_TOLERANCE_EM * units),
        "stem_em_bounds": list(_TRUETYPE_STEM_EM_BOUNDS),
        "horizontal_stem_measured": False,
    }
    return units, dominant, detail


def _source_stem_metrics(
    payload: bytes, digest: str, glyph_names: Sequence[str], layout: Sequence[TextCharLayout],
) -> Tuple[str, float, float, Optional[float], Dict[str, Any]]:
    """Dominant stems of the bound font program, by the rule its kind admits.

    Returns ``(rule, units, vertical, horizontal, extra)``. Name-keyed CFF
    reads Private StdVW/StdHW exactly as before; CID-keyed CFF reads them from
    the font dicts this span's glyphs select; TrueType measures its outlines.
    """
    from fontTools.ttLib import TTFont

    metrics = _source_cff_stem_cache.get(digest)
    if metrics is not None:
        return (_NATIVE_PEN_RULE_CFF, *metrics, {})
    cid = _source_cid_stem_cache.get(digest)
    truetype = _source_truetype_stem_cache.get(digest)
    if cid is None and truetype is None:
        # The table directory decides the rule. A TrueType program is measured
        # from a lazily loaded glyf table: only the reference glyphs are ever
        # decompiled, however large the embedded program is.
        with TTFont(BytesIO(payload), lazy=None, recalcTimestamp=False) as program:
            is_cff = "CFF " in program
            if not is_cff:
                if "glyf" not in program:
                    raise ValueError("source has no usable CFF dominant-stem metric or TrueType outlines")
                try:
                    truetype = _truetype_dominant_vertical_stem(program)
                except ValueError as exc:
                    truetype = str(exc)
                except Exception as exc:  # a malformed reference glyph refuses the pen
                    truetype = f"source TrueType outlines cannot be measured: {type(exc).__name__}: {exc}"
        if is_cff:
            # CFF is read exactly as before: fully loaded, stem hints only.
            with TTFont(BytesIO(payload), lazy=False, recalcTimestamp=False) as program:
                units = float(program["head"].unitsPerEm)
                if not math.isfinite(units) or units <= 0:
                    raise ValueError("source has no usable CFF dominant-stem metric")
                tops = program["CFF "].cff.topDictIndex
                if len(tops) != 1:
                    raise ValueError("ambiguous CFF font dictionary")
                top = tops[0]
                if hasattr(top, "FDArray"):
                    cid = _cid_cff_stem_model(top, program.getGlyphOrder(), units)
                    cid = (units, *cid)
                else:
                    matrix = tuple(float(v) for v in top.FontMatrix)
                    if not _cff_matrix_matches_units(matrix, units):
                        raise ValueError("CFF FontMatrix does not match source font units")
                    metrics = (units, *_cff_dominant_stems(top.Private, "CFF"))
        # Only parsed scalars and measurements are cached, keyed by freshly checked bytes.
        for cache, value in ((_source_cff_stem_cache, metrics), (_source_cid_stem_cache, cid),
                             (_source_truetype_stem_cache, truetype)):
            if value is not None:
                if len(cache) >= 128:
                    cache.clear()
                cache[digest] = value
        if metrics is not None:
            return (_NATIVE_PEN_RULE_CFF, *metrics, {})
    if truetype is not None:
        if isinstance(truetype, str):
            raise ValueError(truetype)
        units, vertical, detail = truetype
        return _NATIVE_PEN_RULE_TRUETYPE, units, vertical, None, {"detail": deepcopy(detail)}
    units, entries, font_dict_of = cid
    used = sorted({font_dict_of[name] for name, character in zip(glyph_names, layout, strict=True)
                   if character.text != " "})
    stems = []
    for index in used:
        if isinstance(entries[index], str):
            raise ValueError(entries[index])
        stems.append(entries[index])
    if not stems or len(set(stems)) != 1:
        raise ValueError(f"CID font dicts {used} used by this span disagree on dominant stems")
    return (_NATIVE_PEN_RULE_CID, units, stems[0][0], stems[0][1], {"font_dicts": used})


def _source_native_text_lineweight(
    text_item: NormalizedText,
    resolution: _ExactFontResolution,
) -> Dict[str, Any]:
    """Approximate one native pen from the bound source font's dominant stems.

    CFF StdVW/StdHW (name-keyed, or from the CID font dicts this span uses)
    and a TrueType program's outline-measured vertical stem describe
    representative stems, not every glyph's ink. The chosen uniform DXF pen
    and its quantization error remain disclosed; this proves neither
    source-font equivalence nor matching outer ink/cap bounds. A font program
    none of these rules can measure gets no pen, never a default one.
    """
    from fontTools.ttLib import TTLibError

    try:
        content = str(text_item.text)
        layout = tuple(text_item.source_char_layout)
        if (not content.strip() or not resolution.exact or not resolution.asset_sha256
                or len(layout) != len(content) or "".join(c.text for c in layout) != content):
            raise ValueError("source font or original character binding is unavailable")
        payload = Path(resolution.filename).read_bytes()
        digest = hashlib.sha256(payload).hexdigest()
        if digest != resolution.asset_sha256:
            raise ValueError("source font bytes changed")
        glyph_names = _positioned_source_glyph_names(layout, resolution)
        rule, units, vertical, horizontal, extra = _source_stem_metrics(payload, digest, glyph_names, layout)
        choices = tuple(value for value in VALID_DXF_LINEWEIGHTS if value > 0)
        stems, selected, first_axes = [], [], None
        nominal = _positive_finite(text_item.font_size)
        if nominal is None:
            raise ValueError("source model em size is invalid")
        for character in layout:
            if character.text == " ":
                continue
            x_axis, y_axis = _source_character_affine_axes(character)
            nx, ny = math.hypot(*x_axis), math.hypot(*y_axis)
            cross = x_axis[0] * y_axis[1] - x_axis[1] * y_axis[0]
            if (not all(math.isfinite(v) and v > 0 for v in (nx, ny, abs(cross)))
                    or abs(x_axis[0] * y_axis[0] + x_axis[1] * y_axis[1]) > _POSITIONED_SHEAR_NOISE * nx * ny
                    or not math.isclose(math.sqrt(abs(cross)), nominal, rel_tol=2e-5, abs_tol=1e-7)):
                raise ValueError("source stem has no compatible orthogonal model frame")
            if first_axes is None:
                first_axes = (x_axis, y_axis)
            elif not all(math.isclose(a, b, rel_tol=2e-5, abs_tol=1e-7)
                    for old, new in zip(first_axes, (x_axis, y_axis), strict=True)
                    for a, b in zip(old, new, strict=True)):
                raise ValueError("source characters do not share a native pen frame")
            if horizontal is None:
                # A vertical stem's width runs along the character's x axis.
                values = (vertical * nx / units,)
            else:
                values = vertical * nx / units, horizontal * ny / units
            representative = max(values)
            if not min(choices) / 100 <= representative <= max(choices) / 100:
                raise ValueError("source stem is outside positive DXF pen widths")
            selected.append(min(choices, key=lambda value: (abs(value / 100 - representative), -value)))
            stems.append(values)
        if not stems or len(set(selected)) != 1:
            raise ValueError("source characters do not agree on one supported native pen")
        measured = max(max(pair) for pair in stems)
        code = selected[0]
        proof: Dict[str, Any] = {"native_text_source_stem_rule": rule}
        if rule != _NATIVE_PEN_RULE_CFF:
            proof["native_text_source_stem_pen_source"] = NATIVE_PEN_SOURCE_LABELS[rule]
        proof.update({
            "native_text_source_stem_font_sha256": digest,
            "native_text_source_stem_units_per_em": units,
        })
        if rule == _NATIVE_PEN_RULE_TRUETYPE:
            proof["native_text_source_stem_outline_vertical"] = vertical
            proof["native_text_source_stem_outline"] = extra["detail"]
        else:
            proof["native_text_source_stem_StdVW"] = vertical
            proof["native_text_source_stem_StdHW"] = horizontal
            if rule == _NATIVE_PEN_RULE_CID:
                proof["native_text_source_stem_cid_font_dicts"] = extra["font_dicts"]
        proof.update({
            "native_text_source_stem_widths_mm": {
                "vertical": max(v[0] for v in stems),
                "horizontal": None if horizontal is None else max(v[1] for v in stems)},
            "native_text_source_stem_width_mm": measured,
            "native_text_source_stem_frames_checked": len(stems),
            "native_text_source_stem_approximation": True,
            "native_text_lineweight": code,
            "native_text_lineweight_mm": code / 100,
            "native_text_lineweight_quantization_error_mm": code / 100 - measured,
            "native_text_lineweight_source_verified": True,
            "native_text_weight_source_ink_parity_verified": False,
            "native_text_lineweight_plot_semantics": "nominal DXF millimetres; physical paper weight is not multiplied by text print scale",
        })
        return proof
    except (AttributeError, KeyError, OSError, TypeError, ValueError, TTLibError) as exc:
        reason = f"native text has no source-bound positive {_source_pen_program_label(resolution)} pen: {exc}"
        if resolution.resolution_source == "installed_exact_font" and resolution.pdf_font_failure_reason:
            reason += ("; the PDF does not embed this font, so an installed copy "
                       "cannot bind a source pen")
        raise _RepresentationImpossible(reason) from exc


_OUTLINE_ENGINE_FONT_DIRS: set = set()
_OUTLINE_ENGINE_FONT_SUFFIXES = frozenset({".ttf", ".otf", ".ttc"})


def _outline_engine_font_name(filename: str) -> str:
    """Return the name under which ezdxf's outline engine loads ``filename``.

    ezdxf (``fonts.get_font_face`` / ``text2path`` / ``text_size``) resolves fonts by
    *file name* against a cache of scanned system folders. The absolute path of an
    extracted embedded-font asset is unknown to that cache, and the lookup does not
    fail: it silently returns the FALLBACK face (Arial Unicode MS on the reference
    machine). That is how 1011's embedded RomanT title -- a light serif in every PDF
    viewer -- rendered as a bold sans in LibreCAD while every evidence field said
    "exact embedded source-font program". Every outline in this module goes through
    that lookup, so the fix is at the lookup: register the asset's folder once and hand
    ezdxf the basename it can resolve.

    Fails closed as an item-scoped impossibility when the engine still cannot load the
    exact program (or would substitute another face): the ladder then descends to
    raster, which is visually faithful; a silently substituted font is not.
    """
    raw = str(filename or "").strip()
    if not raw:
        raise _RepresentationImpossible("exact source font is unavailable")
    manager = ezdxf_fonts.font_manager
    path = Path(raw)
    has_directory = path.is_absolute() or path.parent != Path(".")
    if has_directory and path.suffix.lower() in _OUTLINE_ENGINE_FONT_SUFFIXES:
        if not path.is_file():
            raise _RepresentationImpossible(
                f"exact source font program is missing: {path.name}"
            )
        folder = path.parent.resolve()
        if str(folder).lower() not in _OUTLINE_ENGINE_FONT_DIRS:
            manager.scan_folder(folder)
            _OUTLINE_ENGINE_FONT_DIRS.add(str(folder).lower())
        name = path.name
    else:
        name = raw
    if not manager.has_font(name):
        raise _RepresentationImpossible(
            f"outline engine cannot load exact source font {name}"
        )
    face = manager.get_font_face(name)
    resolved = str(getattr(face, "filename", "") or "")
    if resolved.lower() != name.lower():
        raise _RepresentationImpossible(
            f"outline engine resolved {name} to {resolved}; refusing font substitution"
        )
    return name


def _ensure_text_style(
    doc: ezdxf.document.Drawing,
    resolution: _ExactFontResolution,
    *,
    style_font: Optional[str] = None,
    preferred_style_name: Optional[str] = None,
) -> Tuple[str, str, bool]:
    """Return style name, actual handle, and whether this call created it."""
    global _style_counter  # noqa: PLW0603

    selected_font = str(style_font or resolution.filename or "").strip()
    if not selected_font:
        raise ValueError("exact source font is unavailable")
    if style_font is None and not resolution.exact:
        raise ValueError("exact source font is unavailable")
    selected_path = Path(selected_font)
    if (
        selected_path.suffix.lower() in _OUTLINE_ENGINE_FONT_SUFFIXES
        and (selected_path.is_absolute() or selected_path.parent != Path("."))
    ):
        # A STYLE font is only ever consumed by name; an absolute asset path made
        # ezdxf substitute its fallback face for every embedded-font outline. Bare
        # names pass through; outline generation re-verifies them at use.
        selected_font = _outline_engine_font_name(selected_font)
    cache_key = f"{resolution.source_name}|{selected_font}"
    if cache_key in _created_styles:
        style_name = _created_styles[cache_key]
        if style_name in doc.styles:
            style = doc.styles.get(style_name)
            return style_name, _handle(style), False

    style_name = str(preferred_style_name or "").strip()
    if style_name and style_name in doc.styles:
        style = doc.styles.get(style_name)
        if str(style.dxf.font or "").strip().lower() != selected_font.lower():
            raise ValueError(
                f"existing text style {style_name!r} does not reference {selected_font!r}"
            )
        _created_styles[cache_key] = style_name
        return style_name, _handle(style), False
    if not style_name:
        while True:
            _style_counter += 1
            candidate = f"S{_style_counter}"
            if candidate not in doc.styles:
                style_name = candidate
                break
    style = doc.styles.add(style_name, font=selected_font)
    _created_styles[cache_key] = style_name
    return style_name, _handle(style), True


def _normalized_mode(value: Any) -> str:
    mode = str(value or "text").strip().lower()
    if mode == "label":
        return "labels"
    if mode == "native_text":
        return "text"
    if mode == "text3d":
        return "3d_text"
    if mode == "outlines":
        return "glyphs"
    return mode


def _source_id(text_item: NormalizedText) -> str:
    page = int(getattr(text_item, "page_number", 0) or 0)
    item_id = getattr(text_item, "id", None)
    if item_id is None or str(item_id).strip() == "":
        return ""
    return f"text_span:{page}:{item_id}"


def _positive_finite(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or number <= 0.0:
        return None
    return number


def _finite_point(value: Any, *, field_name: str) -> Tuple[float, float]:
    try:
        point = tuple(float(component) for component in value)
    except (TypeError, ValueError) as exc:
        raise _RepresentationImpossible(
            f"positioned fraction {field_name} is not a numeric point"
        ) from exc
    if len(point) != 2 or not all(math.isfinite(component) for component in point):
        raise _RepresentationImpossible(
            f"positioned fraction {field_name} is not a finite 2D point"
        )
    return point


def _finite_quad(
    value: Any,
    *,
    field_name: str,
) -> Tuple[Tuple[float, float], ...]:
    try:
        points = tuple(
            _finite_point(point, field_name=field_name) for point in value
        )
    except TypeError as exc:
        raise _RepresentationImpossible(
            f"positioned fraction {field_name} is not a four-point quad"
        ) from exc
    if len(points) != 4:
        raise _RepresentationImpossible(
            f"positioned fraction {field_name} is not a four-point quad"
        )
    return points


def _finite_bbox(value: Any, *, field_name: str) -> Tuple[float, float, float, float]:
    try:
        bbox = tuple(float(component) for component in value)
    except (TypeError, ValueError) as exc:
        raise _RepresentationImpossible(
            f"positioned fraction {field_name} is not a numeric bbox"
        ) from exc
    if (
        len(bbox) != 4
        or not all(math.isfinite(component) for component in bbox)
        or bbox[2] <= bbox[0]
        or bbox[3] <= bbox[1]
    ):
        raise _RepresentationImpossible(
            f"positioned fraction {field_name} is not a finite positive bbox"
        )
    return bbox


def _quad_frame(
    quad: Tuple[Tuple[float, float], ...],
) -> Tuple[float, float, float]:
    q0, q1, q2, q3 = quad
    top = (q1[0] - q0[0], q1[1] - q0[1])
    bottom = (q2[0] - q3[0], q2[1] - q3[1])
    right = (q2[0] - q1[0], q2[1] - q1[1])
    left = (q3[0] - q0[0], q3[1] - q0[1])
    width = math.hypot(*top)
    height = math.hypot(*right)
    if width <= 0.0 or height <= 0.0:
        raise _RepresentationImpossible("positioned fraction target quad has zero area")
    edge_tolerance = max(width, height) * _POSITIONED_FRAME_NOISE
    if any(
        abs(expected - actual) > edge_tolerance
        for expected, actual in zip((*top, *right), (*bottom, *left), strict=True)
    ):
        raise _RepresentationImpossible(
            "positioned fraction target quad is not a parallelogram"
        )
    dot = top[0] * right[0] + top[1] * right[1]
    # PDF quads can carry small rounding noise. A dimensionless bound keeps
    # the same shear rejected at tiny and large model scales.
    if abs(dot) / (width * height) > _POSITIONED_SHEAR_NOISE:
        raise _RepresentationImpossible(
            "positioned fraction target quad contains unsupported shear"
        )
    determinant = top[0] * (-right[1]) - top[1] * (-right[0])
    if determinant <= 0.0:
        raise _RepresentationImpossible(
            "positioned fraction target quad has an invalid orientation"
        )
    rotation = math.degrees(math.atan2(top[1], top[0]))
    return width, height, rotation


def _pdf_edge_angle_roundoff(
    character: TextCharLayout, source_quad: Tuple[Tuple[float, float], ...]
) -> float:
    """Bound the angular error in a short edge reconstructed from PDF float32 points."""
    if _positive_finite(character.source_font_size_pdf) is None:
        return 0.0
    width = math.dist(source_quad[0], source_quad[1])
    if not width:
        return 0.0
    magnitude = max(abs(value) for point in source_quad[:2] for value in point)
    quantum = math.ldexp(1.0, math.frexp(magnitude)[1] - 24)
    return 2 * math.sqrt(2) * quantum / width


def _positioned_fraction_layout(
    text_item: NormalizedText,
) -> Optional[Tuple[TextCharLayout, ...]]:
    """Return complete stacked-fraction placement truth or fail closed.

    Ordinary strings, including raw character spans which happen to retain a
    character layout, are deliberately outside this contract.  The special
    route is activated only by the merger's semantic fraction plus its exact
    individual-positioning flag.
    """

    semantic = str(getattr(text_item, "text", "") or "")
    if not (
        bool(getattr(text_item, "requires_individual_positioning", False))
        and _POSITIONED_FRACTION_RE.fullmatch(semantic)
    ):
        return None
    # An ordinary text span whose text merely looks like a fraction ("3/8" on a
    # dimension string) keeps its real source quad and aggregate advance from
    # rawdict extraction; the extractor marks every span that carries a
    # character layout as requiring individual positioning.  Such a span is an
    # ordinary string and is delivered through the regular ladder exactly as it
    # was before positioned-fraction fidelity existed.  Only the merger's
    # semantic fraction, which never carries quads, enters the special route.
    if (
        getattr(text_item, "source_quad_pdf", None) is not None
        or getattr(text_item, "target_quad_model", None) is not None
    ):
        return None
    if (
        getattr(text_item, "font_asset", None) is not None
        and getattr(text_item, "font_failure", None) is not None
    ):
        raise _RepresentationImpossible(
            "positioned fraction carries conflicting exact-font bindings"
        )
    try:
        aggregate_advance = float(
            getattr(text_item, "advance_width", 0.0) or 0.0
        )
        aggregate_height = float(
            getattr(text_item, "glyph_height", 0.0) or 0.0
        )
    except (TypeError, ValueError) as exc:
        raise _RepresentationImpossible(
            "positioned fraction aggregate placement metrics are invalid"
        ) from exc
    if (
        not math.isfinite(aggregate_advance)
        or not math.isfinite(aggregate_height)
        or aggregate_advance != 0.0
        or aggregate_height != 0.0
    ):
        raise _RepresentationImpossible(
            "positioned fraction contains invented aggregate placement metrics"
        )
    raw_layout = getattr(text_item, "source_char_layout", ())
    if not isinstance(raw_layout, tuple) or len(raw_layout) != len(semantic):
        raise _RepresentationImpossible(
            "positioned fraction layout is missing or not a complete bijection"
        )
    if len({id(character) for character in raw_layout}) != len(raw_layout):
        raise _RepresentationImpossible(
            "positioned fraction layout reuses a character occurrence"
        )
    if not all(isinstance(character, TextCharLayout) for character in raw_layout):
        raise _RepresentationImpossible(
            "positioned fraction layout contains an unexpected object"
        )
    layout = tuple(raw_layout)
    if any(not isinstance(character.text, str) for character in layout):
        raise _RepresentationImpossible(
            "positioned fraction layout contains non-text character data"
        )
    layout_text = "".join(character.text for character in layout)
    if (
        layout_text != semantic
        or layout_text.count("/") != 1
        or any(len(character.text) != 1 for character in layout)
    ):
        raise _RepresentationImpossible(
            "positioned fraction layout text is not the exact one-slash semantic"
        )

    try:
        item_rotation = float(getattr(text_item, "rotation", 0.0) or 0.0)
    except (TypeError, ValueError) as exc:
        raise _RepresentationImpossible(
            "positioned fraction rotation is not numeric"
        ) from exc
    if not math.isfinite(item_rotation):
        raise _RepresentationImpossible("positioned fraction rotation is not finite")
    slash = layout[semantic.index("/")]
    slash_roundoff = _pdf_edge_angle_roundoff(
        slash, _finite_quad(slash.source_quad_pdf, field_name="source_quad_pdf")
    )
    for character in layout:
        _finite_point(character.target_origin, field_name="target_origin")
        _finite_point(character.source_origin_pdf, field_name="source_origin_pdf")
        target_quad = _finite_quad(character.target_quad, field_name="target_quad")
        source_quad = _finite_quad(
            character.source_quad_pdf,
            field_name="source_quad_pdf",
        )
        _finite_bbox(
            character.source_bbox_pdf,
            field_name="source_bbox_pdf",
        )
        width, _, rotation = _quad_frame(target_quad)
        # Extraction measures height on the left edge. The independently
        # rounded right edge was already checked by the parallelogram guard.
        height = math.dist(target_quad[0], target_quad[3])
        advance_width = _positive_finite(character.advance_width)
        glyph_height = _positive_finite(character.glyph_height)
        if (
            advance_width is None
            or glyph_height is None
            or not math.isclose(width, advance_width, rel_tol=1e-8, abs_tol=1e-9)
            or not math.isclose(height, glyph_height, rel_tol=1e-8, abs_tol=1e-9)
        ):
            raise _RepresentationImpossible(
                "positioned fraction target quad and character size disagree"
            )
        rotation_delta = (rotation - item_rotation + 180.0) % 360.0 - 180.0
        # The slash supplies the item frame. Both it and the digit have
        # independently rounded paper coordinates; their angle errors add.
        orientation_noise = max(
            _POSITIONED_FRAME_NOISE,
            min(1e-4, slash_roundoff + _pdf_edge_angle_roundoff(character, source_quad)),
        )
        if not math.isclose(
            rotation_delta, 0.0, rel_tol=0.0,
            abs_tol=math.degrees(orientation_noise),
        ):
            raise _RepresentationImpossible(
                "positioned fraction character orientation is incompatible"
            )
    _finite_bbox(getattr(text_item, "bbox", None), field_name="item bbox")
    _finite_bbox(
        getattr(text_item, "source_bbox_pdf", None),
        field_name="item source_bbox_pdf",
    )
    _finite_point(getattr(text_item, "insertion", None), field_name="item insertion")
    return layout


def _source_affine_layout(
    text_item: NormalizedText, *, require_original_frame: bool = False,
) -> Optional[Tuple[TextCharLayout, ...]]:
    """Use source frames where one aggregate glyph run loses physical geometry.

    Raw spans can retain genuine baseline shifts, shear and unequal font-X/Y
    scale. Font em axes, not advance cells or aggregate ink boxes, define shapes.
    An observed absent font program needs the same original character proof
    for isotropic strings: MuPDF's substitute glyph IDs are not installed-font
    identity, and whole-string DXF conversion interprets literal controls.
    """
    if _positioned_empty_font_program_proven(text_item) and str(text_item.text).strip():
        # Reconstructed stacked fractions own separate authenticated character
        # frames, not one aggregate raw-span quad. Their existing path checks
        # the font advance on every character as well.
        if text_item.source_quad_pdf is None and _positioned_fraction_layout(text_item) is not None:
            return None
        require_original_frame = True
    if (text_item.source_quad_pdf is None
            or (not text_item.requires_individual_positioning and not require_original_frame)):
        return None
    layout = tuple(text_item.source_char_layout)
    is_fraction = bool(_POSITIONED_FRACTION_RE.fullmatch(str(text_item.text)))
    has_metrics = any(getattr(char, "source_font_size_pdf", None) is not None for char in layout)
    if not is_fraction and not has_metrics:
        return None  # Legacy/adapted inputs carry no original source metric claim.
    if (not layout or len(layout) != len(text_item.text)
            or len({id(char) for char in layout}) != len(layout)
            or any(not isinstance(char, TextCharLayout) for char in layout)
            or "".join(char.text for char in layout) != text_item.text):
        raise ValueError("raw source character inventory is incomplete")
    if not str(text_item.text).strip():
        return None  # The existing zero-ink ladder handles a wholly blank item.
    needs_affine = is_fraction or require_original_frame
    for char in layout:
        source, target = char.source_quad_pdf, char.target_quad
        # A zero-advance space has no baseline direction. Its exact font program
        # must independently prove empty ink before the outline writer omits it.
        zero_space = char.text.isspace() and char.advance_width == 0.0
        if zero_space:
            if (char.source_font_size_pdf is None or char.source_writing_mode != 0):
                raise ValueError("zero-advance source space has no bound font metrics")
            continue
        x_axis, y_axis = _source_character_affine_axes(char)
        def area(quad):
            bx, by = quad[1][0]-quad[0][0], quad[1][1]-quad[0][1]
            ux, uy = quad[0][0]-quad[3][0], quad[0][1]-quad[3][1]
            return abs(bx*uy-by*ux)
        model_scale = math.sqrt(area(target)/area(source))
        if not math.isclose(char.source_font_size_pdf*model_scale, text_item.font_size,
                            rel_tol=1e-5, abs_tol=1e-7):
            raise ValueError("source character size is not bound to the raw span")
        nominal = float(text_item.font_size)
        nx, ny = math.hypot(*x_axis), math.hypot(*y_axis)
        dot = x_axis[0]*y_axis[0]+x_axis[1]*y_axis[1]
        needs_affine |= (not math.isclose(nx, nominal, rel_tol=2e-5, abs_tol=1e-7)
                         or not math.isclose(ny, nominal, rel_tol=2e-5, abs_tol=1e-7)
                         or abs(dot)/(nx*ny) > 2e-5)
    needs_affine |= _raw_layout_has_multiple_baselines(layout)
    return layout if needs_affine else None


def _source_character_affine_axes(character: TextCharLayout) -> Tuple[Tuple[float, float], Tuple[float, float]]:
    """Recover exact model-space font em axes without fitting glyph ink to cells."""
    def finite_point(point):
        try:
            values = tuple(float(value) for value in point)
        except (TypeError, ValueError) as exc:
            raise ValueError("source character affine point is invalid") from exc
        if len(values) != 2 or not all(math.isfinite(value) for value in values):
            raise ValueError("source character affine point is not finite")
        return values

    source = tuple(finite_point(point) for point in character.source_quad_pdf)
    target = tuple(finite_point(point) for point in character.target_quad)
    if len(source) != 4 or len(target) != 4:
        raise ValueError("source character affine frame needs four corners")
    size = _positive_finite(character.source_font_size_pdf)
    asc = character.source_font_ascender
    desc = character.source_font_descender
    if (size is None or type(character.source_writing_mode) is not int
            or character.source_writing_mode != 0
            or type(asc) not in (int, float) or type(desc) not in (int, float)
            or not math.isfinite(asc) or not math.isfinite(desc) or asc <= desc):
        raise ValueError("original source font metrics unavailable or invalid")

    def tolerance(quad):
        magnitude = max(abs(v) for point in quad for v in point)
        return max(1e-7, 4.0 * math.ldexp(1.0, math.frexp(magnitude)[1] - 24))

    # Target coordinates retain the original float32 PDF uncertainty after
    # page rotation/translation/scale. A page Y flip can bring a large source
    # coordinate near model zero; recomputing only target ULPs loses that budget.
    sb = tuple(source[1][i]-source[0][i] for i in range(2))
    su = tuple(source[0][i]-source[3][i] for i in range(2))
    tb = tuple(target[1][i]-target[0][i] for i in range(2))
    tu = tuple(target[0][i]-target[3][i] for i in range(2))
    determinant = sb[0]*su[1]-sb[1]*su[0]
    if not math.isfinite(determinant) or determinant == 0:
        raise ValueError("source character affine axes are degenerate")
    linear_rows = tuple(((tb[i]*su[1]-tu[i]*sb[1])/determinant,
                         (tu[i]*sb[0]-tb[i]*su[0])/determinant) for i in range(2))
    propagated_tolerance = tolerance(source)*max(sum(abs(v) for v in row) for row in linear_rows)
    if not math.isfinite(propagated_tolerance):
        raise ValueError("source-to-model affine roundoff budget is invalid")
    for quad, origin, tol in (
        (source, character.source_origin_pdf, tolerance(source)),
        (target, character.target_origin, max(tolerance(target), propagated_tolerance)),
    ):
        origin = finite_point(origin)
        if any(abs(quad[0][i]+quad[2][i]-quad[1][i]-quad[3][i]) > tol for i in range(2)):
            raise ValueError("source character frame is not affine")
        if any(abs(quad[0][i] - asc/(asc-desc)*(quad[0][i]-quad[3][i]) - origin[i]) > tol
               for i in range(2)):
            raise ValueError("source font metrics do not reconstruct the character baseline")
    bx, by = source[1][0]-source[0][0], source[1][1]-source[0][1]
    ux, uy = (source[0][0]-source[3][0])/(asc-desc), (source[0][1]-source[3][1])/(asc-desc)
    advance, y_length = math.hypot(bx, by), math.hypot(ux, uy)
    if advance <= 0 or y_length <= 0:
        raise ValueError("source character affine axes are degenerate")
    determinant = abs((bx*uy-by*ux)/(advance*y_length))
    if not math.isfinite(determinant) or determinant <= 1e-12:
        raise ValueError("source character affine axes are collinear")
    # MuPDF char.size is sqrt(abs(det(text matrix))). The source declared
    # advance is independent of actual glyph ink and is never a width-fit target.
    x_length = size*size/(y_length*determinant)
    x_axis = tuple((target[1][i]-target[0][i])*x_length/advance for i in range(2))
    y_axis = tuple((target[0][i]-target[3][i])/(asc-desc) for i in range(2))
    if not all(math.isfinite(v) for v in (*x_axis, *y_axis)):
        raise ValueError("source character font em transform is not finite")
    return x_axis, y_axis


def _raw_layout_has_multiple_baselines(layout: Sequence[TextCharLayout]) -> bool:
    first = next(char for char in layout if char.advance_width > 0)
    start = first.source_origin_pdf
    quad = first.source_quad_pdf
    bx, by = quad[1][0]-quad[0][0], quad[1][1]-quad[0][1]
    length = math.hypot(bx, by)
    magnitude = max(abs(v) for char in layout for v in char.source_origin_pdf)
    tolerance = max(1e-7, 4.0 * math.ldexp(1.0, math.frexp(magnitude)[1] - 24))
    return any(abs(bx*(char.source_origin_pdf[1]-start[1]) - by*(char.source_origin_pdf[0]-start[0]))/length > tolerance
               for char in layout)


def _target_advance_width(text_item: NormalizedText) -> Tuple[Optional[float], str]:
    explicit = _positive_finite(getattr(text_item, "advance_width", None))
    if explicit is not None:
        return explicit, "target_quad_model"

    target_quad = getattr(text_item, "target_quad_model", None)
    if target_quad and len(target_quad) >= 2:
        try:
            run_width = math.hypot(
                float(target_quad[1][0]) - float(target_quad[0][0]),
                float(target_quad[1][1]) - float(target_quad[0][1]),
            )
        except (TypeError, ValueError, IndexError):
            run_width = 0.0
        recovered = _positive_finite(run_width)
        if recovered is not None:
            return recovered, "target_quad_model"

    bbox = getattr(text_item, "bbox", None)
    if not bbox or len(bbox) < 4:
        return None, "unavailable"
    try:
        x0, y0, x1, y1 = [float(value) for value in bbox[:4]]
        width = abs(x1 - x0)
        height = abs(y1 - y0)
        angle = float(getattr(text_item, "rotation", 0.0) or 0.0) % 180.0
    except (TypeError, ValueError):
        return None, "unavailable"
    if math.isclose(angle, 0.0, abs_tol=1e-6) or math.isclose(
        angle, 180.0, abs_tol=1e-6
    ):
        return (_positive_finite(width), "axis_aligned_bbox")
    if math.isclose(angle, 90.0, abs_tol=1e-6):
        return (_positive_finite(height), "axis_aligned_bbox")
    return None, "unavailable_for_diagonal_bbox"


def _handle(entity: Any) -> str:
    return str(getattr(getattr(entity, "dxf", None), "handle", "") or "")


def _is_live_handle(doc: ezdxf.document.Drawing, handle: str) -> bool:
    if not handle:
        return False
    entity = doc.entitydb.get(str(handle))
    return bool(entity is not None and getattr(entity, "is_alive", True))


def _delete_entity(layout: Any, entity: Any) -> bool:
    handle = _handle(entity)
    try:
        if getattr(entity, "is_alive", True):
            layout.delete_entity(entity)
    except Exception:
        try:
            entity.destroy()
        except Exception:
            return False
    return bool(handle)


def _delete_block(doc: ezdxf.document.Drawing, name: str) -> bool:
    try:
        doc.blocks.delete_block(name, safe=False)
        return True
    except Exception:
        return False


def _delete_owned_style(
    doc: ezdxf.document.Drawing,
    style_name: str,
    style_handle: str,
    attempt: TextDeliveryAttempt,
) -> None:
    if not style_name or not style_handle:
        return
    try:
        doc.styles.remove(style_name)
    except Exception:
        return
    if style_handle not in attempt.removed_entity_handles:
        attempt.removed_entity_handles.append(style_handle)
    for key, cached_name in list(_created_styles.items()):
        if cached_name == style_name:
            _created_styles.pop(key, None)


def _verify_owned_state(
    doc: ezdxf.document.Drawing,
    attempt: TextDeliveryAttempt,
) -> bool:
    created = {handle for handle in attempt.created_entity_handles if handle}
    removed = {handle for handle in attempt.removed_entity_handles if handle}
    retained = {
        handle
        for handle in attempt.entity_handles + attempt.support_entity_handles
        if handle
    }
    if created != removed | retained or removed & retained:
        return False
    if any(_is_live_handle(doc, handle) for handle in removed):
        return False
    if any(not _is_live_handle(doc, handle) for handle in retained):
        return False
    if any(
        not _is_live_handle(doc, handle)
        for handle in attempt.referenced_entity_handles
        if handle
    ):
        return False
    return True


_OUTLINE_ENTITY_TYPES = frozenset({"LWPOLYLINE", "POLYLINE"})


def _transformed_definition_outlines(insert: Any):
    """Transformed bbox geometry from one glyph-definition INSERT.

    Same copy + ``transform(m)`` path as ezdxf's ``virtual_block_reference_entities``
    (which ``recursive_decompose`` uses). Ordinary mixed definitions use contours only.
    A narrowly recognized SOLID-only positioned definition has no contour to inspect,
    so its persisted fill triangles become the bbox geometry instead.
    """
    from ezdxf.disassemble import recursive_decompose
    from ezdxf.explode import virtual_block_reference_entities
    from ezdxf.math import NonUniformScalingError

    layout = insert.block()
    if layout is None:
        # Let ezdxf raise its own error for the missing definition.
        for entity in virtual_block_reference_entities(insert):
            if entity.dxftype() in _OUTLINE_ENTITY_TYPES:
                yield entity
        return
    layout_entities = list(layout)
    if insert.mcount > 1 or any(
        entity.dxftype() not in ("LWPOLYLINE", "POLYLINE", "SOLID")
        for entity in layout_entities
    ):
        # Not the definition shape this builder writes: defer to ezdxf unchanged.
        for entity in recursive_decompose([insert]):
            if entity.dxftype() in _OUTLINE_ENTITY_TYPES:
                yield entity
        return
    has_contours = any(
        entity.dxftype() in _OUTLINE_ENTITY_TYPES for entity in layout_entities
    )
    if not has_contours and (
        not layout_entities
        or any(
            entity.dxftype() != "SOLID"
            or int(entity.dxf.get("invisible", 0) or 0) != 0
            for entity in layout_entities
        )
    ):
        # A positioned definition is accepted for fill-derived bounds only when
        # every persisted child contributes visible SOLID ink. Filtering a mixed
        # definition would make its bbox look complete while silently omitting a
        # hidden source-owned child.
        return
    accepted_types = _OUTLINE_ENTITY_TYPES if has_contours else {"SOLID"}
    m = insert.matrix44()
    for entity in layout_entities:
        if entity.dxftype() not in accepted_types:
            continue
        copy = entity.copy()
        if hasattr(copy, "remove_association"):
            copy.remove_association()
        try:
            copy.transform(m)
        except NonUniformScalingError:
            # ezdxf would yield the transformed LINE/ARC/ELLIPSE sub-entities here,
            # none of which pass the outline filter.
            continue
        except NotImplementedError:
            continue
        yield copy


def iter_glyph_outline_entities(block_ref: Any):
    """Yield persisted geometry used to verify a glyph block's bbox.

    Only the nested-glyph structure this builder writes (outer BLOCK of INSERTs ->
    definition BLOCKs) takes the cheap path. Mixed ordinary definitions remain exactly
    contour-based; only a definition containing SOLIDs and no contours uses its fills.
    Anything else defers to ezdxf's own decomposition unchanged.
    """
    from ezdxf.disassemble import recursive_decompose
    from ezdxf.explode import virtual_block_reference_entities
    from ezdxf.protocols import SupportsVirtualEntities

    if block_ref.dxftype() != "INSERT" or block_ref.mcount > 1:
        for entity in recursive_decompose([block_ref]):
            if entity.dxftype() in _OUTLINE_ENTITY_TYPES:
                yield entity
        return
    for child in virtual_block_reference_entities(block_ref):
        dxftype = child.dxftype()
        if dxftype in _OUTLINE_ENTITY_TYPES:
            yield child
        elif dxftype == "INSERT":
            yield from _transformed_definition_outlines(child)
        elif isinstance(child, SupportsVirtualEntities):
            for entity in recursive_decompose([child]):
                if entity.dxftype() in _OUTLINE_ENTITY_TYPES:
                    yield entity
        # SOLID and other leaves: the filter would drop them; skip without copying.


def _plain_lwpolyline_bbox(
    entities: Sequence[Any],
) -> Optional[Tuple[float, float, float, float]]:
    """Exact bbox of straight-segment, width-less, WCS-plane LWPOLYLINEs, or None.

    For that shape ezdxf's ``bbox.extents`` builds a Path per polyline and takes the
    precise bbox of its LINE_TO vertices -- i.e. the min/max of the very same vertex
    floats -- after decomposing/converting every entity through the generic primitive
    machinery. Anything outside that shape (bulges, widths, elevation, non-Z
    extrusion, fewer than two vertices, non-finite coordinates, other entity types)
    returns None so the caller falls back to ezdxf and stays bit-identical.
    """
    if not entities:
        return None
    min_x = min_y = math.inf
    max_x = max_y = -math.inf
    for entity in entities:
        if entity.dxftype() != "LWPOLYLINE":
            return None
        try:
            if entity.has_width:
                return None
            if float(entity.dxf.get("elevation", 0.0) or 0.0) != 0.0:
                return None
            ex, ey, ez = tuple(entity.dxf.get("extrusion", (0.0, 0.0, 1.0)))
            if (float(ex), float(ey), float(ez)) != (0.0, 0.0, 1.0):
                return None
            points = entity.get_points(format="xyb")
        except Exception:
            return None
        if len(points) < 2:
            # ezdxf: a single-vertex polyline is an empty path with no bbox.
            return None
        for x, y, bulge in points:
            if bulge:
                return None
            if not (math.isfinite(x) and math.isfinite(y)):
                return None
            if x < min_x:
                min_x = x
            if x > max_x:
                max_x = x
            if y < min_y:
                min_y = y
            if y > max_y:
                max_y = y
    return (float(min_x), float(min_y), float(max_x), float(max_y))


def _plain_solid_bbox(
    entities: Sequence[Any],
) -> Optional[Tuple[float, float, float, float]]:
    """Exact bbox of flat, thickness-less, WCS-plane SOLIDs, or None.

    Glyph fills are SOLIDs. For a SOLID, ezdxf's ``bbox.extents`` builds
    ``path.from_vertices(solid.wcs_vertices(), close=True)`` and takes the
    precise bbox of its LINE_TO points -- the min/max of the very same vertex
    floats, after the generic primitive machinery. This walks the same vertex
    list with the same "drop a vertex that is close to the previous one" rule,
    so the result is identical by construction, only much cheaper. Anything
    else (another entity type, a non-Z extrusion such as a mirrored glyph,
    thickness, a non-finite vertex, an empty list) returns None and the
    caller falls back to ezdxf.
    """
    if not entities:
        return None
    min_x = min_y = math.inf
    max_x = max_y = -math.inf
    for entity in entities:
        if entity.dxftype() != "SOLID":
            return None
        try:
            ex, ey, ez = tuple(entity.dxf.get("extrusion", (0.0, 0.0, 1.0)))
            if (float(ex), float(ey), float(ez)) != (0.0, 0.0, 1.0):
                return None
            if float(entity.dxf.get("thickness", 0.0) or 0.0) != 0.0:
                return None
            vertices = list(entity.wcs_vertices())
        except Exception:
            return None
        if len(vertices) < 2:
            continue  # ezdxf: an empty path, no bbox contribution
        # path.from_vertices: skip a vertex close to the path's end. Its
        # close() then adds the start again, so even a fill whose vertices all
        # coincide still contributes that one point.
        kept = [vertices[0]]
        for vertex in vertices[1:]:
            if not kept[-1].isclose(vertex):
                kept.append(vertex)
        for vertex in kept:
            x, y = vertex.x, vertex.y
            if not (math.isfinite(x) and math.isfinite(y) and math.isfinite(vertex.z)):
                return None
            if x < min_x:
                min_x = x
            if x > max_x:
                max_x = x
            if y < min_y:
                min_y = y
            if y > max_y:
                max_y = y
    if min_x > max_x or min_y > max_y:
        return None  # nothing contributed: let ezdxf say so
    return (float(min_x), float(min_y), float(max_x), float(max_y))


def _bbox_tuple(entities: Sequence[Any]) -> Optional[Tuple[float, float, float, float]]:
    plain = _plain_lwpolyline_bbox(entities)
    if plain is not None:
        return plain
    plain = _plain_solid_bbox(entities)
    if plain is not None:
        return plain
    box = ezdxf_bbox.extents(entities)
    if not box.has_data:
        return None
    return (
        float(box.extmin.x),
        float(box.extmin.y),
        float(box.extmax.x),
        float(box.extmax.y),
    )


# Sentinel: this INSERT is not the nested-glyph shape the fast bbox understands.
# Callers then use iter_glyph_outline_entities, which stays the bit-identical path.
_GLYPH_BBOX_FALLBACK = object()
_definition_local_cache: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()


def _solid_local_vertices(entity: Any) -> Optional[List[Vec3]]:
    """OCS vertices in the same order as ``Solid.vertices``, or None if not a flat WCS solid."""
    try:
        extrusion = tuple(entity.dxf.get("extrusion", (0.0, 0.0, 1.0)))
        if tuple(float(value) for value in extrusion) != (0.0, 0.0, 1.0):
            return None
        if float(entity.dxf.get("thickness", 0.0) or 0.0) != 0.0:
            return None
        if int(entity.dxf.get("invisible", 0) or 0) != 0:
            return None
        dxf = entity.dxf
        vertices = [Vec3(dxf.vtx0), Vec3(dxf.vtx1), Vec3(dxf.vtx2)]
        if dxf.vtx3 != dxf.vtx2:
            vertices.append(Vec3(dxf.vtx3))
            vertices[2], vertices[3] = vertices[3], vertices[2]
    except Exception:
        return None
    return vertices


def _plain_lwpolyline_local_points(entity: Any) -> Optional[List[Vec3]]:
    """Straight WCS LWPOLYLINE vertices, or None when ezdxf's generic bbox would differ."""
    try:
        if entity.dxftype() != "LWPOLYLINE" or entity.has_width:
            return None
        if float(entity.dxf.get("elevation", 0.0) or 0.0) != 0.0:
            return None
        extrusion = tuple(entity.dxf.get("extrusion", (0.0, 0.0, 1.0)))
        if tuple(float(value) for value in extrusion) != (0.0, 0.0, 1.0):
            return None
        points = entity.get_points(format="xyb")
    except Exception:
        return None
    if len(points) < 2:
        return None
    local: List[Vec3] = []
    for x, y, bulge in points:
        if bulge:
            return None
        if not (math.isfinite(x) and math.isfinite(y)):
            return None
        local.append(Vec3(x, y, 0.0))
    return local


def _definition_local_geometry(definition: Any) -> Any:
    """Cached local vertices for one glyph definition.

    ``"empty"`` contributes nothing. ``"fallback"`` is a shape this walker does
    not reproduce. Otherwise ``("solid"|"lw", (vertex-groups,))``.
    """
    cached = _definition_local_cache.get(definition)
    if cached is not None:
        return cached
    entities = list(definition)
    if not entities:
        result: Any = "empty"
    elif any(entity.dxftype() not in ("LWPOLYLINE", "POLYLINE", "SOLID") for entity in entities):
        result = "fallback"
    elif any(entity.dxftype() == "POLYLINE" for entity in entities):
        result = "fallback"
    elif any(entity.dxftype() in ("LWPOLYLINE", "POLYLINE") for entity in entities):
        groups = []
        for entity in entities:
            if entity.dxftype() != "LWPOLYLINE":
                continue
            points = _plain_lwpolyline_local_points(entity)
            if points is None:
                result = "fallback"
                break
            groups.append(tuple(points))
        else:
            result = ("lw", tuple(groups)) if groups else "fallback"
    else:
        groups = []
        for entity in entities:
            if entity.dxftype() != "SOLID":
                result = "fallback"
                break
            vertices = _solid_local_vertices(entity)
            if vertices is None:
                result = "fallback"
                break
            groups.append(tuple(vertices))
        else:
            result = ("solid", tuple(groups))
    _definition_local_cache[definition] = result
    return result


def _accumulate_transformed_points(points: Sequence[Vec3], matrix: Matrix44, bounds: List[float]) -> bool:
    """Grow ``bounds`` by transformed vertices. Solids drop a vertex isclose to the previous one."""
    if not points:
        return True
    transformed = [matrix.transform(point) for point in points]
    if len(transformed) >= 2 and bounds[4] == 1.0:
        kept = [transformed[0]]
        for vertex in transformed[1:]:
            if not kept[-1].isclose(vertex):
                kept.append(vertex)
        transformed = kept
    min_x, min_y, max_x, max_y, _solid_rule = bounds
    for vertex in transformed:
        x, y, z = float(vertex.x), float(vertex.y), float(vertex.z)
        if not (math.isfinite(x) and math.isfinite(y) and math.isfinite(z)):
            return False
        if x < min_x:
            min_x = x
        if x > max_x:
            max_x = x
        if y < min_y:
            min_y = y
        if y > max_y:
            max_y = y
    bounds[0] = min_x
    bounds[1] = min_y
    bounds[2] = max_x
    bounds[3] = max_y
    return True


def _fast_nested_glyph_bbox(block_ref: Any) -> Any:
    """Bbox of a nested glyph INSERT without copying its definition entities.

    Identical to ``_bbox_tuple(list(iter_glyph_outline_entities(block_ref)))``
    for the shape this builder writes: an outer INSERT of per-character INSERTs,
    each pointing at a flat WCS SOLID definition or a straight LWPOLYLINE
    definition. The placement matrix is ``child.matrix44() @ outer.matrix44()``,
    which is the matrix of the virtually exploded child. Anything else
    (mirrors, bulges, heavy POLYLINEs, multi-insert arrays) returns
    ``_GLYPH_BBOX_FALLBACK`` so the caller keeps ezdxf's copy-and-transform path.
    """
    if getattr(block_ref, "dxftype", lambda: "")() != "INSERT" or int(getattr(block_ref, "mcount", 1) or 1) > 1:
        return _GLYPH_BBOX_FALLBACK
    try:
        scale = (
            float(block_ref.dxf.xscale),
            float(block_ref.dxf.yscale),
            float(block_ref.dxf.zscale),
        )
    except Exception:
        return _GLYPH_BBOX_FALLBACK
    if any(value <= 0.0 for value in scale) or any(
        not math.isclose(value, scale[0], rel_tol=0.0, abs_tol=1e-12) for value in scale[1:]
    ):
        return _GLYPH_BBOX_FALLBACK
    layout = block_ref.block()
    if layout is None:
        return _GLYPH_BBOX_FALLBACK
    outer = block_ref.matrix44()
    # min_x, min_y, max_x, max_y, solid_isclose_rule (1) or polyline exact vertices (0)
    bounds = [math.inf, math.inf, -math.inf, -math.inf, 0.0]
    saw = False
    for child in layout:
        if child.dxftype() != "INSERT" or int(getattr(child, "mcount", 1) or 1) > 1:
            return _GLYPH_BBOX_FALLBACK
        try:
            child_scale = (
                float(child.dxf.xscale),
                float(child.dxf.yscale),
                float(child.dxf.zscale),
            )
        except Exception:
            return _GLYPH_BBOX_FALLBACK
        if any(value <= 0.0 for value in child_scale):
            return _GLYPH_BBOX_FALLBACK
        definition = child.block()
        if definition is None:
            return _GLYPH_BBOX_FALLBACK
        geometry = _definition_local_geometry(definition)
        if geometry == "empty":
            continue
        if geometry == "fallback" or not isinstance(geometry, tuple):
            return _GLYPH_BBOX_FALLBACK
        kind, groups = geometry
        matrix = child.matrix44() @ outer
        bounds[4] = 1.0 if kind == "solid" else 0.0
        for group in groups:
            if not _accumulate_transformed_points(group, matrix, bounds):
                return _GLYPH_BBOX_FALLBACK
            saw = True
    if not saw or bounds[0] > bounds[2] or bounds[1] > bounds[3]:
        return None
    return (float(bounds[0]), float(bounds[1]), float(bounds[2]), float(bounds[3]))


def glyph_outline_bbox(block_ref: Any) -> Optional[Tuple[float, float, float, float]]:
    """Bbox used to certify a glyph INSERT, without copying shared fill triangles.

    Same floats as walking ``iter_glyph_outline_entities`` into ``_bbox_tuple``.
    The fast path only covers nested glyph blocks; every other entity still goes
    through that walker.
    """
    fast = _fast_nested_glyph_bbox(block_ref)
    if fast is _GLYPH_BBOX_FALLBACK:
        return _bbox_tuple(list(iter_glyph_outline_entities(block_ref)))
    return fast


def _bbox_matches(
    expected: Optional[Tuple[float, float, float, float]],
    actual: Optional[Tuple[float, float, float, float]],
    *,
    offset: Tuple[float, float] = (0.0, 0.0),
) -> bool:
    if expected is None or actual is None:
        return False
    shifted = (
        expected[0] + offset[0],
        expected[1] + offset[1],
        expected[2] + offset[0],
        expected[3] + offset[1],
    )
    scale = max(1.0, *(abs(value) for value in shifted + actual))
    tolerance = max(1e-7, scale * 1e-8)
    return all(
        math.isclose(left, right, rel_tol=1e-8, abs_tol=tolerance)
        for left, right in zip(shifted, actual, strict=True)
    )


def _base_attributes(
    text_item: NormalizedText,
    *,
    layer_name: str,
    height: float,
    insert: Tuple[float, float],
    is_r12: bool,
    style_name: str,
    aci_color: bool = False,
) -> Dict[str, Any]:
    """``aci_color``: the drawing stores no true colour (R2000), so write ACI."""
    attribs: Dict[str, Any] = {
        "layer": layer_name,
        "rotation": float(getattr(text_item, "rotation", 0.0) or 0.0),
        "height": height,
        "insert": insert,
    }
    text_color = getattr(text_item, "color", None)
    if text_color is not None and not is_r12:
        from ezdxf.colors import rgb2int

        rgb = tuple(round(float(component) * 255) for component in text_color[:3])
        # Near-black neutral ink is written as exact black, as the vector
        # exporter does: LibreCAD draws only exact black in its foreground colour.
        fixed = bound_fill_backed_receipt(text_item)
        delivered = tuple(fixed["delivered_rgb"]) if fixed else text_ink_rgb8(*rgb)
        if aci_color:
            # A true colour is dropped when R2000 is saved, which changed the
            # saved glyph block and sent every text item to a raster patch.
            attribs["color"] = pre_r2004_aci(*delivered)
        else:
            attribs["true_color"] = rgb2int(delivered)
    attribs["style"] = style_name
    return attribs


def _aci_color(msp: Any) -> bool:
    """True when ``msp``'s drawing stores no true colour (R12 and R2000)."""

    return not dxf_stores_true_color(msp.doc.dxfversion)


def _source_rgb8(text_item: NormalizedText) -> Optional[Tuple[int, int, int]]:
    """Return the observed source color in the builder's existing sRGB8 rounding."""

    color = getattr(text_item, "color", None)
    if color is None:
        return None
    try:
        components = tuple(float(value) for value in color[:3])
    except (TypeError, ValueError) as exc:
        raise _RepresentationImpossible("source text color is malformed") from exc
    if len(components) != 3 or any(
        not math.isfinite(value) or value < 0.0 or value > 1.0
        for value in components
    ):
        raise _RepresentationImpossible("source text color is outside sRGB")
    return tuple(round(value * 255.0) for value in components)


def _exact_r12_aci(rgb: Tuple[int, int, int]) -> Optional[int]:
    """Return the lowest deterministic ACI whose palette RGB is exactly ``rgb``."""

    from ezdxf.colors import aci2rgb

    for index in range(1, 256):
        if tuple(int(component) for component in aci2rgb(index)) == rgb:
            return index
    return None


def _positioned_r12_color_contract(
    text_item: NormalizedText,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Bind positioned R12 ink to a zero-error, context-free ACI mapping."""

    observed = _source_rgb8(text_item)
    if observed is None:
        return {}, {"r12_source_color_encoding": "source_color_absent"}
    # Near-black neutral ink is bound as exact black (the importer's ink rule);
    # the ACI match stays zero-error against that delivered ink.
    rgb = delivered_rgb8(*observed)
    aci = _exact_r12_aci(rgb)
    if aci is None:
        raise _R12ColorImpossible(rgb)
    evidence = {
        "r12_source_color_encoding": "exact_srgb8_aci_match",
        "r12_source_color_rgb": list(rgb),
        "r12_source_color_aci": aci,
        "r12_source_color_max_channel_error": 0,
    }
    if rgb != observed:
        evidence["r12_ink_rule"] = INK_RULE_NEAR_BLACK
        evidence["r12_observed_source_color_rgb"] = list(observed)
    return {"color": aci}, evidence


def _fit_text_advance(
    entity: Any,
    target_width: Optional[float],
    *,
    parent_fit_alignment: bool = False,
    native_lff: Optional[_LibreCadLffResolution] = None,
) -> Optional[float]:
    if target_width is None or entity.dxftype() != "TEXT":
        return None
    if parent_fit_alignment:
        # LibreCAD FIT scales by ink width but keeps leading-space bearings.
        # LEFT scales the complete native advance and retains the source anchor.
        resolution = native_lff or _resolve_librecad_unicode_lff(fresh=True)
        if not resolution.verified or resolution.layout_metrics is None:
            raise _RepresentationImpossible("native LFF advance metrics are unavailable")
        try:
            advance, _ink = resolution.layout_metrics.run(str(entity.dxf.text))
        except ValueError as exc:
            raise _RepresentationImpossible(str(exc)) from exc
        if advance <= 0.0 or not math.isfinite(target_width) or target_width <= 0.0:
            raise _RepresentationImpossible("native LFF full advance is invalid")
        factor = 9.0 * target_width / (float(entity.dxf.height) * advance)
        # Match RS_EntityContainer::scale's guard; smaller positive factors do
        # not scale native glyphs and cannot be certified as a tiny advance.
        if not math.isfinite(factor) or min(float(entity.dxf.height) / 9.0, factor * float(entity.dxf.height) / 9.0) <= 1e-6:
            raise _RepresentationImpossible("native LFF scale is below LibreCAD tolerance")
        entity.dxf.halign = 0
        entity.dxf.valign = 0
        entity.dxf.width = factor
        try:
            return float(_librecad_native_layout(entity, resolution)["native_lff_actual_advance"])
        except ValueError as exc:
            raise _RepresentationImpossible(str(exc)) from exc
    measured = float(text_size(entity).width)
    if not math.isfinite(measured) or measured <= 0.0:
        if str(getattr(entity.dxf, "text", "") or "") and not str(
            getattr(entity.dxf, "text", "") or ""
        ).strip():
            return 0.0
        raise ValueError("DXF text width could not be measured")
    width_factor = target_width / measured
    if not math.isfinite(width_factor) or width_factor <= 0.0:
        raise ValueError("DXF text width factor is invalid")
    entity.dxf.width = width_factor
    return float(text_size(entity).width)


def _librecad_native_layout(entity: Any, resolution: _LibreCadLffResolution) -> Dict[str, Any]:
    """Replay native LEFT layout from entity fields and executable-bound LFF.

    The rotated ink envelope is conservative, not a source-font appearance or
    native paint certificate. Advance is independently measured from the full
    string, including leading/trailing U+0020, and actual serialized scales.
    """
    if not resolution.verified or resolution.layout_metrics is None:
        raise ValueError("native LFF layout metrics are unavailable")
    if (entity.dxftype() != "TEXT" or int(entity.dxf.halign) != 0
            or int(entity.dxf.valign) != 0 or int(entity.dxf.text_generation_flag) != 0
            or float(entity.dxf.oblique) != 0.0
            or tuple(entity.dxf.extrusion) != (0.0, 0.0, 1.0)):
        raise ValueError("unsupported native LFF text transform")
    content = str(entity.dxf.text)
    advance, ink = resolution.layout_metrics.run(content)
    height, width, rotation = float(entity.dxf.height), float(entity.dxf.width), float(entity.dxf.rotation)
    insert = tuple(float(value) for value in entity.dxf.insert)
    sx, sy = height * width / 9.0, height / 9.0
    if (not all(math.isfinite(value) for value in (height, width, rotation, *insert, sx, sy))
            or min(sx, sy) <= 1e-6 or advance <= 0.0):
        raise ValueError("unsupported native LFF text scale or advance")
    envelope = None
    pen_envelope = None
    lineweight = int(entity.dxf.get("lineweight", -1))
    if lineweight > 0 and lineweight not in VALID_DXF_LINEWEIGHTS:
        raise ValueError("unsupported native TEXT lineweight")
    pen_radius = max(lineweight, 0) / 200.0
    if ink is not None:
        # Native LFF arcs are inside polylines: RS_Arc::scale scales their
        # center by (sx,sy), but their radius by sx alone. Pad the affine Y
        # interval by the maximum possible radius difference, then rotate the
        # enclosing rectangle. This contains native ink without pretending
        # those arcs use ideal affine/TrueType geometry.
        radius = max((resolution.layout_metrics.arc_radii[ord(ch)] for ch in content if ch != " "), default=0.0)
        pad = radius * abs(sx - sy)
        c, s = math.cos(math.radians(rotation)), math.sin(math.radians(rotation))
        corners = [(insert[0] + x * c - y * s, insert[1] + x * s + y * c)
                   for x in (ink[0] * sx, ink[2] * sx) for y in (ink[1] * sy - pad, ink[3] * sy + pad)]
        envelope = [min(p[0] for p in corners), min(p[1] for p in corners), max(p[0] for p in corners), max(p[1] for p in corners)]
        pen_envelope = [envelope[0] - pen_radius, envelope[1] - pen_radius,
                        envelope[2] + pen_radius, envelope[3] + pen_radius]
        if not all(math.isfinite(value) for value in envelope):
            raise ValueError("nonfinite native LFF ink envelope")
    actual = advance * sx
    if not math.isfinite(actual):
        raise ValueError("nonfinite native LFF advance")
    return {
        "native_lff_font_family": Path(resolution.path).stem.lower(),
        "native_lff_stroke_geometry_safe": _native_lff_stroke_safety(resolution, content, sx, sy),
        "native_lff_layout_verified": True,
        "native_lff_layout_rule": "librecad_left_baseline_full_advance_v1",
        "native_lff_layout_sha256": resolution.sha256,
        "native_lff_raw_advance": advance,
        "native_lff_actual_advance": actual,
        "native_lff_width_factor": width,
        "native_lff_raw_ink_bounds": list(ink) if ink is not None else None,
        "native_lff_rotated_ink_envelope": envelope,
        "native_lff_ink_envelope_rule": "native_polyline_arc_x_radius_conservative",
        "native_lff_estimated_pen_envelope": pen_envelope,
        "native_lff_estimated_pen_envelope_rule": "world XY expansion by half nominal DXF millimetre weight; not a paper-scale or source-ink certificate",
        "native_lff_lineweight": lineweight,
        "native_lff_pen_width_mm": pen_radius * 2,
        "native_lff_empty_ink": ink is None,
    }


def _verify_label(
    entity: Any,
    text_item: NormalizedText,
    *,
    height: float,
    target_width: Optional[float],
    measured_width: Optional[float],
    width_source: str,
    expected_content: Optional[str] = None,
) -> Tuple[bool, bool, Dict[str, Any]]:
    entity_type = entity.dxftype()
    type_ok = entity_type in {"TEXT", "MTEXT"}
    actual_text = str(
        entity.dxf.text if entity_type == "TEXT" else entity.plain_text()
    )
    if entity_type == "TEXT":
        insert = tuple(entity.dxf.insert)[:2]
        actual_height = float(entity.dxf.height)
        actual_rotation = float(entity.dxf.rotation)
    else:
        insert = tuple(entity.dxf.insert)[:2]
        actual_height = float(entity.dxf.char_height)
        actual_rotation = float(entity.dxf.rotation)

    expected_insert = tuple(float(value) for value in text_item.insertion[:2])
    expected_rotation = float(getattr(text_item, "rotation", 0.0) or 0.0)
    expected_text = str(text_item.text if expected_content is None else expected_content)
    content_ok = actual_text == expected_text
    insert_ok = all(
        math.isclose(float(left), float(right), rel_tol=0.0, abs_tol=1e-9)
        for left, right in zip(insert, expected_insert, strict=True)
    )
    height_ok = math.isclose(actual_height, height, rel_tol=1e-9, abs_tol=1e-12)
    rotation_ok = math.isclose(
        actual_rotation, expected_rotation, rel_tol=0.0, abs_tol=1e-9
    )
    whitespace_zero_ink = bool(
        actual_text and not actual_text.strip() and measured_width == 0.0
    )
    width_ok = whitespace_zero_ink or bool(
        target_width is not None
        and measured_width is not None
        and math.isclose(
            measured_width,
            target_width,
            rel_tol=1e-6,
            abs_tol=max(1e-9, target_width * 1e-8),
        )
    )
    visual_ok = content_ok and insert_ok and height_ok and rotation_ok and width_ok
    return type_ok, visual_ok, {
        "entity_type": entity_type,
        "content_verified": content_ok,
        "source_content": str(text_item.text),
        "delivered_content": actual_text,
        "content_compatibility_normalized": actual_text != str(text_item.text),
        "anchor_verified": insert_ok,
        "height_verified": height_ok,
        "rotation_verified": rotation_ok,
        "width_verified": width_ok,
        "fit_alignment_verified": False,
        "whitespace_zero_ink_verified": whitespace_zero_ink,
        "width_source": width_source,
        "expected_insert": list(expected_insert),
        "actual_insert": list(insert),
        "expected_height": height,
        "actual_height": actual_height,
        "expected_rotation": expected_rotation,
        "actual_rotation": actual_rotation,
        "expected_advance_width": target_width,
        "actual_advance_width": measured_width,
    }


def _verify_parent_native_text_delivery(
    *,
    target_app: str,
    style_font: str,
    parent_font_format: str,
    parent_font_substituted: bool,
    entity: Any,
    style_name: str,
    style_handle: str,
    is_3d_text: bool,
    source_content_whitespace_only: bool,
    accept_librecad_font_substitution: bool,
    librecad_lff_asset_verified: bool,
    librecad_lff_coverage_verified: bool,
) -> Tuple[bool, Dict[str, Any], str]:
    """Verify native editable delivery without inventing source-font equivalence.

    DXF accepts TTF/OTF names, but LibreCAD's native text renderer consumes its
    own LFF stroke-font format.  Merely writing a TEXT entity with a TTF/OTF
    style therefore proves the DXF declaration, not the pixels LibreCAD will
    display.  This gate runs only after the item-specific entity was created so
    the failure evidence and cleanup ownership belong to that exact source span.
    """

    parent = str(target_app or "generic").strip().lower()
    candidate_format = str(parent_font_format or "unknown").strip().lower()
    evidence: Dict[str, Any] = {
        "target_app": parent,
        "item_specific_creation_attempted": True,
        "created_entity_handle": _handle(entity),
        "created_style_name": style_name,
        "created_style_handle": style_handle,
        "parent_native_font_candidate": style_font or None,
        "parent_native_font_candidate_format": candidate_format,
        "parent_native_font_substituted": bool(parent_font_substituted),
        "parent_source_font_equivalence_verified": not bool(
            parent_font_substituted
        ),
    }
    if parent != "librecad":
        source_visual_ok = bool(
            source_content_whitespace_only or not bool(parent_font_substituted)
        )
        evidence.update(
            {
                "parent_native_font_required_format": None,
                "parent_native_font_format_verified": True,
                "parent_native_font_renderability_verified": True,
                "parent_native_text_delivery_verified": True,
                "parent_native_3d_display_verified": True,
                "parent_visual_fidelity_verified": source_visual_ok,
                "fallback_authorized_for_this_item": not source_visual_ok,
            }
        )
        return True, evidence, ""

    try:
        actual_style = entity.doc.styles.get(style_name)
        actual_style_font = str(actual_style.dxf.font or "").strip()
    except Exception:
        actual_style_font = ""
    entity_style_ok = str(entity.dxf.style or "").strip() == style_name
    style_binding_ok = bool(
        entity_style_ok
        and actual_style_font.lower() == str(style_font or "").strip().lower()
    )
    builtin_unicode_lff_ok = bool(
        candidate_format == "lff"
        and str(style_font or "").strip().lower() in {"unicode", "romans"}
        and native_font_family(style_name) == str(style_font).lower()
        and style_binding_ok
        and librecad_lff_asset_verified
        and librecad_lff_coverage_verified
    )
    font_ok = builtin_unicode_lff_ok
    # A whitespace-only PDF span has no font pixels to reproduce.  A native
    # TEXT entity still preserves its exact semantic content and placement, so
    # requiring an LFF renderer for pixels that do not exist would manufacture
    # a false impossibility and can ultimately rasterize unrelated nearby ink.
    font_rendering_required = not source_content_whitespace_only
    font_requirement_ok = bool(font_ok or not font_rendering_required)
    native_3d_ok = not is_3d_text
    parent_delivery_ok = bool(font_requirement_ok and native_3d_ok)
    source_visual_ok = bool(
        native_3d_ok
        and (
            not font_rendering_required
            or (font_ok and not bool(parent_font_substituted))
        )
    )
    substitution_accepted = bool(
        accept_librecad_font_substitution
        and parent_font_substituted
        and font_ok
        and native_3d_ok
    )
    evidence.update(
        {
            "parent_native_font_required_format": "lff",
            "parent_native_font_format_verified": font_ok,
            "parent_native_font_renderability_verified": False,
            "parent_native_font_asset_coverage_verified": font_ok,
            "parent_native_font_style_binding_verified": style_binding_ok,
            "parent_native_font_builtin_lff_verified": builtin_unicode_lff_ok,
            "parent_render_verification_required": True,
            "parent_native_font_rendering_required": font_rendering_required,
            "source_content_whitespace_only": source_content_whitespace_only,
            "parent_native_3d_display_verified": native_3d_ok,
            "parent_native_text_delivery_verified": parent_delivery_ok,
            "parent_visual_fidelity_verified": source_visual_ok,
            "parent_visual_fidelity_limited_by_font_substitution": bool(
                parent_font_substituted and not source_visual_ok
            ),
            "parent_native_font_substitution_accepted": substitution_accepted,
            "fallback_authorized_for_this_item": not (
                parent_delivery_ok and (source_visual_ok or substitution_accepted)
            ),
        }
    )
    reasons: List[str] = []
    if not font_requirement_ok:
        reasons.append(
            "the exact source font program is "
            f"{candidate_format}, not a LibreCAD-renderable LFF program"
        )
    if not native_3d_ok:
        reasons.append(
            "the created TEXT thickness is not verified as visible/editable 3D text "
            "in the LibreCAD parent"
        )
    return parent_delivery_ok, evidence, "; ".join(reasons)


def _attempt_labels(
    text_item: NormalizedText,
    msp: Any,
    layer_name: str,
    *,
    requested: str,
    source_id: str,
    is_r12: bool,
    target_app: str,
    librecad_executable: Optional[str],
    dxf_version: str,
    config: ImportConfig,
    extrusion_depth: Optional[float] = None,
    semantic_representation: str = "labels",
) -> TextDeliveryAttempt:
    is_3d_text = extrusion_depth is not None
    semantic_representation = _normalized_mode(semantic_representation)
    if semantic_representation not in {"text", "labels"}:
        semantic_representation = "labels"
    attempted_representation = (
        "3d_text" if is_3d_text else semantic_representation
    )
    attempt = TextDeliveryAttempt(
        source_id=source_id,
        requested_representation=requested,
        attempted_representation=attempted_representation,
        strategy="native_dxf_text_extrusion" if is_3d_text else "native_dxf_text",
    )
    doc = msp.doc
    entity = None
    style_name = ""
    style_handle = ""
    style_created = False
    try:
        parent = str(target_app or "generic").strip().lower()
        positioned_layout = _positioned_fraction_layout(text_item)
        raw_layout = _source_affine_layout(text_item)
        if raw_layout is not None and _raw_layout_has_multiple_baselines(raw_layout):
            positioned_layout = raw_layout
        if positioned_layout is not None:
            attempt.reason = (
                "_RepresentationImpossible: native DXF text cannot preserve "
                "the exact per-character transforms of a positioned fraction"
            )
            attempt.evidence.update(
                {
                    "target_app": parent,
                    "source_item_id": source_id,
                    "positioned_character_count": len(positioned_layout),
                    "positioned_layout_bijection_verified": True,
                    "native_text_per_character_transform_available": False,
                    "item_specific_creation_attempted": False,
                    "fallback_authorized_for_this_item": False,
                }
            )
            attempt.outcome = "impossible"
            attempt.cleanup_verified = True
            return attempt
        if not is_3d_text and semantic_representation == "labels":
            # DXF has TEXT and MTEXT entities but no native Label entity.  A
            # report-only semantic tag on either text entity would be a peer
            # alias, not delivery of the distinct requested representation.
            # Record the exact item-scoped schema evaluation, create no wrong-
            # type artifact, and let the finite ladder try editable Text next.
            attempt.reason = (
                "_RepresentationImpossible: the DXF export contract exposes "
                "no native Label entity; TEXT/MTEXT aliases are not accepted"
            )
            attempt.evidence.update(
                {
                    "target_app": parent,
                    "parent_export_format": "dxf",
                    "source_item_id": source_id,
                    "item_specific_capability_evaluation": True,
                    "item_specific_creation_attempted": False,
                    "parent_native_label_entity_available": False,
                    "available_parent_text_entity_types": ["TEXT", "MTEXT"],
                    "text_alias_accepted_as_label": False,
                    "fallback_authorized_for_this_item": True,
                }
            )
            attempt.outcome = "impossible"
            attempt.cleanup_verified = True
            return attempt
        if is_3d_text:
            depth = _positive_finite(extrusion_depth)
            if depth is None:
                raise ValueError("3D text extrusion depth is missing or invalid")
        else:
            depth = None
        source_em_height = _positive_finite(getattr(text_item, "font_size", None))
        if source_em_height is None:
            raise _RepresentationImpossible(
                "source nominal text height is missing or invalid for structural delivery"
            )
        insert = tuple(float(value) for value in text_item.insertion[:2])
        delivered_text = (
            unicodedata.normalize("NFKC", str(text_item.text))
            if parent == "librecad"
            else str(text_item.text)
        )
        font_resolution = _resolve_item_font(text_item, config)
        attempt.evidence.update(font_resolution.evidence())
        height, cap_height_ratio = _delivery_cap_height(source_em_height, font_resolution)
        target_width, width_source = _target_advance_width(text_item)
        source_content_whitespace_only = not bool(
            str(getattr(text_item, "text", "") or "").strip()
        )
        # A substituted LFF can preserve editable structure, but it cannot
        # prove the source glyph appearance for visible text.  By default
        # only a zero-ink whitespace span can terminate on this native rung;
        # visible content descends to exact outlines (or the next finite
        # fallback).  "Editable text (LibreCAD font)" is the operator's
        # explicit choice to accept LibreCAD's font for visible words: the
        # substitution stays disclosed per item, never certified as the look.
        # A symbol font stays outlines: unicode.lff would draw a different character.
        editable_requested = bool(
            parent == "librecad"
            and requested in {"text", "labels"}
            and not is_3d_text
            and bool(getattr(config, "_librecad_editable_text", False))
        )
        symbol_font = None
        if editable_requested and not source_content_whitespace_only:
            symbol_font = _source_font_symbol_evidence(text_item, font_resolution)
            if symbol_font is not None:
                attempt.evidence.update(symbol_font)
        accept_librecad_font_substitution = bool(
            parent == "librecad"
            and requested in {"text", "labels"}
            and not is_3d_text
            and (
                source_content_whitespace_only
                or (editable_requested and symbol_font is None)
            )
        )
        native_lff = None
        native_weight = None
        if parent == "librecad":
            native_lff = _resolve_librecad_unicode_lff(librecad_executable, fresh=True)
            lff_evidence = native_lff.evidence(delivered_text)
            attempt.evidence.update(lff_evidence)
            if lff_evidence["librecad_lff_asset_verified"] is not True:
                raise _RepresentationImpossible(
                    str(lff_evidence["librecad_lff_resolution_reason"])
                )
            if lff_evidence["librecad_lff_coverage_verified"] is not True:
                unavailable = ", ".join(
                    [
                        *lff_evidence["librecad_lff_missing_codepoints"],
                        *lff_evidence["librecad_lff_invalid_codepoints"],
                    ]
                )
                raise _RepresentationImpossible(
                    "LibreCAD unicode.lff does not provide a drawable glyph "
                    f"body for {unavailable}"
                )
            native_lff = _select_librecad_native_lff(
                delivered_text, height, target_width, librecad_executable, unicode_font=native_lff,
            )
            lff_evidence = native_lff.evidence(delivered_text)
            attempt.evidence.update(lff_evidence)
            # Keep the broad Unicode face where native scaling is safe. A
            # proved anisotropic arc limitation may select the installation's
            # admitted linear Romans face. Both remain disclosed substitutions;
            # only the explicit Editable choice accepts their visible words.
            style_font = Path(native_lff.path).stem.lower()
            continuity = _source_continuous_underline(text_item, font_resolution)
            if continuity and native_lff.layout_metrics is not None and target_width is not None:
                metrics = native_lff.layout_metrics
                raw_advance, _ink = metrics.run(delivered_text)
                bounds = metrics.glyph_bounds(ord("_"))
                gap = (bounds[0] + metrics.letter_spacing) * target_width / raw_advance
                if gap > continuity["frame_tolerance"]:
                    attempt.evidence["source_continuous_rule"] = dict(continuity, native_join_gap=gap)
                    raise _RepresentationImpossible("native LFF spacing breaks the proven connected source underline; exact glyph outlines required")
            if accept_librecad_font_substitution:
                vertical_loss = _source_vertical_pipe_rule_loss(text_item, font_resolution, native_lff, height)
                if vertical_loss is not None:
                    attempt.evidence["source_vertical_rule"] = vertical_loss
                    raise _RepresentationImpossible("native LFF vertical range shortens the proven source pipe interval; exact glyph outlines required")
            if accept_librecad_font_substitution and not source_content_whitespace_only:
                if is_r12:
                    raise _RepresentationImpossible("R12 cannot serialize a source-bound positive native TEXT lineweight")
                native_weight = _source_native_text_lineweight(text_item, font_resolution)
                attempt.evidence.update(native_weight)
            parent_font_format = (
                Path(str(lff_evidence["librecad_lff_path"] or ""))
                .suffix.lower()
                .lstrip(".")
                or "unknown"
            )
            parent_font_substituted = True
            preferred_style_name = style_font
        else:
            if not font_resolution.exact:
                if font_resolution.item_impossibility_proven:
                    raise _RepresentationImpossible(font_resolution.reason)
                raise ValueError(font_resolution.reason)
            style_font = font_resolution.filename
            parent_font_format = (
                Path(str(style_font or "")).suffix.lower().lstrip(".") or "unknown"
            )
            source_origin = str(
                font_resolution.source_origin
                or font_resolution.resolution_source
                or ""
            ).strip().lower()
            parent_font_substituted = source_origin != "embedded_pdf_font"
            preferred_style_name = None
        height_basis = "source_font_cap_height"
        style_name, style_handle, style_created = _ensure_text_style(
            doc,
            font_resolution,
            style_font=style_font,
            preferred_style_name=preferred_style_name,
        )
        if style_created:
            attempt.created_entity_handles.append(style_handle)
            attempt.support_entity_handles.append(style_handle)
        else:
            attempt.referenced_entity_handles.append(style_handle)
        attribs = _base_attributes(
            text_item,
            layer_name=layer_name,
            height=height,
            insert=insert,
            is_r12=is_r12,
            style_name=style_name,
            aci_color=_aci_color(msp),
        )
        if native_weight is not None:
            attribs["lineweight"] = native_weight["native_text_lineweight"]
        force_text = (
            is_3d_text
            or semantic_representation == "text"
            or
            is_r12
            or str(target_app or "").lower() == "librecad"
            or str(dxf_version or "R2010") <= "R2000"
        )
        if force_text and plain_text(delivered_text) != delivered_text:
            # DXF TEXT treats a trailing caret as a control and ezdxf removes
            # it. Marker fonts use a lone caret as visible source content, so
            # certify this item as impossible in native TEXT before creating a
            # silently mutated entity; the caller can continue down its finite
            # item-scoped fallback ladder without aborting the page.
            raise _RepresentationImpossible(
                "DXF TEXT cannot carry trailing caret marker control without "
                "mutating source content"
            )
        if len(delivered_text) > _MTEXT_THRESHOLD and not force_text:
            mtext_attribs = dict(attribs)
            mtext_attribs.pop("height", None)
            mtext_attribs.pop("insert", None)
            mtext_attribs["char_height"] = height
            entity = msp.add_mtext(delivered_text, dxfattribs=mtext_attribs)
            entity.set_location(insert, attachment_point=1)
        else:
            entity = msp.add_text(delivered_text, dxfattribs=attribs)

        if is_3d_text:
            if entity.dxftype() != "TEXT":
                raise ValueError("native 3D text requires a DXF TEXT entity")
            entity.dxf.thickness = float(depth)
            entity.dxf.extrusion = (0.0, 0.0, 1.0)

        handle = _handle(entity)
        attempt.created_entity_handles.append(handle)
        target_width, width_source = _target_advance_width(text_item)
        measured_width = _fit_text_advance(
            entity,
            target_width,
            parent_fit_alignment=parent == "librecad",
            native_lff=native_lff,
        )
        type_ok, visual_ok, evidence = _verify_label(
            entity,
            text_item,
            height=height,
            target_width=target_width,
            measured_width=measured_width,
            width_source=width_source,
            expected_content=delivered_text,
        )
        attempt.type_verified = type_ok
        attempt.visual_verified = visual_ok
        attempt.evidence.update(evidence)
        if parent == "librecad":
            attempt.evidence.update(_librecad_native_layout(entity, native_lff))
            if attempt.evidence["native_lff_stroke_geometry_safe"] is not True:
                raise _RepresentationImpossible("native LFF arcs cannot preserve joined strokes under this text scale")
        attempt.evidence["semantic_representation"] = attempted_representation
        if semantic_representation == "text" and entity.dxftype() != "TEXT":
            type_ok = False
            attempt.type_verified = False
        if is_3d_text:
            actual_depth = float(entity.dxf.thickness)
            actual_extrusion = tuple(float(value) for value in entity.dxf.extrusion)
            depth_ok = math.isclose(
                actual_depth,
                float(depth),
                rel_tol=1e-9,
                abs_tol=1e-12,
            )
            extrusion_ok = all(
                math.isclose(left, right, rel_tol=0.0, abs_tol=1e-12)
                for left, right in zip(
                    actual_extrusion,
                    (0.0, 0.0, 1.0),
                    strict=True,
                )
            )
            type_ok = bool(type_ok and entity.dxftype() == "TEXT" and depth_ok)
            visual_ok = bool(visual_ok and extrusion_ok)
            attempt.evidence.update(
                {
                    "target_app": str(target_app or "generic").strip().lower(),
                    "dxf_version": str(dxf_version),
                    "item_specific_creation_attempted": True,
                    "entity_type": entity.dxftype(),
                    "extrusion_depth_mm": float(depth),
                    "actual_extrusion_depth_mm": actual_depth,
                    "extrusion_vector": list(actual_extrusion),
                    "extrusion_depth_verified": depth_ok,
                    "extrusion_vector_verified": extrusion_ok,
                    "flat_text_alias_accepted": False,
                }
            )
        parent_delivery_ok, parent_evidence, parent_reason = (
            _verify_parent_native_text_delivery(
                target_app=target_app,
                style_font=style_font,
                parent_font_format=parent_font_format,
                parent_font_substituted=parent_font_substituted,
                entity=entity,
                style_name=style_name,
                style_handle=style_handle,
                is_3d_text=is_3d_text,
                source_content_whitespace_only=source_content_whitespace_only,
                accept_librecad_font_substitution=(
                    accept_librecad_font_substitution
                ),
                librecad_lff_asset_verified=bool(
                    attempt.evidence.get("librecad_lff_asset_verified")
                ),
                librecad_lff_coverage_verified=bool(
                    attempt.evidence.get("librecad_lff_coverage_verified")
                ),
            )
        )
        attempt.evidence.update(parent_evidence)
        if accept_librecad_font_substitution:
            parent_contract_ok = bool(
                parent_delivery_ok
                and parent_evidence.get("parent_native_font_substitution_accepted")
                is True
            )
        else:
            parent_contract_ok = bool(
                parent_delivery_ok
                and parent_evidence.get("parent_visual_fidelity_verified") is True
            )
        delivery_ok = bool(
            visual_ok
            and (parent_contract_ok if parent == "librecad" else parent_delivery_ok)
        )
        attempt.delivery_verified = delivery_ok
        attempt.visual_verified = bool(
            delivery_ok
            if parent != "librecad"
            else (
                delivery_ok
                and parent_evidence.get("parent_visual_fidelity_verified") is True
            )
        )
        cap_height_invariant_ok = math.isclose(
            height,
            source_em_height * cap_height_ratio,
            rel_tol=1e-9,
            abs_tol=1e-12,
        )
        attempt.evidence.update(
            {
                "source_font_em_height": source_em_height,
                "source_cap_height_ratio": cap_height_ratio,
                "native_text_height_basis": height_basis,
                "native_text_structure_verified": delivery_ok,
                "cap_height_invariant_verified": cap_height_invariant_ok,
            }
        )
        if not parent_delivery_ok:
            raise _RepresentationImpossible(parent_reason)
        label = "native 3D text" if is_3d_text else "native DXF text"
        if not type_ok:
            # Wrong entity kind is our defect, not a property of the source
            # item. Keep it an unproven failure so it cannot hide behind a
            # certified descent: the exporter degrades the item as unverified.
            raise ValueError(f"{label} failed type verification")
        if not delivery_ok:
            # The entity was built correctly and still does not reproduce the
            # source. That is affirmative, item-specific proof that this rung
            # cannot carry this item, so the ladder descends rather than
            # killing the whole import -- one ESRIDefaultMarker glyph was
            # discarding 3,034 of 3,035 verified spans. Lower rungs render the
            # glyph as curves or raster, which reproduce it more faithfully
            # than substituted DXF text does.
            raise _RepresentationImpossible(
                f"{label} does not reproduce the source appearance of this item"
            )

        attempt.entity_handles = [handle]
        attempt.outcome = "verified"
        attempt.cleanup_verified = _verify_owned_state(doc, attempt)
        if not attempt.cleanup_verified:
            raise ValueError("native DXF text ownership verification failed")
        return attempt
    except Exception as exc:
        attempt.delivery_verified = False
        attempt.visual_verified = False
        attempt.reason = f"{type(exc).__name__}: {exc}"
        if entity is not None:
            handle = _handle(entity)
            if _delete_entity(msp, entity):
                attempt.removed_entity_handles.append(handle)
        if style_created:
            _delete_owned_style(doc, style_name, style_handle, attempt)
        attempt.entity_handles = []
        attempt.support_entity_handles = []
        attempt.outcome = (
            "impossible" if isinstance(exc, _RepresentationImpossible) else "failed"
        )
        attempt.cleanup_verified = _verify_owned_state(doc, attempt)
        return attempt


def _attempt_degraded_text(
    delivery: TextDeliveryResult,
    text_item: NormalizedText,
    msp: Any,
    layer_name: str,
    *,
    is_r12: bool,
) -> TextDeliveryResult:
    """Last visible rung: the exact source string as native TEXT, never certified.

    The exporter reaches this only after the requested rungs and the item
    raster patch both failed, so a dimension value is never silently lost. It
    promises the exact string at the item's insertion, rotation and approximate
    height -- not the source appearance -- and therefore always returns
    ``verified=False`` with the attempt outcome ``degraded``.
    """
    attempts = list(delivery.attempts)
    for prior in attempts:
        prior.superseded = True
    attempt = TextDeliveryAttempt(
        source_id=delivery.source_id,
        requested_representation=delivery.requested_representation,
        attempted_representation="text",
        strategy="degraded_visible_source_text",
    )
    attempts.append(attempt)
    doc = msp.doc
    entity = None
    style_name = ""
    style_handle = ""
    style_created = False
    try:
        if not delivery.source_id:
            raise ValueError("degraded TEXT has no stable source identity")
        content = str(getattr(text_item, "text", "") or "")
        if (
            not content
            or plain_text(content) != content
            or any(ord(character) < 32 for character in content)
        ):
            raise ValueError("DXF TEXT cannot carry this source string unchanged")
        source_em_height = _positive_finite(getattr(text_item, "font_size", None))
        if source_em_height is None:
            raise ValueError("source nominal text height is missing or invalid")
        height = source_em_height * _DEGRADED_TEXT_CAP_HEIGHT_RATIO
        insert = tuple(float(value) for value in text_item.insertion[:2])
        rotation = float(getattr(text_item, "rotation", 0.0) or 0.0)
        if len(insert) != 2 or not all(
            math.isfinite(value) for value in (*insert, rotation)
        ):
            raise ValueError("source text insertion or rotation is not finite")
        style_name, style_handle, style_created = _ensure_text_style(
            doc,
            _ExactFontResolution(
                source_name=str(getattr(text_item, "font_name", "") or "")
            ),
            style_font="unicode",
            preferred_style_name="unicode",
        )
        if style_created:
            attempt.created_entity_handles.append(style_handle)
            attempt.support_entity_handles.append(style_handle)
        else:
            attempt.referenced_entity_handles.append(style_handle)
        entity = msp.add_text(
            content,
            dxfattribs=_base_attributes(
                text_item,
                layer_name=layer_name,
                height=height,
                insert=insert,
                is_r12=is_r12,
                style_name=style_name,
                aci_color=_aci_color(msp),
            ),
        )
        handle = _handle(entity)
        attempt.created_entity_handles.append(handle)
        attempt.type_verified = entity.dxftype() == "TEXT"
        if not attempt.type_verified or str(entity.dxf.text) != content:
            raise ValueError("degraded TEXT did not keep the exact source string")
        attempt.entity_handles = [handle]
        attempt.evidence = {
            "delivered_content": content,
            "expected_insert": [float(insert[0]), float(insert[1])],
            "expected_height": height,
            "expected_rotation": rotation,
            "native_text_height_basis": "source_em_height_times_nominal_cap_ratio",
            "layer": layer_name,
            "source_appearance_verified": False,
        }
        attempt.outcome = "degraded"
        attempt.cleanup_verified = _verify_owned_state(doc, attempt)
        if not attempt.cleanup_verified:
            raise ValueError("degraded TEXT ownership verification failed")
        return TextDeliveryResult(
            source_id=delivery.source_id,
            requested_representation=delivery.requested_representation,
            final_representation="text",
            verified=False,
            entity_handles=[handle],
            support_entity_handles=list(attempt.support_entity_handles),
            referenced_entity_handles=list(attempt.referenced_entity_handles),
            attempts=attempts,
            failure_reason=delivery.failure_reason,
        )
    except Exception as exc:
        attempt.reason = f"{type(exc).__name__}: {exc}"
        if entity is not None:
            handle = _handle(entity)
            if _delete_entity(msp, entity):
                attempt.removed_entity_handles.append(handle)
        if style_created:
            _delete_owned_style(doc, style_name, style_handle, attempt)
        attempt.entity_handles = []
        attempt.support_entity_handles = []
        attempt.referenced_entity_handles = []
        attempt.outcome = "failed"
        attempt.cleanup_verified = _verify_owned_state(doc, attempt)
        return TextDeliveryResult(
            source_id=delivery.source_id,
            requested_representation=delivery.requested_representation,
            final_representation=None,
            verified=False,
            attempts=attempts,
            failure_reason=delivery.failure_reason or attempt.reason,
        )


def _write_search_text_companion(
    text_item: NormalizedText,
    msp: Any,
    layer_name: str,
    *,
    is_r12: bool,
    cap_height_ratio: Optional[float] = None,
    librecad_executable: Optional[str] = None,
) -> Dict[str, Any]:
    """Hidden, non-certifying companion: the exact source string as native TEXT.

    The exporter calls this AFTER an item's delivery is settled, for an item
    whose string is not in the file (glyph outlines, raw geometry, raster patch,
    reported drop), and puts it on a frozen layer. It certifies nothing visual
    -- the outlines stay the visual truth -- and is no rung of the ladder. The
    string is the exact source text, never NFKC-normalised. It never raises:
    ``not_representable`` is a string native TEXT cannot carry literally, and
    ``failed`` costs this one companion only.
    """
    content = str(getattr(text_item, "text", "") or "")
    record: Dict[str, Any] = {
        "status": "failed",
        "handle": None,
        "layer": layer_name,
        "content": content,
    }
    entity = None
    try:
        pre_r2007 = str(msp.doc.dxfversion) < "AC1021"
        if (
            plain_text(content) != content
            or has_dxf_unicode(content)
            # LibreCAD's DXF filter rewrites these two inside TEXT (line break, space).
            or "\\P" in content
            or "\\~" in content
            # Controls and lone surrogates: ezdxf writes \xNN / \U+dXXX text instead.
            or any(unicodedata.category(character) in ("Cc", "Cs") for character in content)
            # ezdxf writes \U+XXXXXXXX there, which no reader decodes back.
            or (pre_r2007 and any(ord(character) > 0xFFFF for character in content))
        ):
            record["status"] = "not_representable"
            record["reason"] = "DXF TEXT cannot carry this source string unchanged"
            return record
        source_em_height = _positive_finite(getattr(text_item, "font_size", None))
        if source_em_height is None:
            raise ValueError("source nominal text height is missing or invalid")
        height = source_em_height * (
            _positive_finite(cap_height_ratio) or _DEGRADED_TEXT_CAP_HEIGHT_RATIO
        )
        insert = tuple(float(value) for value in text_item.insertion[:2])
        rotation = float(getattr(text_item, "rotation", 0.0) or 0.0)
        if len(insert) != 2 or not all(
            math.isfinite(value) for value in (*insert, rotation, height)
        ):
            raise ValueError("source text insertion, rotation or height is not finite")
        style_name, _style_handle, _style_created = _ensure_text_style(
            msp.doc,
            _ExactFontResolution(
                source_name=str(getattr(text_item, "font_name", "") or "")
            ),
            style_font="unicode",
            preferred_style_name="unicode",
        )
        entity = msp.add_text(
            content,
            dxfattribs=_base_attributes(
                text_item,
                layer_name=layer_name,
                height=height,
                insert=insert,
                is_r12=is_r12,
                style_name=style_name,
                aci_color=_aci_color(msp),
            ),
        )
        target_width, _width_source = _target_advance_width(text_item)
        record.update(expected_insert=list(insert), expected_height=height,
                      expected_rotation=rotation, expected_advance_width=target_width)
        native_lff = _resolve_librecad_unicode_lff(librecad_executable, fresh=True)
        try:
            _fit_text_advance(entity, target_width, parent_fit_alignment=True, native_lff=native_lff)
            try:
                record.update(_librecad_native_layout(entity, native_lff))
            except ValueError as exc:
                raise _RepresentationImpossible(str(exc)) from exc
        except _RepresentationImpossible as exc:
            # Search text certifies no visible representation. Keep the exact
            # string and source anchor as an unmeasured LEFT carrier when its
            # font metrics/advance cannot be proved; never emit hazardous FIT.
            entity.dxf.halign = entity.dxf.valign = 0
            entity.dxf.width = 1.0
            record.update(native_lff_layout_verified=False, native_layout_reason=str(exc))
        if entity.dxftype() != "TEXT" or str(entity.dxf.text) != content:
            raise ValueError("companion TEXT did not keep the exact source string")
        record["handle"] = _handle(entity)
        record["status"] = "written"
        return record
    except Exception as exc:
        if entity is not None:
            _delete_entity(msp, entity)
        record["handle"] = None
        record["status"] = "failed"
        record["reason"] = f"{type(exc).__name__}: {exc}"
        return record


def _outline_attributes(attribs: Dict[str, Any]) -> Dict[str, Any]:
    return {
        key: value
        for key, value in attribs.items()
        if key in {"layer", "color", "true_color", "lineweight", "linetype"}
    }


def _to_outline_entities(
    paths: Sequence[Any],
    *,
    is_r12: bool,
    attribs: Dict[str, Any],
) -> List[Any]:
    if is_r12:
        return list(ezdxf_path.to_polylines2d(paths, dxfattribs=attribs))
    return list(ezdxf_path.to_lwpolylines(paths, dxfattribs=attribs))


def _to_solid_fill_entities(
    paths: Sequence[Any],
    *,
    is_r12: bool,
    attribs: Dict[str, Any],
) -> List[Any]:
    """Return parent-visible solid fills while preserving outline ownership.

    Use contour-aware triangulation for every DXF version. LibreCAD can
    misrender nested HATCH boundaries inside blocks, while SOLID triangles are
    stable in the parent and are also available in R12.
    """

    from ezdxf.entities import factory

    fills: List[Any] = []
    for triangle in ezdxf_path.triangulate(
        paths,
        max_sagitta=0.01,
        # The sagitta bound is the visual-accuracy oracle. Requiring sixteen
        # segments for every BÃƒÆ’Ã‚Â©zier inflated real drawings by hundreds of MB
        # without improving that bound; two prevents pathological under-sampling
        # while adaptive flattening adds segments wherever curvature requires.
        min_segments=2,
    ):
        points = [(float(point.x), float(point.y)) for point in triangle]
        if len(points) != 3:
            continue
        p0, p1, p2 = points
        area2 = abs(
            (p1[0] - p0[0]) * (p2[1] - p0[1])
            - (p1[1] - p0[1]) * (p2[0] - p0[0])
        )
        # ezdxf's contour triangulator can emit duplicate-point slivers for
        # otherwise valid glyphs. They carry no visible area, so retaining one
        # would make the serialized fill unverifiable without improving the
        # parent render. Keep the valid triangles and discard only the artifact.
        if not math.isfinite(area2) or area2 <= 1e-14:
            continue
        fills.append(
            factory.new(
                "SOLID",
                dxfattribs={
                    **attribs,
                    "vtx0": p0,
                    "vtx1": p1,
                    "vtx2": p2,
                    "vtx3": p2,
                },
            )
        )
    return fills


def _solid_fill_verified(fills: Sequence[Any], *, is_r12: bool) -> bool:
    if not fills:
        return False
    expected_type = "SOLID"
    if any(entity.dxftype() != expected_type for entity in fills):
        return False
    for entity in fills:
        if (
            not getattr(entity, "is_alive", True)
            or int(entity.dxf.get("invisible", 0) or 0) != 0
        ):
            return False
        p0 = (float(entity.dxf.vtx0.x), float(entity.dxf.vtx0.y))
        p1 = (float(entity.dxf.vtx1.x), float(entity.dxf.vtx1.y))
        p2 = (float(entity.dxf.vtx2.x), float(entity.dxf.vtx2.y))
        area2 = abs(
            (p1[0] - p0[0]) * (p2[1] - p0[1])
            - (p1[1] - p0[1]) * (p2[0] - p0[0])
        )
        if not math.isfinite(area2) or area2 <= 1e-14:
            return False
    return True


def _path_geometry_fingerprint(
    paths: Sequence[Any],
    *,
    is_r12: bool,
    attribs: Dict[str, Any],
) -> str:
    """Return a translation-independent key for one persisted glyph definition."""

    path_records = []
    for glyph_path in paths:
        vertices = tuple(
            (
                round(float(vertex.x), 12),
                round(float(vertex.y), 12),
                round(float(vertex.z), 12),
            )
            for vertex in glyph_path.control_vertices()
        )
        path_records.append((tuple(glyph_path.command_codes()), vertices))
    attribute_record = tuple(
        (str(key), repr(value)) for key, value in sorted(attribs.items())
    )
    payload = repr((bool(is_r12), attribute_record, tuple(path_records))).encode(
        "utf-8"
    )
    return hashlib.sha256(payload).hexdigest()


def _entity_visual_attribute_record(entity: Any) -> Tuple[Any, ...]:
    """Normalize common DXF attributes that can hide or restyle geometry."""

    def value(name: str, default: Any) -> Any:
        try:
            return entity.dxf.get(name, default)
        except Exception:
            return default

    return (
        int(value("paperspace", 0) or 0),
        str(value("layer", "0") or "0"),
        str(value("linetype", "BYLAYER") or "BYLAYER"),
        int(value("color", 256)),
        (
            int(entity.dxf.true_color)
            if entity.dxf.hasattr("true_color")
            else None
        ),
        (
            str(entity.dxf.color_name)
            if entity.dxf.hasattr("color_name")
            else None
        ),
        (
            int(entity.dxf.transparency)
            if entity.dxf.hasattr("transparency")
            else None
        ),
        int(value("invisible", 0) or 0),
        int(value("lineweight", -1)),
        round(float(value("ltscale", 1.0) or 1.0), 12),
        str(value("material_handle", "") or ""),
        str(value("plotstyle_handle", "") or ""),
        int(value("plotstyle_enum", 0) or 0),
        str(value("visualstyle_handle", "") or ""),
        int(value("shadow_mode", 0) or 0),
    )


def _canonical_dxf_fingerprint_value(value: Any) -> Any:
    """Normalize one persisted DXF namespace value for a stable hash."""

    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        if math.isnan(value):
            return ("float", "nan")
        if math.isinf(value):
            return ("float", "+inf" if value > 0.0 else "-inf")
        return round(value, 12)
    if isinstance(value, bytes):
        return ("bytes", value.hex())
    if isinstance(value, dict):
        return tuple(
            (
                str(key),
                _canonical_dxf_fingerprint_value(item),
            )
            for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))
        )
    if isinstance(value, (tuple, list)):
        return tuple(_canonical_dxf_fingerprint_value(item) for item in value)
    try:
        return tuple(_canonical_dxf_fingerprint_value(item) for item in value)
    except (TypeError, ValueError):
        return repr(value)


def _existing_dxf_attribute_record(entity: Any) -> Tuple[Any, ...]:
    """Bind every present DXF attribute except unstable identity/ownership tags."""

    try:
        attributes = dict(entity.dxfattribs())
    except Exception:
        return ()
    entity_type = str(entity.dxftype())
    if entity_type in {"LWPOLYLINE", "POLYLINE"}:
        # ezdxf's writer materializes the absent, default-equivalent group 70.
        attributes.setdefault("flags", 0)
    if entity_type == "POLYLINE":
        # The R12 reader likewise materializes the absent zero elevation.
        attributes.setdefault("elevation", (0.0, 0.0, 0.0))
    if entity_type == "INSERT":
        # The writer omits explicitly stored INSERT defaults. Canonicalize only
        # those exact defaults so non-default transforms and arrays stay bound.
        for name, default in (
            ("xscale", 1.0),
            ("yscale", 1.0),
            ("zscale", 1.0),
            ("rotation", 0.0),
            ("row_spacing", 0.0),
            ("column_spacing", 0.0),
        ):
            try:
                current = float(attributes.get(name, default))
            except (TypeError, ValueError):
                continue
            if current == default:
                attributes[name] = default
        for name in ("row_count", "column_count"):
            try:
                current = int(attributes.get(name, 1))
            except (TypeError, ValueError):
                continue
            if current == 1:
                attributes[name] = 1
    return tuple(
        (str(name), _canonical_dxf_fingerprint_value(value))
        for name, value in sorted(attributes.items(), key=lambda pair: str(pair[0]))
        if str(name) not in {"handle", "owner"}
    )


def _glyph_instance_transform_fingerprint(entities: Sequence[Any]) -> str:
    """Bind every delivery-relevant INSERT attribute to durable evidence."""

    records = []
    for entity in entities:
        if entity.dxftype() != "INSERT":
            return ""
        insert = tuple(
            round(float(value), 12) for value in tuple(entity.dxf.insert)[:3]
        )
        records.append(
            (
                str(entity.dxf.name),
                insert,
                round(float(entity.dxf.xscale or 1.0), 12),
                round(float(entity.dxf.yscale or 1.0), 12),
                round(float(entity.dxf.zscale or 1.0), 12),
                round(float(entity.dxf.rotation or 0.0), 12),
                tuple(
                    round(float(value), 12)
                    for value in tuple(
                        entity.dxf.get("extrusion", (0.0, 0.0, 1.0))
                    )
                ),
                int(entity.dxf.get("row_count", 1)),
                int(entity.dxf.get("column_count", 1)),
                round(float(entity.dxf.get("row_spacing", 0.0) or 0.0), 12),
                round(float(entity.dxf.get("column_spacing", 0.0) or 0.0), 12),
                _entity_visual_attribute_record(entity),
                _existing_dxf_attribute_record(entity),
                str(entity.dxf.get("layer", "0") or "0"),
                int(entity.dxf.get("color", 256)),
                (
                    int(entity.dxf.true_color)
                    if entity.dxf.hasattr("true_color")
                    else None
                ),
                (
                    int(entity.dxf.transparency)
                    if entity.dxf.hasattr("transparency")
                    else None
                ),
                str(entity.dxf.get("linetype", "BYLAYER") or "BYLAYER"),
                int(entity.dxf.get("lineweight", -1)),
                tuple(
                    (
                        str(attrib.dxf.get("tag", "") or ""),
                        str(attrib.dxf.get("text", "") or ""),
                        tuple(
                            round(float(value), 12)
                            for value in tuple(attrib.dxf.insert)
                        ),
                        round(float(attrib.dxf.get("height", 0.0) or 0.0), 12),
                        round(float(attrib.dxf.get("rotation", 0.0) or 0.0), 12),
                        str(attrib.dxf.get("style", "Standard") or "Standard"),
                        str(attrib.dxf.get("layer", "0") or "0"),
                        int(attrib.dxf.get("color", 256)),
                        (
                            int(attrib.dxf.true_color)
                            if attrib.dxf.hasattr("true_color")
                            else None
                        ),
                        _existing_dxf_attribute_record(attrib),
                    )
                    for attrib in getattr(entity, "attribs", ())
                ),
            )
        )
    return hashlib.sha256(repr(tuple(records)).encode("utf-8")).hexdigest()


def _rounded_vector(value: Any) -> Tuple[float, ...]:
    return tuple(round(float(component), 12) for component in tuple(value))


def _glyph_block_header_record(block: Any) -> Tuple[Any, ...]:
    """Normalize rendering/reference-relevant BLOCK/BLOCK_RECORD header state."""

    header = block.block
    record = block.block_record

    def header_value(name: str, default: Any) -> Any:
        try:
            return header.dxf.get(name, default)
        except Exception:
            return default

    def record_value(name: str, default: Any) -> Any:
        try:
            return record.dxf.get(name, default)
        except Exception:
            return default

    layout = str(record_value("layout", "") or "")
    normalized_layout = "" if layout in {"", "0"} else layout
    return (
        str(block.name),
        str(header_value("name", "") or ""),
        _rounded_vector(header.dxf.base_point),
        int(header_value("flags", 0) or 0),
        str(header_value("xref_path", "") or ""),
        str(header_value("description", "") or ""),
        str(header_value("layer", "0") or "0"),
        int(header_value("paperspace", 0) or 0),
        str(record_value("name", "") or ""),
        int(record_value("units", 0) or 0),
        int(record_value("explode", 1)),
        int(record_value("scale", 0) or 0),
        normalized_layout,
    )


def _glyph_outer_block_structure_fingerprint(block: Any) -> str:
    """Hash the outer BLOCK header and its ordered nested INSERT structures."""

    children = list(block)
    payload = (
        _glyph_block_header_record(block),
        tuple(entity.dxftype() for entity in children),
        _glyph_instance_transform_fingerprint(children),
    )
    return hashlib.sha256(repr(payload).encode("utf-8")).hexdigest()


def _glyph_definition_geometry_fingerprint(block: Any) -> str:
    """Hash ordered persisted geometry and visual attributes without handles."""

    header_record = _glyph_block_header_record(block)
    records = []
    for entity in block:
        entity_type = entity.dxftype()
        visual_attributes = (
            _entity_visual_attribute_record(entity),
            _existing_dxf_attribute_record(entity),
            str(entity.dxf.get("layer", "0") or "0"),
            int(entity.dxf.get("color", 256)),
            (
                int(entity.dxf.true_color)
                if entity.dxf.hasattr("true_color")
                else None
            ),
            str(entity.dxf.get("linetype", "BYLAYER") or "BYLAYER"),
            int(entity.dxf.get("lineweight", -1)),
            round(float(entity.dxf.get("thickness", 0.0) or 0.0), 12),
            _rounded_vector(
                entity.dxf.get("extrusion", (0.0, 0.0, 1.0))
            ),
        )
        if entity_type == "LWPOLYLINE":
            geometry = (
                int(entity.dxf.get("flags", 0) or 0),
                round(float(entity.dxf.get("elevation", 0.0) or 0.0), 12),
                _rounded_vector(
                    entity.dxf.get("extrusion", (0.0, 0.0, 1.0))
                ),
                tuple(
                    tuple(round(float(value), 12) for value in point)
                    for point in entity.get_points(format="xyseb")
                ),
            )
        elif entity_type == "POLYLINE":
            geometry = (
                int(entity.dxf.get("flags", 0) or 0),
                _rounded_vector(
                    entity.dxf.get("elevation", (0.0, 0.0, 0.0))
                ),
                _rounded_vector(
                    entity.dxf.get("extrusion", (0.0, 0.0, 1.0))
                ),
                tuple(
                    (
                        _rounded_vector(vertex.dxf.location),
                        round(float(vertex.dxf.get("start_width", 0.0) or 0.0), 12),
                        round(float(vertex.dxf.get("end_width", 0.0) or 0.0), 12),
                        round(float(vertex.dxf.get("bulge", 0.0) or 0.0), 12),
                        _existing_dxf_attribute_record(vertex),
                    )
                    for vertex in entity.vertices
                ),
            )
        elif entity_type == "SOLID":
            geometry = tuple(
                _rounded_vector(entity.dxf.get(name, (0.0, 0.0, 0.0)))
                for name in ("vtx0", "vtx1", "vtx2", "vtx3")
            )
        else:
            geometry = ("unsupported",)
        records.append((entity_type, visual_attributes, geometry))
    return hashlib.sha256(
        repr((header_record, tuple(records))).encode("utf-8")
    ).hexdigest()


def _positioned_geometry_fingerprint(
    entities: Sequence[Any],
    *,
    character_solid_counts: Sequence[int],
    character_text: Sequence[str],
    source_glyph_ids: Sequence[Optional[int]],
) -> str:
    """Hash ordered per-character SOLID identity, placement, and styling."""

    schema = "ordered-positioned-character-solids-v1"
    try:
        counts = tuple(int(value) for value in character_solid_counts)
        texts = tuple(str(value) for value in character_text)
        glyph_ids = tuple(None if value is None else int(value) for value in source_glyph_ids)
    except (TypeError, ValueError):
        return ""
    if (
        not counts
        or len(counts) != len(texts)
        or len(counts) != len(glyph_ids)
        or any(count < 0 or (count == 0 and not text.isspace())
               for count, text in zip(counts, texts, strict=True))
        or any(gid is None and (count != 0 or not text.isspace())
               for gid, count, text in zip(glyph_ids, counts, texts, strict=True))
        or sum(counts) != len(entities)
    ):
        return ""

    character_records = []
    offset = 0
    for index, (text, glyph_id, count) in enumerate(
        zip(texts, glyph_ids, counts, strict=True)
    ):
        solid_records = []
        for entity in entities[offset : offset + count]:
            entity_type = str(entity.dxftype())
            geometry = (
                tuple(
                    _rounded_vector(
                        entity.dxf.get(name, (0.0, 0.0, 0.0))
                    )
                    for name in ("vtx0", "vtx1", "vtx2", "vtx3")
                )
                if entity_type == "SOLID"
                else ("unsupported",)
            )
            solid_records.append(
                (
                    entity_type,
                    str(entity.dxf.get("handle", "") or ""),
                    _entity_visual_attribute_record(entity),
                    round(float(entity.dxf.get("thickness", 0.0) or 0.0), 12),
                    _rounded_vector(
                        entity.dxf.get("extrusion", (0.0, 0.0, 1.0))
                    ),
                    geometry,
                )
            )
        character_records.append((index, text, glyph_id, tuple(solid_records)))
        offset += count
    return hashlib.sha256(
        repr((schema, tuple(character_records))).encode("utf-8")
    ).hexdigest()


def _nested_outline_tolerance(
    entities: Sequence[Any],
    expected_bbox: Optional[Sequence[float]],
) -> Tuple[float, float]:
    """Project local definition sagitta onto world X/Y plus roundoff."""

    tolerance_x = 0.0
    tolerance_y = 0.0
    for entity in entities:
        if entity.dxftype() != "INSERT":
            continue
        xscale = abs(float(entity.dxf.xscale or 1.0))
        yscale = abs(float(entity.dxf.yscale or 1.0))
        angle = math.radians(float(entity.dxf.rotation or 0.0))
        cosine = abs(math.cos(angle))
        sine = abs(math.sin(angle))
        tolerance_x = max(
            tolerance_x,
            0.01 * (cosine * xscale + sine * yscale),
        )
        tolerance_y = max(
            tolerance_y,
            0.01 * (sine * xscale + cosine * yscale),
        )
    bbox_values = tuple(float(value) for value in expected_bbox or ())
    magnitude_x = max(
        (abs(bbox_values[index]) for index in (0, 2) if index < len(bbox_values)),
        default=1.0,
    )
    magnitude_y = max(
        (abs(bbox_values[index]) for index in (1, 3) if index < len(bbox_values)),
        default=1.0,
    )
    return (
        tolerance_x + max(1.0, magnitude_x) * 1e-12,
        tolerance_y + max(1.0, magnitude_y) * 1e-12,
    )


def _path_bbox_tuple(
    paths: Sequence[Any],
) -> Optional[Tuple[float, float, float, float]]:
    box = ezdxf_path.bbox(paths, fast=False)
    if not box.has_data:
        return None
    return (
        float(box.extmin.x),
        float(box.extmin.y),
        float(box.extmax.x),
        float(box.extmax.y),
    )


def _exact_font_cache_identity(
    entity: Any,
    resolution: _ExactFontResolution,
) -> Tuple[str, ...]:
    """Identify the exact font program, never only its reported family name."""

    try:
        style = entity.doc.styles.get(str(entity.dxf.style or ""))
        style_font = str(style.dxf.get("font", "") or "")
        style_bigfont = str(style.dxf.get("bigfont", "") or "")
    except Exception:
        style_font = ""
        style_bigfont = ""
    return (
        str(resolution.asset_sha256 or resolution.source_sha256 or "").lower(),
        str(resolution.asset_id or ""),
        str(resolution.filename or "").replace("\\", "/").lower(),
        style_font.replace("\\", "/").lower(),
        style_bigfont.replace("\\", "/").lower(),
        str(resolution.family or "").lower(),
        str(resolution.style or "").lower(),
        str(resolution.resolution_source or "").lower(),
    )


def _source_outline_bbox_key(
    entity: Any,
    font_identity: Tuple[str, ...],
) -> Tuple[Any, ...]:
    """Capture every source TEXT field that can change text2path geometry."""

    return (
        font_identity,
        str(entity.plain_text()),
        str(entity.font_name()),
        float(entity.dxf.height or 0.0),
        float(entity.dxf.get("width", 1.0) or 1.0),
        float(entity.dxf.get("rotation", 0.0) or 0.0),
        float(entity.dxf.get("oblique", 0.0) or 0.0),
        int(entity.dxf.get("halign", 0) or 0),
        int(entity.dxf.get("valign", 0) or 0),
        int(entity.dxf.get("text_generation_flag", 0) or 0),
        tuple(float(value) for value in tuple(entity.dxf.insert)),
        tuple(
            float(value)
            for value in tuple(
                entity.dxf.get("align_point", (0.0, 0.0, 0.0))
            )
        ),
        tuple(
            float(value)
            for value in tuple(entity.dxf.get("extrusion", (0.0, 0.0, 1.0)))
        ),
    )


def _source_outline_bbox(
    entity: Any,
    font_identity: Tuple[str, ...],
) -> Optional[Tuple[float, float, float, float]]:
    cache_key = _source_outline_bbox_key(entity, font_identity)
    if cache_key not in _source_outline_bbox_cache:
        paths = text2path.make_paths_from_entity(entity)
        _source_outline_bbox_cache[cache_key] = _path_bbox_tuple(paths)
    return _source_outline_bbox_cache[cache_key]


def _positioned_font_identity(
    resolution: _ExactFontResolution,
) -> Tuple[str, ...]:
    asset_sha256 = str(resolution.asset_sha256 or "").strip().lower()
    if asset_sha256:
        return ("asset_sha256", asset_sha256)
    source_sha256 = str(resolution.source_sha256 or "").strip().lower()
    if source_sha256:
        return ("source_sha256", source_sha256)
    asset_id = str(resolution.asset_id or "").strip()
    if asset_id:
        return ("asset_id", asset_id)
    if resolution.source_xref is not None:
        return (
            "source_reference",
            str(resolution.source_origin or "").strip().lower(),
            str(resolution.source_page_number or ""),
            str(int(resolution.source_xref)),
        )
    return (
        "local_resolution",
        str(resolution.filename or "").replace("\\", "/").lower(),
        str(resolution.family or "").lower(),
        str(resolution.style or "").lower(),
        str(resolution.resolution_source or "").lower(),
    )


def _installed_font_advance_proof(
    character: TextCharLayout,
    font_program: Any,
    glyph_name: str,
) -> Dict[str, Any]:
    """Does the PDF's own advance for this character fit the installed glyph?

    A font the PDF does not embed has no glyph ids of its own: the id MuPDF
    reports belongs to its built-in stand-in face, so it can never name a glyph
    of the installed program. What the PDF does declare for such a font is the
    advance of every character (/Widths, in 1/1000 em), and MuPDF lays the
    character out with exactly that advance. The installed face is the named
    source font for this character when the two advances agree within one
    glyph-space unit - the bound the glyph-code recovery already uses for a
    declared width - plus the float32 budget of the measured character frame.
    """
    proof: Dict[str, Any] = {
        "character": character.text,
        "verified": False,
        "proof_scope": "source_spacing_only",
        "exact_contours_verified": False,
        "tolerance_basis": "one_glyph_space_unit_plus_float32_frame_budget",
    }
    try:
        x_axis, _ = _source_character_affine_axes(character)
        source = tuple(
            (float(point[0]), float(point[1])) for point in character.source_quad_pdf
        )
        target = tuple(
            (float(point[0]), float(point[1])) for point in character.target_quad
        )
        em_length = math.hypot(*x_axis)
        target_advance = math.hypot(
            target[1][0] - target[0][0], target[1][1] - target[0][1]
        )
        source_advance = math.hypot(
            source[1][0] - source[0][0], source[1][1] - source[0][1]
        )
        source_height = math.hypot(
            source[0][0] - source[3][0], source[0][1] - source[3][1]
        )
        units = float(font_program["head"].unitsPerEm)
        installed_units = float(font_program["hmtx"][glyph_name][0])
    except Exception as exc:
        proof["reason"] = f"no measurable source advance: {type(exc).__name__}: {exc}"
        return proof
    if not (
        all(
            math.isfinite(value) and value > 0.0
            for value in (em_length, target_advance, source_advance, source_height, units)
        )
        and math.isfinite(installed_units)
    ):
        proof["reason"] = "source advance or installed font metrics are degenerate"
        return proof
    observed = target_advance / em_length * 1000.0
    installed = installed_units * 1000.0 / units
    magnitude = max(abs(value) for point in source for value in point)
    coordinate_budget = max(
        1e-7, 4.0 * math.ldexp(1.0, math.frexp(magnitude)[1] - 24)
    )
    # Both ends of the advance and both ends of the em height carry the budget.
    frame_budget = observed * 2.0 * coordinate_budget * (
        1.0 / source_advance + 1.0 / source_height
    )
    tolerance = _INSTALLED_ADVANCE_TOLERANCE_PER_MILLE + frame_budget
    proof.update(
        {
            "observed_advance_per_mille": observed,
            "installed_advance_per_mille": installed,
            "tolerance_per_mille": tolerance,
            "verified": bool(
                math.isfinite(tolerance) and abs(observed - installed) <= tolerance
            ),
        }
    )
    if not proof["verified"]:
        proof["reason"] = "source advance does not match the installed glyph"
    return proof


def _positioned_source_glyph_names(
    layout: Sequence[TextCharLayout],
    resolution: _ExactFontResolution,
    *,
    empty_glyph_names: Optional[set] = None,
    advance_proofs: Optional[List[Dict[str, Any]]] = None,
) -> List[str]:
    """Bind every observed PDF glyph id to the exact outline font program."""

    from fontTools.ttLib import TTFont

    filename = str(resolution.filename or "")
    if not filename:
        raise ValueError(
            "positioned fraction exact font program has no readable asset"
        )
    try:
        if resolution.resolution_source == "installed_exact_font":
            font_bytes = Path(filename).read_bytes()
            if hashlib.sha256(font_bytes).hexdigest() != resolution.asset_sha256:
                raise ValueError("installed font changed after its exact-match proof")
            font_program = TTFont(BytesIO(font_bytes), lazy=True, recalcTimestamp=False)
        else:
            font_program = TTFont(filename, lazy=True, recalcTimestamp=False)
    except Exception as exc:
        raise ValueError(
            "positioned fraction exact font program cannot be inspected"
        ) from exc
    try:
        cmap = font_program.getBestCmap() or {}
        glyph_names: List[str] = []
        for character_index, character in enumerate(layout):
            glyph_id = character.glyph_id
            glyph_name = str(cmap.get(ord(character.text)) or "")
            if (resolution.resolution_source == "installed_exact_font" and glyph_id is None
                    and (character.source_font_binding_verified is not True
                         or character.source_font_program_sha256 != resolution.asset_sha256)):
                raise _RepresentationImpossible("installed outline font lacks verified original source program binding")
            if character.text.isspace() and glyph_name:
                # Check the original exact font, not an outline-engine sentinel:
                # a valid-ID space can also have unusual visible glyph ink.
                from fontTools.pens.boundsPen import BoundsPen
                glyph_set = font_program.getGlyphSet()
                pen = BoundsPen(glyph_set)
                glyph_set[glyph_name].draw(pen)
                if pen.bounds is None and empty_glyph_names is not None:
                    empty_glyph_names.add(glyph_name)
                if glyph_id is None:
                    # MuPDF may insert a spacing character absent from texttrace.
                    # Preserve its missing source id instead of inventing one.
                    if pen.bounds is None:
                        glyph_names.append(glyph_name)
                        continue
                    raise _RepresentationImpossible(
                        "source space without a glyph id has visible exact-font ink"
                    )
            if (
                not isinstance(glyph_id, int)
                or isinstance(glyph_id, bool)
                or glyph_id < 0
            ):
                raise _RepresentationImpossible(
                    "positioned fraction character has no exact source glyph id"
                )
            glyph_name = str(cmap.get(ord(character.text)) or "")
            if not glyph_name:
                raise _RepresentationImpossible(
                    "positioned fraction character is absent from the exact font"
                )
            try:
                resolved_glyph_id = int(font_program.getGlyphID(glyph_name))
            except Exception as exc:
                raise ValueError(
                    "positioned fraction glyph program cannot be resolved"
                ) from exc
            if resolved_glyph_id != glyph_id:
                failure = _RepresentationImpossible(
                    "positioned fraction observed glyph id does not match the exact font"
                )
                if resolution.resolution_source == "installed_exact_font":
                    failure.installed_font_rejection = {
                        "schema": "bcs.installed_font_rejection/1",
                        "reason": "source_glyph_id_mismatch",
                        "font_sha256": resolution.asset_sha256,
                        "source_xref": resolution.source_xref,
                        "source_page_number": resolution.source_page_number,
                        "span_font_name": resolution.asset_span_font_name,
                        "character_index": character_index,
                        "character": character.text,
                        "observed_glyph_id": glyph_id,
                        "resolved_glyph_id": resolved_glyph_id,
                    }
                raise failure
            if resolution.resolution_source == "installed_exact_font":
                if (character.source_font_binding_verified is not True
                        or character.source_font_program_sha256 != resolution.asset_sha256):
                    raise _RepresentationImpossible("installed outline font lacks verified original source program binding")
                if advance_proofs is not None and not character.text.isspace():
                    proof = _installed_font_advance_proof(character, font_program, glyph_name)
                    proof["character_index"] = character_index
                    advance_proofs.append(proof)
            glyph_names.append(glyph_name)
        return glyph_names
    finally:
        font_program.close()


def _positioned_character_local_bbox(
    character: TextCharLayout,
) -> Tuple[float, float, float, float, float]:
    target_quad = tuple(
        (float(point[0]), float(point[1])) for point in character.target_quad
    )
    _, _, rotation = _quad_frame(target_quad)
    angle = math.radians(rotation)
    cosine = math.cos(angle)
    sine = math.sin(angle)
    origin_x, origin_y = (
        float(character.target_origin[0]),
        float(character.target_origin[1]),
    )
    projected = []
    for point_x, point_y in target_quad:
        dx = point_x - origin_x
        dy = point_y - origin_y
        projected.append(
            (
                dx * cosine + dy * sine,
                -dx * sine + dy * cosine,
            )
        )
    return (
        min(point[0] for point in projected),
        min(point[1] for point in projected),
        max(point[0] for point in projected),
        max(point[1] for point in projected),
        rotation,
    )


def _missing_cap_reference_design_paths(resolution, font_identity, layout, glyph_names):
    """Read exact em outlines when a subset omits the engine's A/x references.

    A PDF subset need only contain the characters it actually draws. ezdxf's
    cap-height normalization instead measures A relative to x, which can be
    zero for such a valid subset. Use the unchanged program's design units and
    original character affine, never an inferred cap height from other ink.
    """
    from ezdxf.fonts.ttfonts import PathPen
    from fontTools.ttLib import TTFont

    program = None
    try:
        if font_identity not in _missing_cap_reference_cache:
            program = TTFont(resolution.filename, lazy=False)
            glyph_set = program.getGlyphSet()
            cmap = program.getBestCmap() or {}
            reference_vertices = []
            for char in ("x", "A"):
                pen = PathPen(glyph_set)
                glyph_set[cmap.get(ord(char), ".notdef")].draw(pen)
                reference_vertices.append(list(pen.path.control_vertices()))
            baseline = min((point.y for point in reference_vertices[0]), default=0.0)
            cap_height = max((point.y for point in reference_vertices[1]), default=0.0) - baseline
            units = float(program["head"].unitsPerEm)
            if not math.isfinite(units) or units <= 0.0:
                raise ValueError("exact source font has invalid design units")
            _missing_cap_reference_cache[font_identity] = units if cap_height <= 0.0 else None
        units = _missing_cap_reference_cache[font_identity]
        if units is None:
            return None
        if not all(character.source_font_size_pdf is not None for character in layout):
            raise ValueError(
                "missing font cap reference requires complete original character affine"
            )
        design_identity = (*font_identity, "original_design_units_per_em", str(units))
        created = set()
        for character, glyph_name in zip(layout, glyph_names, strict=True):
            key = (design_identity, character.text)
            if key in _canonical_glyph_path_cache:
                continue
            created.add(key)
            if program is None:
                program = TTFont(resolution.filename, lazy=False)
            glyph_set = program.getGlyphSet()
            pen = PathPen(glyph_set)
            glyph_set[glyph_name].draw(pen)
            path = pen.path
            if len(path) == 0:
                _canonical_glyph_path_cache[key] = None
                continue
            path.transform_inplace(Matrix44.scale(1.0 / units, 1.0 / units, 1.0))
            _canonical_glyph_path_cache[key] = path
        return design_identity, created
    finally:
        if program is not None:
            program.close()


def _positioned_fraction_glyph_run(
    text_item: NormalizedText,
    layout: Sequence[TextCharLayout],
    resolution: _ExactFontResolution,
    *,
    is_r12: bool,
    attribs: Dict[str, Any],
) -> Tuple[_NestedGlyphRun, List[List[Any]], Dict[str, Any]]:
    """Create exact-font paths in each observed character coordinate frame."""

    engine_name = _outline_engine_font_name(resolution.filename)
    face = ezdxf_fonts.get_font_face(engine_name)
    if str(face.filename or "").lower() != engine_name.lower():
        raise _RepresentationImpossible(
            f"outline engine resolved {engine_name} to {face.filename}; "
            "refusing font substitution"
        )
    font_identity = _positioned_font_identity(resolution)
    empty_glyph_names = set()
    advance_proofs: List[Dict[str, Any]] = []
    glyph_names = _positioned_source_glyph_names(
        layout, resolution, empty_glyph_names=empty_glyph_names,
        advance_proofs=advance_proofs,
    )
    design_paths = _missing_cap_reference_design_paths(
        resolution, font_identity, layout, glyph_names,
    )
    design_identity, design_created = design_paths if design_paths else (None, set())
    font = None if design_identity else text2path.get_font(face)
    item_insert = tuple(float(value) for value in text_item.insertion[:2])
    attribute_record = tuple(
        (str(key), repr(value)) for key, value in sorted(attribs.items())
    )
    geometries: List[_NestedGlyphGeometry] = []
    world_path_groups: List[List[Any]] = []
    canonical_created_count = 0
    canonical_reused_count = 0
    local_bboxes: List[List[float]] = []
    rotations: List[float] = []
    source_affine_metrics = []
    for character, glyph_name in zip(layout, glyph_names, strict=True):
        canonical_key = (design_identity or font_identity, character.text)
        if canonical_key in design_created:
            design_created.remove(canonical_key)
            canonical_created_count += 1
        elif canonical_key not in _canonical_glyph_path_cache:
            character_paths = font.text_glyph_paths(character.text, 1.0, 1.0)
            if len(character_paths) > 1:
                raise ValueError("outline engine returned multiple paths for one source character")
            _canonical_glyph_path_cache[canonical_key] = (
                character_paths[0] if character_paths else None
            )
            canonical_created_count += 1
        else:
            canonical_reused_count += 1
        canonical_path = _canonical_glyph_path_cache[canonical_key]
        if canonical_path is None:
            if character.text.isspace() and glyph_name in empty_glyph_names:
                # The original exact glyph program independently proved zero
                # ink. Retain its source occurrence and zero SOLID count.
                world_path_groups.append([])
                local_bboxes.append([0.0, 0.0, 0.0, 0.0])
                rotations.append(0.0)
                source_affine_metrics.append((
                    character.source_font_size_pdf, character.source_font_ascender,
                    character.source_font_descender, character.source_writing_mode,
                    "exact_font_zero_ink_space",
                ))
                continue
            if character.text.isspace():
                raise ValueError("outline engine omitted a visible exact-font space glyph")
            raise _RepresentationImpossible(
                "positioned character has no single exact source-glyph path"
            )
        canonical_bbox = _path_bbox_tuple([canonical_path.to_path()])
        if canonical_bbox is None:
            raise _RepresentationImpossible(
                "positioned fraction source glyph has no visible outline"
            )
        source_width = canonical_bbox[2] - canonical_bbox[0]
        source_height = canonical_bbox[3] - canonical_bbox[1]
        if source_width <= 0.0 or source_height <= 0.0:
            raise _RepresentationImpossible(
                "positioned fraction source glyph outline has zero area"
            )
        if character.source_font_size_pdf is not None:
            left, bottom, right, top, rotation = (*canonical_bbox, 0.0)
        else:
            left, bottom, right, top, rotation = _positioned_character_local_bbox(character)
        target_width = right - left
        target_height = top - bottom
        definition_path = canonical_path.clone()
        if character.source_font_size_pdf is not None:
            x_axis, y_axis = _source_character_affine_axes(character)
            source_affine_metrics.append((
                character.source_font_size_pdf, character.source_font_ascender,
                character.source_font_descender, character.source_writing_mode,
                x_axis, y_axis,
            ))
            cap_ratio = 1.0 if design_identity else _delivery_cap_height(1.0, resolution)[1]
            # Ordinary engine outlines use cap-height=1; the missing-reference
            # route already uses original em units. Apply the source affine.
            # Preserve shear/reflection as geometry instead of pretending a DXF
            # INSERT rotation plus X/Y scales can encode either one.
            definition_path.transform_inplace(Matrix44((
                x_axis[0]*cap_ratio, x_axis[1]*cap_ratio, 0.0, 0.0,
                y_axis[0]*cap_ratio, y_axis[1]*cap_ratio, 0.0, 0.0,
                0.0, 0.0, 1.0, 0.0,
                0.0, 0.0, 0.0, 1.0,
            )))
            affine_bbox = _path_bbox_tuple([definition_path.to_path()])
            if affine_bbox is None:
                raise ValueError("source character affine produced no glyph outline")
            left, bottom, right, top = affine_bbox
            rotation = 0.0
        else:
            definition_path.transform_inplace(
                Matrix44.translate(-canonical_bbox[0], -canonical_bbox[1], 0.0)
            )
            definition_path.transform_inplace(
                Matrix44.scale(target_width / source_width, target_height / source_height, 1.0)
            )
            definition_path.transform_inplace(Matrix44.translate(left, bottom, 0.0))
        paths = list(definition_path.to_path().sub_paths())
        if not paths:
            raise _RepresentationImpossible(
                "positioned fraction source glyph decomposition lost its outline"
            )
        base_fingerprint = _path_geometry_fingerprint(
            paths,
            is_r12=is_r12,
            attribs=attribs,
        )
        fingerprint_payload = (
            "positioned-fill-only-v1",
            font_identity,
            character.text,
            character.glyph_id,
            tuple(round(value, 12) for value in (left, bottom, right, top)),
            attribute_record,
            base_fingerprint,
        )
        fingerprint = hashlib.sha256(
            repr(fingerprint_payload).encode("utf-8")
        ).hexdigest()
        target_origin = tuple(float(value) for value in character.target_origin)
        geometries.append(
            _NestedGlyphGeometry(
                insertion=(
                    target_origin[0] - item_insert[0],
                    target_origin[1] - item_insert[1],
                ),
                xscale=1.0,
                yscale=1.0,
                rotation=rotation,
                paths=paths,
                attribs=dict(attribs),
                fingerprint=fingerprint,
                outline_visible=False,
            )
        )
        rotation_matrix = Matrix44.z_rotate(math.radians(rotation))
        translation_matrix = Matrix44.translate(
            target_origin[0],
            target_origin[1],
            0.0,
        )
        world_path_groups.append(
            [
                path.transform(rotation_matrix).transform(translation_matrix)
                for path in paths
            ]
        )
        local_bboxes.append([left, bottom, right, top])
        rotations.append(rotation)

    origins = [list(map(float, character.target_origin)) for character in layout]
    quads = [
        [list(map(float, point)) for point in character.target_quad]
        for character in layout
    ]
    layout_payload = (
        str(text_item.text),
        tuple(character.text for character in layout),
        tuple(character.glyph_id for character in layout),
        tuple(tuple(origin) for origin in origins),
        tuple(tuple(tuple(point) for point in quad) for quad in quads),
        tuple(tuple(bbox) for bbox in local_bboxes),
        tuple(rotations),
        font_identity,
        tuple(source_affine_metrics),
    )
    evidence = {
        "positioned_character_text": [character.text for character in layout],
        "positioned_source_glyph_ids": [
            character.glyph_id for character in layout
        ],
        "positioned_source_glyph_names": glyph_names,
        "positioned_character_origins": origins,
        "positioned_character_quads": quads,
        "positioned_character_local_bboxes": local_bboxes,
        "positioned_character_rotations": rotations,
        "positioned_character_count": len(layout),
        "positioned_layout_bijection_verified": True,
        "positioned_source_font_glyphs_verified": True,
        "positioned_source_font_identity_sha256": hashlib.sha256(
            repr(font_identity).encode("utf-8")
        ).hexdigest(),
        "positioned_layout_sha256": hashlib.sha256(
            repr(layout_payload).encode("utf-8")
        ).hexdigest(),
        "positioned_visible_geometry_fill_only": True,
        "positioned_contour_entities_omitted": True,
        "outline_engine_font_name": engine_name,
        "outline_engine_font_verified": True,
        "outline_engine_coordinate_basis": (
            "original_design_units_per_em" if design_identity else "exact_font_cap_height"
        ),
        "source_character_affine_metrics": source_affine_metrics,
        "source_character_ink_fit_to_advance": False if source_affine_metrics else None,
    }
    if advance_proofs:
        # The PDF embeds no program for this font: its glyph ids are MuPDF's
        # stand-in face's, so the installed face is bound by declared advance.
        # (Not "positioned_*": that prefix is the exporter's closed receipt set.)
        evidence.update(
            {
                "installed_font_glyph_binding": (
                    "original_program_and_glyph_id_with_spacing_proof"
                ),
                "installed_font_advance_proofs": advance_proofs,
                "installed_font_advance_max_error_per_mille": max(
                    abs(
                        proof["observed_advance_per_mille"]
                        - proof["installed_advance_per_mille"]
                    )
                    for proof in advance_proofs
                ),
            }
        )
    return (
        _NestedGlyphRun(
            geometries=geometries,
            canonical_created_count=canonical_created_count,
            canonical_reused_count=canonical_reused_count,
        ),
        world_path_groups,
        evidence,
    )


def _definition_scale_for_transform(xscale: float, yscale: float) -> float:
    """Keep nested scaling at or below one so tessellation never gets coarser."""

    largest = max(abs(float(xscale)), abs(float(yscale)))
    if not math.isfinite(largest) or largest <= 0.0:
        raise ValueError("glyph transform scale is invalid")
    if largest <= 1.0:
        return 1.0
    return float(2 ** math.ceil(math.log2(largest)))


def _decompose_nested_transform(matrix: Matrix44) -> Tuple[float, float, float]:
    """Return DXF INSERT x/y scales and rotation for an orthogonal 2D matrix."""

    x_axis = matrix.transform_direction((1.0, 0.0, 0.0))
    y_axis = matrix.transform_direction((0.0, 1.0, 0.0))
    xscale = math.hypot(float(x_axis.x), float(x_axis.y))
    yscale = math.hypot(float(y_axis.x), float(y_axis.y))
    if xscale <= 0.0 or yscale <= 0.0:
        raise ValueError("glyph transform has a zero scale")
    dot = float(x_axis.x) * float(y_axis.x) + float(x_axis.y) * float(y_axis.y)
    tolerance = max(1.0, xscale * yscale) * 1e-10
    if not math.isclose(dot, 0.0, rel_tol=0.0, abs_tol=tolerance):
        raise ValueError("glyph transform contains unsupported shear")
    determinant = (
        float(x_axis.x) * float(y_axis.y)
        - float(x_axis.y) * float(y_axis.x)
    )
    if determinant <= 0.0:
        raise ValueError("glyph transform contains unsupported reflection")
    rotation = math.degrees(math.atan2(float(x_axis.y), float(x_axis.x)))
    return xscale, yscale, rotation


def _nested_glyph_geometry_from_entity(
    entity: Any,
    *,
    font_identity: Tuple[str, ...],
    is_r12: bool,
    attribs: Dict[str, Any],
    outline_visible: bool = True,
) -> _NestedGlyphRun:
    """Reproduce ezdxf's text path transform as reusable per-glyph INSERTs."""

    content = str(entity.plain_text())
    height = _positive_finite(entity.dxf.height)
    if height is None:
        raise ValueError("glyph source height is invalid")
    engine_name = _outline_engine_font_name(entity.font_name())
    face = ezdxf_fonts.get_font_face(engine_name)
    if str(face.filename or "").lower() != engine_name.lower():
        raise _RepresentationImpossible(
            f"outline engine resolved {engine_name} to {face.filename}; "
            "refusing font substitution"
        )
    font = text2path.get_font(face)
    font_key = font_identity
    run_unit_paths = font.text_glyph_paths(content, 1.0, 1.0)
    canonical_unit_paths: List[Tuple[str, Any]] = []
    canonical_created_count = 0
    canonical_reused_count = 0
    for character in content:
        canonical_key = (font_key, character)
        if canonical_key not in _canonical_glyph_path_cache:
            character_paths = font.text_glyph_paths(character, 1.0, 1.0)
            _canonical_glyph_path_cache[canonical_key] = (
                character_paths[0] if character_paths else None
            )
            canonical_created_count += 1
        else:
            canonical_reused_count += 1
        canonical_path = _canonical_glyph_path_cache[canonical_key]
        if canonical_path is not None:
            canonical_unit_paths.append((character, canonical_path))
    if len(run_unit_paths) != len(canonical_unit_paths):
        raise ValueError("glyph path decomposition lost a visible character")
    if not run_unit_paths:
        return _NestedGlyphRun(
            geometries=[],
            canonical_created_count=canonical_created_count,
            canonical_reused_count=canonical_reused_count,
        )

    sized_path = font.text_path_ex(content, height, 1.0)
    sized_box = ezdxf_path.bbox([sized_path.to_path()], fast=True)
    measurements = font.measurements.scale_from_baseline(height)
    alignment = text2path.alignment_transformation(
        measurements,
        sized_box,
        entity.get_align_enum(),
        entity.fit_length(),
    )
    transform = Matrix44.scale(height, height, 1.0)
    transform *= alignment
    transform *= entity.wcs_transformation_matrix()
    xscale, yscale, rotation = _decompose_nested_transform(transform)
    definition_scale = _definition_scale_for_transform(xscale, yscale)
    nested_xscale = xscale / definition_scale
    nested_yscale = yscale / definition_scale
    attribute_record = tuple(
        (str(key), repr(value)) for key, value in sorted(attribs.items())
    )

    geometries: List[_NestedGlyphGeometry] = []
    for run_path, (character, canonical_path) in zip(
        run_unit_paths,
        canonical_unit_paths,
        strict=True,
    ):
        run_start = run_path.start
        canonical_start = canonical_path.start
        unit_offset = (
            float(run_start.x) - float(canonical_start.x),
            float(run_start.y) - float(canonical_start.y),
            0.0,
        )
        insertion_point = transform.transform(unit_offset)
        scaled_cache_key = (
            font_key,
            character,
            round(definition_scale, 12),
            bool(is_r12),
            attribute_record,
            outline_visible,
        )
        cached_geometry = _scaled_glyph_geometry_cache.get(scaled_cache_key)
        if cached_geometry is None:
            definition_path = canonical_path.clone()
            definition_path.transform_inplace(
                Matrix44.scale(definition_scale, definition_scale, 1.0)
            )
            paths = list(definition_path.to_path().sub_paths())
            fingerprint = _path_geometry_fingerprint(
                paths,
                is_r12=is_r12,
                attribs=attribs,
            )
            if not outline_visible:
                fingerprint = hashlib.sha256((fingerprint + ":fill-only").encode("ascii")).hexdigest()
            _scaled_glyph_geometry_cache[scaled_cache_key] = (paths, fingerprint)
        else:
            paths, fingerprint = cached_geometry
        geometries.append(
            _NestedGlyphGeometry(
                insertion=(float(insertion_point.x), float(insertion_point.y)),
                xscale=nested_xscale,
                yscale=nested_yscale,
                rotation=rotation,
                paths=paths,
                attribs=dict(attribs),
                fingerprint=fingerprint,
                outline_visible=outline_visible,
            )
        )
    return _NestedGlyphRun(
        geometries=geometries,
        canonical_created_count=canonical_created_count,
        canonical_reused_count=canonical_reused_count,
    )


def _unique_block_name(doc: ezdxf.document.Drawing, source_id: str) -> str:
    base = "BCS_GLYPH_" + re.sub(r"[^A-Za-z0-9_]+", "_", source_id).strip("_")
    if not base or base == "BCS_GLYPH_":
        base = "BCS_GLYPH_ITEM"
    candidate = base[:240]
    suffix = 1
    while candidate in doc.blocks:
        suffix += 1
        candidate = f"{base[:230]}_{suffix}"
    return candidate


def _block_structure_handles(
    block: Any,
    *,
    include_block_record: bool = True,
) -> List[str]:
    values = [
        getattr(block, "block_record", None),
        getattr(block, "block", None),
        getattr(block, "endblk", None),
    ]
    if not include_block_record:
        values = values[1:]
    return [
        handle
        for handle in (_handle(value) for value in values)
        if handle
    ]


def _unique_glyph_definition_name(
    doc: ezdxf.document.Drawing,
    fingerprint: str,
) -> str:
    base = f"BCS_GDEF_{fingerprint[:32]}"
    candidate = base
    suffix = 1
    while candidate in doc.blocks:
        suffix += 1
        candidate = f"{base[:245]}_{suffix}"
    return candidate


def _add_nested_glyph_definitions(
    attempt: TextDeliveryAttempt,
    outer_block: Any,
    geometries: Sequence[_NestedGlyphGeometry],
    *,
    is_r12: bool,
    block_attribs: Dict[str, Any],
) -> Tuple[List[Any], int, int, List[str], List[str], Dict[str, str], int, bool]:
    """Populate one span block with references to shared glyph definitions."""

    doc = outer_block.doc
    doc_block_cache = _glyph_block_cache.setdefault(doc, {})
    doc_fingerprint_cache = _glyph_definition_fingerprint_cache.setdefault(doc, {})
    definition_blocks: List[Any] = []
    definition_names: List[str] = []
    definition_fingerprints: Dict[str, str] = {}
    created_count = 0
    reused_count = 0
    support_handles: List[str] = []
    for geometry in geometries:
        cache_key = (bool(is_r12), geometry.fingerprint)
        block_name = doc_block_cache.get(cache_key, "")
        if block_name and block_name not in doc.blocks:
            doc_block_cache.pop(cache_key, None)
            block_name = ""
        if block_name:
            definition = doc.blocks.get(block_name)
            reused_count += 1
            if block_name not in attempt.owned_block_names:
                referenced = _block_structure_handles(
                    definition,
                    include_block_record=not is_r12,
                ) + [_handle(entity) for entity in definition]
                attempt.referenced_entity_handles.extend(
                    handle
                    for handle in referenced
                    if handle and handle not in attempt.referenced_entity_handles
                )
        else:
            block_name = _unique_glyph_definition_name(doc, geometry.fingerprint)
            definition = doc.blocks.new(name=block_name)
            doc_block_cache[cache_key] = block_name
            attempt.owned_block_names.append(block_name)
            definition_support = _block_structure_handles(
                definition,
                include_block_record=not is_r12,
            )
            attempt.created_entity_handles.extend(definition_support)
            outlines = _to_outline_entities(
                geometry.paths,
                is_r12=is_r12,
                attribs=geometry.attribs,
            )
            fills = _to_solid_fill_entities(
                geometry.paths,
                is_r12=is_r12,
                attribs=geometry.attribs,
            )
            if (
                (geometry.outline_visible and not outlines)
                or not _solid_fill_verified(fills, is_r12=is_r12)
            ):
                raise ValueError("shared glyph definition is not visibly complete")
            definition_entities = (
                outlines + fills if geometry.outline_visible else fills
            )
            for entity in definition_entities:
                definition.add_entity(entity)
                handle = _handle(entity)
                attempt.created_entity_handles.append(handle)
                definition_support.append(handle)
            support_handles.extend(definition_support)
            created_count += 1
        definition_blocks.append(definition)
        definition_names.append(block_name)
        definition_fingerprint = doc_fingerprint_cache.get(block_name)
        if not definition_fingerprint:
            definition_fingerprint = _glyph_definition_geometry_fingerprint(definition)
            doc_fingerprint_cache[block_name] = definition_fingerprint
        definition_fingerprints[block_name] = definition_fingerprint
        nested_attribs = {
            **block_attribs,
            "xscale": geometry.xscale,
            "yscale": geometry.yscale,
            "rotation": geometry.rotation,
        }
        nested_ref = outer_block.add_blockref(
            block_name,
            geometry.insertion,
            dxfattribs=nested_attribs,
        )
        nested_handle = _handle(nested_ref)
        attempt.created_entity_handles.append(nested_handle)
        support_handles.append(nested_handle)
    unique_definitions = {
        name: definition
        for name, definition in zip(definition_names, definition_blocks, strict=True)
    }
    definition_fills = [
        entity
        for definition in unique_definitions.values()
        for entity in definition
        if entity.dxftype() == "SOLID"
    ]
    return (
        definition_blocks,
        created_count,
        reused_count,
        support_handles,
        definition_names,
        definition_fingerprints,
        len(definition_fills),
        _solid_fill_verified(definition_fills, is_r12=is_r12),
    )


def _commit_outlines(
    attempt: TextDeliveryAttempt,
    outlines: List[Any],
    fills: List[Any],
    msp: Any,
    *,
    representation: str,
    insertion: Tuple[float, float],
    expected_bbox: Optional[Tuple[float, float, float, float]],
    is_r12: bool,
    glyph_geometries: Optional[Sequence[_NestedGlyphGeometry]] = None,
    fill_only: bool = False,
) -> None:
    doc = msp.doc
    nested_glyphs = bool(glyph_geometries)
    if not outlines and not nested_glyphs and not (fill_only and fills):
        raise ValueError("outline strategy returned zero entities")
    fill_verified = (
        True if nested_glyphs else _solid_fill_verified(fills, is_r12=is_r12)
    )
    attempt.evidence.update(
        {
            "solid_fill_entity_type": "SOLID",
            "solid_fill_entity_count": 0 if nested_glyphs else len(fills),
            "solid_fill_verified": fill_verified,
        }
    )
    if not fill_verified:
        raise ValueError("outline strategy did not create verified solid glyph fill")

    if representation == "geometry":
        for entity in outlines + fills:
            msp.add_entity(entity)
            attempt.created_entity_handles.append(_handle(entity))
        committed_entities = outlines + fills
        attempt.entity_handles = [_handle(entity) for entity in committed_entities]
        bbox_entities = fills if fill_only else outlines
        actual_bbox = _bbox_tuple(bbox_entities)
        attempt.type_verified = (
            bool(attempt.entity_handles)
            and (
                not outlines
                if fill_only
                else all(
                    entity.dxftype() in {"LWPOLYLINE", "POLYLINE"}
                    for entity in outlines
                )
            )
            and _solid_fill_verified(fills, is_r12=is_r12)
        )
        attempt.visual_verified = _bbox_matches(expected_bbox, actual_bbox)
        attempt.evidence.update(
            {
                "expected_outline_bbox": list(expected_bbox) if expected_bbox else None,
                "actual_outline_bbox": list(actual_bbox) if actual_bbox else None,
                "bbox_geometry_source": "solid_fills" if fill_only else "contours",
            }
        )
        if fill_only:
            character_solid_counts = list(
                attempt.evidence.get(
                    "positioned_geometry_character_solid_counts"
                )
                or []
            )
            geometry_digest = _positioned_geometry_fingerprint(
                committed_entities,
                character_solid_counts=character_solid_counts,
                character_text=list(
                    attempt.evidence.get("positioned_character_text") or []
                ),
                source_glyph_ids=list(
                    attempt.evidence.get("positioned_source_glyph_ids") or []
                ),
            )
            if not geometry_digest:
                raise ValueError(
                    "positioned geometry has no complete per-character SOLID mapping"
                )
            attempt.evidence.update(
                {
                    "positioned_geometry_fingerprint_schema": (
                        "ordered-positioned-character-solids-v1"
                    ),
                    "positioned_geometry_entity_count": len(committed_entities),
                    "positioned_geometry_sha256": geometry_digest,
                }
            )
        return

    if outlines or (fill_only and fills):
        styled_entities = outlines or fills
        block_attribs: Dict[str, Any] = {
            "layer": str(styled_entities[0].dxf.layer or "0"),
        }
        outline_true_color = (
            int(styled_entities[0].dxf.true_color)
            if styled_entities[0].dxf.hasattr("true_color")
            else None
        )
        outline_color = (
            int(styled_entities[0].dxf.color)
            if styled_entities[0].dxf.hasattr("color")
            else None
        )
    else:
        glyph_attribs = dict(glyph_geometries[0].attribs)  # type: ignore[index]
        block_attribs = {"layer": str(glyph_attribs.get("layer") or "0")}
        outline_true_color = glyph_attribs.get("true_color")
        outline_color = glyph_attribs.get("color")
    # LibreCAD resolves a block reference's display color before child entity
    # true-color in several export/render paths.  Carry the exact source color
    # on both the glyph children and their parent INSERT so a blue source glyph
    # cannot reopen or print as black.
    if outline_true_color is not None:
        block_attribs["true_color"] = int(outline_true_color)
    if outline_color is not None:
        block_attribs["color"] = int(outline_color)
    block_name = _unique_block_name(doc, attempt.source_id)
    block = doc.blocks.new(name=block_name)
    attempt.owned_block_names.append(block_name)
    # R12 has no serialized BLOCK_RECORD table. ezdxf creates a transient
    # record in memory and assigns a different synthetic handle after reload,
    # so it cannot be part of durable delivery identity for an R12 artifact.
    block_structure_handles = _block_structure_handles(
        block,
        include_block_record=not is_r12,
    )
    attempt.created_entity_handles.extend(block_structure_handles)
    definition_blocks: List[Any] = []
    definition_created_count = 0
    definition_reused_count = 0
    definition_names: List[str] = []
    definition_fingerprints: Dict[str, str] = {}
    nested_support: List[str] = []
    definition_fill_count = 0
    if glyph_geometries:
        (
            definition_blocks,
            definition_created_count,
            definition_reused_count,
            nested_support,
            definition_names,
            definition_fingerprints,
            definition_fill_count,
            fill_verified,
        ) = _add_nested_glyph_definitions(
            attempt,
            block,
            glyph_geometries,
            is_r12=is_r12,
            block_attribs=block_attribs,
        )
        attempt.owned_block_names.remove(block_name)
        attempt.owned_block_names.append(block_name)
        attempt.evidence.update(
            {
                "solid_fill_entity_count": definition_fill_count,
                "solid_fill_verified": fill_verified,
            }
        )
        if not fill_verified:
            raise ValueError("shared glyph definitions lost verified solid fill")
    else:
        for entity in outlines + fills:
            block.add_entity(entity)
            attempt.created_entity_handles.append(_handle(entity))
    block_ref = msp.add_blockref(
        block_name,
        insertion,
        dxfattribs=block_attribs,
    )
    attempt.created_entity_handles.append(_handle(block_ref))
    attempt.entity_handles = [_handle(block_ref)]
    attempt.support_entity_handles = block_structure_handles + nested_support
    if not glyph_geometries:
        attempt.support_entity_handles.extend(
            _handle(entity) for entity in outlines + fills
        )
    if glyph_geometries:
        # Same bbox as filtering the exploded outlines, without copying every
        # shared SOLID. Unusual definitions still explode through ezdxf.
        resolved_bbox = glyph_outline_bbox(block_ref)
    else:
        resolved_bbox = None
    actual_bbox = (
        (
            resolved_bbox[0] - insertion[0],
            resolved_bbox[1] - insertion[1],
            resolved_bbox[2] - insertion[0],
            resolved_bbox[3] - insertion[1],
        )
        if resolved_bbox is not None
        else _bbox_tuple(fills if fill_only else outlines)
    )
    actual_insert = tuple(float(value) for value in tuple(block_ref.dxf.insert)[:2])
    insert_verified = all(
        math.isclose(left, right, rel_tol=0.0, abs_tol=1e-12)
        for left, right in zip(actual_insert, insertion, strict=True)
    )
    expected_true_color = block_attribs.get("true_color")
    expected_color = block_attribs.get("color")
    actual_true_color = (
        block_ref.dxf.true_color
        if block_ref.dxf.hasattr("true_color")
        else None
    )
    insert_color_verified = bool(
        (
            expected_true_color is None
            or (
                actual_true_color is not None
                and int(actual_true_color) == int(expected_true_color)
            )
        )
        and (
            expected_color is None
            or int(block_ref.dxf.get("color", 256)) == int(expected_color)
        )
    )
    attempt.type_verified = (
        block_ref.dxftype() == "INSERT"
        and bool(attempt.support_entity_handles)
        and (
            all(entity.dxftype() == "INSERT" for entity in block)
            and all(
                entity.dxftype() in {"LWPOLYLINE", "POLYLINE", "SOLID"}
                for definition in definition_blocks
                for entity in definition
            )
            if glyph_geometries
            else all(
                entity.dxftype() in {"LWPOLYLINE", "POLYLINE", "SOLID"}
                for entity in block
            )
        )
        and fill_verified
    )
    bbox_errors = (
        tuple(
            abs(float(left) - float(right))
            for left, right in zip(expected_bbox, actual_bbox, strict=True)
        )
        if expected_bbox is not None and actual_bbox is not None
        else ()
    )
    bbox_error = max(bbox_errors, default=math.inf)
    bbox_tolerance = (
        _nested_outline_tolerance(list(block), expected_bbox)
        if glyph_geometries
        else None
    )
    bbox_verified = (
        bool(
            len(bbox_errors) == 4
            and bbox_errors[0] <= bbox_tolerance[0]
            and bbox_errors[2] <= bbox_tolerance[0]
            and bbox_errors[1] <= bbox_tolerance[1]
            and bbox_errors[3] <= bbox_tolerance[1]
        )
        if bbox_tolerance is not None
        else _bbox_matches(expected_bbox, actual_bbox)
    )
    attempt.visual_verified = bool(
        insert_verified
        and insert_color_verified
        and bbox_verified
    )
    attempt.evidence.update(
        {
            "block_name": block_name,
            "nonserializable_support_roles": ["BLOCK_RECORD"] if is_r12 else [],
            "expected_outline_bbox": list(expected_bbox) if expected_bbox else None,
            "actual_outline_bbox": list(actual_bbox) if actual_bbox else None,
            "expected_block_insert": list(insertion),
            "actual_block_insert": list(actual_insert),
            "block_insert_verified": insert_verified,
            "block_insert_color_verified": insert_color_verified,
            "block_insert_true_color": expected_true_color,
            "block_insert_aci": expected_color,
            "nested_glyph_definitions": bool(glyph_geometries),
            "glyph_instance_count": len(glyph_geometries or []),
            "glyph_definition_created_count": definition_created_count,
            "glyph_definition_reused_count": definition_reused_count,
            "glyph_definition_names": sorted(set(definition_names)),
            "glyph_definition_geometry_sha256": definition_fingerprints,
            "glyph_outer_block_structure_sha256": (
                _glyph_outer_block_structure_fingerprint(block)
                if glyph_geometries
                else None
            ),
            "glyph_outer_insert_sha256": (
                _glyph_instance_transform_fingerprint([block_ref])
                if glyph_geometries
                else None
            ),
            "glyph_instance_transform_sha256": (
                _glyph_instance_transform_fingerprint(list(block))
                if glyph_geometries
                else None
            ),
            "outline_bbox_max_abs_error": bbox_error,
            "outline_bbox_tessellation_tolerance": (
                list(bbox_tolerance) if bbox_tolerance is not None else None
            ),
            "outline_bbox_verified": bbox_verified,
        }
    )


def _rollback_outline_attempt(attempt: TextDeliveryAttempt, msp: Any) -> None:
    doc = msp.doc
    # Modelspace entities must be removed before their block definition.
    for handle in list(attempt.entity_handles):
        entity = doc.entitydb.get(handle)
        if entity is not None and getattr(entity, "is_alive", True):
            if _delete_entity(msp, entity):
                attempt.removed_entity_handles.append(handle)
    deleted_block_names: set[str] = set()
    for block_name in reversed(attempt.owned_block_names):
        block = doc.blocks.get(block_name)
        child_handles = (
            _block_structure_handles(block) + [_handle(entity) for entity in block]
            if block is not None
            else []
        )
        if _delete_block(doc, block_name):
            deleted_block_names.add(block_name)
            attempt.removed_entity_handles.extend(
                handle
                for handle in child_handles
                if handle in attempt.created_entity_handles
                and handle not in attempt.removed_entity_handles
            )
    doc_block_cache = _glyph_block_cache.get(doc)
    if doc_block_cache is not None:
        for cache_key, block_name in list(doc_block_cache.items()):
            if block_name in deleted_block_names:
                doc_block_cache.pop(cache_key, None)
    doc_fingerprint_cache = _glyph_definition_fingerprint_cache.get(doc)
    if doc_fingerprint_cache is not None:
        for block_name in deleted_block_names:
            doc_fingerprint_cache.pop(block_name, None)
    # Raw Geometry edges are final modelspace entities, not support entities.
    for handle in list(attempt.created_entity_handles):
        if handle in attempt.removed_entity_handles:
            continue
        entity = doc.entitydb.get(handle)
        if entity is not None and getattr(entity, "is_alive", True):
            if _delete_entity(msp, entity):
                attempt.removed_entity_handles.append(handle)
    attempt.entity_handles = []
    attempt.support_entity_handles = []


def _attempt_outline_entity(
    text_item: NormalizedText,
    msp: Any,
    layer_name: str,
    *,
    representation: str,
    requested: str,
    source_id: str,
    is_r12: bool,
    config: ImportConfig,
) -> TextDeliveryAttempt:
    attempt = TextDeliveryAttempt(
        source_id=source_id,
        requested_representation=requested,
        attempted_representation=representation,
        strategy="entity_text2path",
    )
    doc = msp.doc
    source = None
    style_name = ""
    style_handle = ""
    style_created = False
    try:
        source_em_height = _positive_finite(getattr(text_item, "font_size", None))
        if source_em_height is None:
            raise _RepresentationImpossible(
                "source nominal text height is missing or invalid for outline delivery"
            )
        insertion = tuple(float(value) for value in text_item.insertion[:2])
        source_insert = (0.0, 0.0) if representation == "glyphs" else insertion
        font_resolution = _require_exact_item_font(text_item, config, attempt)
        positioned_layout = (_source_affine_layout(text_item,
            require_original_frame=font_resolution.resolution_source == "installed_exact_font")
                             or _positioned_fraction_layout(text_item))
        if (positioned_layout is None and text_item.font_asset is not None
                and text_item.source_char_layout):
            # Even a collinear isotropic string needs its original em frame
            # when the subset has no reference letters for engine sizing.
            missing_reference = _missing_cap_reference_design_paths(
                font_resolution, _positioned_font_identity(font_resolution), (), (),
            )
            if missing_reference is not None:
                positioned_layout = _source_affine_layout(
                    text_item, require_original_frame=True,
                )
                if positioned_layout is None:
                    raise ValueError("missing cap reference has no original source character frame")
        if positioned_layout is not None:
            attempt.strategy = "positioned_source_glyph_outlines"
            positioned_base_attribs = _base_attributes(
                text_item,
                layer_name=layer_name,
                height=source_em_height,
                insert=(0.0, 0.0),
                is_r12=is_r12,
                style_name="Standard",
                aci_color=_aci_color(msp),
            )
            if is_r12:
                r12_attribs, r12_evidence = _positioned_r12_color_contract(
                    text_item
                )
                positioned_base_attribs.update(r12_attribs)
                attempt.evidence.update(r12_evidence)
            positioned_attribs = _outline_attributes(positioned_base_attribs)
            glyph_run, world_path_groups, positioned_evidence = (
                _positioned_fraction_glyph_run(
                    text_item,
                    positioned_layout,
                    font_resolution,
                    is_r12=is_r12,
                    attribs=positioned_attribs,
                )
            )
            attempt.evidence.update(positioned_evidence)
            attempt.evidence.update(
                {
                    "canonical_glyph_created_count": (
                        glyph_run.canonical_created_count
                    ),
                    "canonical_glyph_reused_count": (
                        glyph_run.canonical_reused_count
                    ),
                }
            )
            if (len(world_path_groups) != len(positioned_layout)
                    or len(glyph_run.geometries) != sum(bool(paths) for paths in world_path_groups)):
                raise ValueError("positioned source-glyph decomposition is incomplete")
            world_paths = [
                path for path_group in world_path_groups for path in path_group
            ]
            if representation == "glyphs":
                expected_entities = _to_solid_fill_entities(
                    world_paths,
                    is_r12=is_r12,
                    attribs=positioned_attribs,
                )
                expected_world_bbox = _bbox_tuple(expected_entities)
                expected_bbox = (
                    (
                        expected_world_bbox[0] - insertion[0],
                        expected_world_bbox[1] - insertion[1],
                        expected_world_bbox[2] - insertion[0],
                        expected_world_bbox[3] - insertion[1],
                    )
                    if expected_world_bbox is not None
                    else None
                )
                outlines = []
                fills = []
                glyph_geometries: Optional[
                    Sequence[_NestedGlyphGeometry]
                ] = glyph_run.geometries
            else:
                outlines = []
                fills = []
                character_solid_counts: List[int] = []
                for character, path_group in zip(positioned_layout, world_path_groups, strict=True):
                    if not path_group and character.text.isspace():
                        character_solid_counts.append(0)
                        continue
                    character_fills = _to_solid_fill_entities(
                        path_group,
                        is_r12=is_r12,
                        attribs=positioned_attribs,
                    )
                    if not character_fills:
                        raise _RepresentationImpossible(
                            "positioned fraction character produced no visible SOLID ink"
                        )
                    character_solid_counts.append(len(character_fills))
                    fills.extend(character_fills)
                attempt.evidence["positioned_geometry_character_solid_counts"] = (
                    character_solid_counts
                )
                expected_bbox = _bbox_tuple(fills)
                glyph_geometries = None
            if expected_bbox is None:
                raise _RepresentationImpossible(
                    "positioned fraction source glyphs produced no visible geometry"
                )
            _commit_outlines(
                attempt,
                outlines,
                fills,
                msp,
                representation=representation,
                insertion=insertion,
                expected_bbox=expected_bbox,
                is_r12=is_r12,
                glyph_geometries=glyph_geometries,
                fill_only=True,
            )
            if not attempt.type_verified or not attempt.visual_verified:
                raise _RepresentationImpossible(
                    "positioned fraction outline delivery failed structural or "
                    "placement verification"
                )
            attempt.delivery_verified = True
            attempt.outcome = "verified"
            attempt.cleanup_verified = _verify_owned_state(doc, attempt)
            if not attempt.cleanup_verified:
                raise ValueError(
                    "positioned fraction outline ownership verification failed"
                )
            return attempt
        height, cap_height_ratio = _delivery_cap_height(
            source_em_height, font_resolution
        )
        style_name, style_handle, style_created = _ensure_text_style(
            doc, font_resolution
        )
        if style_created:
            attempt.created_entity_handles.append(style_handle)
        else:
            attempt.referenced_entity_handles.append(style_handle)
        attribs = _base_attributes(
            text_item,
            layer_name=layer_name,
            height=height,
            insert=source_insert,
            is_r12=is_r12,
            style_name=style_name,
            aci_color=_aci_color(msp),
        )
        source = msp.add_text(str(text_item.text), dxfattribs=attribs)
        source_handle = _handle(source)
        attempt.created_entity_handles.append(source_handle)
        target_width, width_source = _target_advance_width(text_item)
        measured_width = _fit_text_advance(source, target_width)
        verification_item = (
            replace(text_item, insertion=source_insert)
            if representation == "glyphs"
            else text_item
        )
        source_type_ok, source_visual_ok, source_evidence = _verify_label(
            source,
            verification_item,
            height=height,
            target_width=target_width,
            measured_width=measured_width,
            width_source=width_source,
        )
        attempt.evidence.update(
            {
                "expected_advance_width": target_width,
                "actual_advance_width": measured_width,
                "width_source": width_source,
                "source_text_type_verified": source_type_ok,
                "source_text_parameters_verified": source_visual_ok,
                "source_text_evidence": source_evidence,
            }
        )
        source_evidence.update(
            {
                "source_font_em_height": source_em_height,
                "source_cap_height_ratio": cap_height_ratio,
            }
        )
        if not source_type_ok or not source_visual_ok:
            raise ValueError(
                "outline source text failed content, anchor, size, rotation, or width verification"
            )
        font_cache_identity = _exact_font_cache_identity(source, font_resolution)
        # The outline engine must draw the exact program the evidence names. The
        # source STYLE already carries the engine name (see _ensure_text_style);
        # re-resolving here proves it still loads and is not substituted.
        outline_engine_font = _outline_engine_font_name(str(source.font_name()))
        attempt.evidence.update(
            {
                "outline_engine_font_name": outline_engine_font,
                "outline_engine_font_verified": True,
            }
        )
        fill_receipt = (bound_fill_receipt(text_item, getattr(config, "_source_text_fill_receipts", {}))
                        if representation == "glyphs" else None)
        if fill_receipt:
            attempt.evidence.update(source_text_fill=fill_receipt, source_fill_contours_omitted=True)
        glyph_run = (
            _nested_glyph_geometry_from_entity(
                source,
                font_identity=font_cache_identity,
                is_r12=is_r12,
                attribs=_outline_attributes(attribs),
                outline_visible=not bool(fill_receipt),
            )
            if representation == "glyphs"
            else None
        )
        glyph_geometries = glyph_run.geometries if glyph_run else None
        if glyph_run is not None:
            attempt.evidence.update(
                {
                    "canonical_glyph_created_count": (
                        glyph_run.canonical_created_count
                    ),
                    "canonical_glyph_reused_count": (
                        glyph_run.canonical_reused_count
                    ),
                }
            )
            expected_bbox = _source_outline_bbox(source, font_cache_identity)
            outlines: List[Any] = []
            fills: List[Any] = []
        else:
            paths = text2path.make_paths_from_entity(source)
            outlines = _to_outline_entities(
                paths,
                is_r12=is_r12,
                attribs=_outline_attributes(attribs),
            )
            fills = _to_solid_fill_entities(
                paths,
                is_r12=is_r12,
                attribs=_outline_attributes(attribs),
            )
            expected_bbox = _bbox_tuple(outlines)
        if expected_bbox is None and str(text_item.text) and not str(text_item.text).strip():
            attempt.evidence.update(
                {
                    "source_content_whitespace_only": True,
                    "visible_ink_expected": False,
                    "zero_outline_result_verified": True,
                    "item_specific_creation_attempted": True,
                }
            )
            raise _RepresentationImpossible(
                "whitespace-only source item has no outline ink"
            )
        if expected_bbox is None:
            attempt.evidence.update(
                {
                    "visible_ink_expected": True,
                    "zero_outline_result_verified": False,
                    "item_specific_creation_attempted": True,
                }
            )
            raise ValueError(
                "non-whitespace outline source produced no visible geometry"
            )
        if _delete_entity(msp, source):
            attempt.removed_entity_handles.append(source_handle)
        source = None
        if style_created:
            _delete_owned_style(doc, style_name, style_handle, attempt)
            style_created = False
        _commit_outlines(
            attempt,
            outlines,
            fills,
            msp,
            representation=representation,
            insertion=insertion,
            expected_bbox=expected_bbox,
            is_r12=is_r12,
            glyph_geometries=glyph_geometries,
        )
        if not attempt.type_verified:
            raise ValueError("outline delivery failed type verification")
        if not attempt.visual_verified:
            # Same split as native text: a correctly built outline that still
            # does not match the source proves this rung cannot carry the
            # item, so descend rather than abort the whole import.
            raise _RepresentationImpossible(
                "outline delivery does not reproduce the source appearance "
                "of this item"
            )
        attempt.delivery_verified = True
        attempt.outcome = "verified"
        attempt.cleanup_verified = _verify_owned_state(doc, attempt)
        if not attempt.cleanup_verified:
            raise ValueError("outline ownership verification failed")
        return attempt
    except Exception as exc:
        attempt.delivery_verified = False
        attempt.reason = f"{type(exc).__name__}: {exc}"
        receipt = getattr(exc, "installed_font_rejection", None)
        if isinstance(exc, _RepresentationImpossible) and isinstance(receipt, dict):
            attempt.evidence["installed_font_rejection"] = dict(receipt, source_id=source_id)
            if not _installed_font_rejection_bound_to_item(text_item, attempt):
                del attempt.evidence["installed_font_rejection"]
        if source is not None:
            handle = _handle(source)
            if _delete_entity(msp, source):
                attempt.removed_entity_handles.append(handle)
        if style_created:
            _delete_owned_style(doc, style_name, style_handle, attempt)
        _rollback_outline_attempt(attempt, msp)
        attempt.outcome = (
            "impossible" if isinstance(exc, _RepresentationImpossible) else "failed"
        )
        attempt.cleanup_verified = _verify_owned_state(doc, attempt)
        return attempt


def _attempt_outline_string(
    text_item: NormalizedText,
    msp: Any,
    layer_name: str,
    *,
    representation: str,
    requested: str,
    source_id: str,
    is_r12: bool,
    config: ImportConfig,
) -> TextDeliveryAttempt:
    attempt = TextDeliveryAttempt(
        source_id=source_id,
        requested_representation=requested,
        attempted_representation=representation,
        strategy="string_text2path",
    )
    doc = msp.doc
    try:
        positioned_layout = (_source_affine_layout(text_item)
                             or _positioned_fraction_layout(text_item))
        if positioned_layout is not None:
            attempt.evidence.update(
                {
                    "positioned_character_count": len(positioned_layout),
                    "positioned_layout_bijection_verified": True,
                    "whole_string_outline_positioning_preserved": False,
                    "item_specific_creation_attempted": False,
                }
            )
            raise _RepresentationImpossible(
                "whole-string outline conversion cannot preserve positioned "
                "fraction character transforms"
            )
        source_em_height = _positive_finite(getattr(text_item, "font_size", None))
        if source_em_height is None:
            raise _RepresentationImpossible(
                "source nominal text height is missing or invalid for outline delivery"
            )
        insertion = tuple(float(value) for value in text_item.insertion[:2])
        rotation = math.radians(float(getattr(text_item, "rotation", 0.0) or 0.0))
        target_width, width_source = _target_advance_width(text_item)
        font_resolution = _require_exact_item_font(text_item, config, attempt)
        if (font_resolution.resolution_source == "installed_exact_font"
                and _source_affine_layout(text_item, require_original_frame=True) is not None):
            raise _RepresentationImpossible(
                "whole-string installed outlines cannot certify original character placement"
            )
        height, cap_height_ratio = _delivery_cap_height(
            source_em_height, font_resolution
        )
        engine_font_name = _outline_engine_font_name(font_resolution.filename)
        face = ezdxf_fonts.get_font_face(engine_font_name)
        if str(face.filename or "").lower() != engine_font_name.lower():
            raise _RepresentationImpossible(
                f"outline engine resolved {engine_font_name} to {face.filename}; "
                "refusing font substitution"
            )
        paths = text2path.make_paths_from_str(
            str(text_item.text),
            face,
            size=height,
            length=target_width or 0.0,
            m=Matrix44.z_rotate(rotation),
        )
        attribs = _base_attributes(
            text_item,
            layer_name=layer_name,
            height=height,
            insert=(0.0, 0.0),
            is_r12=is_r12,
            style_name="Standard",
            aci_color=_aci_color(msp),
        )
        outlines = _to_outline_entities(
            paths, is_r12=is_r12, attribs=_outline_attributes(attribs)
        )
        fills = _to_solid_fill_entities(
            paths,
            is_r12=is_r12,
            attribs=_outline_attributes(attribs),
        )
        if not outlines and str(text_item.text) and not str(text_item.text).strip():
            attempt.evidence.update(
                {
                    "source_content_whitespace_only": True,
                    "visible_ink_expected": False,
                    "zero_outline_result_verified": True,
                    "item_specific_creation_attempted": True,
                }
            )
            raise _RepresentationImpossible(
                "whitespace-only source item has no outline ink"
            )
        if representation == "geometry":
            for entity in outlines + fills:
                entity.translate(insertion[0], insertion[1], 0.0)
        expected_bbox = _bbox_tuple(outlines)
        fill_receipt = (bound_fill_receipt(text_item, getattr(config, "_source_text_fill_receipts", {}))
                        if representation == "glyphs" else None)
        if fill_receipt:
            outlines = []
            attempt.evidence.update(source_text_fill=fill_receipt, source_fill_contours_omitted=True)
        attempt.evidence.update(
            {
                "expected_advance_width": target_width,
                "width_source": width_source,
                "font_candidate": face.filename,
                "source_font_em_height": source_em_height,
                "source_cap_height_ratio": cap_height_ratio,
            }
        )
        _commit_outlines(
            attempt,
            outlines,
            fills,
            msp,
            representation=representation,
            insertion=insertion,
            expected_bbox=expected_bbox,
            is_r12=is_r12,
            fill_only=bool(fill_receipt),
        )
        if not attempt.type_verified:
            raise ValueError("outline delivery failed type verification")
        if not attempt.visual_verified:
            # Same split as native text: a correctly built outline that still
            # does not match the source proves this rung cannot carry the
            # item, so descend rather than abort the whole import.
            raise _RepresentationImpossible(
                "outline delivery does not reproduce the source appearance "
                "of this item"
            )
        attempt.delivery_verified = True
        attempt.outcome = "verified"
        attempt.cleanup_verified = _verify_owned_state(doc, attempt)
        if not attempt.cleanup_verified:
            raise ValueError("outline ownership verification failed")
        return attempt
    except Exception as exc:
        attempt.delivery_verified = False
        attempt.reason = f"{type(exc).__name__}: {exc}"
        _rollback_outline_attempt(attempt, msp)
        attempt.outcome = (
            "impossible" if isinstance(exc, _RepresentationImpossible) else "failed"
        )
        attempt.cleanup_verified = _verify_owned_state(doc, attempt)
        return attempt


def _representation_ladder(requested: str) -> List[str]:
    ladders = {
        "text": ["text", "glyphs", "geometry"],
        "labels": ["labels", "text", "glyphs", "geometry"],
        "glyphs": ["glyphs", "geometry", "text"],
        "geometry": ["geometry", "glyphs", "text"],
        # Native flat Text is the closest semantic degradation after the exact
        # item-specific 3D Text attempt is affirmatively proven impossible.
        "3d_text": ["3d_text", "text", "glyphs", "geometry"],
        # Raster is a direct requested representation. The DXF builder has no
        # source PDF pixels, so the source-bound exporter performs this sole
        # rung and verifies the resulting IMAGE plus its persisted asset.
        "raster": ["raster"],
    }
    return list(ladders.get(requested, []))


def _build_delivery(
    text_item: NormalizedText,
    msp: Any,
    layer_name: str,
    config: ImportConfig,
    *,
    is_r12: bool,
    target_app: str,
    librecad_executable: Optional[str],
    dxf_version: str,
) -> TextDeliveryResult:
    requested = _normalized_mode(getattr(config, "text_mode", "text"))
    source_id = _source_id(text_item)
    if not source_id:
        return TextDeliveryResult(
            source_id="",
            requested_representation=requested,
            final_representation=None,
            verified=False,
            failure_reason="source text item has no stable identity",
        )
    if str(getattr(text_item, "text", "") or "") == "":
        return TextDeliveryResult(
            source_id=source_id,
            requested_representation=requested,
            final_representation=None,
            verified=False,
            failure_reason="source text item is empty",
        )

    try:
        positioned_layout = _positioned_fraction_layout(text_item)
    except _RepresentationImpossible as exc:
        reason = f"{type(exc).__name__}: {exc}"
        validation_attempt = TextDeliveryAttempt(
            source_id=source_id,
            requested_representation=requested,
            attempted_representation=requested,
            strategy="positioned_fraction_layout_validation",
            outcome="impossible",
            reason=reason,
            cleanup_verified=True,
            evidence={
                "positioned_layout_bijection_verified": False,
                "item_specific_creation_attempted": False,
                "fallback_authorized_for_this_item": False,
            },
        )
        return TextDeliveryResult(
            source_id=source_id,
            requested_representation=requested,
            final_representation=None,
            verified=False,
            attempts=[validation_attempt],
            terminal_fallback_authorized=False,
            failure_reason=reason,
        )

    if positioned_layout is not None and is_r12:
        try:
            _positioned_r12_color_contract(text_item)
        except _R12ColorImpossible as exc:
            reason = f"{type(exc).__name__}: {exc}"
            validation_attempt = TextDeliveryAttempt(
                source_id=source_id,
                requested_representation=requested,
                attempted_representation=requested,
                strategy="positioned_fraction_r12_color_validation",
                outcome="impossible",
                reason=reason,
                cleanup_verified=True,
                evidence={
                    "fallback_authorized_for_this_item": False,
                    "item_specific_creation_attempted": False,
                    "positioned_layout_bijection_verified": True,
                    "r12_source_color_encoding": "unrepresentable_srgb8",
                    "r12_source_color_rgb": list(exc.rgb),
                },
            )
            return TextDeliveryResult(
                source_id=source_id,
                requested_representation=requested,
                final_representation=None,
                verified=False,
                attempts=[validation_attempt],
                terminal_fallback_authorized=False,
                failure_reason=reason,
            )

    ladder = _representation_ladder(requested)
    if not ladder:
        return TextDeliveryResult(
            source_id=source_id,
            requested_representation=requested,
            final_representation=None,
            verified=False,
            failure_reason=f"unsupported requested representation: {requested}",
        )

    from pdfcadcore.embedded_fonts import source_control_zero_ink_proof
    control_proof = source_control_zero_ink_proof(text_item)
    ignored = getattr(text_item, "_ignore_text_seqnos", ())
    if (control_proof is not None or ignored) and ladder != ["raster"]:
        reason = (
            "original unencoded control has no visible exact-font glyph; "
            "native text cannot preserve its control code and outlines have no drawable ink"
        )
        proof = {"original_control_zero_ink": control_proof}
        strategy = "original_control_zero_ink_structure"
        if ignored:
            reason = "PDF render mode 3 paints no glyphs for this source span"
            proof = {"ignore_text_seqnos": list(ignored)}
            strategy = "source_ignored_text_structure"
        return TextDeliveryResult(
            source_id=source_id, requested_representation=requested,
            final_representation=None, verified=False,
            terminal_fallback_authorized=True, failure_reason=reason,
            attempts=[TextDeliveryAttempt(
                source_id=source_id, requested_representation=requested,
                attempted_representation=representation,
                strategy=strategy,
                outcome="impossible", reason=reason, cleanup_verified=True,
                evidence={
                    **proof,
                    "item_specific_creation_attempted": False,
                    "source_specific_impossibility_proven": True,
                    "fallback_authorized_for_this_item": True,
                },
            ) for representation in ladder],
        )

    attempts: List[TextDeliveryAttempt] = []

    def verified_result(
        representation: str,
        attempt: TextDeliveryAttempt,
    ) -> TextDeliveryResult:
        for prior in attempts[:-1]:
            prior.superseded = True
        return TextDeliveryResult(
            source_id=source_id,
            requested_representation=requested,
            final_representation=representation,
            verified=True,
            entity_handles=list(attempt.entity_handles),
            support_entity_handles=list(attempt.support_entity_handles),
            referenced_entity_handles=list(attempt.referenced_entity_handles),
            attempts=attempts,
        )

    def unverified_result(reason: str, *, terminal: bool = False) -> TextDeliveryResult:
        return TextDeliveryResult(
            source_id=source_id,
            requested_representation=requested,
            final_representation=None,
            verified=False,
            attempts=attempts,
            terminal_fallback_authorized=terminal,
            failure_reason=reason,
        )

    if ladder == ["raster"]:
        return unverified_result(
            "requested Raster is pending a source-bound item render",
            terminal=True,
        )

    for representation in ladder:
        representation_start = len(attempts)
        if representation == "3d_text":
            attempt = _attempt_labels(
                text_item,
                msp,
                layer_name,
                requested=requested,
                source_id=source_id,
                is_r12=is_r12,
                target_app=target_app,
                librecad_executable=librecad_executable,
                dxf_version=dxf_version,
                config=config,
                extrusion_depth=getattr(config, "model3d_depth_mm", None),
            )
            attempts.append(attempt)
            if attempt.outcome == "verified":
                return verified_result("3d_text", attempt)
            if attempt.outcome != "impossible":
                return unverified_result(
                    attempt.reason
                    or "native extruded TEXT impossibility was not proven"
                )
            continue

        if representation == "labels":
            attempt = _attempt_labels(
                text_item,
                msp,
                layer_name,
                requested=requested,
                source_id=source_id,
                is_r12=is_r12,
                target_app=target_app,
                librecad_executable=librecad_executable,
                dxf_version=dxf_version,
                config=config,
                semantic_representation="labels",
            )
            attempts.append(attempt)
            if attempt.outcome == "verified":
                return verified_result("labels", attempt)
            if attempt.outcome != "impossible":
                return unverified_result(
                    attempt.reason or "Labels failed without impossibility proof"
                )
            continue

        if representation == "text":
            attempt = _attempt_labels(
                text_item,
                msp,
                layer_name,
                requested=requested,
                source_id=source_id,
                is_r12=is_r12,
                target_app=target_app,
                librecad_executable=librecad_executable,
                dxf_version=dxf_version,
                config=config,
                semantic_representation="text",
            )
            attempts.append(attempt)
            if attempt.outcome == "verified":
                return verified_result("text", attempt)
            if attempt.outcome != "impossible":
                return unverified_result(
                    attempt.reason or "Text failed without impossibility proof"
                )
            continue

        outline_attempt = _attempt_outline_entity(
            text_item,
            msp,
            layer_name,
            representation=representation,
            requested=requested,
            source_id=source_id,
            is_r12=is_r12,
            config=config,
        )
        attempts.append(outline_attempt)
        if outline_attempt.outcome == "verified":
            return verified_result(representation, outline_attempt)

        second_attempt = _attempt_outline_string(
            text_item,
            msp,
            layer_name,
            representation=representation,
            requested=requested,
            source_id=source_id,
            is_r12=is_r12,
            config=config,
        )
        attempts.append(second_attempt)
        if second_attempt.outcome == "verified":
            return verified_result(representation, second_attempt)

        representation_attempts = attempts[representation_start:]
        if not representation_attempts or any(
            attempt.outcome != "impossible" for attempt in representation_attempts
        ):
            reason = "; ".join(
                attempt.reason for attempt in representation_attempts if attempt.reason
            ) or f"{representation} failed without impossibility proof"
            return unverified_result(reason)

    failure_reason = "; ".join(
        attempt.reason for attempt in attempts if attempt.reason
    ) or "all safe representation attempts failed verification"
    if positioned_layout is None:
        return unverified_result(failure_reason, terminal=True)
    # Only the observed, item-bound empty font program opens this new route.
    # Invalid layout, runtime inventory/extraction/staging errors, and merely
    # missing font assets never prove source-representation impossibility.
    authorize_item_raster = bool(
        _positioned_empty_font_program_proven(text_item)
        and attempts
        and all(attempt.outcome == "impossible" for attempt in attempts)
        and any(
            (attempt.evidence.get("font_item_impossibility_proven") is True
             and attempt.evidence.get("font_source_xref") == text_item.font_failure.source_xref)
            or _installed_font_rejection_bound_to_item(text_item, attempt)
            for attempt in attempts
        )
    )
    for attempt in attempts:
        attempt.evidence["fallback_authorized_for_this_item"] = authorize_item_raster
    return unverified_result(
        failure_reason,
        terminal=authorize_item_raster,
    )


def build_text(
    text_item: NormalizedText,
    msp: Any,
    layer_name: str,
    config: ImportConfig,
    is_r12: bool = False,
    target_app: str = "generic",
    dxf_version: str = "R2010",
    return_delivered_kind: bool = False,
    return_delivery_result: bool = False,
    librecad_executable: Optional[str] = None,
) -> Union[int, Tuple[str, int], TextDeliveryResult]:
    """Build and verify one requested representation.

    The legacy integer and ``(kind, count)`` return forms remain available.
    New production callers should request :class:`TextDeliveryResult` and
    persist its exact handles and attempt history.
    """
    result = _build_delivery(
        text_item,
        msp,
        layer_name,
        config,
        is_r12=is_r12,
        target_app=target_app,
        librecad_executable=librecad_executable,
        dxf_version=dxf_version,
    )
    if return_delivery_result:
        return result
    if return_delivered_kind:
        return result.delivered_kind, result.count
    return result.count


def reset_text_styles() -> None:
    """Clear per-document text-style and embedded-font caches."""
    global _style_counter  # noqa: PLW0603
    _created_styles.clear()
    _embedded_cap_height_cache.clear()
    _source_cff_stem_cache.clear()
    _source_cid_stem_cache.clear()
    _source_truetype_stem_cache.clear()
    _source_program_identity_cache.clear()
    _staged_font_verification_cache.clear()
    _glyph_block_cache.clear()
    _canonical_glyph_path_cache.clear()
    _missing_cap_reference_cache.clear()
    _scaled_glyph_geometry_cache.clear()
    _source_outline_bbox_cache.clear()
    _glyph_definition_fingerprint_cache.clear()
    _librecad_lff_cache.clear()
    _style_counter = 0


__all__ = [
    "TextDeliveryAttempt",
    "TextDeliveryResult",
    "build_text",
    "reset_text_styles",
]
