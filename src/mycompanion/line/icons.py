"""ペルソナを見分けるためのアイコン(本体仕様書 §15.1 の M12)。

背景が「好きな色」、絵が「好きな食べ物」。画像は、Web の静的ファイルとして置いておく
(`web/public/line-icons/`。`scripts/make_line_icons.py` で作る)。だれでも開ける URL なので、
色と食べ物の番号だけを入れ、ペルソナやユーザーの ID は入れない。
"""

from __future__ import annotations

from mycompanion.llm.client import Persona
from mycompanion.state.catalog import CATALOG

NONE = "none"  # 未設定(色は灰色、食べ物は吹き出しの絵)


def icon_name(persona: Persona) -> str:
    parts = []
    for category in ("color", "food"):
        item = str(persona.liked.get(category) or "")
        parts.append(item.split(".", 1)[1] if item in CATALOG and item.startswith(f"{category}.") else NONE)
    return f"{parts[0]}-{parts[1]}.png"


def icon_url(web_url: str, persona: Persona | None) -> str:
    """アイコンの URL。Web の URL がなければ空(公式アカウントのアイコンのまま)。"""
    if not web_url or persona is None:
        return ""
    return f"{web_url.rstrip('/')}/line-icons/{icon_name(persona)}"
