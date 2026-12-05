"""Exact, in-memory font evidence recovered from one PDF page.

The catalog never searches the operating system for a similarly named font.
Raw CFF programs are directly usable by Blender.  When the free ``fontTools``
package is available, raw CFF is wrapped as deterministic OpenType and subset
TTF cmap tables are repaired from PyMuPDF text-trace glyph identities.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from hashlib import sha256
from io import BytesIO
import math
import re
import struct
from types import MappingProxyType
from typing import Mapping, Optional


_SUBSET_PREFIX = re.compile(r"^[A-Z]{6}\+")
_SAFE_POSTSCRIPT_NAME = re.compile(r"[^A-Za-z0-9._-]+")
MAX_EMBEDDED_FONT_BYTES = 64 * 1024 * 1024
MAX_EMBEDDED_FONT_GLYPHS = 65_535
MAX_EMBEDDED_FONT_TABLES = 512
MAX_EMBEDDED_FONT_WORK_UNITS = 2_000_000
_BASE14_FONT_CODES = {
    "Helvetica": "helv",
    "Helvetica-Bold": "hebo",
    "Helvetica-Oblique": "heit",
    "Helvetica-BoldOblique": "hebi",
    "Times-Roman": "tiro",
    "Times-Bold": "tibo",
    "Times-Italic": "tiit",
    "Times-BoldItalic": "tibi",
    "Courier": "cour",
    "Courier-Bold": "cobo",
    "Courier-Oblique": "coit",
    "Courier-BoldOblique": "cobi",
    "Symbol": "symb",
    "ZapfDingbats": "zadb",
}


class ExactFontSourceImpossible(ValueError):
    """The exact PDF font program cannot represent this source item."""


class ExactFontRuntimeUnavailable(RuntimeError):
    """The current free runtime cannot build the exact font asset."""


@dataclass(frozen=True)
class EmbeddedFontFailure:
    page_number: int
    span_font_name: str
    reason: str
    source_xref: Optional[int] = None
    error_type: str = ""
    detail: str = ""
    proof_category: str = ""


@dataclass(frozen=True)
class EmbeddedFontAsset:
    page_number: int
    span_font_name: str
    base_font_name: str
    source_xref: int
    resource_name: str
    source_font_type: str
    source_encoding: str
    source_format: str
    source_origin: str
    source_bytes: bytes = field(repr=False, compare=False)
    source_sha256: str
    usable_format: str
    usable_bytes: bytes = field(repr=False, compare=False)
    usable_sha256: str
    asset_id: str
    unicode_map_installed: bool = False
    units_per_em: int = 0
    ascender: int = 0
    descender: int = 0
    glyph_advances: tuple[int, ...] = field(default=(), repr=False)
    source_binding_method: str = ""
    source_program_candidates: tuple[tuple[int, str], ...] = ()
    source_inventory_format: str = ""
    source_inventory_type: str = ""
    observed_source_space_glyph_id: Optional[int] = None


def _without_subset_prefix(name: object) -> str:
    return _SUBSET_PREFIX.sub("", str(name or ""))


def _digest(data: bytes) -> str:
    return sha256(data).hexdigest()


def _validate_font_work_bounds(
    data: bytes,
    *,
    glyph_count: Optional[int] = None,
    table_count: Optional[int] = None,
    work_units: Optional[int] = None,
) -> None:
    """Reject font programs that exceed finite importer-owned work bounds."""
    byte_count = len(bytes(data or b""))
    if byte_count > int(MAX_EMBEDDED_FONT_BYTES):
        raise ExactFontSourceImpossible(
            f"embedded font size {byte_count} exceeds embedded-font byte limit "
            f"{int(MAX_EMBEDDED_FONT_BYTES)}"
        )
    if glyph_count is not None and int(glyph_count) > int(MAX_EMBEDDED_FONT_GLYPHS):
        raise ExactFontSourceImpossible(
            f"embedded font glyph count {int(glyph_count)} exceeds embedded-font "
            f"glyph limit {int(MAX_EMBEDDED_FONT_GLYPHS)}"
        )
    if table_count is not None and int(table_count) > int(MAX_EMBEDDED_FONT_TABLES):
        raise ExactFontSourceImpossible(
            f"embedded font table count {int(table_count)} exceeds embedded-font "
            f"table limit {int(MAX_EMBEDDED_FONT_TABLES)}"
        )
    if work_units is not None and int(work_units) > int(MAX_EMBEDDED_FONT_WORK_UNITS):
        raise ExactFontSourceImpossible(
            f"embedded font work estimate {int(work_units)} exceeds embedded-font "
            f"work limit {int(MAX_EMBEDDED_FONT_WORK_UNITS)}"
        )


def _fonttools_loadable(data: bytes) -> bool:
    from fontTools.ttLib import TTFont, TTLibError

    _validate_font_work_bounds(data)
    try:
        font = TTFont(BytesIO(data), lazy=False, recalcTimestamp=False)
        _validate_font_work_bounds(
            data,
            glyph_count=len(font.getGlyphOrder()),
            table_count=len(tuple(font.reader.keys())),
        )
        for tag in font.reader.keys():
            font[tag].compile(font)
        font.close()
        return True
    except (
        AssertionError,
        AttributeError,
        EOFError,
        KeyError,
        OSError,
        TTLibError,
        TypeError,
        ValueError,
        struct.error,
    ):
        return False


def _font_delivery_metrics(data: bytes) -> tuple[int, int, int, tuple[int, ...]]:
    """Return bounded metrics needed to map Blender font axes to PDF axes."""
    from fontTools.ttLib import TTFont, TTLibError

    _validate_font_work_bounds(data)
    font = None
    try:
        font = TTFont(BytesIO(data), lazy=False, recalcTimestamp=False)
        glyph_order = tuple(font.getGlyphOrder())
        _validate_font_work_bounds(
            data,
            glyph_count=len(glyph_order),
            table_count=len(tuple(font.reader.keys())),
            work_units=len(glyph_order) + len(tuple(font.reader.keys())),
        )
        units_per_em = int(font["head"].unitsPerEm)
        ascender = int(font["hhea"].ascent)
        descender = int(font["hhea"].descent)
        if not 16 <= units_per_em <= 16384:
            raise ExactFontSourceImpossible(
                f"usable font unitsPerEm is out of range: {units_per_em}"
            )
        if ascender <= descender:
            raise ExactFontSourceImpossible(
                f"usable font has invalid vertical metrics: {ascender}, {descender}"
            )
        hmtx = font["hmtx"].metrics
        advances = tuple(int(hmtx[name][0]) for name in glyph_order)
        if len(advances) != len(glyph_order) or any(value < 0 for value in advances):
            raise ExactFontSourceImpossible("usable font has invalid horizontal metrics")
        return units_per_em, ascender, descender, advances
    except ExactFontSourceImpossible:
        raise
    except (
        AssertionError,
        AttributeError,
        EOFError,
        KeyError,
        OSError,
        TTLibError,
        TypeError,
        ValueError,
        struct.error,
    ) as exc:
        raise ExactFontSourceImpossible(
            f"usable font delivery metrics are unavailable: {type(exc).__name__}: {exc}"
        ) from exc
    finally:
        if font is not None:
            font.close()


def _cff_units_per_em(font_matrix) -> int:
    try:
        scale = abs(float(font_matrix[0]))
    except (IndexError, TypeError, ValueError):
        scale = 0.001
    if not math.isfinite(scale) or scale <= 0.0:
        raise ExactFontSourceImpossible("raw CFF has no finite positive FontMatrix scale")
    units_per_em = int(round(1.0 / scale))
    if not 16 <= units_per_em <= 16384:
        raise ExactFontSourceImpossible(
            f"raw CFF unitsPerEm is out of range: {units_per_em}"
        )
    return units_per_em


def _cff_character_map(top_dict, glyph_order: list[str]) -> dict[int, str]:
    cmap: dict[int, str] = {}
    glyph_names = set(glyph_order)
    encoding = getattr(top_dict, "Encoding", None)
    if isinstance(encoding, (list, tuple)):
        for codepoint, glyph_name in enumerate(encoding):
            if glyph_name in glyph_names and glyph_name != ".notdef":
                cmap[codepoint] = glyph_name
    try:
        from fontTools.agl import toUnicode

        for glyph_name in glyph_order:
            if glyph_name == ".notdef":
                continue
            text = toUnicode(glyph_name)
            if len(text) == 1:
                cmap.setdefault(ord(text), glyph_name)
    except ImportError:
        pass
    return cmap


def _cff_to_otf_unchecked(source_bytes: bytes, base_font_name: str) -> bytes:
    from fontTools.cffLib import CFFFontSet
    from fontTools.fontBuilder import FontBuilder
    from fontTools.pens.boundsPen import BoundsPen
    from fontTools.pens.basePen import NullPen

    _validate_font_work_bounds(source_bytes)
    cff = CFFFontSet()
    cff.decompile(BytesIO(source_bytes), None, isCFF2=False)
    if not cff.topDictIndex:
        raise ExactFontSourceImpossible("raw CFF has no top dictionary")
    top = cff.topDictIndex[0]
    glyph_order = list(top.charset)
    _validate_font_work_bounds(source_bytes, glyph_count=len(glyph_order))
    if not glyph_order or glyph_order[0] != ".notdef":
        raise ExactFontSourceImpossible(
            "raw CFF has no canonical .notdef-first glyph order"
        )

    work_units = 0
    for glyph_name in glyph_order:
        char_string = top.CharStrings[glyph_name]
        bytecode = getattr(char_string, "bytecode", None)
        program = getattr(char_string, "program", None)
        work_units += len(bytecode or program or ())
        _validate_font_work_bounds(source_bytes, work_units=work_units)
    cff.desubroutinize()

    units_per_em = _cff_units_per_em(getattr(top, "FontMatrix", None))
    char_strings = {name: top.CharStrings[name] for name in glyph_order}
    metrics: dict[str, tuple[int, int]] = {}
    for glyph_name, char_string in char_strings.items():
        char_string.draw(NullPen())
        advance = int(round(float(char_string.width)))
        bounds_pen = BoundsPen(None)
        char_string.draw(bounds_pen)
        left = int(round(float(bounds_pen.bounds[0]))) if bounds_pen.bounds else 0
        metrics[glyph_name] = (advance, left)

    font_bbox = [float(v) for v in getattr(top, "FontBBox", (0, 0, 0, 0))]
    if len(font_bbox) != 4:
        font_bbox = [0.0, 0.0, 0.0, 0.0]
    descent = int(math.floor(min(font_bbox[1], 0.0)))
    ascent = int(math.ceil(max(font_bbox[3], float(units_per_em))))
    safe_name = _SAFE_POSTSCRIPT_NAME.sub("-", base_font_name).strip("-") or "EmbeddedFont"
    weight = str(getattr(top, "Weight", "Regular") or "Regular")

    builder = FontBuilder(units_per_em, isTTF=False)
    builder.font["head"].created = 2_082_844_800
    builder.font["head"].modified = 2_082_844_800
    builder.setupGlyphOrder(glyph_order)
    builder.setupCharacterMap(_cff_character_map(top, glyph_order))
    builder.setupHorizontalMetrics(metrics)
    builder.setupHorizontalHeader(ascent=ascent, descent=descent)
    builder.setupNameTable({
        "familyName": base_font_name,
        "styleName": weight,
        "uniqueFontIdentifier": f"PDF embedded {safe_name}",
        "fullName": base_font_name,
        "psName": safe_name,
        "version": "Version 1.000",
    })
    builder.setupOS2(
        sTypoAscender=ascent,
        sTypoDescender=descent,
        usWinAscent=max(ascent, 0),
        usWinDescent=max(-descent, 0),
    )
    builder.setupPost()
    private_dict = {
        key: value
        for key, value in getattr(top.Private, "rawDict", {}).items()
        if key != "Subrs"
    }
    builder.setupCFF(
        safe_name,
        {
            "FullName": base_font_name,
            "FamilyName": base_font_name,
            "Weight": weight,
            "FontBBox": font_bbox,
            "FontMatrix": list(getattr(top, "FontMatrix", (0.001, 0, 0, 0.001, 0, 0))),
            "Notice": str(getattr(top, "Notice", "") or ""),
        },
        char_strings,
        private_dict,
    )
    builder.setupDummyDSIG()
    output = BytesIO()
    builder.font.save(output, reorderTables=False)
    return output.getvalue()


def _cff_to_otf(source_bytes: bytes, base_font_name: str) -> bytes:
    """Wrap source-data parser failures without masking resource failures."""

    from fontTools.ttLib import TTLibError

    try:
        return _cff_to_otf_unchecked(source_bytes, base_font_name)
    except ExactFontSourceImpossible:
        raise
    except (
        AssertionError,
        EOFError,
        KeyError,
        OSError,
        TTLibError,
        TypeError,
        ValueError,
        struct.error,
    ) as exc:
        raise ExactFontSourceImpossible(
            f"raw CFF parse failed: {type(exc).__name__}: {exc}"
        ) from exc


def _install_pdf_unicode_cmap_unchecked(
    usable_bytes: bytes,
    unicode_to_glyph_id: Mapping[int, int],
    base_font_name: str = "EmbeddedFont",
) -> tuple[bytes, bool]:
    if not unicode_to_glyph_id:
        return usable_bytes, False
    from fontTools.ttLib import TTFont, newTable
    from fontTools.ttLib.tables._c_m_a_p import CmapSubtable

    font = TTFont(BytesIO(usable_bytes), lazy=False, recalcTimestamp=False)
    try:
        glyph_order = font.getGlyphOrder()
        existing = dict(font.getBestCmap() or {}) if "cmap" in font else {}
        for codepoint, glyph_id in unicode_to_glyph_id.items():
            if not 0 <= int(glyph_id) < len(glyph_order):
                raise ExactFontSourceImpossible(
                    f"PDF glyph id {glyph_id} outside glyph order"
                )
            existing[int(codepoint)] = glyph_order[int(glyph_id)]

        table = newTable("cmap")
        table.tableVersion = 0
        table.tables = []
        bmp = {cp: name for cp, name in existing.items() if 0 <= cp <= 0xFFFF}
        if bmp:
            subtable = CmapSubtable.newSubtable(4)
            subtable.platformID = 3
            subtable.platEncID = 1
            subtable.language = 0
            subtable.cmap = bmp
            table.tables.append(subtable)
        full = {cp: name for cp, name in existing.items() if 0 <= cp <= 0x10FFFF}
        if full:
            subtable = CmapSubtable.newSubtable(12)
            subtable.platformID = 3
            subtable.platEncID = 10
            subtable.language = 0
            subtable.cmap = full
            table.tables.append(subtable)
        if not table.tables:
            raise ExactFontSourceImpossible(
                "exact PDF Unicode-to-glyph map is empty"
            )
        font["cmap"] = table
        if "name" not in font:
            name_table = newTable("name")
            name_table.names = []
            font["name"] = name_table
        else:
            name_table = font["name"]
        existing_name_ids = {
            int(record.nameID)
            for record in name_table.names
            if str(record.toUnicode() or "").strip()
        }
        family_name = str(base_font_name or "").strip() or "EmbeddedFont"
        safe_name = (
            _SAFE_POSTSCRIPT_NAME.sub("-", family_name).strip("-")
            or "EmbeddedFont"
        )[:63]
        source_token = sha256(usable_bytes).hexdigest()[:16]
        required_names = {
            1: family_name,
            2: "Regular",
            3: f"BCS-PDFExact-{source_token}",
            4: family_name,
            5: "Version 1.000",
            6: safe_name,
        }
        for name_id, value in required_names.items():
            if name_id in existing_name_ids:
                continue
            name_table.setName(value, name_id, 3, 1, 0x0409)
            name_table.setName(value, name_id, 1, 0, 0)
        output = BytesIO()
        font.save(output, reorderTables=False)
        return output.getvalue(), True
    finally:
        font.close()


def _install_pdf_unicode_cmap(
    usable_bytes: bytes,
    unicode_to_glyph_id: Mapping[int, int],
    base_font_name: str = "EmbeddedFont",
) -> tuple[bytes, bool]:
    """Install PDF glyph identity while classifying source parse failures."""

    from fontTools.ttLib import TTLibError

    try:
        return _install_pdf_unicode_cmap_unchecked(
            usable_bytes, unicode_to_glyph_id, base_font_name
        )
    except ExactFontSourceImpossible:
        raise
    except (
        AssertionError,
        EOFError,
        KeyError,
        OSError,
        TTLibError,
        TypeError,
        ValueError,
        struct.error,
    ) as exc:
        raise ExactFontSourceImpossible(
            "embedded font cmap repair failed: "
            f"{type(exc).__name__}: {exc}"
        ) from exc


def _canonical_source_font_format(source_bytes: bytes, source_format: str) -> str:
    """Recognize name-keyed CFF bytes behind a PDF Type0 ``cid`` label.

    ``cid`` describes the PDF font container, not necessarily the extracted
    program. Only the existing single name-keyed CFF1 representation is
    qualified here; CID-keyed FDArray/ROS programs remain unsupported.
    """
    source_format = str(source_format).lower().lstrip(".")
    if source_format != "cid":
        return source_format
    _validate_font_work_bounds(source_bytes)
    if len(source_bytes) < 4 or source_bytes[0] != 1:
        raise ExactFontSourceImpossible("cid program is not raw CFF1")
    try:
        from fontTools.cffLib import CFFFontSet
    except ImportError:
        raise ExactFontRuntimeUnavailable(
            "free FontTools runtime required to qualify the cid font program"
        ) from None
    try:
        cff = CFFFontSet()
        cff.decompile(BytesIO(source_bytes), None, isCFF2=False)
        if len(cff.topDictIndex) != 1:
            raise ExactFontSourceImpossible("cid CFF program must contain exactly one font")
        top = cff.topDictIndex[0]
        if (any(key in top.rawDict for key in ("ROS", "FDArray", "FDSelect"))
                or "Private" not in top.rawDict):
            raise ExactFontSourceImpossible("CID-keyed CFF font program is unsupported")
        order = list(top.charset)
        _validate_font_work_bounds(source_bytes, glyph_count=len(order))
        if not order or order[0] != ".notdef":
            raise ExactFontSourceImpossible("cid CFF has no canonical glyph order")
    except ExactFontSourceImpossible:
        raise
    except (AssertionError, AttributeError, EOFError, IndexError, KeyError,
            OSError, TypeError, ValueError, struct.error) as exc:
        raise ExactFontSourceImpossible(
            f"cid CFF qualification failed: {type(exc).__name__}: {exc}"
        ) from exc
    return "cff"



def _usable_font(
    source_bytes: bytes,
    source_format: str,
    base_font_name: str,
    unicode_map: Mapping[int, int],
) -> tuple[str, bytes, bool]:
    _validate_font_work_bounds(source_bytes)
    source_format = source_format.lower().lstrip(".")
    source_has_cmap = (
        source_format in {"ttf", "otf"}
        and _sfnt_has_table(source_bytes, b"cmap")
    )
    if not unicode_map and not source_has_cmap:
        raise ExactFontSourceImpossible(
            "exact PDF Unicode map unavailable for font without existing cmap"
        )
    try:
        if source_format == "cff":
            usable_format = "otf"
            usable_bytes = _cff_to_otf(source_bytes, base_font_name)
        elif source_format in {"ttf", "otf"}:
            usable_format = source_format
            usable_bytes = source_bytes
        else:
            raise ExactFontSourceImpossible(
                f"unsupported embedded font format: {source_format or '<empty>'}"
            )
        usable_bytes, cmap_installed = _install_pdf_unicode_cmap(
            usable_bytes,
            unicode_map,
            base_font_name,
        )
        if not _fonttools_loadable(usable_bytes):
            raise ExactFontSourceImpossible(
                f"embedded {usable_format} font program is not loadable"
            )
        return usable_format, usable_bytes, cmap_installed
    except ImportError:
        raise ExactFontRuntimeUnavailable(
            "free FontTools runtime required to validate or repair this exact embedded font"
        ) from None


def _sfnt_has_table(data: bytes, tag: bytes) -> bool:
    if len(data) < 12:
        return False
    try:
        count = int.from_bytes(data[4:6], "big")
        for offset in range(12, 12 + count * 16, 16):
            if data[offset : offset + 4] == tag:
                return True
    except (IndexError, TypeError, ValueError):
        return False
    return False


def _font_program_name_aliases(data: bytes, source_format: str) -> set[str]:
    """Return exact family/full/PostScript names declared by an SFNT program."""

    if str(source_format).lower().lstrip(".") not in {"ttf", "otf"}:
        return set()
    from fontTools.ttLib import TTFont, TTLibError

    font = None
    try:
        font = TTFont(BytesIO(data), lazy=False, recalcTimestamp=False)
        _validate_font_work_bounds(
            data,
            glyph_count=len(font.getGlyphOrder()),
            table_count=len(tuple(font.reader.keys())),
        )
        if "name" not in font:
            return set()
        aliases = set()
        for record in font["name"].names:
            if int(record.nameID) not in {1, 4, 6, 16, 17}:
                continue
            try:
                name = _without_subset_prefix(record.toUnicode()).strip()
            except (UnicodeDecodeError, UnicodeError, ValueError):
                continue
            if name:
                aliases.add(name)
        return aliases
    except (
        AssertionError,
        AttributeError,
        EOFError,
        KeyError,
        OSError,
        TTLibError,
        TypeError,
        ValueError,
        struct.error,
    ):
        return set()
    finally:
        if font is not None:
            font.close()


def _merged_trace_glyph_map(
    aliases: set[str],
    glyph_maps: Mapping[str, Mapping[int, int]],
    ambiguous_maps: set[str],
    *,
    inventory_name: str = "",
) -> tuple[dict[int, int], tuple[str, ...]]:
    preferred = str(inventory_name or "").strip()
    if preferred and preferred in glyph_maps:
        # The PDF inventory/span name is the exact painting identity. Family
        # or PostScript aliases from the same SFNT (e.g. Arial-Bold → "Arial")
        # must not union traces that belong to a sibling embedded program.
        trace_names = (preferred,)
    else:
        trace_names = tuple(sorted(name for name in aliases if name in glyph_maps))
    if any(name in ambiguous_maps for name in trace_names):
        raise ExactFontSourceImpossible(
            "PDF Unicode maps one character to multiple glyph ids"
        )
    merged: dict[int, int] = {}
    for name in trace_names:
        for codepoint, glyph_id in glyph_maps[name].items():
            previous = merged.get(int(codepoint))
            if previous is not None and previous != int(glyph_id):
                raise ExactFontSourceImpossible(
                    "font-name aliases disagree on PDF Unicode glyph identity"
                )
            merged[int(codepoint)] = int(glyph_id)
    return merged, trace_names


def _base14_renderer_program(base_font_name: str) -> bytes:
    code = _BASE14_FONT_CODES.get(base_font_name)
    if not code:
        return b""
    try:
        import pymupdf
    except ImportError:  # pragma: no cover
        import fitz as pymupdf  # type: ignore
    return bytes(pymupdf.Font(fontname=code).buffer)


def _page_unicode_glyph_maps(
    page,
) -> tuple[dict[str, dict[int, int]], set[str], Optional[tuple[str, str]]]:
    mappings: dict[str, dict[int, int]] = {}
    ambiguous: set[str] = set()
    try:
        traces = page.get_texttrace()
    except (AttributeError, RuntimeError, TypeError, ValueError) as exc:
        return mappings, ambiguous, (type(exc).__name__, str(exc))
    for trace in traces or ():
        font_name = _without_subset_prefix(trace.get("font"))
        if not font_name:
            continue
        mapping = mappings.setdefault(font_name, {})
        for record in trace.get("chars") or ():
            try:
                codepoint, glyph_id = int(record[0]), int(record[1])
            except (IndexError, TypeError, ValueError):
                ambiguous.add(font_name)
                continue
            previous = mapping.get(codepoint)
            if previous is not None and previous != glyph_id:
                ambiguous.add(font_name)
            else:
                mapping[codepoint] = glyph_id
    return mappings, ambiguous, None


def _page_program_glyph_maps(page, source_text=None):
    """Separate identically named programs using verified character occurrences.

    The exact font buffer SHA and exact Unicode/origin occurrence must agree.
    A family name alone cannot distinguish a subset from a Form's Base14 font.
    """
    try:
        if source_text is None:
            from .primitive_extractor import _raw_text_with_source_quads

            source_text = _raw_text_with_source_quads(page)
        traces = page.get_texttrace()
    except (AttributeError, ImportError, RuntimeError, TypeError, ValueError):
        return {}, set()
    occurrences = {}
    for trace in traces or ():
        name = _without_subset_prefix(trace.get("font"))
        for record in trace.get("chars") or ():
            try:
                codepoint, glyph = int(record[0]), int(record[1])
                origin = (float(record[2][0]), float(record[2][1]))
            except (IndexError, KeyError, TypeError, ValueError):
                continue
            occurrences.setdefault((name, codepoint, *origin), []).append(glyph)
    characters = {}
    for block in source_text.get("blocks", ()):
        if block.get("type") != 0:
            continue
        for line in block.get("lines", ()):
            for span in line.get("spans", ()):
                name = _without_subset_prefix(span.get("font"))
                for char in span.get("chars", ()):
                    digest = char.get("source_font_program_sha256", "")
                    if char.get("source_font_binding_verified") is not True or not re.fullmatch(r"[0-9a-f]{64}", digest):
                        continue
                    try:
                        codepoint = int(char["source_font_character_codepoint"])
                        origin = tuple(float(v) for v in char["origin"])
                        if len(origin) != 2:
                            continue
                    except (KeyError, TypeError, ValueError):
                        continue
                    characters.setdefault((name, codepoint, *origin), []).append((digest, char))
    mappings, ambiguous = {}, set()
    for key, chars in characters.items():
        glyphs = occurrences.get(key, ())
        if len(chars) == 1 and len(glyphs) > 1 and len(set(glyphs)) == 1:
            glyphs = (glyphs[0],)
        native_synthetic = []
        if key[1] == 32:
            for _, char in chars:
                flags = char.get("source_stext_flags")
                if (char.get("c") == " " and isinstance(flags, int)
                        and not isinstance(flags, bool) and flags & 4):
                    native_synthetic.append(char)
        if native_synthetic and glyphs:
            # Native inferred spacing did not paint. A competing paint at the
            # same identity/origin cannot become its glyph, even when raw and
            # trace census counts happen to match one-to-one.
            for _, char in chars:
                char["source_font_binding_verified"] = False
                char["source_synthetic_spacing"] = False
                char.pop("source_trace_glyph_id", None)
            continue
        if len(chars) != len(glyphs) or len({digest for digest, _ in chars}) != 1:
            if len(chars) == 1 and not glyphs and native_synthetic:
                char = chars[0][1]
                # MuPDF explicitly marked this as inferred spacing, not
                # painted text. Retain its semantic gap and original quad,
                # without inventing a trace glyph ID. Host builders still
                # require the exact font's space to have no visible ink.
                char["source_synthetic_spacing"] = True
                continue
            for _, char in chars:
                # Printable characters without a complete trace occurrence
                # must not borrow a same-family program's glyph later. The
                # independently bound unencoded-control/gid0 path is separate.
                if key[1] >= 32:
                    char["source_font_binding_verified"] = False
            continue
        for (digest, char), glyph in zip(chars, glyphs, strict=True):
            codepoint = key[1]
            mapping = mappings.setdefault(digest, {})
            if codepoint in mapping and mapping[codepoint] != glyph:
                ambiguous.add(digest)
            else:
                mapping[codepoint] = glyph
                char["source_trace_glyph_id"] = glyph
    return mappings, ambiguous


def _annotation_font_records(page):
    """Inventory normal appearance resources omitted by Page.get_fonts.

    Read the original PDF object graph through MuPDF's generated wrappers.
    These records are only candidates: actual character program SHA equality
    must bind them before they can disambiguate a text item. No annotation is
    updated, flattened, or rendered into another source document.
    """
    try:
        import pymupdf as fitz
        mupdf = fitz.mupdf
        document = mupdf.PdfDocument(page.parent.this)
        records = []
        seen = set()
        work = [0]

        def visit(obj, depth=0):
            work[0] += 1
            if depth > 16 or work[0] > 2048:
                raise ValueError("annotation font resource traversal exceeds work bound")
            xref = mupdf.pdf_to_num(obj)
            if xref:
                if xref in seen:
                    return
                seen.add(xref)
            if not mupdf.pdf_is_dict(obj):
                return
            resources = mupdf.pdf_dict_gets(obj, "Resources")
            fonts = mupdf.pdf_dict_gets(resources, "Font")
            for index in range(mupdf.pdf_dict_len(fonts)):
                font = mupdf.pdf_dict_get_val(fonts, index)
                font_xref = mupdf.pdf_to_num(font)
                if font_xref <= 0:
                    continue  # extract_font requires a genuine PDF source xref.
                records.append((
                    font_xref, "", mupdf.pdf_to_name(mupdf.pdf_dict_gets(font, "Subtype")),
                    mupdf.pdf_to_name(mupdf.pdf_dict_gets(font, "BaseFont")),
                    mupdf.pdf_to_name(mupdf.pdf_dict_get_key(fonts, index)),
                    mupdf.pdf_to_name(mupdf.pdf_dict_gets(font, "Encoding")), xref,
                ))
            forms = mupdf.pdf_dict_gets(resources, "XObject")
            for index in range(mupdf.pdf_dict_len(forms)):
                visit(mupdf.pdf_dict_get_val(forms, index), depth + 1)
            if mupdf.pdf_to_name(mupdf.pdf_dict_gets(obj, "Subtype")) != "Form":
                # /AP/N may be a state dictionary whose values are Form streams.
                for index in range(mupdf.pdf_dict_len(obj)):
                    visit(mupdf.pdf_dict_get_val(obj, index), depth + 1)

        for annotation in page.annots() or ():
            obj = mupdf.pdf_load_object(document, annotation.xref)
            visit(mupdf.pdf_dict_gets(mupdf.pdf_dict_gets(obj, "AP"), "N"))
        return tuple(records)
    except (AttributeError, ImportError, RuntimeError, TypeError, ValueError):
        # Older bindings cannot prove the extra inventory. Character matching
        # then stays unavailable; it must not substitute an installed font.
        return ()


class EmbeddedFontCatalog:
    def __init__(self, page_number: int, assets, failures, candidates=(),
                 program_failures=()) -> None:
        self.page_number = int(page_number)
        self._assets = MappingProxyType(dict(assets))
        self._failures = MappingProxyType(dict(failures))
        self._candidates = tuple(candidates) or tuple(self._assets.values())
        failed = {}
        for digest, failure in program_failures:
            if not re.fullmatch(r"[0-9a-f]{64}", digest):
                raise ValueError("Invalid failed source-font program digest")
            failed.setdefault(digest, []).append(failure)
        self._program_failures = MappingProxyType({
            digest: tuple(dict.fromkeys(rows)) for digest, rows in failed.items()
        })
        self._source_programs = frozenset(
            {a.source_sha256 for a in self._candidates} | set(self._program_failures)
        )
        self._empty_space_proofs = {}
        self._source_space_glyph_ids = MappingProxyType({})

    def _observed_source_space_is_empty(self, asset):
        """Use only an original-program-bound painted space's exact glyph ID."""
        glyph_id = self._source_space_glyph_ids.get(asset.source_sha256)
        if (not isinstance(glyph_id, int) or isinstance(glyph_id, bool)
                or not 0 <= glyph_id < MAX_EMBEDDED_FONT_GLYPHS
                or str(asset.source_format).lower().lstrip(".") not in {"ttf", "otf"}):
            return False
        from fontTools.ttLib import TTFont
        from fontTools.pens.boundsPen import BoundsPen

        _validate_font_work_bounds(asset.source_bytes)
        with TTFont(BytesIO(asset.source_bytes), lazy=False) as font:
            order = font.getGlyphOrder()
            _validate_font_work_bounds(asset.source_bytes, glyph_count=len(order))
            if glyph_id >= len(order):
                return False
            name = order[glyph_id]
            glyphs = font.getGlyphSet()
            pen = BoundsPen(glyphs)
            glyphs[name].draw(pen)
            advance = float(font["hmtx"].metrics[name][0])
            return pen.bounds is None and math.isfinite(advance) and advance >= 0

    def _original_space_is_empty(self, asset):
        digest = asset.source_sha256
        # Bind a cached proof to immutable original bytes as well as their claim.
        # A different program must never reuse a same-digest cached assertion.
        key = (digest, bytes(asset.source_bytes))
        if key not in self._empty_space_proofs:
            verified = False
            try:
                from fontTools.ttLib import TTFont, TTLibError
                from fontTools.pens.boundsPen import BoundsPen
            except ImportError:
                self._empty_space_proofs[key] = False
                return False
            try:
                if _digest(asset.source_bytes) != digest:
                    self._empty_space_proofs[key] = False
                    return False
                src_format = str(asset.source_format).lower().lstrip(".")
                original = b""
                if src_format == "cff":
                    # Wrap only the original CFF encoding/charstrings. The
                    # general usable-font path requires a PDF Unicode census
                    # for raw CFF, which an unpainted synthetic space lacks.
                    original = _cff_to_otf(asset.source_bytes, asset.base_font_name)
                elif src_format in {"ttf", "otf"} and _sfnt_has_table(
                    asset.source_bytes, b"cmap"
                ):
                    _, original, _ = _usable_font(
                        asset.source_bytes, asset.source_format, asset.base_font_name, {}
                    )
                name = None
                if original:
                    with TTFont(BytesIO(original), lazy=False) as font:
                        name = (font.getBestCmap() or {}).get(32) if "cmap" in font else None
                        if name:
                            glyphs = font.getGlyphSet()
                            pen = BoundsPen(glyphs)
                            glyphs[name].draw(pen)
                            advance = float(font["hmtx"].metrics[name][0])
                            verified = pen.bounds is None and math.isfinite(advance) and advance >= 0
                if not name:
                    # CIDFontType2 and symbolic subsets can omit a cmap table or
                    # Unicode space cmap while the PDF's actual painted-space
                    # occurrence identifies its original glyph. Never use a
                    # repaired cmap, family name, or synthetic spacing flag as
                    # that identity proof.
                    verified = self._observed_source_space_is_empty(asset)
            except (AssertionError, AttributeError, EOFError, ImportError, IndexError,
                    KeyError, OSError, RuntimeError, TTLibError, TypeError, ValueError,
                    struct.error):
                pass
            self._empty_space_proofs[key] = verified
        return self._empty_space_proofs[key]

    @property
    def assets(self) -> tuple[EmbeddedFontAsset, ...]:
        return tuple(self._assets.values())

    @property
    def failures(self) -> tuple[EmbeddedFontFailure, ...]:
        return tuple(self._failures.values())

    def for_span(self, span_font_name: str) -> Optional[EmbeddedFontAsset]:
        return self._assets.get(str(span_font_name or ""))

    def resolve_span(self, span_font_name: str, characters):
        """Bind a complete original TextPage occurrence census to PDF bytes.

        Family names cannot distinguish complementary subsets. The renderer's
        actual character font buffer can: its SHA must equal an extracted PDF
        program. A repeated resource for identical bytes is a candidate set,
        never a claim that one particular resource invocation was recovered.
        Older wrappers retain the established unique-name path; they cannot
        resolve a name already proved ambiguous.
        """
        name = str(span_font_name or "")
        original_failure = self.failure_for_span(name)
        empty_absence = (
            original_failure.page_number == self.page_number
            and original_failure.reason == "embedded_font_asset_build_failed"
            and original_failure.proof_category == "source_specific_impossibility"
            and original_failure.detail == "embedded font stream is empty"
            and type(original_failure.source_xref) is int
            and original_failure.source_xref > 0
            and not any(f.span_font_name == name
                        for rows in self._program_failures.values() for f in rows)
        )
        type3_absence = (
            name in self._failures
            and original_failure.page_number == self.page_number
            and original_failure.span_font_name == name
            and original_failure.reason == "embedded_type3_font_program_unavailable"
            and original_failure.proof_category == "source_specific_impossibility"
        )
        chars = tuple(characters or ())
        hashes = tuple(str(c.get("source_font_program_sha256", "")) for c in chars)
        if empty_absence and not any(digest in self._source_programs for digest in hashes):
            # A proved empty stream is independently absent even when ActualText
            # prevents a complete glyph census for the renderer substitute. It
            # must never override a program actually present in this catalog.
            return None, original_failure
        if not any(hashes):
            asset = self.for_span(name)
            if (asset is None and self._program_failures
                    and not (empty_absence or type3_absence)):
                # A failed embedded program is present, but these characters
                # do not identify it. Names cannot turn that into font absence
                # or borrow another program's affirmative failure.
                return None, EmbeddedFontFailure(
                    self.page_number, name, "incomplete_source_font_character_binding",
                    proof_category="source_font_binding_unverified_for_item",
                )
            return asset, None if asset else self.failure_for_span(name)
        reason = ""
        if not chars or not all(
            re.fullmatch(r"[0-9a-f]{64}", digest)
            and c.get("source_font_binding_verified") is True
            for c, digest in zip(chars, hashes, strict=True)
        ):
            reason = "incomplete_source_font_character_binding"
        elif len(set(hashes)) != 1:
            reason = "mixed_source_font_programs_in_span"
        matches = tuple(a for a in self._candidates if hashes and a.source_sha256 == hashes[0])
        failed = self._program_failures.get(hashes[0], ()) if hashes else ()
        if not reason and failed:
            if matches or len(failed) != 1:
                reason = "ambiguous_source_font_program_failure"
            else:
                failure = failed[0]
                if (failure.page_number != self.page_number
                        or type(failure.source_xref) is not int
                        or failure.source_xref <= 0
                        or failure.reason != "embedded_font_asset_build_failed"):
                    reason = "source_font_failure_identity_unverified"
                else:
                    # The original character program equals the extracted PDF
                    # bytes even when its asset could not be built. Retain the
                    # actual failure category and xref; only the occurrence's
                    # observed spelling changes, never its font identity.
                    return None, replace(failure, span_font_name=name)
        if not reason and not matches:
            reason = "source_character_font_program_not_in_pdf_inventory"
        if not reason and len({a.asset_id for a in matches}) != 1:
            reason = "ambiguous_source_font_program_delivery"
        if reason:
            return None, EmbeddedFontFailure(
                self.page_number, name, reason,
                proof_category="source_font_binding_unverified_for_item",
            )
        synthetic = tuple(c for c in chars if c.get("source_synthetic_spacing") is True)
        if synthetic and not self._original_space_is_empty(matches[0]):
            for char in synthetic:
                char["source_synthetic_spacing"] = False
                char["source_font_binding_verified"] = False
            return None, EmbeddedFontFailure(
                self.page_number, name, "synthetic_space_zero_ink_unverified",
                proof_category="source_font_binding_unverified_for_item",
            )
        raw_observed_space_gid = self._source_space_glyph_ids.get(matches[0].source_sha256)
        observed_space_gid = (
            raw_observed_space_gid
            if (isinstance(raw_observed_space_gid, int)
                and not isinstance(raw_observed_space_gid, bool)
                and 0 <= raw_observed_space_gid < MAX_EMBEDDED_FONT_GLYPHS)
            else None
        )
        candidates = tuple(sorted({(a.source_xref, a.resource_name) for a in matches}))
        return replace(
            matches[0], span_font_name=name,
            source_binding_method="original_textpage_character_program_sha256",
            source_program_candidates=candidates,
            observed_source_space_glyph_id=observed_space_gid,
        ), None

    def failure_for_span(self, span_font_name: str) -> EmbeddedFontFailure:
        name = str(span_font_name or "")
        specific = self._failures.get(name)
        if specific is not None:
            return specific
        page_failure = self._failures.get("")
        if page_failure is not None:
            return replace(page_failure, span_font_name=name)
        return EmbeddedFontFailure(
            self.page_number,
            name,
            "no_exact_embedded_font_match",
            proof_category="source_font_absent_for_item",
        )

    @classmethod
    def from_page(cls, page, page_number: int, source_text=None) -> "EmbeddedFontCatalog":
        assets: dict[str, EmbeddedFontAsset] = {}
        failures: dict[str, EmbeddedFontFailure] = {}
        candidates: list[EmbeddedFontAsset] = []
        program_failures = []
        ambiguous_names: set[str] = set()
        ambiguous_exact_names: set[str] = set()
        glyph_maps, ambiguous_maps, trace_failure = _page_unicode_glyph_maps(page)
        program_maps, ambiguous_programs = _page_program_glyph_maps(page, source_text)
        try:
            page_records = tuple(page.get_fonts(full=True))
            records = page_records + _annotation_font_records(page)
        except (AttributeError, OSError, RuntimeError, TypeError, ValueError) as exc:
            failures[""] = EmbeddedFontFailure(
                int(page_number), "", "page_font_inventory_failed", None,
                type(exc).__name__, str(exc),
                "runtime_inventory_unavailable_for_item",
            )
            return cls(page_number, assets, failures)
        if not records and trace_failure is not None:
            error_type, detail = trace_failure
            failures[""] = EmbeddedFontFailure(
                int(page_number), "", "page_text_trace_inventory_failed", None,
                error_type, detail,
                "runtime_inventory_unavailable_for_item",
            )
            return cls(page_number, assets, failures)

        document = getattr(page, "parent", None)
        for record_index, record in enumerate(records):
            try:
                source_type_hint = str(record[2] or "").strip()
                if source_type_hint.lower() == "type3":
                    # A Type3 font never has an extractable font program: its
                    # glyphs are PDF content streams, not a TTF/CFF payload.
                    # Valid Type3 inventories may still carry an object xref
                    # while BaseFont is empty and only a resource name is
                    # available. The xref identifies PDF content streams, not
                    # an extractable font program; sending such records through
                    # font extraction misclassifies valid input as corrupt.
                    observed_names = []
                    # PyMuPDF reports such a span as "Type3 (<xref> 0 R)"; that
                    # synthetic span name must be observed or the text item
                    # never matches any recorded failure.
                    synthetic_type3_name = (
                        "Type3 (%d 0 R)" % record[0]
                        if isinstance(record[0], int)
                        else ""
                    )
                    for observed_name in (
                        synthetic_type3_name,
                        _without_subset_prefix(record[3]).strip(),
                        str(record[4] or "").strip(),
                    ):
                        if observed_name and observed_name not in observed_names:
                            observed_names.append(observed_name)
                    if not observed_names:
                        raise ValueError(
                            "Type3 font inventory record has no exact observed name"
                        )
                    for observed_name in observed_names:
                        failures[observed_name] = EmbeddedFontFailure(
                            int(page_number),
                            observed_name,
                            "embedded_type3_font_program_unavailable",
                            None,
                            "ExactFontSourceImpossible",
                            "PDF Type3 resource has no extractable font program",
                            "source_specific_impossibility",
                        )
                    continue
                xref = int(record[0])
                source_format = str(record[1] or "").lower().lstrip(".")
                source_type = str(record[2] or "")
                source_inventory_format = source_format
                source_inventory_type = source_type
                base_name = _without_subset_prefix(record[3])
                resource_name = str(record[4] or "")
                source_encoding = str(record[5] or "")
            except (IndexError, TypeError, ValueError) as exc:
                failures[""] = EmbeddedFontFailure(
                    int(page_number), "", "invalid_page_font_record", None,
                    type(exc).__name__, str(exc),
                    "source_inventory_invalid_for_page",
                )
                return cls(page_number, {}, failures)
            if document is None or not hasattr(document, "extract_font"):
                failures[base_name] = EmbeddedFontFailure(
                    int(page_number), base_name, "source_document_unavailable", xref,
                    "SourceDocumentUnavailable",
                    "PDF page parent does not expose extract_font",
                    proof_category="runtime_source_document_unavailable_for_item",
                )
                continue

            if trace_failure is not None:
                error_type, detail = trace_failure
                failures[base_name] = EmbeddedFontFailure(
                    int(page_number), base_name,
                    "page_text_trace_inventory_failed", xref,
                    error_type, detail,
                    "runtime_inventory_unavailable_for_item",
                )
                continue

            try:
                extracted_name, extracted_format, extracted_type, data = (
                    document.extract_font(xref)
                )
            except (OSError, RuntimeError, TypeError, ValueError) as exc:
                failures[base_name] = EmbeddedFontFailure(
                    int(page_number), base_name,
                    "embedded_font_asset_build_failed", xref,
                    type(exc).__name__, str(exc),
                    "runtime_source_font_extraction_unavailable_for_item",
                )
                continue

            source_sha = ""
            try:
                source_bytes = bytes(data)
                source_origin = "embedded_pdf_font"
                if not source_bytes:
                    source_bytes = _base14_renderer_program(base_name)
                    if not source_bytes:
                        raise ExactFontSourceImpossible(
                            "embedded font stream is empty"
                        )
                    source_origin = "pdf_base14_renderer_font"
                    extracted_format = "cff"
                    extracted_type = "Base14 renderer Type1"
                source_sha = _digest(source_bytes)
                source_format = _canonical_source_font_format(
                    source_bytes, extracted_format or source_format
                )
                extracted_base = _without_subset_prefix(extracted_name)
                name_aliases = {base_name}
                name_aliases.update(
                    _font_program_name_aliases(source_bytes, source_format)
                )
                if extracted_base and extracted_base not in name_aliases:
                    raise ExactFontSourceImpossible(
                        f"font inventory/extraction identity mismatch: {base_name!r} != {extracted_base!r}"
                    )
                if extracted_base:
                    name_aliases.add(extracted_base)
                source_type = str(extracted_type or source_type)
                if source_sha in ambiguous_programs:
                    raise ExactFontSourceImpossible(
                        "PDF Unicode maps one character to multiple glyph ids in its source program"
                    )
                if source_sha in program_maps:
                    unicode_map = program_maps[source_sha]
                    trace_names = (
                        (base_name,) if base_name in glyph_maps
                        else tuple(sorted(name for name in name_aliases if name in glyph_maps))
                    )
                else:
                    unicode_map, trace_names = _merged_trace_glyph_map(
                        name_aliases,
                        glyph_maps,
                        ambiguous_maps,
                        inventory_name=base_name,
                    )
                usable_format, usable_bytes, cmap_installed = _usable_font(
                    source_bytes,
                    source_format,
                    base_name,
                    unicode_map,
                )
                source_sha = _digest(source_bytes)
                usable_sha = _digest(usable_bytes)
                units_per_em, ascender, descender, glyph_advances = (
                    _font_delivery_metrics(usable_bytes)
                )
                asset = EmbeddedFontAsset(
                    page_number=int(page_number),
                    span_font_name=base_name,
                    base_font_name=base_name,
                    source_xref=xref,
                    resource_name=resource_name,
                    source_font_type=source_type,
                    source_encoding=source_encoding,
                    source_format=source_format,
                    source_origin=source_origin,
                    source_bytes=source_bytes,
                    source_sha256=source_sha,
                    usable_format=usable_format,
                    usable_bytes=usable_bytes,
                    usable_sha256=usable_sha,
                    asset_id=f"sha256:{usable_sha}",
                    unicode_map_installed=cmap_installed,
                    units_per_em=units_per_em,
                    ascender=ascender,
                    descender=descender,
                    glyph_advances=glyph_advances,
                    source_inventory_format=source_inventory_format,
                    source_inventory_type=source_inventory_type,
                )
            except ExactFontSourceImpossible as exc:
                failures[base_name] = EmbeddedFontFailure(
                    int(page_number), base_name, "embedded_font_asset_build_failed",
                    xref, type(exc).__name__, str(exc),
                    "source_specific_impossibility",
                )
                if source_sha:
                    program_failures.append((source_sha, failures[base_name]))
                continue
            except ExactFontRuntimeUnavailable as exc:
                failures[base_name] = EmbeddedFontFailure(
                    int(page_number), base_name, "embedded_font_asset_build_failed",
                    xref, type(exc).__name__, str(exc),
                    "runtime_capability_unavailable_for_item",
                )
                if source_sha:
                    program_failures.append((source_sha, failures[base_name]))
                continue
            except struct.error as exc:
                # fontTools unpacks fixed-width headers with struct; a truncated or
                # corrupt table raises struct.error, which derives from Exception and
                # not ValueError. That is a malformed source program for this item,
                # exactly like the fontTools AssertionError case -- never a reason to
                # abort text extraction for the whole page.
                failures[base_name] = EmbeddedFontFailure(
                    int(page_number), base_name, "embedded_font_asset_build_failed",
                    xref, type(exc).__name__, str(exc),
                    "source_specific_impossibility",
                )
                if source_sha:
                    program_failures.append((source_sha, failures[base_name]))
                continue
            except (AttributeError, ImportError, OSError, RuntimeError) as exc:
                failures[base_name] = EmbeddedFontFailure(
                    int(page_number), base_name, "embedded_font_asset_build_failed",
                    xref, type(exc).__name__, str(exc),
                    "runtime_capability_unavailable_for_item",
                )
                if source_sha:
                    program_failures.append((source_sha, failures[base_name]))
                continue
            delivery_names = trace_names or (base_name,)
            candidates.append(asset)
            if record_index >= len(page_records):
                # The extra AP inventory is only usable with the original
                # character program proof, never a new name-only fallback.
                continue
            for delivery_name in delivery_names:
                previous = assets.get(delivery_name)
                if previous is not None and previous.asset_id != asset.asset_id:
                    previous_is_exact = previous.base_font_name == delivery_name
                    current_is_exact = base_name == delivery_name
                    if previous_is_exact and not current_is_exact:
                        # An exact PDF inventory name outranks a weaker internal
                        # family/full-name alias from another embedded program.
                        continue
                    if current_is_exact and not previous_is_exact:
                        assets[delivery_name] = replace(
                            asset, span_font_name=delivery_name
                        )
                        ambiguous_names.discard(delivery_name)
                        failures.pop(delivery_name, None)
                        continue
                    if previous_is_exact and current_is_exact:
                        ambiguous_exact_names.add(delivery_name)
                    assets.pop(delivery_name, None)
                    ambiguous_names.add(delivery_name)
                    failures[delivery_name] = EmbeddedFontFailure(
                        int(page_number), delivery_name,
                        "ambiguous_exact_embedded_font_match", xref,
                        proof_category="source_font_ambiguous_for_item",
                    )
                    continue
                if delivery_name in ambiguous_exact_names:
                    # Distinct exact inventory programs are conclusive
                    # ambiguity. Repeating either program later cannot make
                    # the source name exact again.
                    continue
                if (
                    delivery_name in ambiguous_names
                    and base_name != delivery_name
                ):
                    # Do not let a later weak alias silently resurrect a name
                    # already proven ambiguous by distinct font programs.
                    continue
                if base_name == delivery_name:
                    ambiguous_names.discard(delivery_name)
                assets[delivery_name] = replace(
                    asset, span_font_name=delivery_name
                )
                failures.pop(delivery_name, None)
            if base_name not in ambiguous_names:
                failures.pop(base_name, None)
        catalog = cls(page_number, assets, failures, candidates, program_failures)
        source_digests = {asset.source_sha256 for asset in candidates}
        catalog._source_space_glyph_ids = MappingProxyType({
            digest: mapping[32]
            for digest, mapping in program_maps.items()
            if digest in source_digests and digest not in ambiguous_programs
            and 32 in mapping
            and isinstance(mapping[32], int) and not isinstance(mapping[32], bool)
            and 0 <= mapping[32] < MAX_EMBEDDED_FONT_GLYPHS
        })
        return catalog


def source_control_zero_ink_proof(text_item):
    """Prove an original unencoded control paints an empty exact glyph zero.

    This is not a whitespace rule. Missing IDs, changed programs, a visible
    .notdef box, incomplete occurrence evidence, or ordinary visible text all
    remain unverified. The original semantic control and advance are retained.
    """
    text = str(getattr(text_item, "text", "") or "")
    layout = tuple(getattr(text_item, "source_char_layout", ()) or ())
    asset = getattr(text_item, "font_asset", None)
    if (not text or any(ord(c) >= 32 for c in text) or not layout
            or "".join(c.text for c in layout) != text or asset is None
            or asset.source_binding_method != "original_textpage_character_program_sha256"
            or _digest(asset.source_bytes) != asset.source_sha256
            or _digest(asset.usable_bytes) != asset.usable_sha256):
        return None
    if not all(
        c.glyph_id == 0 and c.source_glyph_trace_codepoint == 0xFFFD
        and c.source_font_binding_verified
        and c.source_font_program_sha256 == asset.source_sha256
        and c.source_font_character_codepoint == ord(c.text)
        and all(math.isfinite(v) for v in c.source_origin_pdf)
        and math.isfinite(c.advance_width) and c.advance_width >= 0
        for c in layout
    ):
        return None
    try:
        from fontTools.ttLib import TTFont
        from fontTools.pens.boundsPen import BoundsPen
        _validate_font_work_bounds(asset.source_bytes)
        if asset.source_format == "cff":
            from fontTools.cffLib import CFFFontSet
            cff = CFFFontSet()
            cff.decompile(BytesIO(asset.source_bytes), None, isCFF2=False)
            top = cff.topDictIndex[0]
            source_name = top.charset[0]
            source_pen = BoundsPen(top.CharStrings)
            top.CharStrings[source_name].draw(source_pen)
            if source_pen.bounds is not None:
                return None
        else:
            with TTFont(BytesIO(asset.source_bytes), lazy=False) as source_font:
                source_name = source_font.getGlyphOrder()[0]
                source_glyphs = source_font.getGlyphSet()
                source_pen = BoundsPen(source_glyphs)
                source_glyphs[source_name].draw(source_pen)
                if source_pen.bounds is not None:
                    return None
        with TTFont(BytesIO(asset.usable_bytes), lazy=False) as font:
            name = font.getGlyphOrder()[0]
            glyphs = font.getGlyphSet()
            pen = BoundsPen(glyphs)
            glyphs[name].draw(pen)
            if pen.bounds is not None:
                return None
    except (AttributeError, ImportError, IndexError, KeyError, OSError, RuntimeError, TypeError, ValueError):
        return None
    return {
        "schema": "bcs.original_control_zero_ink/1",
        "source_program_sha256": asset.source_sha256,
        "usable_program_sha256": asset.usable_sha256,
        "source_program_candidates": [list(c) for c in asset.source_program_candidates],
        "glyph_id": 0, "glyph_name": name, "glyph_bounds": None,
        "original_glyph_name": source_name, "original_glyph_bounds": None,
        "original_character_count": len(layout),
        "characters": [{
            "codepoint": ord(c.text), "trace_codepoint": c.source_glyph_trace_codepoint,
            "origin_pdf": list(c.source_origin_pdf), "advance_width": c.advance_width,
        } for c in layout],
    }


__all__ = ["EmbeddedFontAsset", "EmbeddedFontCatalog", "EmbeddedFontFailure"]
