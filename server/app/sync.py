"""Plaid transaction sync engine.

Uses /transactions/sync (cursor-based) exclusively.
Handles new accounts and added/modified/removed in a single DB transaction;
a failed sync rolls all of it back and leaves the cursor where it was.
Refreshes account balances via /accounts/get after each sync.
Detects ITEM_LOGIN_REQUIRED for re-auth flow.
"""

import json
import logging
import random
import time
from datetime import datetime, timedelta, timezone

from plaid.exceptions import ApiException
from plaid.model.accounts_get_request import AccountsGetRequest
from plaid.model.transactions_sync_request import TransactionsSyncRequest
from plaid.model.transactions_sync_request_options import TransactionsSyncRequestOptions
from sqlalchemy.orm import Session

from .config import get_settings
from .encryption import decrypt_token
from .models import Account, PlaidItem, SyncLog, Transaction
from .plaid_client import get_plaid_client

logger = logging.getLogger(__name__)

# Automatic retry of transient failures. A transient Plaid failure (HTTP 5xx or
# 429, or an API, institution or rate-limit error) leaves the item in "error"
# but eligible for the scheduler again after an exponential backoff, up to a
# bound. Login-required and other failures wait for a manual sync.
TRANSIENT_MARKER = "[transient] "
TRANSIENT_ERROR_TYPES = frozenset({"API_ERROR", "INSTITUTION_ERROR", "RATE_LIMIT_EXCEEDED"})
MAX_TRANSIENT_RETRIES = 6
RETRY_BACKOFF_BASE_SECONDS = 15 * 60
RETRY_BACKOFF_CAP_SECONDS = 24 * 60 * 60


class UnknownAccountError(RuntimeError):
    """A transaction names an account Plaid did not return for this item."""


def _utcnow() -> datetime:
    # Naive UTC, matching how the DateTime columns store and return values.
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _plaid_error(e: ApiException) -> tuple[str, str]:
    """Return (error_code, error_type) from a Plaid ApiException body."""
    body = getattr(e, "body", None)
    if not body:
        return "", ""
    try:
        data = json.loads(body)
    except (json.JSONDecodeError, TypeError):
        return "", ""
    if not isinstance(data, dict):
        return "", ""
    return str(data.get("error_code") or ""), str(data.get("error_type") or "")


def _is_transient(e: ApiException) -> bool:
    status = getattr(e, "status", None)
    if isinstance(status, int) and (status == 429 or status >= 500):
        return True
    _, error_type = _plaid_error(e)
    return error_type in TRANSIENT_ERROR_TYPES


def _record_failure(
    db: Session, item_id: int, started_at: datetime, error: str, status: str
) -> None:
    """Discard everything the failed sync applied, then log the failure on its own.

    The rollback keeps the cursor and the transaction rows at their pre-sync
    state, so nothing from a half-applied page survives. sync_item owns its
    transaction: callers must not leave pending work in the session.
    """
    db.rollback()
    item = db.query(PlaidItem).filter(PlaidItem.id == item_id).first()
    if item is not None:
        item.status = status
    db.add(SyncLog(
        item_id=item_id,
        started_at=started_at,
        finished_at=_utcnow(),
        error=error[:2000],
    ))
    db.commit()


def sync_item(item_id: int, db: Session) -> dict:
    """Sync transactions for a single Plaid Item. Returns counts dict.

    All writes (new accounts, added/modified/removed transactions, the cursor)
    commit together or not at all.
    """
    item = db.query(PlaidItem).filter(PlaidItem.id == item_id).first()
    if not item:
        raise ValueError(f"Item {item_id} not found")

    started_at = _utcnow()
    plaid_item_id = item.plaid_item_id
    institution_name = item.institution_name

    client = get_plaid_client()
    settings = get_settings()
    access_token = decrypt_token(item.access_token)

    added_all, modified_all, removed_ids = [], [], []
    cursor = item.cursor or ""
    has_more = True

    try:
        while has_more:
            req = TransactionsSyncRequest(
                access_token=access_token,
                cursor=cursor,
                count=settings.sync_batch_size,
                options=TransactionsSyncRequestOptions(
                    include_personal_finance_category=True,
                ),
            )
            resp = client.transactions_sync(req)
            added_all.extend(resp.added)
            modified_all.extend(resp.modified)
            removed_ids.extend(t.transaction_id for t in resp.removed)
            cursor = resp.next_cursor
            has_more = resp.has_more

        # An account added to an existing bank connection appears in the
        # transaction pages before it exists here. Store it first, inside this
        # same transaction.
        known = {
            a.plaid_account_id
            for a in db.query(Account).filter(Account.item_id == item.id).all()
        }
        referenced = {t.account_id for t in added_all + modified_all}
        if referenced - known:
            _upsert_accounts(client, access_token, item.id, db)

        added_count = _upsert_transactions(db, item, added_all)
        modified_count = _upsert_transactions(db, item, modified_all)
        _preserve_pending_edits(db, item.id, removed_ids)
        removed_count = _soft_delete_transactions(db, removed_ids)

        item.cursor = cursor
        item.last_synced_at = _utcnow()
        item.status = "healthy"

        db.add(SyncLog(
            item_id=item_id,
            started_at=started_at,
            finished_at=_utcnow(),
            added_count=added_count,
            modified_count=modified_count,
            removed_count=removed_count,
        ))
        db.commit()

        _refresh_balances(access_token, item.id, db)

        logger.info(
            "Synced item=%s inst=%s added=%d modified=%d removed=%d",
            plaid_item_id,
            institution_name,
            added_count,
            modified_count,
            removed_count,
        )
        return {
            "added": added_count,
            "modified": modified_count,
            "removed": removed_count,
        }

    except ApiException as e:
        error_code, _ = _plaid_error(e)
        if error_code == "ITEM_LOGIN_REQUIRED":
            _record_failure(db, item_id, started_at, "ITEM_LOGIN_REQUIRED", "reauth_required")
            logger.warning(
                "Item %s (%s) requires re-authentication",
                plaid_item_id,
                institution_name,
            )
            return {"error": "reauth_required"}

        marker = TRANSIENT_MARKER if _is_transient(e) else ""
        _record_failure(db, item_id, started_at, marker + str(e), "error")
        logger.exception("Sync failed for item %s", plaid_item_id)
        raise

    except Exception as e:
        _record_failure(db, item_id, started_at, str(e) or type(e).__name__, "error")
        logger.exception("Sync failed for item %s", plaid_item_id)
        raise


def _retry_due(item_id: int, db: Session, now: datetime) -> bool:
    """True when an errored item's failures are all transient and its backoff has passed."""
    logs = (
        db.query(SyncLog)
        .filter(SyncLog.item_id == item_id)
        .order_by(SyncLog.id.desc())
        .limit(MAX_TRANSIENT_RETRIES + 1)
        .all()
    )
    failures = 0
    last_failure_at = None
    for log in logs:
        if not log.error:
            break  # the last success ends the failure streak
        if not log.error.startswith(TRANSIENT_MARKER):
            return False  # a non-transient failure waits for a manual sync
        failures += 1
        if last_failure_at is None:
            last_failure_at = log.finished_at or log.started_at
    if failures == 0 or failures > MAX_TRANSIENT_RETRIES:
        return False
    delay = min(RETRY_BACKOFF_BASE_SECONDS * 2 ** (failures - 1), RETRY_BACKOFF_CAP_SECONDS)
    return last_failure_at is None or now >= last_failure_at + timedelta(seconds=delay)


def sync_all_healthy(db: Session) -> list[dict]:
    """Sync healthy items, plus errored items whose transient-failure retry is due.

    Called by scheduler. Applies random jitter (5-30s) between each item to
    avoid thundering-herd on Plaid's rate limits when multiple items sync in
    the same cycle.
    """
    now = _utcnow()
    candidates = (
        db.query(PlaidItem)
        .filter(PlaidItem.status.in_(("healthy", "error")))
        .order_by(PlaidItem.id)
        .all()
    )
    items = [
        (i.id, i.institution_name)
        for i in candidates
        if i.status == "healthy" or _retry_due(i.id, db, now)
    ]
    results = []
    for n, (item_id, institution) in enumerate(items):
        if n > 0:
            jitter = random.randint(5, 30)
            logger.debug("Sync jitter: sleeping %ds before item %s", jitter, institution)
            time.sleep(jitter)
        try:
            result = sync_item(item_id, db)
            results.append({"item_id": item_id, "institution": institution, **result})
        except Exception:
            results.append({"item_id": item_id, "institution": institution, "error": "failed"})
    return results


def _upsert_transactions(db: Session, item: PlaidItem, plaid_txns: list) -> int:
    """Insert or update transactions from Plaid response objects.

    Flushes in batches of 50 to avoid exceeding MySQL max_allowed_packet
    on large initial syncs (400+ transactions).
    """
    account_map = {
        a.plaid_account_id: a.id
        for a in db.query(Account).filter(Account.item_id == item.id).all()
    }
    count = 0
    batch_size = 50

    for t in plaid_txns:
        account_db_id = account_map.get(t.account_id)
        if not account_db_id:
            # Never skip it: skipping and then advancing the cursor loses the
            # transaction for good. Fail the sync so the page is fetched again.
            raise UnknownAccountError(
                f"Unknown account {t.account_id} in transaction {t.transaction_id}"
            )

        location = t.location if hasattr(t, "location") and t.location else None
        pfc = None
        if hasattr(t, "personal_finance_category") and t.personal_finance_category:
            pfc = t.personal_finance_category

        counterparty_name = None
        counterparty_type = None
        counterparty_logo = None
        counterparty_website = None
        if hasattr(t, "counterparties") and t.counterparties:
            cp = t.counterparties[0]
            counterparty_name = getattr(cp, "name", None)
            counterparty_type = str(getattr(cp, "type", "")) if getattr(cp, "type", None) else None
            counterparty_logo = getattr(cp, "logo_url", None)
            counterparty_website = getattr(cp, "website", None)

        values = {
            "plaid_transaction_id": t.transaction_id,
            "account_id": account_db_id,
            "amount": float(t.amount),
            "iso_currency_code": getattr(t, "iso_currency_code", "USD") or "USD",
            "txn_date": t.date,
            "txn_datetime": getattr(t, "datetime", None),
            "posted_date": getattr(t, "authorized_date", None),
            "name": t.name,
            "merchant_name": getattr(t, "merchant_name", None),
            "original_description": getattr(t, "original_description", None),
            "payment_channel": getattr(t, "payment_channel", None),
            "pending": 1 if t.pending else 0,
            "pending_transaction_id": getattr(t, "pending_transaction_id", None),
            "pfc_primary": pfc.primary if pfc else None,
            "pfc_detailed": pfc.detailed if pfc else None,
            "pfc_confidence": getattr(pfc, "confidence_level", None) if pfc else None,
            "counterparty_name": counterparty_name,
            "counterparty_type": counterparty_type,
            "counterparty_logo_url": counterparty_logo,
            "counterparty_website": counterparty_website,
            "mcc": getattr(t, "merchant_entity_id", None),
            "city": location.city if location else None,
            "region": location.region if location else None,
            "postal_code": location.postal_code if location else None,
            "country": location.country if location else None,
            "lat": location.lat if location and location.lat else None,
            "lon": location.lon if location and location.lon else None,
        }

        existing = (
            db.query(Transaction)
            .filter(Transaction.plaid_transaction_id == t.transaction_id)
            .first()
        )
        if existing:
            for col, val in values.items():
                if col == "plaid_transaction_id":
                    continue
                db_col = col
                if col == "txn_date":
                    db_col = "date"
                elif col == "txn_datetime":
                    db_col = "datetime"
                setattr(existing, db_col, val)
        else:
            txn = Transaction(
                plaid_transaction_id=values["plaid_transaction_id"],
                account_id=values["account_id"],
                amount=values["amount"],
                iso_currency_code=values["iso_currency_code"],
                date=values["txn_date"],
                datetime=values["txn_datetime"],
                posted_date=values["posted_date"],
                name=values["name"],
                merchant_name=values["merchant_name"],
                original_description=values["original_description"],
                payment_channel=values["payment_channel"],
                pending=values["pending"],
                pending_transaction_id=values["pending_transaction_id"],
                pfc_primary=values["pfc_primary"],
                pfc_detailed=values["pfc_detailed"],
                pfc_confidence=values["pfc_confidence"],
                counterparty_name=values["counterparty_name"],
                counterparty_type=values["counterparty_type"],
                counterparty_logo_url=values["counterparty_logo_url"],
                counterparty_website=values["counterparty_website"],
                mcc=values["mcc"],
                city=values["city"],
                region=values["region"],
                postal_code=values["postal_code"],
                country=values["country"],
                lat=values["lat"],
                lon=values["lon"],
            )
            db.add(txn)
        count += 1

        if count % batch_size == 0:
            db.flush()

    db.flush()
    return count


def posted_successors(db: Session, account_id: int, pending_plaid_id: str):
    return db.query(Transaction).filter(
        Transaction.pending_transaction_id == pending_plaid_id,
        Transaction.account_id == account_id,
        Transaction.pending.is_(False),
    )


def _preserve_pending_edits(db: Session, item_id: int, removed_ids: list[str]) -> None:
    """Carry owner decisions onto a uniquely linked posted charge before deleting its pending row."""
    if not removed_ids:
        return

    item_accounts = db.query(Account.id).filter(Account.item_id == item_id)
    pending_rows = (
        db.query(Transaction)
        .filter(
            Transaction.plaid_transaction_id.in_(removed_ids),
            Transaction.account_id.in_(item_accounts),
            Transaction.pending.is_(True),
        )
        .order_by(Transaction.id)
        .with_for_update()
        .populate_existing()
        .all()
    )
    for pending in pending_rows:
        if not pending.reviewed and pending.notes is None:
            continue

        successors = posted_successors(db, pending.account_id, pending.plaid_transaction_id)
        candidates = successors.with_entities(Transaction.id).limit(2).all()
        if len(candidates) != 1:
            continue

        # Lock only the identified successor. The provider link has no lookup index.
        posted = (
            successors.filter(Transaction.id == candidates[0].id)
            .with_for_update()
            .populate_existing()
            .first()
        )
        if posted is None:
            continue
        if pending.reviewed and not posted.reviewed:
            posted.reviewed = True
            posted.business_unit = pending.business_unit
            posted.expense_category = pending.expense_category
            posted.is_deductible = pending.is_deductible
            posted.rule_id = pending.rule_id
        if posted.notes is None:
            posted.notes = pending.notes

    db.flush()


def _soft_delete_transactions(db: Session, transaction_ids: list[str]) -> int:
    """Remove transactions that Plaid has removed (pending -> posted swap)."""
    if not transaction_ids:
        return 0
    result = (
        db.query(Transaction)
        .filter(Transaction.plaid_transaction_id.in_(transaction_ids))
        .delete(synchronize_session="fetch")
    )
    db.flush()
    return result


def _refresh_balances(access_token: str, item_db_id: int, db: Session):
    """Update account balances via /accounts/get after sync."""
    try:
        client = get_plaid_client()
        req = AccountsGetRequest(access_token=access_token)
        resp = client.accounts_get(req)
        for acct in resp.accounts:
            db_acct = (
                db.query(Account)
                .filter(Account.plaid_account_id == acct.account_id)
                .first()
            )
            if db_acct:
                bal = acct.balances
                db_acct.current_balance = bal.current
                db_acct.available_balance = bal.available
                db_acct.credit_limit = bal.limit
                db_acct.iso_currency_code = bal.iso_currency_code or "USD"
        db.commit()
    except Exception:
        db.rollback()
        logger.exception("Balance refresh failed for item_id=%d", item_db_id)


def _upsert_accounts(client, access_token: str, item_db_id: int, db: Session) -> list[int]:
    """Insert accounts Plaid returns that are not stored yet. Flushes, never commits."""
    req = AccountsGetRequest(access_token=access_token)
    resp = client.accounts_get(req)
    ids = []
    for acct in resp.accounts:
        existing = (
            db.query(Account)
            .filter(Account.plaid_account_id == acct.account_id)
            .first()
        )
        if existing:
            ids.append(existing.id)
            continue
        bal = acct.balances
        db_acct = Account(
            plaid_account_id=acct.account_id,
            item_id=item_db_id,
            name=acct.name,
            official_name=getattr(acct, "official_name", None),
            type=str(acct.type) if acct.type else None,
            subtype=str(acct.subtype) if acct.subtype else None,
            mask=getattr(acct, "mask", None),
            current_balance=bal.current,
            available_balance=bal.available,
            credit_limit=bal.limit,
            iso_currency_code=bal.iso_currency_code or "USD",
        )
        db.add(db_acct)
        db.flush()
        ids.append(db_acct.id)
    return ids


def store_accounts_from_plaid(access_token: str, item_db_id: int, db: Session):
    """Fetch and store accounts after initial Link. Returns list of db IDs."""
    ids = _upsert_accounts(get_plaid_client(), access_token, item_db_id, db)
    db.commit()
    return ids
