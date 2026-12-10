"""Import the official Olist ZIP into the dedicated MySQL warehouse."""

import argparse
import asyncio
import os
from getpass import getpass
from pathlib import Path

from sqlalchemy import URL
from sqlalchemy.ext.asyncio import create_async_engine

from app.datasets.olist import OLIST_WAREHOUSE, import_snapshot


async def import_olist(archive: Path, host: str, port: int, user: str, password: str):
    url = URL.create(
        "mysql+asyncmy",
        username=user,
        password=password,
        host=host,
        port=port,
        database=OLIST_WAREHOUSE,
        query={"charset": "utf8mb4"},
    )
    engine = create_async_engine(url)
    try:
        async with engine.connect() as connection:
            return await connection.run_sync(import_snapshot, archive)
    finally:
        await engine.dispose()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path, help="Olist 官方数据 ZIP")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=3307)
    parser.add_argument("--user", default="root")
    args = parser.parse_args()
    password = os.environ.get("OLIST_MYSQL_PASSWORD")
    if password is None:
        password = getpass(f"MySQL {args.user} 密码：")
    counts = asyncio.run(
        import_olist(args.archive, args.host, args.port, args.user, password)
    )
    for table, count in counts.items():
        print(f"{table}: {count:,}")


if __name__ == "__main__":
    main()
