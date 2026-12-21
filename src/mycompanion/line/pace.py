"""性格による、返事までの間(本体仕様書 §15.1 の M12 の手順4)。

受信からの時間(生成の時間を含む)で決める。口数の多いペルソナは短く、少ないペルソナは長い。
"""

from __future__ import annotations

_MARKS = ("?", "\uff1f")  # 半角と全角の疑問符
_TRAILING = " \n\u3000。.!\uff01〜~"
_QUESTION_ENDS = ("か", "かな", "かい", "の")


def is_question(text: str) -> bool:
    """質問らしいか(質問への返事には、間を足さない)。広めに拾う。"""
    return any(mark in text for mark in _MARKS) or text.rstrip(_TRAILING).endswith(_QUESTION_ENDS)


def pause_seconds(talkativeness: float, reply_chars: int, limit: float, jitter: float = 1.0) -> float:
    """受信から返信までの、目安の秒数。`jitter` は、毎回同じ長さにならないようにする倍率。"""
    quiet = 1.0 - max(0.0, min(1.0, talkativeness))
    return min(limit, (3.0 + 9.0 * quiet + min(6.0, reply_chars / 25)) * jitter)
