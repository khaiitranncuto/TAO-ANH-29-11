"""Classify each narration line by the first matching keyword group."""
import html
import re
import unicodedata
from collections.abc import Iterator


SCENE_KEYWORDS = (
    ("emotion", ("khoc", "so", "hoang", "dau", "cam thay", "buon", "lo lang")),
    ("action", ("chay", "di", "giu", "nem", "tan cong", "tim", "cuu", "nhay", "leo")),
    ("environment", ("rung", "dem", "nui", "song", "bien", "troi", "mua", "lua", "hang", "tuyet")),
    ("character", ("nguoi me", "dua tre", "co gai", "chang trai", "nhan vat", "ong lao", "ba gia")),
)
SCENE_TYPES = tuple(label for label, _ in SCENE_KEYWORDS) + ("general",)
_SUBTITLE_MARKUP = re.compile(r"<[^>]+>|\{\\[^}]+\}")
_APOSTROPHES = str.maketrans({char: "'" for char in "’‘ʼʻ＇\x60´"})
_LETTER_OR_NUMBER = r"[^\W_]"


def classify_scene(content: str) -> str:
    text = _SUBTITLE_MARKUP.sub(" ", html.unescape(content))
    text = text.casefold().translate(_APOSTROPHES).replace("đ", "d").replace("ð", "d")
    text = "".join(
        char for char in unicodedata.normalize("NFKD", text)
        if not unicodedata.category(char).startswith("M")
    )
    text = re.sub(rf"(?<={_LETTER_OR_NUMBER})'(?={_LETTER_OR_NUMBER})", "", text)
    text = " ".join(re.findall(rf"{_LETTER_OR_NUMBER}+", text))
    for label, keywords in SCENE_KEYWORDS:
        if any(keyword in text for keyword in keywords):
            return label
    return "general"


def classify_scene_types(contents: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(classify_scene(content) for content in contents)


def iter_scene_type_batches(contents: tuple[str, ...]) -> Iterator[tuple[str, ...]]:
    for start in range(0, len(contents), 12):
        yield classify_scene_types(contents[start:start + 12])
