"""LINE の公式アカウントに、リッチメニューを登録する(本体仕様書 §15.1 の M12 の手順4)。

「相手を選ぶ」と「Web を開く」の2つのボタンを、全員のトークの下に出す。前にこのスクリプトで登録したものは、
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

IMAGE = Path(__file__).resolve().parent.parent / "assets" / "line" / "richmenu.png"
WIDTH, HEIGHT = 1200, 405  # 画像と同じ大きさ
NAME = "mycompanion-main"


def menu(web_url: str) -> dict:
    half = WIDTH // 2
    actions = (
        {"type": "postback", "label": "相手を選ぶ", "data": f"{msg.LIST}0", "displayText": "相手を選ぶ"},
        {"type": "uri", "label": "Web を開く", "uri": web_url},
    )
    return {
        "size": {"width": WIDTH, "height": HEIGHT}, "selected": True, "name": NAME, "chatBarText": "メニュー",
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
    body = menu(args.web_url)
    async with httpx.AsyncClient(timeout=30.0, headers=headers) as http:
        (await http.post(f"{API}/v2/bot/richmenu/validate", json=body)).raise_for_status()
        listed = (await http.get(f"{API}/v2/bot/richmenu/list")).raise_for_status().json()["richmenus"]
        old = [item["richMenuId"] for item in listed if item["name"] == NAME]
        if not args.apply:
            print(f"内容は正しい形です。登録すると、前の {len(old)} 個と入れ替えます(登録するときは --apply)。")
            return 0
        created = (await http.post(f"{API}/v2/bot/richmenu", json=body)).raise_for_status().json()["richMenuId"]
        upload = f"https://api-data.line.me/v2/bot/richmenu/{created}/content"
        content = IMAGE.read_bytes()
        (await http.post(upload, content=content, headers={"Content-Type": "image/png"})).raise_for_status()
        (await http.post(f"{API}/v2/bot/user/all/richmenu/{created}")).raise_for_status()
        for menu_id in old:
            (await http.delete(f"{API}/v2/bot/richmenu/{menu_id}")).raise_for_status()
    print("リッチメニューを登録しました。トークを開き直すと表示されます。")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
