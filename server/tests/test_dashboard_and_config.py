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


def test_csv_exports_preserve_literal_text_and_numeric_values(db, session_factory, monkeypatch):
    import csv
    import io
    from datetime import date

    from fastapi.testclient import TestClient

    from app import database, main
    from app.dashboard import auth
    from app.models import Account, Transaction

    token = "synthetic-export-session"
    monkeypatch.setattr(auth, "_get_redis", lambda: SimpleNamespace(
        exists=lambda key: key == f"ledger:session:{token}", close=lambda: None,
    ))

    def use_local_db():
        with session_factory() as session:
            yield session

    monkeypatch.setitem(main.app.dependency_overrides, database.get_db, use_local_db)
    account = Account(plaid_account_id="fixture-account", item_id=1, name="@Local Ledger")
    db.add(account)
    db.flush()
    export_day = date(2026, 11, 12)
    db.add_all([
        Transaction(
            plaid_transaction_id="fixture-charge", account_id=account.id, date=export_day,
            amount=27.25, merchant_name=" + Main Lane", name="\tWarranty note",
            business_unit="PERSONAL", expense_category="- Archive credits",
            reviewed=True, pending=False,
        ),
        Transaction(
            plaid_transaction_id="fixture-refund", account_id=account.id, date=export_day,
            amount=-12.5, merchant_name="Ordinary", name="plain, with punctuation", pending=False,
        ),
        Transaction(
            plaid_transaction_id="fixture-pending", account_id=account.id, date=export_day,
            amount=9.0, merchant_name="Still pending", pending=True,
        ),
    ])
    db.commit()

    client = TestClient(main.app, base_url="https://testserver")
    try:
        assert client.get("/api/export/transactions").status_code == 401
        client.cookies.set("ledger_session", token)
        got_transactions = client.get("/api/export/transactions")
        got_report = client.get("/api/export/reports", params={
            "period": "custom", "date_from": export_day.isoformat(), "date_to": export_day.isoformat(),
        })
    finally:
        client.close()

    for response in (got_transactions, got_report):
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/csv")
        assert response.headers["content-disposition"].startswith("attachment;")

    transactions = csv.DictReader(io.StringIO(got_transactions.text))
    assert transactions.fieldnames == [
        "Date", "Merchant", "Description", "Amount", "Account", "Business Unit", "Category",
        "Deductible", "Reviewed",
    ]
    by_amount = {row["Amount"]: row for row in transactions}
    assert set(by_amount) == {"27.25", "-12.5"}
    charge = by_amount["27.25"]
    assert (charge["Merchant"], charge["Description"], charge["Account"], charge["Category"]) == (
        "' + Main Lane", "'\tWarranty note", "'@Local Ledger", "'- Archive credits",
    )
    assert charge["Reviewed"] == "Yes"
    assert by_amount["-12.5"]["Description"] == "plain, with punctuation"

    reports = csv.DictReader(io.StringIO(got_report.text))
    assert reports.fieldnames == ["Date", "Merchant", "Amount", "Account", "Business Unit", "Category", "Deductible"]
    assert list(reports) == [{name: charge[name] for name in reports.fieldnames}]


@pytest.mark.parametrize("redis_available", [True, False])
def test_login_reports_redis_session_failure(monkeypatch, redis_available):
    from fastapi.testclient import TestClient

    from app import main
    from app.dashboard import auth, routes

    class SessionRedis:
        def set(self, key, value, ex):
            if not redis_available:
                raise ConnectionError("synthetic Redis refusal")
            return True

        def close(self):
            pass

    monkeypatch.setattr(auth, "_get_redis", SessionRedis)
    monkeypatch.setattr(routes, "is_locked_out", lambda _: False)
    monkeypatch.setattr(routes, "check_credentials", lambda username, password: True)
    monkeypatch.setattr(routes, "clear_login_attempts", lambda _: None)
    client = TestClient(main.app, base_url="https://ledger.example.test")
    response = client.post(
        "/login", data={"username": "fixture", "password": "fixture"}, follow_redirects=False
    )
    if redis_available:
        assert response.status_code == 302
        assert response.cookies.get("ledger_session")
    else:
        assert response.status_code == 503
        assert "Sign-in is temporarily unavailable" in response.text
        assert "set-cookie" not in response.headers

@pytest.fixture
def export_client(session_factory, monkeypatch):
    from fastapi.testclient import TestClient

    from app import database, main
    from app.dashboard import auth

    token = "synthetic-filter-session"
    monkeypatch.setattr(auth, "_get_redis", lambda: SimpleNamespace(
        exists=lambda key: key == f"ledger:session:{token}", close=lambda: None,
    ))

    def use_local_db():
        with session_factory() as session:
            yield session

    monkeypatch.setitem(main.app.dependency_overrides, database.get_db, use_local_db)
    client = TestClient(main.app, base_url="https://testserver")
    client.cookies.set("ledger_session", token)
    try:
        yield client
    finally:
        client.close()


def _download_from_page(client, page, route):
    import csv
    import io
    from html import unescape

    assert page.status_code == 200
    href = re.search(rf'href="({re.escape(route)}[^"]*)"', page.text)
    assert href is not None
    response = client.get(unescape(href[1]))
    assert response.status_code == 200
    return list(csv.DictReader(io.StringIO(response.text)))


@pytest.mark.parametrize(("filters", "visible", "exported"), [
    ({}, "$36.00", ["Current"]),
    ({"period": "month", "date_from": "2026-11-01", "date_to": "2026-11-30"}, "$36.00", ["Current"]),
    ({"period": "custom", "date_from": "2026-11-01", "date_to": "2026-11-30"}, "$20.00", ["Prior"]),
])
def test_report_download_uses_the_displayed_date_range(db, export_client, monkeypatch, filters, visible, exported):
    from datetime import date

    from app.dashboard import api, routes
    from app.models import Account, Transaction

    class ReportDate(date):
        @classmethod
        def today(cls):
            return date(2026, 12, 4)

    monkeypatch.setattr(routes, "date", ReportDate)
    monkeypatch.setattr(api, "date", ReportDate)
    account = Account(plaid_account_id="report-account", item_id=1, name="Report Account")
    db.add(account)
    db.flush()
    db.add_all([
        Transaction(plaid_transaction_id="report-current", account_id=account.id,
                    date=date(2026, 12, 1), amount=36, name="Current", pending=False),
        Transaction(plaid_transaction_id="report-previous", account_id=account.id,
                    date=date(2026, 11, 30), amount=20, name="Prior", pending=False),
    ])
    db.commit()

    page = export_client.get("/reports", params=filters)
    assert visible in page.text
    rows = _download_from_page(export_client, page, "/api/export/reports")
    assert [row["Merchant"] for row in rows] == exported


def test_filtered_transaction_download_matches_table_and_preserves_search(db, export_client):
    from datetime import date

    from app.models import Account, Transaction

    selected = Account(plaid_account_id="selected-account", item_id=1, name="Selected Account")
    other = Account(plaid_account_id="other-account", item_id=1, name="Other Account")
    db.add_all([selected, other])
    db.flush()
    for name, account, category, reviewed, pending in (
        ("AT&T selected", selected, "Office", True, False),
        ("AT&T other account", other, "Office", True, False),
        ("AT&T other category", selected, "Travel", True, False),
        ("AT&T unreviewed", selected, "Office", False, False),
        ("AT&T pending", selected, "Office", True, True),
        ("AT different search", selected, "Office", True, False),
    ):
        db.add(Transaction(
            plaid_transaction_id=name, account_id=account.id, amount=12, name=name,
            date=date(2026, 12, 1), business_unit="BUSINESS", expense_category=category,
            reviewed=reviewed, pending=pending,
        ))
    db.commit()

    page = export_client.get("/transactions", params={
        "date_from": "2026-12-01", "date_to": "2026-12-04", "business_unit": "BUSINESS",
        "account_id": selected.id, "expense_category": "Office", "reviewed": "1", "q": "AT&T",
    })
    assert "AT&amp;T selected" in page.text
    rows = _download_from_page(export_client, page, "/api/export/transactions")
    assert [row["Description"] for row in rows] == ["AT&T selected"]
