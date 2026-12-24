"""Names as they were heard or shortened: 散 for 珊, 三楼南房 for 三楼朝南房间.

Alibaba's correction step for task dialogues finds the entity by pinyin and then compares near initials (z/zh),
near finals (an/ang) and the common subsequence. https://developer.aliyun.com/article/785183
A home has a few dozen names, so all of them are compared and no index or weights are needed.
"""

from __future__ import annotations

import contextlib
import io
import re

with contextlib.redirect_stdout(io.StringIO()):  # it prints an advert when imported
    import jionlp

_NEAR_INITIALS = {"zh": "z", "j": "z", "ch": "c", "q": "c", "sh": "s", "x": "s", "l": "n", "h": "f"}
_SYLLABLE = re.compile(r"(zh|ch|sh|[bpmfdtnlgkhjqxrzcsyw]?)([aeiou]{1,3}(?:ng|n)?)")
_DIGITS = str.maketrans("123456789", "一二三四五六七八九")
_PIECE = re.compile(r"[a-z]+|[\u4e00-\u9fff]")
_JUST_ROOM = re.compile(r"(?:的?(?:房间|房|屋))?(?:里面|里)?$")


def sounds(text: str) -> list[tuple[str, tuple[str, str]]]:
    """Each character with its sound; a Latin name that is one syllable, such as Shan, sounds like that syllable."""
    out = []
    for piece in _PIECE.findall(text.lower().translate(_DIGITS)):
        if piece.isascii():
            syllable = _SYLLABLE.fullmatch(piece)
            initial, final = syllable.groups() if syllable else (piece, "")
        else:
            detail = jionlp.pinyin(piece, formater="detail")[0]
            initial, final = detail["consonant"], detail["vowel"]
        final = final[:-1] if final.endswith("ng") else final
        out.append((piece, (_NEAR_INITIALS.get(initial, initial), final)))
    return out


def _in_order(heard: list, full: list) -> bool:
    rest = iter(full)
    return all(any(char == other or sound == near for other, near in rest) for char, sound in heard)


def likeness(said: str, name: str) -> int:
    """2 if all that was said is found in the name in the same order, 1 if so without the word 房间, else 0.

    One syllable alone must be how the name ends, as in 散 for 小珊.
    """
    heard, full = sounds(_JUST_ROOM.sub("", said)), sounds(_JUST_ROOM.sub("", name))
    if not heard or not full or not _in_order(heard, full[-1:] if len(heard) == 1 else full):
        return 0
    return 2 if _in_order(sounds(said.replace("的", "")), sounds(name)) else 1
