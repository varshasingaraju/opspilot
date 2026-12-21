"""Pretend customers. They browse and buy all day, so there is always activity to measure.

Runs in its own container (see docker-compose.yml). Every 30 seconds it prints
how the last 30 seconds went, for example {"last_30s": {"ok": 58, "502": 2}}.
"""

import asyncio
import collections
import json
import os
import random
import time

import httpx

TARGET = os.environ.get("TARGET", "http://gateway:8000")
CHECKOUTS_PER_SECOND = float(os.environ.get("CHECKOUTS_PER_SECOND", "2"))
FALLBACK_ITEMS = ["tshirt", "mug", "hoodie", "cap", "stickers"]


async def customer(client: httpx.AsyncClient, results: collections.Counter) -> None:
    try:
        reply = await client.get(f"{TARGET}/products")
        items = [p["id"] for p in reply.json()] if reply.status_code == 200 else FALLBACK_ITEMS
        reply = await client.post(f"{TARGET}/checkout", json={"item_id": random.choice(items), "qty": random.randint(1, 3)})
        results["ok" if reply.status_code == 200 else str(reply.status_code)] += 1
    except httpx.HTTPError as exc:
        results[type(exc).__name__] += 1


async def main() -> None:
    results: collections.Counter = collections.Counter()
    running: set[asyncio.Task] = set()
    last_report = time.monotonic()
    async with httpx.AsyncClient(timeout=15) as client:
        while True:
            # Start a customer without waiting for them to finish: a slow shop
            # shouldn't slow down how often new customers arrive.
            task = asyncio.create_task(customer(client, results))
            running.add(task)
            task.add_done_callback(running.discard)
            await asyncio.sleep(1 / CHECKOUTS_PER_SECOND)
            if time.monotonic() - last_report >= 30:
                print(json.dumps({"last_30s": dict(results)}), flush=True)
                results.clear()
                last_report = time.monotonic()


if __name__ == "__main__":
    asyncio.run(main())
