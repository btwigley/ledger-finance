"""Ledger — FastAPI application entry point."""

import logging
import sys
import time as _time
from collections import defaultdict
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.requests import Request
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from .config import get_settings
from .database import init_db

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    handlers=[logging.StreamHandler(sys.stdout)],
)
logger = logging.getLogger("ledger")

_scheduler = None


def get_scheduler():
    return _scheduler


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _scheduler
    settings = get_settings()
    init_db()

    from .scheduler import init_scheduler, log_next_fire
    _scheduler = init_scheduler()
    _scheduler.start()
    log_next_fire()
    logger.info("Ledger v%s started | env=%s", settings.app_version, settings.app_env)

    yield

    if _scheduler:
        _scheduler.shutdown(wait=False)
        logger.info("Ledger shutdown complete")


# ── Rate Limiting ────────────────────────────────────────────────

_RATE_LIMITS: dict[str, tuple[int, int]] = {
    "/login": (5, 60),
    "/api/exchange": (5, 60),
    "/api/link-token": (10, 60),
    "/api/sync": (5, 60),
}
_RATE_DEFAULT = (30, 60)
_RATE_EXEMPT = frozenset({"/health", "/readyz"})


class _RateLimitMiddleware(BaseHTTPMiddleware):
    """In-process per-IP rate limiter (single-worker deployment)."""

    _EVICT_INTERVAL = 500

    def __init__(self, app):
        super().__init__(app)
        self._buckets: dict[str, list[float]] = defaultdict(list)
        self._req_count = 0

    async def dispatch(self, request: Request, call_next):
        path = request.url.path.rstrip("/") or "/"
        if path in _RATE_EXEMPT:
            return await call_next(request)

        ip = request.client.host if request.client else "unknown"
        matched_prefix = None
        for prefix in _RATE_LIMITS:
            if path.startswith(prefix):
                matched_prefix = prefix
                break
        max_reqs, window = (
            _RATE_LIMITS[matched_prefix] if matched_prefix else _RATE_DEFAULT
        )

        now = _time.monotonic()
        key = f"{ip}:{matched_prefix or path}"
        bucket = self._buckets[key]
        bucket[:] = [t for t in bucket if now - t < window]

        if len(bucket) >= max_reqs:
            logger.warning(
                "Rate limit hit: %s on %s (%d/%ds)", ip, path, max_reqs, window
            )
            return JSONResponse({"detail": "Too many requests"}, status_code=429)
        bucket.append(now)

        self._req_count += 1
        if self._req_count >= self._EVICT_INTERVAL:
            self._req_count = 0
            stale = [k for k, v in self._buckets.items() if not v]
            for k in stale:
                del self._buckets[k]

        return await call_next(request)


# ── App ──────────────────────────────────────────────────────────

app = FastAPI(title="Ledger", version="1.0.0", lifespan=lifespan)
app.add_middleware(ProxyHeadersMiddleware, trusted_hosts=["127.0.0.1"])
app.add_middleware(_RateLimitMiddleware)


def _mount_routers():
    from .dashboard.routes import router as dashboard_router
    from .dashboard.api import router as api_router
    app.include_router(dashboard_router)
    app.include_router(api_router, prefix="/api")


_mount_routers()


@app.get("/health")
def health_check():
    settings = get_settings()
    return {
        "status": "healthy",
        "service": "ledger-api",
        "version": settings.app_version,
    }


@app.get("/readyz")
def readyz():
    import redis as redis_lib
    from sqlalchemy import text
    settings = get_settings()
    checks = {"db": "unknown", "redis": "unknown"}
    try:
        from .database import get_db_session
        db = get_db_session()
        try:
            db.execute(text("SELECT 1"))
            checks["db"] = "ok"
        finally:
            db.close()
    except Exception:
        checks["db"] = "error"
    try:
        r = redis_lib.Redis(
            host=settings.redis_host, port=settings.redis_port, db=settings.redis_db
        )
        r.ping()
        checks["redis"] = "ok"
        r.close()
    except Exception:
        checks["redis"] = "error"
    overall = "healthy" if all(v == "ok" for v in checks.values()) else "degraded"
    return JSONResponse(
        {"status": overall, "checks": checks, "version": settings.app_version},
        status_code=200 if overall == "healthy" else 503,
    )
