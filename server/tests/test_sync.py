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



@pytest.fixture
def dashboard_client(monkeypatch, session_factory):
    from fastapi.testclient import TestClient

    from app import database, main, recurring
    from app.dashboard import auth

    token = "synthetic-owner-session"
    monkeypatch.setattr(recurring, "decrypt_token", lambda blob: "access-sandbox-test")
    monkeypatch.setattr(recurring, "get_plaid_client", lambda: SimpleNamespace(
        transactions_recurring_get=lambda request: SimpleNamespace(),
    ))
    monkeypatch.setattr(auth, "_get_redis", lambda: SimpleNamespace(
        exists=lambda key: key == f"ledger:session:{token}",
        close=lambda: None,
    ))

    def local_database():
        with session_factory() as session:
            yield session

    monkeypatch.setitem(main.app.dependency_overrides, database.get_db, local_database)
    client = TestClient(main.app, base_url="https://testserver", raise_server_exceptions=False)
    client.cookies.set("ledger_session", token)
    yield client
    client.close()


def _pending_fixture(db, item, monkeypatch, name="t-pending"):
    tx = _txn(name, "acct-1")
    tx.pending = True
    _use(monkeypatch, FakeClient(added=[tx]))
    sync.sync_item(item, db)
    return db.query(Transaction).filter_by(plaid_transaction_id=name).one()


def _posted_fixture(pending_id="t-pending", account_id="acct-1", name="t-posted"):
    tx = _txn(name, account_id, amount=14.75, name="Final card charge")
    tx.pending_transaction_id = pending_id
    return tx


def _remove_plaid_txn(txn_id="t-pending"):
    return SimpleNamespace(transaction_id=txn_id)


@pytest.mark.parametrize("owner_action", ["categorize", "review", "none"])
def test_dashboard_sync_preserves_the_pending_owner_decision(
    dashboard_client, db, item, monkeypatch, owner_action
):
    from app.models import CategorizationRule

    pending = _pending_fixture(db, item, monkeypatch)
    pending.notes = "Existing local note"
    if owner_action != "categorize":
        pending.business_unit = "PERSONAL"
        pending.expense_category = "reviewed-existing-category"
        pending.is_deductible = True
    account = db.get(Account, pending.account_id)
    account.default_business_unit = "PERSONAL"
    db.add(CategorizationRule(
        priority=1, match_field="merchant_name", match_op="equals", match_value="does not match",
        business_unit="PERSONAL", enabled=True,
    ))
    db.commit()
    expected = ("BUSINESS", "chosen-category", False)
    if owner_action == "categorize":
        response = dashboard_client.post(f"/api/transactions/{pending.id}/categorize", json={
            "business_unit": expected[0], "expense_category": expected[1],
            "is_deductible": expected[2],
        })
        assert response.status_code == 200
    elif owner_action == "review":
        assert dashboard_client.post(f"/api/transactions/{pending.id}/review").status_code == 200
        expected = ("PERSONAL", "reviewed-existing-category", True)
    else:
        expected = ("PERSONAL", None, None)

    _use(monkeypatch, FakeClient(
        added=[_posted_fixture(), _txn("unrelated", "acct-1")],
        removed=[_remove_plaid_txn()],
    ))
    assert dashboard_client.post("/api/sync", json={"item_id": item}).json() == {
        "added": 2, "modified": 0, "removed": 1,
    }

    db.rollback()
    assert db.query(Transaction).filter_by(plaid_transaction_id="t-pending").count() == 0
    posted = db.query(Transaction).filter_by(plaid_transaction_id="t-posted").one()
    assert posted.reviewed is (owner_action != "none")
    assert (posted.business_unit, posted.expense_category, posted.is_deductible) == expected
    assert posted.notes == "Existing local note"
    assert float(posted.amount) == 14.75
    assert db.query(Transaction).filter_by(plaid_transaction_id="unrelated").one().business_unit == "PERSONAL"


@pytest.mark.parametrize("posted_owner_edit", [False, True])
def test_removal_after_posting_merges_once_without_overwriting_the_posted_owner(
    dashboard_client, db, item, monkeypatch, posted_owner_edit
):
    pending = _pending_fixture(db, item, monkeypatch)
    _use(monkeypatch, FakeClient(added=[_posted_fixture()]))
    sync.sync_item(item, db)
    posted = db.query(Transaction).filter_by(plaid_transaction_id="t-posted").one()
    pending_id, posted_id = pending.id, posted.id
    assert dashboard_client.post(f"/api/transactions/{pending_id}/categorize", json={
        "business_unit": "PERSONAL", "expense_category": "pending-category",
    }).status_code == 200
    expected = "pending-category"
    if posted_owner_edit:
        assert dashboard_client.post(f"/api/transactions/{posted_id}/categorize", json={
            "business_unit": "PERSONAL", "expense_category": "posted-category",
        }).status_code == 200
        expected = "posted-category"

    _use(monkeypatch, FakeClient(modified=[_posted_fixture()], removed=[_remove_plaid_txn()]))
    assert sync.sync_item(item, db)["removed"] == 1
    assert sync.sync_item(item, db)["removed"] == 0
    db.rollback()
    posted = db.get(Transaction, posted_id)
    assert posted.reviewed is True
    assert posted.expense_category == expected
    assert db.query(Transaction).count() == 1


@pytest.mark.parametrize("successor_case", ["different_account", "ambiguous", "unlinked"])
def test_retiring_a_pending_row_does_not_copy_an_owner_edit_to_an_unproven_successor(
    dashboard_client, db, item, monkeypatch, successor_case
):
    pending = _pending_fixture(db, item, monkeypatch)
    old_pk = pending.id
    assert dashboard_client.post(f"/api/transactions/{old_pk}/review").status_code == 200
    other_accounts = ()
    if successor_case == "different_account":
        posted = [_posted_fixture(account_id="acct-other")]
        other_accounts = [_plaid_account("acct-other")]
    elif successor_case == "ambiguous":
        posted = [_posted_fixture(), _posted_fixture(name="second-posted")]
    else:
        posted = [_posted_fixture(pending_id=None)]
    _use(monkeypatch, FakeClient(
        added=posted, removed=[_remove_plaid_txn()], accounts=other_accounts,
    ))
    assert sync.sync_item(item, db)["removed"] == 1
    assert db.query(Transaction).filter_by(reviewed=True).count() == 0
    assert dashboard_client.post(f"/api/transactions/{old_pk}/review").status_code == 404



def test_owner_edit_committed_during_provider_fetch_is_inherited(
    dashboard_client, db, item, monkeypatch,
):
    pending_id = _pending_fixture(db, item, monkeypatch).id

    class EditDuringFetch(FakeClient):
        def transactions_sync(self, req):
            response = dashboard_client.post(f"/api/transactions/{pending_id}/categorize", json={
                "business_unit": "PERSONAL", "expense_category": "saved-during-fetch",
            })
            assert response.status_code == 200
            return super().transactions_sync(req)

    _use(monkeypatch, EditDuringFetch(added=[_posted_fixture()], removed=[_remove_plaid_txn()]))
    assert sync.sync_item(item, db)["removed"] == 1
    posted = db.query(Transaction).one()
    assert posted.reviewed is True and posted.expense_category == "saved-during-fetch"


@pytest.mark.parametrize("successor_count", [1, 2])
def test_owner_edit_in_flight_uses_only_a_unique_posted_successor(
    dashboard_client, db, item, monkeypatch, session_factory, successor_count,
):
    from sqlalchemy import event

    old_pk = _pending_fixture(db, item, monkeypatch).id
    posted = [_posted_fixture(name=f"posted-{i}") for i in range(successor_count)]
    _use(monkeypatch, FakeClient(added=posted, removed=[_remove_plaid_txn()]))
    commits = []

    def sync_after_owner_reads(_conn, _cursor, statement, _parameters, _context, _many):
        if not commits and statement.lstrip().upper().startswith("UPDATE TRANSACTIONS SET"):
            commits.append(True)
            with session_factory() as other:
                assert sync.sync_item(item, other)["removed"] == 1

    engine = db.get_bind()
    event.listen(engine, "before_cursor_execute", sync_after_owner_reads)
    try:
        response = dashboard_client.post(f"/api/transactions/{old_pk}/categorize", json={
            "business_unit": "PERSONAL", "expense_category": "saved-during-posting",
        })
    finally:
        event.remove(engine, "before_cursor_execute", sync_after_owner_reads)

    assert commits == [True]
    db.rollback()
    if successor_count == 1:
        assert response.status_code == 200
        survivor = db.query(Transaction).one()
        assert survivor.reviewed is True and survivor.expense_category == "saved-during-posting"
    else:
        assert response.status_code == 409
        assert db.query(Transaction).filter_by(reviewed=True).count() == 0
