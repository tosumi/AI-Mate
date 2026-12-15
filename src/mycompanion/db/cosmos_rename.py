"""Cosmos DB の保存済みの文書の、分離の項目の名前を1回だけ書き換える(characterId → personaId)。

呼び方の統一(persona-terminology.md の P-Q2)。0023 のマイグレーションと、新しいコードの配信のあとに、1回だけ流す。

- `characterId` を持つ文書の `personaId` に同じ値を入れ、`characterId` を消す。`userId`(パーティションキー)は変えない
- Cosmos DB は、書き換えた時刻から期限(TTL)を数え直す。**保存期間が延びないように**、残りの期限を `ttl` に入れる
  (文書の `ttl`、なければコンテナの既定の TTL から、経過した時間を引く)。残りがなければ、書き換えずに消す
- 何度流しても同じ(書き換え済みの文書は対象にならない)
- 表示するのは件数だけ(ID や中身は出さない)

    uv run --env-file .env python -X utf8 -m mycompanion.db.cosmos_rename           # 件数を数えるだけ
    uv run --env-file .env python -X utf8 -m mycompanion.db.cosmos_rename --apply   # 書き換える
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time
from typing import Any

from mycompanion.db.cosmos import CONTAINERS, SCOPE_FIELD, USER_FIELD

OLD_FIELD = "characterId"
_SYSTEM = {"_rid", "_self", "_etag", "_attachments", "_ts", "_lsn"}


def plan(item: dict[str, Any], now: float, default_ttl: int | None) -> tuple[str, dict[str, Any] | None]:
    """1つの文書をどうするか: ("skip", None)・("delete", None)・("update", 新しい文書)。"""
    if OLD_FIELD not in item:
        return "skip", None
    ttl = item.get("ttl")
    if ttl is None:
        ttl = default_ttl  # 文書に期限がなければ、コンテナの既定(None・-1 は期限なし)
    body = {k: v for k, v in item.items() if k not in _SYSTEM}
    body.setdefault(SCOPE_FIELD, body[OLD_FIELD])
    del body[OLD_FIELD]
    if ttl is not None and ttl > 0:
        remaining = int(ttl - (now - float(item.get("_ts", now))))
        if remaining <= 0:
            return "delete", None
        body["ttl"] = remaining
    return "update", body


async def _run(apply: bool) -> int:
    from azure.cosmos.aio import CosmosClient
    from azure.identity.aio import DefaultAzureCredential

    from mycompanion.config import CosmosConfig

    config = CosmosConfig.from_env()
    credential = DefaultAzureCredential()
    client = CosmosClient(config.endpoint, credential=credential)
    try:
        database = client.get_database_client(config.database)
        for name in CONTAINERS:
            container = database.get_container_client(name)
            properties = await container.read()
            default_ttl = properties.get("defaultTtl")
            counts = {"skip": 0, "update": 0, "delete": 0}
            now = time.time()
            query = f"SELECT * FROM c WHERE IS_DEFINED(c.{OLD_FIELD})"
            async for item in container.query_items(query):
                action, body = plan(item, now, default_ttl)
                counts[action] += 1
                if not apply:
                    continue
                if action == "update":
                    # 同じ id・同じパーティションの文書を置き換える(userId は変えない)
                    assert body is not None and body[USER_FIELD] == item[USER_FIELD]
                    await container.replace_item(item["id"], body)
                elif action == "delete":
                    await container.delete_item(item["id"], partition_key=item[USER_FIELD])
            left = [x async for x in container.query_items(f"SELECT VALUE COUNT(1) FROM c WHERE IS_DEFINED(c.{OLD_FIELD})")]
            mode = "書き換え" if apply else "数えるだけ"
            print(f"{name}: {mode} 対象 {counts['update']} 件、期限切れで削除 {counts['delete']} 件、残り(古い名前){left[0]} 件")
    finally:
        await client.close()
        await credential.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--apply", action="store_true", help="書き換える(指定しなければ、件数を数えるだけ)")
    args = parser.parse_args(argv)
    factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    return asyncio.run(_run(args.apply), loop_factory=factory)


if __name__ == "__main__":
    sys.exit(main())
