"""In-memory text matching. Never use transliteration to establish identity."""
from functools import lru_cache
import re


@lru_cache(maxsize=8192)
def initials(text):
    if not re.search(r"[\u3400-\u9fff]", text):
        return text
    from pypinyin import lazy_pinyin, Style
    return "".join(lazy_pinyin(text, style=Style.FIRST_LETTER)).lower()


def rank(keyword, *values):
    words = keyword.casefold().split()
    fields = [str(x).casefold() for x in values if x is not None]
    if not words or keyword.casefold() in fields:
        return 1
    if any(x.startswith(keyword.casefold()) for x in fields):
        return 2
    if all(any(w in x for x in fields) for w in words):
        return 3
    if all(any(w in x or (w.isascii() and w in initials(x)) for x in fields) for w in words):
        return 4
    return None


def register_match(conn):
    conn.create_function("matches_text", -1, lambda *args: int(rank(*args) is not None))
