"""LINE の公式アカウントに、リッチメニューを登録する(本体仕様書 §15.1 の M12 の手順4)。

「相手を選ぶ」と「Web を開く」の2つのボタンを、トークの下に出す。同じ絵柄で、開いた状態(全員の既定)と、閉じた状態
(最初の返事のあとに、`line/menu.py` が1人ずつ割り当てる)の2つを登録する。前にこのスクリプトで登録したものは、
新しいものに替えたあとで消す(ほかのリッチメニューには触れない)。

    . .\\scripts\\load-env.ps1
    uv run python scripts/setup_line_menu.py --web-url https://<Web のホスト名>          # 確かめるだけ
    uv run python scripts/setup_line_menu.py --web-url https://<Web のホスト名> --apply  # 登録する
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

import httpx

from mycompanion.line import messages as msg
from mycompanion.line.client import API, ChannelSecret, LineClient, LineTokenError, keyvault_secret
from mycompanion.line.menu import CLOSED_NAME, OPEN_NAME

IMAGE = Path(__file__).resolve().parent.parent / "assets" / "line" / "richmenu.png"
WIDTH, HEIGHT = 1200, 405  # 画像と同じ大きさ


def menu(web_url: str, name: str) -> dict:
    half = WIDTH // 2
    actions = (
        {"type": "postback", "label": "相手を選ぶ", "data": f"{msg.LIST}0", "displayText": "相手を選ぶ"},
        {"type": "uri", "label": "Web を開く", "uri": f"{web_url.rstrip('/')}/chat?from=line"},
    )
    return {
        "size": {"width": WIDTH, "height": HEIGHT}, "selected": name == OPEN_NAME, "name": name, "chatBarText": "メニュー",
        "areas": [
            {"bounds": {"x": index * half, "y": 0, "width": half, "height": HEIGHT}, "action": action}
            for index, action in enumerate(actions)
        ],
    }  # fmt: skip


async def main() -> int:
    parser = argparse.ArgumentParser(description="LINE のリッチメニューを登録する")
    parser.add_argument("--web-url", required=True, help="「Web を開く」で開く URL(https)")
    parser.add_argument("--apply", action="store_true", help="実際に登録する(なければ、内容を検証するだけ)")
    args = parser.parse_args()
    channel_id = (os.environ.get("LINE_CHANNEL_ID") or "").strip()
    vault_uri = (os.environ.get("KEY_VAULT_URI") or "").strip()
    if not channel_id or not vault_uri or not args.web_url.startswith("https://"):
        print("エラー: LINE_CHANNEL_ID・KEY_VAULT_URI と、https の --web-url が要ります", file=sys.stderr)
        return 2
    client = LineClient(channel_id, ChannelSecret(keyvault_secret(vault_uri)))
    try:
        headers = {"Authorization": f"Bearer {await client.access_token()}"}
    except LineTokenError as exc:
        print(f"エラー: {exc}", file=sys.stderr)
        return 1
    finally:
        await client.close()
    bodies = [menu(args.web_url, name) for name in (CLOSED_NAME, OPEN_NAME)]
    async with httpx.AsyncClient(timeout=30.0, headers=headers) as http:
        for body in bodies:
            (await http.post(f"{API}/v2/bot/richmenu/validate", json=body)).raise_for_status()
        listed = (await http.get(f"{API}/v2/bot/richmenu/list")).raise_for_status().json()["richmenus"]
        old = [item["richMenuId"] for item in listed if item["name"] in (OPEN_NAME, CLOSED_NAME)]
        if not args.apply:
            print(f"内容は正しい形です。登録すると、前の {len(old)} 個と入れ替えます(登録するときは --apply)。")
            return 0
        content = IMAGE.read_bytes()
        for body in bodies:  # 最後が、全員の既定になるもの
            created = (await http.post(f"{API}/v2/bot/richmenu", json=body)).raise_for_status().json()["richMenuId"]
            upload = f"https://api-data.line.me/v2/bot/richmenu/{created}/content"
            (await http.post(upload, content=content, headers={"Content-Type": "image/png"})).raise_for_status()
        (await http.post(f"{API}/v2/bot/user/all/richmenu/{created}")).raise_for_status()
        for menu_id in old:
            (await http.delete(f"{API}/v2/bot/richmenu/{menu_id}")).raise_for_status()
    print("リッチメニューを登録しました。トークを開き直すと表示されます。")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
