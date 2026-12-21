"""LINE に送るメッセージの組み立て(本体仕様書 §15.1 の M12)。

ペルソナの発話には、ペルソナの名前を付ける。案内(連携、相談窓口、エラーなど)には付けず、公式アカウントの
名前で、別の吹き出しにする(ペルソナの発話と区別するため)。
"""

from __future__ import annotations

import re
from typing import Any

from mycompanion.channel.types import Action
from mycompanion.emotion import rules as emotion_rules
from mycompanion.safety import screening
from mycompanion.safety.resources import crisis_notice

MAX_UNITS = 5000  # 1通の文字数の上限(UTF-16 の単位)
MAX_BUBBLES = 5  # 1回に送れる吹き出しの数
MAX_SENDER_NAME = 20

CONFIRM_LINK, CANCEL_LINK = "link:confirm", "link:cancel"
CONFIRM_UNLINK, CANCEL_UNLINK = "unlink:confirm", "unlink:cancel"
UNLINK_COMMAND = "/解除"
PARTNER_COMMAND = "/相手"
PICK = "persona:"  # 相手を選ぶボタン(うしろに persona_id)
LIST = "personas:"  # 相手の一覧(うしろに、何人目から表示するか)
MAX_CHOICES = 13  # クイックリプライのボタンの数
MAX_LABEL = 20

_BOLD = re.compile(r"(\*\*|__)(?=\S)(.+?)(?<=\S)\1", re.DOTALL)
_HEADING = re.compile(r"^#{1,6}\s+", re.MULTILINE)
_BULLET = re.compile(r"^(\s*)[-*+]\s+", re.MULTILINE)
_CODE = re.compile(r"```\w*\n?|`")


def plain(text: str) -> str:
    """LINE は Markdown を表示しないので、記号を外す。"""
    text = _BOLD.sub(r"\2", _CODE.sub("", text))
    return _BULLET.sub(r"\1・", _HEADING.sub("", text)).strip()


def _clip(text: str) -> str:
    units = text.encode("utf-16-le")
    return text if len(units) <= MAX_UNITS * 2 else units[: MAX_UNITS * 2].decode("utf-16-le", errors="ignore")


def notice(text: str) -> dict[str, Any]:
    """公式アカウントからの案内。"""
    return {"type": "text", "text": _clip(text)}


def with_crisis(text: str, replies: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """エンジンを通さない返事(未連携、同意不足、失敗)の前に、発話に危機の兆候があれば、相談窓口の案内を付ける。

    辞書だけで調べる(LLM には送らない)。年齢が分からないので、子ども向けの窓口も案内する。
    """
    if emotion_rules.analyze(screening.sanitize(text)).crisis:
        return [notice(crisis_notice(under_18=True)), *replies]
    return replies


def speech(text: str, persona_name: str, icon: str = "") -> dict[str, Any]:
    """ペルソナの発話。"""
    message: dict[str, Any] = {"type": "text", "text": _clip(plain(text))}
    name = persona_name.strip()[:MAX_SENDER_NAME]
    if name and "line" not in name.lower():  # 「LINE」を含む名前は、API が受け付けない
        message["sender"] = {"name": name}
    if icon:
        message.setdefault("sender", {})["iconUrl"] = icon
    return message


def choice(label: str, data: str, image: str = "") -> dict[str, Any]:
    """クイックリプライのボタン。"""
    label = label[:MAX_LABEL]
    button: dict[str, Any] = {
        "type": "action", "action": {"type": "postback", "label": label, "data": data, "displayText": label},
    }  # fmt: skip
    if image:
        button["imageUrl"] = image
    return button


def with_choices(message: dict[str, Any], choices: list[dict[str, Any]]) -> dict[str, Any]:
    return {**message, "quickReply": {"items": choices[:MAX_CHOICES]}} if choices else message


def confirm(text: str, yes: str, yes_data: str, no: str, no_data: str) -> dict[str, Any]:
    """2つのボタンのついた確認(本文は240字まで)。

    断るボタンは「やめる」にしない(「連携をやめる」とも読めるため)。「解除しない」のように、何をしないかを書く。
    """
    actions = [
        {"type": "postback", "label": label, "data": data, "displayText": label}
        for label, data in ((yes, yes_data), (no, no_data))
    ]
    return {"type": "template", "altText": text, "template": {"type": "confirm", "text": text, "actions": actions}}


def from_actions(actions: list[Action], persona_name: str, icon: str = "") -> list[dict[str, Any]]:
    """エンジンの出力を、LINE のメッセージにする。無言なら空(既読だけ)。"""
    messages = []
    for action in actions:
        if action.type == "system_notice":
            messages.append(notice(action.text))
        elif action.type != "silence" and plain(action.text):
            messages.append(speech(action.text, persona_name, icon))
    return messages[:MAX_BUBBLES]
