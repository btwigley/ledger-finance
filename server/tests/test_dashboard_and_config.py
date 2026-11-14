"""Readiness, recurring monthly total, account default clearing, DB URL, rule preview."""

import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy.engine import make_url

APP = Path(__file__).resolve().parents[1] / "app"


# ── /readyz ──────────────────────────────────────────────────────

class _Redis:
    fail = False

    def __init__(self, *a, **kw):
        pass

    def ping(self):
        if _Redis.fail:
            raise ConnectionError("synthetic redis outage")
        return True

    def close(self):
        pass


@pytest.fixture
def readyz(monkeypatch, session_factory):
    import redis

    from app import database, main

    monkeypatch.setattr(redis, "Redis", _Redis)
    monkeypatch.setattr(database, "get_db_session", session_factory)
    _Redis.fail = False
    return main.readyz


def _body(resp):
    import json
    return json.loads(resp.body)


def test_readyz_healthy_dependencies_answer_200(readyz):
    resp = readyz()
    assert resp.status_code == 200
    assert _body(resp)["checks"] == {"db": "ok", "redis": "ok"}


def test_readyz_redis_down_answers_503(readyz):
    _Redis.fail = True
    resp = readyz()
    assert resp.status_code == 503
    assert _body(resp)["checks"] == {"db": "ok", "redis": "error"}


def test_readyz_db_down_answers_503(readyz, monkeypatch):
    from app import database

    def broken():
        raise RuntimeError("synthetic db outage")

    monkeypatch.setattr(database, "get_db_session", broken)
    resp = readyz()
    assert resp.status_code == 503
    assert _body(resp)["checks"]["db"] == "error"


# ── Recurring monthly total ──────────────────────────────────────

@pytest.mark.parametrize("freq,amount,monthly", [
    ("WEEKLY", 100, 433.33),
    ("BIWEEKLY", 100, 216.67),
    ("SEMI_MONTHLY", 100, 200.00),
    ("MONTHLY", 100, 100.00),
    ("QUARTERLY", 300, 100.00),
    ("SEMI_ANNUALLY", 600, 100.00),
    ("ANNUALLY", 1200, 100.00),
])
def test_each_frequency_converts_to_a_monthly_figure(freq, amount, monthly):
    from app.dashboard.routes import monthly_equivalent
    assert round(monthly_equivalent(amount, freq), 2) == monthly


def test_mixed_weekly_and_annual_total_is_monthly():
    from app.dashboard.routes import monthly_equivalent
    total = monthly_equivalent(100, "WEEKLY") + monthly_equivalent(1200, "ANNUALLY")
    assert round(total, 2) == 533.33


def test_unknown_frequency_is_not_guessed():
    from app.dashboard.routes import monthly_equivalent
    assert monthly_equivalent(50, "UNKNOWN") is None
    assert monthly_equivalent(50, None) is None


# ── Account default business unit ────────────────────────────────

def test_account_default_set_clear_and_omit(db, monkeypatch):
    from app.dashboard import api
    from app.models import Account

    monkeypatch.setattr(api, "_require_api_auth", lambda request: None)
    acct = Account(plaid_account_id="a1", item_id=1, name="Card")
    db.add(acct)
    db.commit()
    req = SimpleNamespace()

    def post(payload):
        body = api.AccountSettingsRequest.model_validate(payload)
        assert api.update_account_settings(req, acct.id, body, db) == {"status": "ok"}
        db.refresh(acct)
        return acct.default_business_unit

    assert post({"default_business_unit": "BUSINESS"}) == "BUSINESS"
    assert post({"is_business_account": True}) == "BUSINESS"   # omitted: unchanged
    assert post({"default_business_unit": None}) is None        # explicit null: cleared
    assert post({"default_business_unit": "PERSONAL"}) == "PERSONAL"
    assert post({"default_business_unit": ""}) is None          # empty choice: cleared


# ── Database URL ─────────────────────────────────────────────────

@pytest.mark.parametrize("password", ["synthetic@password", "a/b:c%d", "p@ss:w/rd%41"])
def test_database_url_keeps_host_and_password(password):
    from app.config import Settings

    s = Settings(_env_file=None, db_user="ledger_user", db_password=password,
                 db_host="localhost", db_port=3306, db_name="ledger")
    url = s.database_url
    assert url.password == password
    assert url.host == "localhost"
    # Round trip through the rendered string too (what a log or CLI would see).
    again = make_url(url.render_as_string(hide_password=False))
    assert (again.username, again.password, again.host, again.database) == (
        "ledger_user", password, "localhost", "ledger")


# ── Rule preview renders bank text as text ───────────────────────

def test_rule_preview_never_puts_bank_text_into_html():
    html = (APP / "dashboard" / "templates" / "rules.html").read_text(encoding="utf-8")
    body = re.search(r"function testCurrentRule\(\)\s*\{(.*?)\n\}", html, re.S).group(1)
    assert "innerHTML" not in body
    assert "textContent" in body
