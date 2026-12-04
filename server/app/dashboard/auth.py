"""Session-based dashboard authentication.

Password-only login with bcrypt hash verification. Sessions stored in Redis
with 7-day TTL. Brute-force protection via Redis-backed attempt counter.
"""

import logging
import secrets
from typing import Optional

import bcrypt
import redis as redis_lib
from fastapi import Request
from fastapi.responses import RedirectResponse

from ..config import get_settings

logger = logging.getLogger(__name__)

_SESSION_PREFIX = "ledger:session:"
_SESSION_TTL = 60 * 60 * 24 * 7  # 7 days
_COOKIE_NAME = "ledger_session"

_LOGIN_ATTEMPT_PREFIX = "ledger:login_attempts:"
_MAX_LOGIN_ATTEMPTS = 5
_LOCKOUT_SECONDS = 900


def _get_redis() -> redis_lib.Redis:
    s = get_settings()
    return redis_lib.Redis(
        host=s.redis_host, port=s.redis_port, db=s.redis_db, decode_responses=True
    )


def create_session() -> Optional[str]:
    token = secrets.token_urlsafe(32)
    try:
        r = _get_redis()
        r.set(f"{_SESSION_PREFIX}{token}", "1", ex=_SESSION_TTL)
        r.close()
    except Exception:
        logger.warning('{"event": "session_create_redis_failure"}')
        return None
    return token


def validate_session(request: Request) -> bool:
    token = request.cookies.get(_COOKIE_NAME)
    if not token:
        return False
    try:
        r = _get_redis()
        result = bool(r.exists(f"{_SESSION_PREFIX}{token}"))
        r.close()
        return result
    except Exception:
        logger.warning('{"event": "session_validate_redis_failure"}')
        return False


def destroy_session(request: Request):
    token = request.cookies.get(_COOKIE_NAME)
    if token:
        try:
            r = _get_redis()
            r.delete(f"{_SESSION_PREFIX}{token}")
            r.close()
        except Exception:
            logger.warning('{"event": "session_destroy_redis_failure"}')


def is_locked_out(client_ip: str) -> bool:
    try:
        r = _get_redis()
        attempts = r.get(f"{_LOGIN_ATTEMPT_PREFIX}{client_ip}")
        r.close()
        return attempts is not None and int(attempts) >= _MAX_LOGIN_ATTEMPTS
    except Exception:
        logger.warning('{"event": "lockout_check_redis_fallback", "ip": "%s"}', client_ip)
        return False


def record_failed_login(client_ip: str):
    try:
        r = _get_redis()
        key = f"{_LOGIN_ATTEMPT_PREFIX}{client_ip}"
        pipe = r.pipeline()
        pipe.incr(key)
        pipe.expire(key, _LOCKOUT_SECONDS)
        pipe.execute()
        r.close()
    except Exception:
        logger.warning("Failed to record login attempt for %s", client_ip)


def clear_login_attempts(client_ip: str):
    try:
        r = _get_redis()
        r.delete(f"{_LOGIN_ATTEMPT_PREFIX}{client_ip}")
        r.close()
    except Exception:
        logger.warning('{"event": "clear_login_attempts_redis_failure"}')


def check_credentials(username: str, password: str) -> bool:
    s = get_settings()
    if username != s.admin_username:
        return False
    if not s.admin_password_hash:
        return False
    try:
        return bcrypt.checkpw(
            password.encode("utf-8"), s.admin_password_hash.encode("utf-8")
        )
    except Exception:
        logger.exception("bcrypt check failed")
        return False


def set_session_cookie(response, token: str):
    response.set_cookie(
        _COOKIE_NAME,
        token,
        max_age=_SESSION_TTL,
        httponly=True,
        samesite="lax",
        secure=True,
    )
    return response


def clear_session_cookie(response):
    response.delete_cookie(_COOKIE_NAME)
    return response


PUBLIC_PATHS = {"/health", "/readyz", "/login", "/logout"}


def require_auth(request: Request) -> Optional[RedirectResponse]:
    path = request.url.path.rstrip("/") or "/"
    if path in PUBLIC_PATHS:
        return None
    if validate_session(request):
        return None
    return RedirectResponse("/login", status_code=302)
