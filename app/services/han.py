"""Delete-only policy for the discussion, independent of spam predictions."""
import re


# Unified ideographs (including extensions A–J), compatibility ideographs
# and ideographic zero. Do not count punctuation, kana or variation selectors.
_HAN = re.compile(
    r"[\u3007\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufa6d\ufa70-\ufad9"
    r"\U00020000-\U0002a6df\U0002a700-\U0002b81d\U0002b820-\U0002cead"
    r"\U0002ceb0-\U0002ebe0\U0002ebf0-\U0002ee5d\U0002f800-\U0002fa1d"
    r"\U00030000-\U0003134a\U00031350-\U00033479]"
)


def han_delete_only(text: str) -> bool:
    return any(index == 4 for index, _ in enumerate(_HAN.finditer(text), 1))
