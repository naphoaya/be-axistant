"""Section tags around untrusted text (documents, notes, the user's words) in model prompts.

Only code may write a real section tag. In untrusted text, a "<" that could start or end one of the
section tags is written as "&lt;", also when the tag hides behind spaces, a slash, invisible characters
(format, combining, variation selectors, fillers, other default-ignorable code points), fullwidth
forms, accents, look-alike letters, another letter case or a look-alike "<". Any other "<", such as
"< 5%", is left as it is. When the text after a "<" is too long to read, the "<" is fenced.

skeleton() is shared with composer.unlabel, which uses it to find [docN] labels written in documents.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterator
from functools import lru_cache

# "<" and its look-alikes
OPENER = re.compile("[<\uff1c\ufe64\u2039\u2329\u3008\u27e8\u02c2\u1438\u276c\u276e\u2770\u29fc\u16b2]")
SLASHES = "/\u2044\u2215\u29f8\u2571\u30ce\u4e3f"
MAX_NAME = 16
MAX_SKIPPED = 256  # invisible or leading characters read after one opener, so input cannot make it slow
TOO_LONG = ""  # yielded by skeleton() when it stops at MAX_SKIPPED; never a real character

# Invisible characters that are not of category Cf, Mn or Me
FILLERS = frozenset("\u115f\u1160\u3164\uffa0\u2800")
INVISIBLE_RANGES = (
    (0x180B, 0x180F),
    (0x2060, 0x206F),  # includes unassigned default-ignorable code points
    (0xFE00, 0xFE0F),
    (0xFFF0, 0xFFF8),
    (0x1BCA0, 0x1BCA3),
    (0xE0000, 0xE0FFF),
)

# Cyrillic, Greek, Armenian and other look-alikes of the letters in the names we match, mapped to ASCII
LOOK_ALIKES = str.maketrans(
    {
        "\u0430": "a", "\u03b1": "a", "\u0251": "a",
        "\u0441": "c", "\u03f2": "c",
        "\u0501": "d",
        "\u0435": "e", "\u03b5": "e", "\u04bd": "e",
        "\u0261": "g", "\u0581": "g",
        "\u0456": "i", "\u03b9": "i", "\u0131": "i",
        "\u043c": "m", "\u039c": "m",
        "\u043f": "n", "\u03b7": "n", "\u039d": "n", "\u0578": "n",
        "\u043e": "o", "\u03bf": "o", "\u0585": "o",
        "\u051b": "q",
        "\u0433": "r",
        "\u0455": "s",
        "\u0442": "t", "\u03c4": "t",
        "\u03c5": "u", "\u057d": "u",
        "\u0475": "v", "\u03bd": "v",
        "\u0443": "y",
    }
)


def invisible(c: str) -> bool:
    if unicodedata.category(c) in ("Cf", "Mn", "Me") or c in FILLERS:
        return True
    cp = ord(c)
    return any(low <= cp <= high for low, high in INVISIBLE_RANGES)


def fold(c: str) -> str:
    """One character as it reads: NFKD, look-alike letters mapped to ASCII, case folded.
    The result can hold combining marks (accents, or the dot of a Turkish capital I)."""
    return unicodedata.normalize("NFKD", c).translate(LOOK_ALIKES).casefold().translate(LOOK_ALIKES)


def skeleton(text: str, start: int) -> Iterator[tuple[str, int]]:
    """Yields (character, end) for the visible text from `start`, folded one character at a time.
    `end` is the index in `text` just after the source character. Invisible characters, also those
    that fold() returns, are skipped. After MAX_SKIPPED of them it yields (TOO_LONG, end) and stops."""
    skipped = 0
    for i in range(start, len(text)):
        folded = visible_fold(text[i])
        if folded is None:
            skipped += 1
            if skipped > MAX_SKIPPED:
                yield TOO_LONG, i + 1
                return
            continue
        for ch in folded:
            yield ch, i + 1


@lru_cache(maxsize=4096)
def visible_fold(c: str) -> str | None:
    """fold(c) without invisible characters, or None when nothing visible is left."""
    if invisible(c):
        return None
    return "".join(ch for ch in fold(c) if not invisible(ch)) or None


def tag_name_at(text: str, start: int) -> str | None:
    """The letters of a possible tag name after a "<", as skeleton() reads them.
    None when the scan stopped before the name could be read."""
    name = ""
    lead = 0
    for c, _ in skeleton(text, start):
        if c == TOO_LONG:
            return None
        if not name and (c.isspace() or c in SLASHES):
            lead += 1
            if lead > MAX_SKIPPED:
                return None
            continue
        if c.isascii() and c.isalpha():
            name += c
            if len(name) >= MAX_NAME:
                break
            continue
        break
    return name


def neutralize_tags(text: str, names: tuple[str, ...]) -> str:
    """Writes as text every "<" in `text` that could open or close a tag in `names`.
    A "<" whose name cannot be read within the scan limits is written as text too."""
    if not text:
        return text

    def replace(m: re.Match) -> str:
        name = tag_name_at(text, m.end())
        return "&lt;" if name is None or name.startswith(names) else m.group(0)

    return OPENER.sub(replace, text)
