# -*- coding: utf-8 -*-
# dimension_parser.py — Structured dimension parsing
# BlueCollar Systems — BUILT. NOT BOUGHT.
from __future__ import annotations
import re
from .length_reader import find_inches, find_metric, plain_marks, read_bare, read_length
from .primitives import ParsedDimension

MM_PER_INCH = 25.4


def parse(text: str) -> ParsedDimension:
    raw = text
    s = _normalize(raw)
    result = ParsedDimension(raw_text=raw, normalized_text=s)

    qty = _extract_qty(s)
    if qty:
        result.quantity = qty

    # Slot
    m = re.search(r'(\d+(?:\.\d+)?(?:\s*/\s*\d+)?)\s*"?\s*[xX\u00D7]\s*(\d+(?:\.\d+)?(?:\s+\d+\s*/\s*\d+)?(?:\s*/\s*\d+)?)\s*"?\s*(?:SLOT|SSL|LSL)', s, re.I)
    if m:
        w, l = _parse_token(m.group(1)), _parse_token(m.group(2))
        if w and l:
            result.kind, result.value = "slot", {"width": w*MM_PER_INCH, "length": l*MM_PER_INCH}
            result.units, result.confidence = "mm", 0.95
            return result

    # Diameter
    if re.search(r'\u00D8|DIA\b|HOLE', s, re.I):
        clean = re.sub(r'\u00D8|DIA\b|HOLE\b|\(\d+\)|\d+\s*[-xX]\s*', ' ', s, flags=re.I).strip()
        v = _parse_token(clean)
        if v is not None:
            result.kind, result.value = "diameter", v * MM_PER_INCH
            result.units, result.confidence = "mm", 0.95
            return result

    # The whole text is one length: 10'-6 1/2", 10ft-6in, 3,200 mm
    whole = read_length(s, shorthand=False).inches
    if whole is not None:
        # 4-13/16 is four holes, but 4-13/16" is one length
        result.quantity = None
        result.kind, result.value = "linear", whole * MM_PER_INCH
        result.units, result.confidence = "mm", 0.95
        return result

    # One length inside a note. A part of a number is never read as the whole.
    v = find_metric(s)
    if v is not None:
        result.kind, result.value = "linear", v * MM_PER_INCH
        result.units, result.confidence = "mm", 0.90
        return result

    # Inches: a fraction with no mark, or an inch mark at the start of a note
    v = read_bare(s).inches if "/" in s and not qty else None
    # 3/4" = 1'-0" is a scale, not a length
    if v is None and not re.search(r"=\s*[0-9]", s):
        v = find_inches(s, at_start=True)
    if v is not None:
        result.kind, result.value = "linear", v * MM_PER_INCH
        result.units, result.confidence = "mm", 0.85
        return result

    # Scale
    m = re.search(r'(\d+)\s*:\s*(\d+)', s)
    if m:
        result.kind, result.value = "scale", {"ratio": [float(m.group(1)), float(m.group(2))]}
        result.confidence = 0.80
        return result

    result.confidence = 0.1
    result.warnings.append("Could not parse")
    return result


def _normalize(t):
    return re.sub(r'DIA\.?', 'DIA', plain_marks(t), flags=re.I)


def _extract_qty(s):
    m = re.match(r'\s*\((\d+)\)', s) or re.match(r'\s*(\d+)\s*[-xX]\s*(?:\u00D8|\d)', s)
    return int(m.group(1)) if m else None


def _parse_token(s):
    """Inches from 13/16, 1 1/4 or 13/16". A number with no unit is inches."""
    s = (s or "").strip()
    whole = read_length(s, shorthand=False).inches
    return whole if whole is not None else read_bare(s.rstrip('"\'')).inches
