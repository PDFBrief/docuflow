"""Recognize a Korean date printed on its own form line."""
import re


DATE_HINTS = {"날짜", "일자", "년월일", "작성일"}
DATE_LINE = re.compile(r"\s*((?:[0-9]{4}\s*)?년\s*(?:[0-9]{1,2}\s*)?월\s*(?:[0-9]{1,2}\s*)?일)\s*")


def date_assignment(arguments):
    return (arguments.original_text is None and not arguments.field_direction
            and "".join(arguments.field_hint.split()).removesuffix("란") in DATE_HINTS)
