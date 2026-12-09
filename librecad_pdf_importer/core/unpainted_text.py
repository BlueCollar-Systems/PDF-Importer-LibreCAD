"""Identify source-only search text without turning it into visible geometry."""
from collections import Counter, defaultdict, deque


def separate_unpainted_text(page, items):
    """Return the visible inventory and positively identified ignored PDF spans."""
    if not items:
        return items, []
    try:
        log = page.get_bboxlog()
        if not any(event[0] == "ignore-text" for event in log):
            return items, []
        # Only renderer-confirmed, nonpainting occurrences qualify. Ignore an
        # ambiguous character shared by visible and invisible text at one origin.
        ignored = defaultdict(set)
        painted = set()
        for trace in page.get_texttrace():
            seq = trace["seqno"]
            hidden = trace["type"] == 3 and 0 <= seq < len(log) and log[seq][0] == "ignore-text"
            for code, _, origin, _ in trace["chars"]:
                key = trace["font"], chr(code), tuple(origin)
                if hidden:
                    ignored[key].add(seq)
                else:
                    painted.add(key)
        spans = defaultdict(deque)
        for block in page.get_text("rawdict")["blocks"]:
            for line in block.get("lines", ()):
                for span in line["spans"]:
                    if span.get("alpha") != 0 or span.get("char_flags", 24) & 24:
                        continue
                    chars = span["chars"]
                    keys = [(span["font"], char["c"], tuple(char["origin"])) for char in chars
                            if not (char["c"] == " " and char.get("synthetic") is True)]
                    if keys and all(key in ignored and key not in painted for key in keys):
                        text = "".join(char["c"] for char in chars)
                        identity = span["font"], text, tuple(span["bbox"])
                        spans[identity].append(sorted(set().union(*(ignored[key] for key in keys))))
        identities = [(item.font_name, item.text, tuple(item.source_bbox_pdf or ())) for item in items]
        counts = Counter(identities)
        visible, hidden_items = [], []
        for item, identity in zip(items, identities, strict=True):
            matches = spans.get(identity)
            if matches and len(matches) == counts[identity]:
                sequences = matches.popleft()
                counts[identity] -= 1
                hidden_items.append((item, sequences))
            else:
                visible.append(item)
        return visible, hidden_items
    except (AttributeError, IndexError, TypeError, ValueError, KeyError, RuntimeError, OverflowError):
        return items, []
