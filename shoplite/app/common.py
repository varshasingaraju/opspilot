"""Shared building blocks for every ShopLite service.

Each service (gateway, orders, payments, inventory, bank) starts with one line:

    app, settings = create_app({"SOME_SETTING": default_value})

and gets all of this for free:
  * JSON log lines on stdout. Docker stores them; OpsPilot's logs server reads them.
  * Prometheus metrics at /metrics: request counts, error counts, response times.
  * Settings stored in SQLite, with a history of every change (/admin/settings).
  * Chaos switches (/chaos/...) to break the service on purpose during tests.
    OpsPilot is never given access to these, so it has to find problems from
    the symptoms, like a real on-call engineer.
  * call(): a helper for calling other services that logs and counts every call.
"""

import asyncio
import json
import os
import random
import sqlite3
import threading
import time
import traceback
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import NoReturn

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Histogram, generate_latest
from pydantic import BaseModel, Field

SERVICE = os.environ.get("SERVICE_NAME", "unknown")
DATA_DIR = os.environ.get("DATA_DIR", "/data")

# Paths used to run and test the shop. They aren't customer traffic, so chaos
# doesn't affect them and they aren't counted in the metrics.
INTERNAL_PATHS = ("/health", "/metrics", "/admin", "/chaos")


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


# --------------------------------------------------------------------------- logs


def log(level: str, msg: str, **fields) -> None:
    """Write one log line as JSON, for example:
    {"ts": "...", "level": "ERROR", "service": "payments", "msg": "TimeoutError calling bank (limit 10 ms)"}
    """
    print(json.dumps({"ts": now_iso(), "level": level, "service": SERVICE, "msg": msg, **fields}), flush=True)


# ------------------------------------------------------------------------ metrics
# Prometheus adds a "service" label (gateway, orders, ...) when it collects these.

REQUESTS = Counter("http_requests_total", "Requests this service answered", ["method", "path", "status"])
REQUEST_TIME = Histogram("http_request_duration_seconds", "Seconds taken to answer a request", ["method", "path"])
CALLS = Counter("downstream_requests_total", "Calls this service made to other services", ["target", "outcome"])
CALL_TIME = Histogram("downstream_request_duration_seconds", "Seconds spent waiting for other services", ["target"])


# ----------------------------------------------------------------------- database


@contextmanager
def open_db():
    """Open this service's SQLite file (for example /data/orders.db), save changes, and close it."""
    db = sqlite3.connect(os.path.join(DATA_DIR, f"{SERVICE}.db"), timeout=5)
    try:
        yield db
        db.commit()
    finally:
        db.close()


class Settings:
    """This service's settings, kept in SQLite so they survive a restart.

    Every change is recorded with who made it and why. "What changed just before
    things broke?" is often the fastest way to find the cause of an incident, and
    OpsPilot's infra server will read this history.
    """

    def __init__(self, defaults: dict):
        self.defaults = dict(defaults)
        with open_db() as db:
            db.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            db.execute(
                "CREATE TABLE IF NOT EXISTS setting_changes ("
                " id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, key TEXT NOT NULL,"
                " old_value TEXT NOT NULL, new_value TEXT NOT NULL, changed_by TEXT NOT NULL, reason TEXT NOT NULL)"
            )
            saved = dict(db.execute("SELECT key, value FROM settings").fetchall())
        self.values = {key: json.loads(saved[key]) if key in saved else default for key, default in self.defaults.items()}

    def get(self, key: str):
        return self.values[key]

    def change(self, key: str, value, changed_by: str, reason: str) -> None:
        if key not in self.defaults:
            raise ValueError(f"unknown setting {key!r}; this service has {sorted(self.defaults)}")
        if type(value) is not type(self.defaults[key]):
            raise ValueError(f"{key} must be a {type(self.defaults[key]).__name__}")
        old = self.values[key]
        with open_db() as db:
            db.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, json.dumps(value)),
            )
            db.execute(
                "INSERT INTO setting_changes (ts, key, old_value, new_value, changed_by, reason) VALUES (?, ?, ?, ?, ?, ?)",
                (now_iso(), key, json.dumps(old), json.dumps(value), changed_by, reason),
            )
        self.values[key] = value
        log("INFO", f"setting changed: {key} {old} -> {value}", changed_by=changed_by, reason=reason)

    def history(self) -> list[dict]:
        with open_db() as db:
            rows = db.execute(
                "SELECT ts, key, old_value, new_value, changed_by, reason FROM setting_changes ORDER BY id DESC LIMIT 50"
            ).fetchall()
        return [
            {"ts": ts, "key": key, "old_value": json.loads(old), "new_value": json.loads(new), "changed_by": by, "reason": why}
            for ts, key, old, new, by, why in rows
        ]

    def reset(self) -> None:
        """Back to the defaults, with an empty history. Only the test tools do this."""
        with open_db() as db:
            db.execute("DELETE FROM settings")
            db.execute("DELETE FROM setting_changes")
        self.values = dict(self.defaults)


# -------------------------------------------------------------------------- chaos


class Chaos:
    """Switches for breaking this service on purpose. Only the test tools use them."""

    def __init__(self):
        self.latency_ms = 0
        self.error_rate = 0.0
        self.error_message = ""
        self.hogging_cpu = False
        self._leaked: list[bytes] = []
        self._leak_task: asyncio.Task | None = None

    async def before_request(self) -> None:
        """Runs before every customer request: add a delay and/or fail on purpose."""
        if self.latency_ms:
            await asyncio.sleep(self.latency_ms / 1000)
        if self.error_rate and random.random() < self.error_rate:
            log("ERROR", self.error_message)
            raise HTTPException(500, self.error_message)

    def start_memory_leak(self, mb_per_second: int) -> None:
        async def leak():
            while True:
                self._leaked.append(b"x" * (mb_per_second * 1024 * 1024))  # grab memory and never give it back
                await asyncio.sleep(1)

        self._leak_task = asyncio.get_running_loop().create_task(leak())

    def start_cpu_hog(self, threads: int) -> None:
        """Pretend a background job got stuck in a loop and is eating all the CPU."""

        def burn():
            while self.hogging_cpu:
                sum(i * i for i in range(10_000))  # pointless work that keeps the CPU busy

        self.hogging_cpu = True
        log("INFO", "background job started: rebuild search index")
        for _ in range(threads):
            threading.Thread(target=burn, daemon=True).start()

    def reset(self) -> None:
        self.latency_ms = 0
        self.error_rate = 0.0
        self.hogging_cpu = False
        if self._leak_task:
            self._leak_task.cancel()
            self._leak_task = None
        self._leaked.clear()


# ------------------------------------------------------- calling other services

_http = httpx.AsyncClient()


async def call(target: str, method: str, path: str, timeout_ms: int, body: dict | None = None) -> dict:
    """Call another ShopLite service and return its JSON reply.

    Failures are logged here, where they happen, and turned into an HTTP error for
    our own caller. That leaves a trail of clues from the symptom back to the cause:
        the call took too long     -> 504 "TimeoutError calling bank (limit 10 ms)"
        nothing answered           -> 503 "ConnectionError calling payments: ConnectError"
        it answered with a 5xx     -> 502 "payments returned 504: TimeoutError calling bank ..."
        it answered with a 4xx     -> the same 4xx, passed on (a bad request, not an outage)
    """
    # Inside Docker Compose, each service is reachable by its name, e.g. http://bank:8000.
    base_url = os.environ.get(f"{target.upper()}_URL", f"http://{target}:8000")
    start = time.perf_counter()
    try:
        reply = await _http.request(method, base_url + path, json=body, timeout=timeout_ms / 1000)
    except httpx.TimeoutException:
        _fail(target, "timeout", start, 504, f"TimeoutError calling {target} (limit {timeout_ms} ms)")
    except httpx.TransportError as exc:
        _fail(target, "connection_error", start, 503, f"ConnectionError calling {target}: {type(exc).__name__}")

    if reply.status_code >= 500:
        _fail(target, "http_5xx", start, 502, f"{target} returned {reply.status_code}: {_detail(reply)}")
    _record(target, "http_4xx" if reply.status_code >= 400 else "ok", start)
    if reply.status_code >= 400:
        raise HTTPException(reply.status_code, _detail(reply))
    return reply.json()


def _record(target: str, outcome: str, start: float) -> None:
    CALLS.labels(target, outcome).inc()
    CALL_TIME.labels(target).observe(time.perf_counter() - start)


def _fail(target: str, outcome: str, start: float, status: int, message: str) -> NoReturn:
    _record(target, outcome, start)
    log("ERROR", message, target=target)
    raise HTTPException(status, message)


def _detail(reply: httpx.Response) -> str:
    try:
        return reply.json()["detail"]
    except (ValueError, KeyError, TypeError):
        return reply.text[:200]


# ---------------------------------------------------------------- request bodies


class SettingChange(BaseModel):
    key: str
    value: bool | int | float | str
    changed_by: str
    reason: str = ""


class LatencyChaos(BaseModel):
    ms: int = Field(ge=0)


class ErrorChaos(BaseModel):
    rate: float = Field(0.5, ge=0, le=1)
    message: str = "InternalError: something went wrong"


class CrashChaos(BaseModel):
    message: str = "Fatal error: process crashed"


class MemoryLeakChaos(BaseModel):
    mb_per_second: int = Field(5, ge=1, le=50)


class CpuHogChaos(BaseModel):
    threads: int = Field(1, ge=1, le=4)


# ------------------------------------------------------------------- the app


def create_app(default_settings: dict) -> tuple[FastAPI, Settings]:
    settings = Settings(default_settings)
    chaos = Chaos()

    async def apply_chaos(request: Request) -> None:
        if not request.url.path.startswith(INTERNAL_PATHS):
            await chaos.before_request()

    app = FastAPI(title=f"ShopLite {SERVICE}", dependencies=[Depends(apply_chaos)])

    @app.middleware("http")
    async def measure(request: Request, call_next):
        """Count and time every customer request, and log crashes as JSON."""
        if request.url.path.startswith(INTERNAL_PATHS):
            return await call_next(request)
        start = time.perf_counter()
        try:
            response = await call_next(request)
        except Exception as exc:
            message = f"{type(exc).__name__}: {exc}"
            # limit=-3 keeps the last 3 steps: where the error actually happened.
            log("ERROR", message, path=request.url.path, traceback=traceback.format_exc(limit=-3))
            response = JSONResponse({"detail": message}, status_code=500)
        route = request.scope.get("route")
        path = route.path if route else "unknown"
        REQUESTS.labels(request.method, path, str(response.status_code)).inc()
        REQUEST_TIME.labels(request.method, path).observe(time.perf_counter() - start)
        return response

    @app.get("/health")
    def health():
        return {"service": SERVICE, "status": "ok"}

    @app.get("/metrics")
    def metrics():
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    @app.get("/admin/settings")
    def get_settings():
        return settings.values

    @app.put("/admin/settings")
    def change_setting(change: SettingChange):
        try:
            settings.change(change.key, change.value, change.changed_by, change.reason)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        return settings.values

    @app.get("/admin/settings/history")
    def setting_history():
        return settings.history()

    @app.post("/chaos/latency")
    def add_latency(body: LatencyChaos):
        chaos.latency_ms = body.ms
        return {"latency_ms": chaos.latency_ms}

    @app.post("/chaos/errors")
    def add_errors(body: ErrorChaos):
        chaos.error_rate, chaos.error_message = body.rate, body.message
        return {"error_rate": chaos.error_rate, "message": chaos.error_message}

    @app.post("/chaos/crash")
    async def crash(body: CrashChaos):
        log("CRITICAL", body.message)
        asyncio.get_running_loop().call_later(0.2, os._exit, 1)  # exit just after this reply is sent
        return {"crashing": True}

    @app.post("/chaos/memory-leak")
    async def memory_leak(body: MemoryLeakChaos):
        chaos.start_memory_leak(body.mb_per_second)
        return {"leaking_mb_per_second": body.mb_per_second}

    @app.post("/chaos/cpu-hog")
    def cpu_hog(body: CpuHogChaos):
        chaos.start_cpu_hog(body.threads)
        return {"cpu_hog_threads": body.threads}

    @app.post("/chaos/clear")
    def clear():
        """Stop the injected faults but keep settings and their history (used for 'false alarm' tests)."""
        chaos.reset()
        return {"cleared": True}

    @app.post("/chaos/reset")
    def reset():
        chaos.reset()
        settings.reset()
        return {"reset": True, "settings": settings.values}

    return app, settings
