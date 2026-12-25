"""LINE のリッチメニューの、開いた状態と閉じた状態の切り替え(本体仕様書 §15.1 の M12)。

- 全員の既定は「開いた状態」。連携のあと、ペルソナの最初の返事が届いたら、その人だけに「閉じた状態」のものを割り当てる。
- 連携したとき・解除したときは、割り当てを外して、既定に戻す。
- どちらを割り当てたかは、LINE の側が持つ(データベースには残さない)。プロセスの中では、済んだ人を覚えて、毎回は問い合わせない。
- 失敗しても、会話には影響させない(閉じるほうは、次の返事のときにやり直す)。LINE の識別子は、ログに出さない。
"""

from __future__ import annotations

import logging

from mycompanion.line.client import LineClient

logger = logging.getLogger(__name__)

OPEN_NAME = "mycompanion-main"  # 全員の既定
CLOSED_NAME = "mycompanion-closed"  # 会話を始めた人に割り当てる
MENUS = "/v2/bot/richmenu"


class LineMenu:
    def __init__(self, client: LineClient) -> None:
        self._client = client
        self._closed_id: str | None = None
        self._done: set[tuple[str, str]] = set()  # (LINE の識別子, 連携した時刻)。連携し直すと、別のものになる

    async def close(self, line_user_id: str, linked_at: str) -> None:
        """「閉じた状態」にする。済んでいれば、何もしない。"""
        key = (line_user_id, linked_at)
        if key in self._done:
            return
        try:
            if self._closed_id is None:
                self._closed_id = await self._find()
            if self._closed_id is None:
                return  # まだ登録していない(scripts/setup_line_menu.py)
            path = f"/v2/bot/user/{line_user_id}/richmenu"
            current = await self._client.call("GET", path)  # 割り当てがなければ 404
            if current.status_code != 200 or current.json().get("richMenuId") != self._closed_id:
                response = await self._client.call("POST", f"{path}/{self._closed_id}")
                if response.status_code != 200:
                    logger.warning("LINE のメニューを切り替えられませんでした: HTTP %d", response.status_code)
                    self._closed_id = None  # 登録し直したかもしれないので、次の回に探し直す
                    return
            self._done.add(key)
        except Exception as exc:  # noqa: BLE001 - 種類だけを記録する
            logger.warning("LINE のメニューを切り替えられませんでした: %s", type(exc).__name__)

    async def reset(self, line_user_id: str) -> None:
        """割り当てを外して、既定(開いた状態)に戻す。"""
        self._done = {key for key in self._done if key[0] != line_user_id}
        try:
            response = await self._client.call("DELETE", f"/v2/bot/user/{line_user_id}/richmenu")
            if response.status_code not in (200, 404):
                logger.warning("LINE のメニューを戻せませんでした: HTTP %d", response.status_code)
        except Exception as exc:  # noqa: BLE001
            logger.warning("LINE のメニューを戻せませんでした: %s", type(exc).__name__)

    async def _find(self) -> str | None:
        response = await self._client.call("GET", f"{MENUS}/list")
        response.raise_for_status()
        return next((m["richMenuId"] for m in response.json()["richmenus"] if m["name"] == CLOSED_NAME), None)
