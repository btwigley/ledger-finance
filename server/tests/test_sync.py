"""Bank sync integrity: rollback on failure, new accounts, transient retry."""

import json
from datetime import date, timedelta
from types import SimpleNamespace

import pytest
from plaid.exceptions import ApiException

from app import sync
from app.models import Account, PlaidItem, SyncLog, Transaction


def _txn(txn_id, account_id, amount=12.5, name="Coffee"):
    return SimpleNamespace(
        transaction_id=txn_id, account_id=account_id, amount=amount,
        date=date(2026, 11, 1), name=name, merchant_name=name, pending=False,
    )


def _plaid_account(account_id, name="Checking"):
    return SimpleNamespace(
        account_id=account_id, name=name, official_name=None, type="depository",
        subtype="checking", mask="0000",
        balances=SimpleNamespace(current=100, available=90, limit=None, iso_currency_code="USD"),
    )


class FakeClient:
    """Stub Plaid client: one transactions page, a fixed account list."""

    def __init__(self, added=(), modified=(), removed=(), accounts=(), sync_error=None):
        self.page = SimpleNamespace(
            added=list(added), modified=list(modified), removed=list(removed),
            next_cursor="new", has_more=False,
        )
        self.accounts = list(accounts)
        self.sync_error = sync_error
        self.sync_calls = 0

    def transactions_sync(self, req):
        self.sync_calls += 1
        if self.sync_error is not None:
            raise self.sync_error
        return self.page

    def accounts_get(self, req):
        return SimpleNamespace(accounts=self.accounts)


@pytest.fixture
def item(db, monkeypatch):
    monkeypatch.setattr(sync, "decrypt_token", lambda blob: "access-sandbox-test")
    row = PlaidItem(
        plaid_item_id="item-1", institution_id="ins_1", institution_name="Test Bank",
        access_token=b"x", cursor="old", status="healthy",
    )
    db.add(row)
    db.flush()
    db.add(Account(plaid_account_id="acct-1", item_id=row.id, name="Checking"))
    db.commit()
    return row.id


def _use(monkeypatch, client):
    monkeypatch.setattr(sync, "get_plaid_client", lambda: client)
    return client


def _api_error(status, error_type="", error_code=""):
    e = ApiException(status=status, reason="synthetic")
    e.body = json.dumps({"error_type": error_type, "error_code": error_code})
    return e


def test_failed_sync_rolls_back_every_row_and_keeps_the_cursor(db, session_factory, item, monkeypatch):
    # One good added row, then a modified row whose amount cannot convert.
    _use(monkeypatch, FakeClient(
        added=[_txn("t-added", "acct-1")],
        modified=[_txn("t-bad", "acct-1", amount="not-a-number")],
    ))
    with pytest.raises(ValueError):
        sync.sync_item(item, db)

    fresh = session_factory()
    try:
        assert fresh.query(Transaction).count() == 0
        stored = fresh.get(PlaidItem, item)
        assert stored.cursor == "old"
        assert stored.status == "error"
        logs = fresh.query(SyncLog).all()
        assert len(logs) == 1 and logs[0].error
    finally:
        fresh.close()


def test_new_account_and_its_transaction_are_stored_before_the_cursor_moves(db, item, monkeypatch):
    _use(monkeypatch, FakeClient(
        added=[_txn("t-new", "acct-new")],
        accounts=[_plaid_account("acct-1"), _plaid_account("acct-new", "Savings")],
    ))
    result = sync.sync_item(item, db)

    assert result["added"] == 1
    new_acct = db.query(Account).filter_by(plaid_account_id="acct-new").one()
    assert new_acct.item_id == item
    assert db.query(Transaction).filter_by(plaid_transaction_id="t-new").one().account_id == new_acct.id
    assert db.get(PlaidItem, item).cursor == "new"


def test_unresolvable_account_fails_without_advancing_the_cursor(db, session_factory, item, monkeypatch):
    _use(monkeypatch, FakeClient(
        added=[_txn("t-ok", "acct-1"), _txn("t-orphan", "acct-missing")],
        accounts=[_plaid_account("acct-1")],
    ))
    with pytest.raises(sync.UnknownAccountError):
        sync.sync_item(item, db)

    fresh = session_factory()
    try:
        assert fresh.query(Transaction).count() == 0
        assert fresh.get(PlaidItem, item).cursor == "old"
    finally:
        fresh.close()


def test_transient_failure_recovers_on_a_later_cycle(db, item, monkeypatch):
    now = sync._utcnow()
    monkeypatch.setattr(sync, "_utcnow", lambda: now)
    client = _use(monkeypatch, FakeClient(sync_error=_api_error(503, "API_ERROR")))
    with pytest.raises(ApiException):
        sync.sync_item(item, db)
    assert db.get(PlaidItem, item).status == "error"

    # Before the backoff has passed, the scheduler leaves it alone.
    client.sync_error = None
    assert sync.sync_all_healthy(db) == []
    assert client.sync_calls == 1

    # After it, the same item is picked up and recovers with no dashboard action.
    monkeypatch.setattr(sync, "_utcnow", lambda: now + timedelta(hours=1))
    results = sync.sync_all_healthy(db)
    assert results and results[0]["item_id"] == item and "error" not in results[0]
    assert db.get(PlaidItem, item).status == "healthy"


@pytest.mark.parametrize("error", [
    _api_error(400, "INVALID_INPUT", "INVALID_ACCESS_TOKEN"),
    _api_error(400, "ITEM_ERROR", "ITEM_LOGIN_REQUIRED"),
])
def test_non_transient_failures_are_not_retried_automatically(db, item, monkeypatch, error):
    now = sync._utcnow()
    monkeypatch.setattr(sync, "_utcnow", lambda: now)
    client = _use(monkeypatch, FakeClient(sync_error=error))
    try:
        sync.sync_item(item, db)
    except ApiException:
        pass
    assert db.get(PlaidItem, item).status in ("error", "reauth_required")

    monkeypatch.setattr(sync, "_utcnow", lambda: now + timedelta(days=2))
    assert sync.sync_all_healthy(db) == []
    assert client.sync_calls == 1


def test_transient_retries_stop_after_the_bound(db, item, monkeypatch):
    now = sync._utcnow()
    for n in range(sync.MAX_TRANSIENT_RETRIES + 1):
        db.add(SyncLog(item_id=item, started_at=now, finished_at=now,
                       error=sync.TRANSIENT_MARKER + f"503 #{n}"))
    db.get(PlaidItem, item).status = "error"
    db.commit()
    assert not sync._retry_due(item, db, now + timedelta(days=30))
