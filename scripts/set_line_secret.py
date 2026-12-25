"""LINE のチャネルシークレットを Key Vault に保存する(本体仕様書 §15.1 の M12 の手順3)。

- 値は、画面に出ない入力で受け取る(コマンドライン・ファイル・履歴に残さない)。
- `--login` を付けると、LINE ログインのチャネル(§13.4.8)のシークレットとして保存する。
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
from mycompanion.line.signin import LOGIN_SECRET_NAME


async def main() -> int:
    parser = argparse.ArgumentParser(description="LINE のチャネルシークレットを Key Vault に保存する")
    parser.add_argument("--replace", action="store_true", help="すでにあっても置き換える")
    parser.add_argument("--login", action="store_true", help="LINE ログインのチャネルのシークレットを保存する")
    args = parser.parse_args()
    name = LOGIN_SECRET_NAME if args.login else CHANNEL_SECRET_NAME
    vault_uri = (os.environ.get("KEY_VAULT_URI") or "").strip()
    if not vault_uri:
        print("エラー: KEY_VAULT_URI がありません(.env を読み込んでください)", file=sys.stderr)
        return 2
    if await keyvault_secret(vault_uri, name)() and not args.replace:
        print("すでにあります(置き換えるときは --replace)。")
        return 0
    value = getpass.getpass(f"{'LINE ログイン' if args.login else 'Messaging API'}のチャネルシークレット(画面には出ません): ").strip()
    if not re.fullmatch(r"[0-9a-f]{32}", value):
        print("エラー: チャネルシークレットの形(32桁の16進数)ではありません。保存していません。", file=sys.stderr)
        return 2

    from azure.identity.aio import DefaultAzureCredential
    from azure.keyvault.secrets.aio import SecretClient

    async with DefaultAzureCredential() as credential, SecretClient(vault_uri, credential) as client:
        await client.set_secret(name, value)
    print(f"Key Vault に保存しました({name})。API は、次に起動したときに読みます。")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
