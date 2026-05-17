"""Plaid transaction sync engine.

Uses /transactions/sync (cursor-based) exclusively.
Handles added/modified/removed in a single DB transaction.
Refreshes account balances via /accounts/get after each sync.
Detects ITEM_LOGIN_REQUIRED for re-auth flow.
"""

import logging
import random
import time
from datetime import datetime, timezone

from plaid.exceptions import ApiException
from plaid.model.accounts_get_request import AccountsGetRequest
from plaid.model.transactions_sync_request import TransactionsSyncRequest
from plaid.model.transactions_sync_request_options import TransactionsSyncRequestOptions
from sqlalchemy import text
from sqlalchemy.orm import Session

from .config import get_settings
from .encryption import decrypt_token
from .models import Account, PlaidItem, SyncLog, Transaction
from .plaid_client import get_plaid_client

logger = logging.getLogger(__name__)


def sync_item(item_id: int, db: Session) -> dict:
    """Sync transactions for a single Plaid Item. Returns counts dict."""
    item = db.query(PlaidItem).filter(PlaidItem.id == item_id).first()
    if not item:
        raise ValueError(f"Item {item_id} not found")

    log = SyncLog(item_id=item_id, started_at=datetime.now(timezone.utc))
    db.add(log)
    db.flush()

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

        added_count = _upsert_transactions(db, item, added_all)
        modified_count = _upsert_transactions(db, item, modified_all)
        removed_count = _soft_delete_transactions(db, removed_ids)

        item.cursor = cursor
        item.last_synced_at = datetime.now(timezone.utc)
        item.status = "healthy"

        log.added_count = added_count
        log.modified_count = modified_count
        log.removed_count = removed_count
        log.finished_at = datetime.now(timezone.utc)
        db.commit()

        _refresh_balances(access_token, item.id, db)

        logger.info(
            "Synced item=%s inst=%s added=%d modified=%d removed=%d",
            item.plaid_item_id,
            item.institution_name,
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
        error_code = ""
        if hasattr(e, "body") and e.body:
            import json
            try:
                body = json.loads(e.body)
                error_code = body.get("error_code", "")
            except (json.JSONDecodeError, TypeError):
                pass

        if error_code == "ITEM_LOGIN_REQUIRED":
            item.status = "reauth_required"
            log.error = "ITEM_LOGIN_REQUIRED"
            log.finished_at = datetime.now(timezone.utc)
            db.commit()
            logger.warning(
                "Item %s (%s) requires re-authentication",
                item.plaid_item_id,
                item.institution_name,
            )
            return {"error": "reauth_required"}

        log.error = str(e)[:2000]
        log.finished_at = datetime.now(timezone.utc)
        item.status = "error"
        db.commit()
        logger.exception("Sync failed for item %s", item.plaid_item_id)
        raise

    except Exception as e:
        log.error = str(e)[:2000]
        log.finished_at = datetime.now(timezone.utc)
        item.status = "error"
        db.commit()
        logger.exception("Sync failed for item %s", item.plaid_item_id)
        raise


def sync_all_healthy(db: Session) -> list[dict]:
    """Sync all items with status='healthy'. Called by scheduler.

    Applies random jitter (0-30s) between each item to avoid thundering-herd
    on Plaid's rate limits when multiple items sync in the same cycle.
    """
    items = db.query(PlaidItem).filter(PlaidItem.status == "healthy").all()
    results = []
    for i, item in enumerate(items):
        if i > 0:
            jitter = random.randint(5, 30)
            logger.debug("Sync jitter: sleeping %ds before item %s", jitter, item.institution_name)
            time.sleep(jitter)
        try:
            result = sync_item(item.id, db)
            results.append({"item_id": item.id, "institution": item.institution_name, **result})
        except Exception:
            results.append({"item_id": item.id, "institution": item.institution_name, "error": "failed"})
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
            logger.warning("Unknown account %s in transaction %s", t.account_id, t.transaction_id)
            continue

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
        logger.exception("Balance refresh failed for item_id=%d", item_db_id)


def store_accounts_from_plaid(access_token: str, item_db_id: int, db: Session):
    """Fetch and store accounts after initial Link. Returns list of db IDs."""
    client = get_plaid_client()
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
    db.commit()
    return ids
