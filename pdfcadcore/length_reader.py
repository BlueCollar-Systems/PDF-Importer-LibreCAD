# -*- coding: utf-8 -*-
"""One reader for every length that is typed or printed as feet, inches or metric.

It follows the length readers of Tag Logic and Steel Logic, so 10'-6", 10ft-6in,
10 ft. 6 in. and 10'-6-1/2" are the same length in every BlueCollar tool. Text that
could mean two lengths is refused with a reason. Nothing is guessed, and a part of a
number is never read as the whole (3,200 mm is not 200 mm).

A dash between feet and inches joins them, even with spaces. The one exception is
twelve inches or more after a spaced dash (10' - 18"), which could be a subtraction.

``read_length`` reads a whole text. A number with no unit is refused there, because its
meaning belongs to the field it was typed in; ``read_bare`` gives that number.
``find_feet_inches``, ``find_inches`` and ``find_metric`` look inside a longer note.

The SketchUp importer carries the same rules in length_reader.rb.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from fractions import Fraction
from typing import Optional

MAX_TEXT = 128

_VULGAR = {
    "½": "1/2", "¼": "1/4", "¾": "3/4", "⅛": "1/8",
    "⅜": "3/8", "⅝": "5/8", "⅞": "7/8", "⅓": "1/3",
    "⅔": "2/3", "⅙": "1/6", "⅚": "5/6",
}

NOT_ONE_LENGTH = "It could not be read as one length."
NO_UNIT = "It has no unit. Add a foot mark, an inch mark or mm."
BAD_FRACTION = "The fraction is not smaller than one inch or foot, so it could mean two things."
ZERO_FRACTION = "Zero denominator: the fraction has a zero under the line."
COMMA = ("Check the comma: it could be a decimal point or a thousands mark, "
         "so it is not one length.")
DECIMAL_AND_FRACTION = "It has a decimal and a fraction together, so it could mean two things."
PART_FEET = "Part of a foot and a dash could be a subtraction."
SUBTRACTION = "Twelve inches or more after feet and a dash could be a subtraction."


@dataclass(frozen=True)
class LengthReading:
    """``inches`` is None when the text was refused; ``reason`` then says why."""

    inches: Optional[float] = None
    reason: str = ""

    @property
    def ok(self) -> bool:
        return self.inches is not None


def plain_marks(raw: str) -> str:
    """The text with keyboard marks only: straight quotes, plain dashes, 1/2."""
    text = re.sub("[‘’‛′´ʹʼ＇`]", "'", str(raw or ""))
    text = re.sub("[“”‟″ʺ＂]", '"', text)
    text = re.sub("[‐-―−﹣－]", "-", text)
    text = re.sub("[⁄∕]", "/", text)
    for mark, plain in _VULGAR.items():
        text = text.replace(mark, " " + plain + " ")
    return re.sub(r"\s+", " ", text).strip()


_DEC = r"(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)"
_FRAC = r"[0-9]+/[0-9]+"
_FOOT = r"(?: ?'| ?-?ft\.?)"
_INCH = r'(?: ?"| ?-?in\.?)'
_INCH_END = re.compile(_INCH + r"\Z")
# 6, 6.5, 1/2, 6 1/2, 6-1/2 and 6- 1/2. A space before the dash (6 -1/2) could subtract.
_MIXED = rf"(?:({_DEC})(?:(?: |- ?)({_FRAC}))?|({_FRAC}))"

_DECIMAL_COMMA = re.compile(rf"([0-9]+),([0-9]+)(?: ?(?:mm|cm|m|yd)\.?|{_FOOT}|{_INCH})")
_INCH_COMMA = re.compile(rf"([0-9]+),([0-9]+){_INCH}?")
_THOUSANDS_MM = re.compile(r"[1-9][0-9]{0,2}(?:,[0-9]{3})+(?:\.[0-9]+)? ?mm\.?")
_METRIC = re.compile(rf"{_MIXED} ?(mm|cm|m)\.?")
_METRES_AND = re.compile(
    r"([0-9]+) ?m ?([0-9]{1,3}(?:\.[0-9]+)?(?= ?mm)|[0-9]{1,2}(?:\.[0-9]+)?(?= ?cm)) ?(mm|cm)")
_YARDS = re.compile(rf"{_MIXED} ?yd\.?")
_FEET = re.compile(_MIXED + _FOOT)
_INCHES = re.compile(_MIXED + _INCH)
# 6"1/2 and 6" 1/2": the inch mark written before the fraction.
_INCHES_MARK_FIRST = re.compile(rf"([0-9]+){_INCH} ?({_FRAC}){_INCH}?")
_FEET_INCHES = re.compile(rf"({_DEC})({_FOOT})( ?- ?| ?[,&] ?| and | y | ?)([^0-9]?.*)")
_INCH_PART = re.compile(rf"{_MIXED}{_INCH}?")
# 10'-6 -1/2": after feet and whole inches a dash that touches the fraction joins it. With a
# space on both sides of the dash it could subtract, so that is refused.
_SPACED_FRACTION = re.compile(rf"\A([0-9]+) -(?={_FRAC}{_INCH}?\Z)")
# Shop shorthand with both marks left off: 10-6, 10 6 1/2 and 10-6".
_NO_FOOT_MARK = re.compile(rf"([0-9]+)(?:- ?| )([0-9]+(?:[ -]{_FRAC})?(?={_INCH}?\Z)|[0-9]+\.[0-9]+(?={_INCH}\Z)){_INCH}?")
# Drawing text loses its spaces: 3'-858/ was 3'-8 5/8", not 858 inches.
_RUN_TOGETHER = re.compile(r"(?:'|ft\.?)[ -]*[0-9]{3}")
# 0'-5 34/ was 5 3/4: some fonts write the slash last. Only one shop fraction fits.
_SLASH_LAST = re.compile(r"(?<=[0-9] )([0-9]{1,2}?)(2|4|8|16|32)/(?! ?[0-9]+(?![0-9A-Za-z]))(?![0-9])")
_BARE = re.compile(_MIXED)

_METRIC_INCHES = {"mm": Fraction(5, 127), "cm": Fraction(50, 127), "m": Fraction(5000, 127)}


def _plain(raw: str) -> str:
    """One plain spelling: keyboard marks, lower case, ft, in, yd, mm, cm and m."""
    text = plain_marks(raw)
    # 10'-6'' is an inch mark. In 10''13/16" it could be a foot mark typed twice.
    text = re.sub(r"''(?![- ]*[0-9.])", '"', text)
    text = re.sub(r" ?/ ?", "/", text).lower()
    for words, unit in (
        (r"pies?|feet|foot", "ft"),
        (r"pulgadas?|pulg|plg|inch(?:es)?", "in"),
        (r"yards?|yds?", "yd"),
        (r"millimet(?:er|re)s?", "mm"),
        (r"centimet(?:er|re)s?", "cm"),
        (r"met(?:er|re)s?", "m"),
    ):
        text = re.sub(rf"([0-9] ?-? ?)(?:{words})(?![a-z])", rf"\g<1>{unit}", text)
    # Allow 6. in and a full stop after a unit mark. Never strip a second separator.
    text = re.sub(r"""(^|[^0-9.,])([0-9]+)\.(?= ?["'a-z]|$)""", r"\1\2", text)
    text = re.sub(r"""(["'])\.\Z""", r"\1", text)
    if "," in text:
        # Only millimetres use thousands groups. Check the whole number first.
        if _THOUSANDS_MM.fullmatch(text):
            return text.replace(",", "")
        decimal = _DECIMAL_COMMA.fullmatch(text)
        if decimal and (decimal.group(1) == "0" or len(decimal.group(2)) != 3):
            return text.replace(",", ".")
    return text


def _mixed(whole: Optional[str], fraction: Optional[str]) -> "Fraction | str":
    """Whole, fraction or both. 6 4/2 and 61/2 are refused: 61/2 may be 6 1/2."""
    if not fraction:
        return Fraction(whole or "0")
    top, bottom = (int(part) for part in fraction.split("/"))
    if bottom == 0:
        return ZERO_FRACTION
    if whole is not None and "." in whole:
        return DECIMAL_AND_FRACTION
    if top >= bottom:
        return BAD_FRACTION
    return Fraction(whole or "0") + Fraction(top, bottom)


def _answer(value: "Fraction | str", scale: "Fraction | int" = 1) -> LengthReading:
    if isinstance(value, str):
        return LengthReading(reason=value)
    return LengthReading(inches=float(value * scale))


def _feet_and_inches(feet: str, foot: str, join: str, rest: str) -> LengthReading:
    if "." in feet and "-" in join:
        return LengthReading(reason=PART_FEET)
    word = "ft" in foot
    has_unit = bool(_INCH_END.search(rest))
    if word and not join and not has_unit and re.match(r"[23](?![0-9.]| [0-9])", rest):
        return LengthReading(reason="It could be square or cubic feet.")
    if word and foot.endswith(".") and not join and re.match(r"[0-9.]", rest):
        return LengthReading(reason="The full stop after ft could be a decimal point.")
    # After feet a remainder under 12 is in inches. A second comma is no decimal point.
    if "," in rest:
        decimal = _INCH_COMMA.fullmatch(rest)
        if not decimal or "," in join or int(decimal.group(1)) >= 12:
            return LengthReading(reason=NOT_ONE_LENGTH)
        rest = rest.replace(",", ".")
    rest = _SPACED_FRACTION.sub(r"\1 ", rest)
    first = _INCHES_MARK_FIRST.fullmatch(rest)
    part = first or _INCH_PART.fullmatch(rest)
    if not part:
        return LengthReading(reason=NOT_ONE_LENGTH)
    whole = part.group(1)
    fraction = part.group(2) if first else part.group(2) or part.group(3)
    if not has_unit and not first and whole is None and re.search(r"[,&a-z]", join):
        return LengthReading(reason="The fraction could be part of a foot or part of an inch.")
    inches = _mixed(whole, fraction)
    if isinstance(inches, str):
        return LengthReading(reason=inches)
    if "-" in join and join != "-" and inches >= 12:
        return LengthReading(reason=SUBTRACTION)
    return _answer(Fraction(feet) * 12 + inches)


def _read_one(text: str, shorthand: bool) -> LengthReading:
    m = _METRIC.fullmatch(text)
    if m:
        return _answer(_mixed(m.group(1), m.group(2) or m.group(3)), _METRIC_INCHES[m.group(4)])
    m = _METRES_AND.fullmatch(text)
    if m:
        return _answer(Fraction(m.group(1)) * _METRIC_INCHES["m"]
                       + Fraction(m.group(2)) * _METRIC_INCHES[m.group(3)])
    for pattern, scale in ((_FEET, 12), (_INCHES, 1), (_YARDS, 36)):
        m = pattern.fullmatch(text)
        if m:
            return _answer(_mixed(m.group(1), m.group(2) or m.group(3)), scale)
    m = _INCHES_MARK_FIRST.fullmatch(text)
    if m:
        return _answer(_mixed(m.group(1), m.group(2)))
    m = _FEET_INCHES.fullmatch(text)
    if m:
        return _feet_and_inches(*m.groups())
    if _BARE.fullmatch(text):
        return LengthReading(reason=NO_UNIT)
    m = _NO_FOOT_MARK.fullmatch(text)
    if m and shorthand:
        reading = _feet_and_inches(m.group(1), "'", "-", m.group(2) + '"')
        if not reading.ok or reading.inches - float(m.group(1)) * 12 < 12:
            return reading
        return LengthReading(reason=NO_UNIT)
    if re.fullmatch(r"[0-9 ./,-]+", text):
        return LengthReading(reason=NO_UNIT)
    return LengthReading(reason=NOT_ONE_LENGTH)


def read_length(raw: Optional[str], shorthand: bool = True) -> LengthReading:
    """Read a whole text as one length in inches, or refuse it with a reason.

    ``shorthand`` reads 10-6 as 10'-6" in a length field. Turn it off for text on a
    drawing, where 10-6 can be a mark.
    """
    if len(str(raw or "")) > MAX_TEXT:
        return LengthReading(reason=NOT_ONE_LENGTH)
    text = _plain(str(raw or ""))
    if not text:
        return LengthReading(reason="No length is given.")
    if text[0] in "+-":
        return LengthReading(reason="A length cannot have a plus or minus sign.")
    if not shorthand and _RUN_TOGETHER.search(text):
        return LengthReading(reason=NOT_ONE_LENGTH)
    reading = _read_one(text, shorthand)
    if reading.reason == NOT_ONE_LENGTH and "," in text:
        return LengthReading(reason=COMMA)
    return reading


def read_bare(raw: Optional[str]) -> LengthReading:
    """A number with no unit (6, 6.5, 1/2, 6 1/2, 6-1/2), as written."""
    if len(str(raw or "")) > MAX_TEXT:
        return LengthReading(reason=NOT_ONE_LENGTH)
    m = _BARE.fullmatch(re.sub(r" ?/ ?", "/", plain_marks(str(raw or ""))))
    if not m:
        return LengthReading(reason=NOT_ONE_LENGTH)
    return _answer(_mixed(m.group(1), m.group(2) or m.group(3)))


# ---------------------------------------------------------------------------
# One length inside a longer note. A candidate that could mean two lengths gives None.

_FEET_WORD = r"(?:feet|foot|ft|pies?)(?![a-z]|\.?\s*[-./]?\s*(?:lbs?|kips?|#|\^|²|³)|[23]\b)"
_INCH_WORD = r"(?:inch(?:es)?|in|pulgadas?|pulg|plg)(?![a-z])"
_NUMBER = r"(?:[0-9]+(?:(?:\s+|\s*-\s*)[0-9]+\s*/\s*[0-9]+|\s*/\s*[0-9]+)|[0-9][0-9.,]*|\.[0-9]+)"
# Never start in the middle of a number: 3,200 is not 200 and 10.5 is not 5.
# The full stop in EL.21'-4" ends a word, but the one in X.5" is a decimal point.
_START = r"(?<![0-9])(?<![0-9][.,/])(?<![0-9]\s/)(?<!\A\.)(?<![^A-WYZa-wyz]\.)"
_POINT = r"(?<![A-WYZa-wyz])\.[0-9]+"
_FIND_FEET = re.compile(
    rf"{_START}(?:[0-9]+(?:\s+|-)[0-9]+\s*/\s*[0-9]+|[0-9]+\s*/\s*[0-9]+|[0-9]+(?:[.,][0-9]+)*|{_POINT})"
    rf"\s*(?:'(?!')|-?{_FEET_WORD}\.?)"
    rf"(?:(?:\s*[-,&]\s*|\s+and\s+|\s+y\s+|\s*){_NUMBER}(?:\s*(?:\"|''|{_INCH_WORD}\.?))?"
    rf"(?:\s*-?\s*[0-9]+/[0-9]+\s*(?:\"|''|{_INCH_WORD}\.?)(?!\s*=)|(?<=\")[0-9]+/[0-9]+(?![0-9/]))?)?", re.I)
# Not GRADE 50 IN ACCORDANCE, and not the list number of 4. "TYPICAL".
_INCH_NOTE = r"(?:(?<!\.\s)\"|''|(?!in\s+(?!(?:x|lg|long|wide|deep|high|o\.?c|typ|min|max)\b)[a-z]){_INCH_WORD}\.?)".replace("{_INCH_WORD}", _INCH_WORD)
_FIND_INCHES = re.compile(rf"{_START}(?<![0-9]-)(?!\.(?<=[A-WYZa-wyz]\.)){_NUMBER}\s*{_INCH_NOTE}", re.I)
_FIND_METRIC = re.compile(
    rf"{_START}(?:[0-9]+\s*m\s*[0-9]+(?:\.[0-9]+)?\s*(?:mm|cm)|(?:[0-9][0-9.,]*|{_POINT})\s*(?:mm|cm|m))\b",
    re.I)


def _slash_last(m: "re.Match[str]") -> str:
    top, bottom = int(m.group(1)), int(m.group(2))
    return f"{top}/{bottom}" if top % 2 and top < bottom else m.group(0)


# 0'-3 916 was 3 9/16: the fraction lost its slash. 10'-6 132 could also be a weight.
_LOST_SLASH = re.compile(r" ([0-9]{1,2})(16|32|64)(?![0-9])")


def _part_of_a_number(plain: str, m: "re.Match[str]") -> bool:
    """True when the drawing text around a match shows that the match is not the whole."""
    found, before, after = m.group(0), plain[:m.start()], plain[m.end():]
    # In 0'-4 38/ 77z123 the second number is the next mark, not the bottom of the fraction.
    if re.search(r"[0-9]/ [0-9]+\Z", found) and after[:1].isalpha():
        return True
    # 4 8 ' is 48 ft, printed letter by letter
    if re.match(r"[0-9] '", found) and re.search(r"(?<![0-9])[0-9] \Z", before):
        return True
    if not found[-1:].isdigit():
        return False
    lost = None if re.search(r"/[0-9]+\Z", found) else _LOST_SLASH.match(after)
    return bool(re.match(r" ?/", after)) or bool(
        lost and int(lost.group(1)) % 2 and int(lost.group(1)) < int(lost.group(2)))


def _find(pattern: "re.Pattern[str]", text: Optional[str], at_start: bool) -> Optional[float]:
    plain = _SLASH_LAST.sub(_slash_last, plain_marks(text or ""))
    m = pattern.match(plain) if at_start else pattern.search(plain)
    if not m or _part_of_a_number(plain, m):
        return None
    return read_length(m.group(0).rstrip(" ,."), shorthand=False).inches


def has_feet(text: Optional[str]) -> bool:
    """True when the note has a number with a foot mark, readable or not."""
    return bool(_FIND_FEET.search(plain_marks(text or "")))


def find_feet_inches(text: Optional[str], at_start: bool = False) -> Optional[float]:
    """The first length with a foot mark in a note such as W10X22 11'-6 1/2", in inches."""
    return _find(_FIND_FEET, text, at_start)


def find_inches(text: Optional[str], at_start: bool = False) -> Optional[float]:
    """The first length with an inch mark in a note, in inches."""
    return _find(_FIND_INCHES, text, at_start)


def find_metric(text: Optional[str], at_start: bool = False) -> Optional[float]:
    """The first length in mm, cm or m in a note, in inches."""
    return _find(_FIND_METRIC, text, at_start)
