"""Run the same collector once without starting an HTTP server."""

import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.services.notice_collection import collect_notices_async
from app.database import dispose_async_engine


async def run(args):
    try:
        return await collect_notices_async(
            limit=args.limit, scheduled=args.scheduled, retry=args.scheduled
        )
    finally:
        await dispose_async_engine()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--limit", type=int, help="Override configured notice count for this run only"
    )
    parser.add_argument(
        "--scheduled",
        action="store_true",
        help="Catch up the due daily slot; skip if already completed",
    )
    args = parser.parse_args()
    result = asyncio.run(run(args))
    print(result)
    sys.exit(1 if result["status"] in ("failed", "partial") else 0)
