"""Decide whether an extracted paragraph carries any retrievable information.

Only paragraphs that certainly carry nothing are rejected: separator-only form
rows, arrows/dots/roman numerals, decorated page numbers, and short bare
numbers with no heading or table header attached. Anything uncertain is kept,
because wrongly dropping data costs more than embedding a little noise.
"""
import re

_SEPARATORS = re.compile(r"[\s|]")
# Decorated page numbers only. "3/20" is deliberately absent: it is also a date.
_PAGE_NUMBER = re.compile(r"-\s*\d{1,4}\s*-|(?:p|pg|page)\.?\s*\d{1,4}", re.IGNORECASE)
_BARE_NUMBER = re.compile(r"\d{1,4}")


def _has_label(content: str, embedding_text: str | None) -> bool:
    """True when a heading or table header is attached to the paragraph."""
    label = embedding_text or ""
    if content and label.endswith(content):
        label = label[: len(label) - len(content)]
    else:
        label = label.replace(content, "", 1)
    return bool(_SEPARATORS.sub("", label))


def is_meaningful_paragraph(content: str, embedding_text: str | None = None) -> bool:
    content = content or ""
    compact = _SEPARATORS.sub("", content)
    if not compact:
        return False
    if _PAGE_NUMBER.fullmatch(content.strip()):
        return False
    if any(c.isalpha() for c in compact):
        return True
    if not any(c.isdigit() for c in compact):
        return False
    # A bare 1-4 digit number is a page number or a value with no meaning unless
    # a label (heading, table header, even a date-only header) is attached.
    if _BARE_NUMBER.fullmatch(compact) and not _has_label(content, embedding_text):
        return False
    return True
