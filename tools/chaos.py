"""Break ShopLite on purpose, check on it, and put it back to normal.

    uv run python tools/chaos.py status            # is everything up? any alarms?
    uv run python tools/chaos.py list              # the ways you can break it
    uv run python tools/chaos.py break bad-config  # break it
    uv run python tools/chaos.py reset             # put everything back to normal

Each break copies a real kind of incident. In week 5 these become the test
scenarios that OpsPilot is scored on.
"""

import argparse
import subprocess
import sys
import time
from pathlib import Path

import httpx

PORTS = {"gateway": 8080, "orders": 8081, "payments": 8082, "inventory": 8083, "bank": 8084}
ALERTMANAGER = "http://127.0.0.1:9093"
PROJECT_DIR = Path(__file__).resolve().parent.parent

# name: (service, HTTP method, path, request body, what it simulates)
BREAKS = {
    "bad-config": (
        "payments", "PUT", "/admin/settings",
        {"key": "BANK_TIMEOUT_MS", "value": 10, "changed_by": "deploy-bot", "reason": "release 2.4.1: tighter timeouts"},
        "A deploy sets the bank timeout to 10 ms, so almost every payment times out.",
    ),
    "bad-flag": (
        "orders", "PUT", "/admin/settings",
        {"key": "NEW_PRICING_ENGINE", "value": True, "changed_by": "sales-team", "reason": "turn on new pricing for the sale"},
        "A feature flag turns on buggy pricing code that crashes for some products.",
    ),
    "slow-bank": (
        "bank", "POST", "/chaos/latency", {"ms": 2500},
        "The outside bank gets slow (2.5 s per payment); payments gives up after 2 s.",
    ),
    "errors": (
        "inventory", "POST", "/chaos/errors",
        {"rate": 0.5, "message": "sqlite3.OperationalError: database is locked"},
        "Half of inventory's requests fail with a database error.",
    ),
    "crash": (
        "payments", "POST", "/chaos/crash", {"message": "Fatal Python error: Segmentation fault"},
        "The payments service crashes and stays down.",
    ),
    "memory-leak": (
        "orders", "POST", "/chaos/memory-leak", {"mb_per_second": 5},
        "Orders keeps grabbing memory until Docker kills it (takes about 40 s).",
    ),
    "cpu-hog": (
        "inventory", "POST", "/chaos/cpu-hog", {"threads": 1},
        "A stuck background job in inventory uses all the CPU it's allowed.",
    ),
}


def url(service: str, path: str) -> str:
    return f"http://127.0.0.1:{PORTS[service]}{path}"


def status() -> None:
    print("Services:")
    for service in PORTS:
        try:
            settings = httpx.get(url(service, "/admin/settings"), timeout=2).json()
            print(f"  {service:<10} up     settings: {settings or '-'}")
        except httpx.HTTPError:
            print(f"  {service:<10} DOWN")

    print("\nActive alarms:")
    try:
        alerts = httpx.get(f"{ALERTMANAGER}/api/v2/alerts", timeout=2).json()
    except httpx.HTTPError:
        print("  (can't reach Alertmanager - is `docker compose up -d` running?)")
        return
    for alert in alerts:
        labels = alert["labels"]
        print(f"  {labels['alertname']} [{labels.get('severity', '?')}] {alert['annotations'].get('summary', '')}")
    if not alerts:
        print("  none")


def break_it(name: str) -> None:
    service, method, path, body, description = BREAKS[name]
    reply = httpx.request(method, url(service, path), json=body, timeout=10)
    reply.raise_for_status()
    print(f"Broke {service}: {description}")
    print("An alarm should fire within about a minute. Watch the alert listener, or run: "
          "uv run python tools/chaos.py status")


def reset() -> None:
    # Fresh containers: stopped services start again, and old logs are gone, so errors from
    # an earlier test can't mislead the next investigation.
    print("Recreating the ShopLite services (fresh containers, empty logs)...")
    subprocess.run(
        ["docker", "compose", "up", "-d", "--force-recreate", *PORTS], cwd=PROJECT_DIR, check=True, capture_output=True
    )
    deadline = time.monotonic() + 60
    for service in PORTS:
        while True:
            try:
                httpx.post(url(service, "/chaos/reset"), timeout=2).raise_for_status()
                print(f"  {service:<10} back to normal")
                break
            except httpx.HTTPError:
                if time.monotonic() > deadline:
                    sys.exit(f"{service} didn't come back within 60 s; check `docker compose logs {service}`")
                time.sleep(1)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("status", help="show which services are up and which alarms are active")
    commands.add_parser("list", help="list the ways to break the shop")
    breaker = commands.add_parser("break", help="break the shop in one specific way")
    breaker.add_argument("name", choices=sorted(BREAKS))
    commands.add_parser("reset", help="restart stopped services and undo every break")
    args = parser.parse_args()

    if args.command == "status":
        status()
    elif args.command == "list":
        for name, (service, *_, description) in BREAKS.items():
            print(f"  {name:<12} ({service}) {description}")
    elif args.command == "break":
        break_it(args.name)
    elif args.command == "reset":
        reset()


if __name__ == "__main__":
    main()
