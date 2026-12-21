"""LINE のチャネルシークレットを Key Vault に保存する(本体仕様書 §15.1 の M12 の手順3)。

- 値は、画面に出ない入力で受け取る(コマンドライン・ファイル・履歴に残さない)。
- すでにあれば、`--replace` を付けたときだけ置き換える(LINE の側で再発行したとき)。

    . .\\scripts\\load-env.ps1
    uv run python scripts/set_line_secret.py
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import os
import re
import sys

from mycompanion.line.client import CHANNEL_SECRET_NAME, keyvault_secret


async def main() -> int:
    parser = argparse.ArgumentParser(description="LINE のチャネルシークレットを Key Vault に保存する")
    parser.add_argument("--replace", action="store_true", help="すでにあっても置き換える")
    args = parser.parse_args()
    vault_uri = (os.environ.get("KEY_VAULT_URI") or "").strip()
    if not vault_uri:
        print("エラー: KEY_VAULT_URI がありません(.env を読み込んでください)", file=sys.stderr)
        return 2
    if await keyvault_secret(vault_uri)() and not args.replace:
        print("すでにあります(置き換えるときは --replace)。")
        return 0
    value = getpass.getpass("チャネルシークレット(画面には出ません): ").strip()
    if not re.fullmatch(r"[0-9a-f]{32}", value):
        print("エラー: チャネルシークレットの形(32桁の16進数)ではありません。保存していません。", file=sys.stderr)
        return 2

    from azure.identity.aio import DefaultAzureCredential
    from azure.keyvault.secrets.aio import SecretClient

    async with DefaultAzureCredential() as credential, SecretClient(vault_uri, credential) as client:
        await client.set_secret(CHANNEL_SECRET_NAME, value)
    print(f"Key Vault に保存しました({CHANNEL_SECRET_NAME})。API は、次に起動したときに読みます。")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
