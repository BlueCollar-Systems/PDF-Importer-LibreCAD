# -*- coding: utf-8 -*-
"""Detect drawing scale from title-block and page text."""

from __future__ import annotations

import re
from typing import Optional

from .dimension_parser import parse as parse_dimension
from .primitives import PageData, ResolvedScale

MM_PER_INCH = 25.4

_SCALE_LABEL = re.compile(r"\b(SCALE|SC\.?|SCL\.?)\b", re.I)
_ARCH_SCALE = re.compile(
    r'(?<![@\w./\-xX\u00D7])'
    r'(\d+(?:\s*[- ]\s*\d+\s*/\s*\d+|\s*/\s*\d+|\.\d+)?)\s*'
    r'(["\u2033]|IN\.?|INCH(?:ES)?)?\s*=\s*(.+)',
    re.I,
)
_RATIO_SCALE = re.compile(r"\b(\d+)\s*:\s*(\d+)\b")
# A repeat's two operands are lengths. Limit the match to those lengths so a
# separate drawing scale appearing later in the same text run remains visible.
_LENGTH_NUMBER = r"(?:\d+(?:\s+|\s*-\s*)\d+\s*/\s*\d+|\d+\s*/\s*\d+|\d+(?:\.\d+)?)"
_INCH_MARK = r'(?:"|\u2033|(?:inches|inch|in)\b\.?)'
_FOOT_MARK = r"(?:'|\u2032|(?:feet|foot|ft)\b\.?)"
# Where feet are followed by inches, a dash can stand in for the inch mark.
_AFTER_FEET = (
    rf"(?:\s*[-\u2013]\s*{_LENGTH_NUMBER}(?:\s*{_INCH_MARK})?"
    rf"|\s+{_LENGTH_NUMBER}\s*{_INCH_MARK})"
)
_LENGTH = rf"{_LENGTH_NUMBER}(?:\s*(?:{_FOOT_MARK}{_AFTER_FEET}?|{_INCH_MARK}))?"
_SPACING_EQUATION = re.compile(
    r"(?:[,;]\s*)?\(?(?<!\w)\d+(?:\.\d+)?\)?\s*"
    r"(?:[A-Z][A-Z.]*(?![A-Z.])\s*){0,3}?"
    rf"(?:@|[xX\u00D7])\s*{_LENGTH}\s*(?:O\.?\s*C\.?\s*)?=\s*{_LENGTH}",
    re.I,
)
_DATE_TOKEN = re.compile(
    r"(?<!\d)\d{1,2}\s*[/\-]\s*\d{1,2}\s*[/\-]\s*\d{2,4}(?!\d)",
    re.I,
)
_CLOCK_TIME = re.compile(
    r"(?<!\d)(?:"
    r"\d{1,2}\s*:\s*\d{2}\s*:\s*\d{2}(?:\s*(?:AM|PM)\b)?|"
    r"\d{1,2}\s*:\s*\d{2}\s*(?:AM|PM)\b"
    r")",
    re.I,
)


def _without_temporal_context(raw: str) -> str:
    """Remove dates, clock times, and structural spacing equations before scale parsing.

    A title block's issue date and clock time often sit in the same high-score
    region as its real scale, and stair/picket spacing callouts such as
    ``10@11=9'-2`` or ``8 SP @ 4"=2'-8"`` resemble architectural scale equations.
    Removing only those substrings retains a real scale in the same text item.
    """

    without_dates = _DATE_TOKEN.sub(" ", raw)
    without_clocks = _CLOCK_TIME.sub(" ", without_dates)
    return _SPACING_EQUATION.sub(" ", without_clocks).strip()


def _parse_arch_inches(token: str) -> Optional[float]:
    if not token:
        return None
    s = token.strip().rstrip('"\'\u2032\u2033')
    m = re.match(r"(\d+)\s*[- ]\s*(\d+)\s*/\s*(\d+)$", s)
    if m and int(m.group(3)) != 0:
        return float(m.group(1)) + float(m.group(2)) / float(m.group(3))
    m = re.match(r"(\d+)\s*/\s*(\d+)$", s)
    if m and int(m.group(2)) != 0:
        return float(m.group(1)) / float(m.group(2))
    m = re.match(r"(\d+(?:\.\d+)?)$", s)
    if m:
        return float(m.group(1))
    return None


def _parse_feet_inches_token(token: str) -> Optional[float]:
    if not token:
        return None
    s = token.strip().upper().rstrip('"\'')
    m = re.match(
        r"(\d+(?:\.\d+)?)\s*(?:'|\u2032|FT|FEET)?\s*[-\u2013]?\s*"
        r"(\d+(?:\.\d+)?)?\s*(?:(\d+)\s*/\s*(\d+))?\s*(?:\"|\u2033|IN|INCH|INCHES)?\s*$",
        s,
    )
    if m:
        feet = float(m.group(1))
        inches = float(m.group(2)) if m.group(2) else 0.0
        if m.group(3) and m.group(4) and int(m.group(4)) != 0:
            inches += float(m.group(3)) / float(m.group(4))
        return feet * 12.0 + inches
    return _parse_arch_inches(s)


def _factor_from_arch_match(raw: str) -> Optional[tuple[float, float]]:
    m = _ARCH_SCALE.search(raw)
    if not m:
        return None
    paper_tok = m.group(1)
    paper_unit = m.group(2)
    real_tok = m.group(3)
    # Require explicit paper-side unit, fraction, or scale keyword so bare
    # non-scale equations (e.g. "11 = 9'-2" or "L=9'-2") are never guessed.
    if not paper_unit and "/" not in paper_tok and not _SCALE_LABEL.search(raw):
        return None
    paper_in = _parse_arch_inches(paper_tok)
    real_in = _parse_feet_inches_token(real_tok)
    if paper_in and real_in and paper_in > 0:
        return real_in / paper_in, 0.88
    return None


def _factor_from_parsed(parsed) -> Optional[tuple[float, float]]:
    if parsed.kind != "scale" or parsed.value is None:
        return None
    value = parsed.value
    if isinstance(value, dict) and "ratio" in value:
        num, den = value["ratio"]
        if num <= 0 or den <= 0:
            return None
        # 1:50 on paper => multiply drawing by den/num to reach real size.
        return den / num, 0.75
    if isinstance(value, dict) and "from" in value and "to" in value:
        paper_in = _parse_arch_inches(str(value["from"]))
        real_in = _parse_arch_inches(str(value["to"]))
        if paper_in and real_in and paper_in > 0:
            return real_in / paper_in, 0.85
    return None


def _titleblock_score(page: PageData, insertion: tuple[float, float]) -> float:
    x, y = insertion
    score = 0.0
    if y <= page.height * 0.35:
        score += 0.35
    if x >= page.width * 0.45:
        score += 0.35
    return score


def resolve_page_scale(page_data: PageData) -> ResolvedScale:
    """Best-effort scale detection for one page."""
    best: Optional[ResolvedScale] = None

    for txt in page_data.text_items:
        raw = (txt.text or "").strip()
        if not raw:
            continue
        scale_text = _without_temporal_context(raw)
        if not scale_text:
            continue
        normalized = scale_text.upper()
        parsed = parse_dimension(scale_text)
        factor_conf = _factor_from_parsed(parsed)
        if not factor_conf:
            factor_conf = _factor_from_arch_match(scale_text)
        if not factor_conf:
            m = _RATIO_SCALE.search(normalized)
            if m:
                parsed = parse_dimension(f"{m.group(1)}:{m.group(2)}")
                factor_conf = _factor_from_parsed(parsed)
        if not factor_conf:
            continue

        factor, base_conf = factor_conf
        conf = base_conf + _titleblock_score(page_data, txt.insertion)
        if _SCALE_LABEL.search(normalized):
            conf += 0.15
        if "titleblock_like" in txt.generic_tags:
            conf += 0.10
        if "scale_like" in txt.generic_tags:
            conf += 0.10
        conf = min(conf, 0.98)

        candidate = ResolvedScale(
            factor=float(factor),
            notation=raw,
            source="titleblock" if conf >= 0.70 else "page_text",
            confidence=round(conf, 3),
        )
        if best is None or candidate.confidence > best.confidence:
            best = candidate

    if best:
        return best

    return ResolvedScale(
        factor=1.0,
        notation="1:1",
        source="default",
        confidence=0.0,
        fallback_reason="no_scale_detected",
    )


def probe_page_scale(page, page_num: int = 1) -> ResolvedScale:
    """Detect scale from page text only (no vector primitive extraction)."""
    from .generic_classifier import classify_text
    from .primitive_extractor import _extract_text
    from .primitives import PageData

    page_h = float(page.rect.height)
    page_w = float(page.rect.width)
    text_items = _extract_text(page, page_h, page_num, flip_y=True, scale=1.0)
    page_data = PageData(
        page_number=page_num,
        width=page_w,
        height=page_h,
        text_items=text_items,
    )
    classify_text(page_data)
    return resolve_page_scale(page_data)


__all__ = ["resolve_page_scale", "probe_page_scale"]
