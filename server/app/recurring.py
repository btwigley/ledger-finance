"""Recurring transaction detection.

Primary: Plaid /transactions/recurring/get endpoint.
Supplemental: custom detection for streams Plaid misses (annual, irregular).
"""

import logging
from collections import defaultdict
from datetime import timedelta
from statistics import mean, stdev

from plaid.model.transactions_recurring_get_request import (
    TransactionsRecurringGetRequest,
)
from sqlalchemy.orm import Session

from .encryption import decrypt_token
from .models import Account, PlaidItem, RecurringStream, Transaction
from .plaid_client import get_plaid_client

logger = logging.getLogger(__name__)

_FREQ_BUCKETS = [
    ("WEEKLY", 7, 1.5),
    ("BIWEEKLY", 14, 2),
    ("SEMI_MONTHLY", 15, 2),
    ("MONTHLY", 30, 4),
    ("QUARTERLY", 91, 7),
    ("SEMI_ANNUALLY", 182, 14),
    ("ANNUALLY", 365, 21),
]


def refresh_recurring_for_item(item_id: int, db: Session):
    """Pull Plaid recurring streams for one item and upsert into DB."""
    item = db.query(PlaidItem).filter(PlaidItem.id == item_id).first()
    if not item:
        return

    access_token = decrypt_token(item.access_token)
    account_ids = [
        a.plaid_account_id
        for a in db.query(Account).filter(Account.item_id == item.id).all()
    ]
    if not account_ids:
        return

    client = get_plaid_client()
    try:
        resp = client.transactions_recurring_get(
            TransactionsRecurringGetRequest(
                access_token=access_token,
                account_ids=account_ids,
            )
        )
    except Exception:
        logger.exception("Recurring detection failed for item %s", item.plaid_item_id)
        return

    account_map = {
        a.plaid_account_id: a.id
        for a in db.query(Account).filter(Account.item_id == item.id).all()
    }

    all_streams = []
    if hasattr(resp, "inflow_streams") and resp.inflow_streams:
        all_streams.extend(resp.inflow_streams)
    if hasattr(resp, "outflow_streams") and resp.outflow_streams:
        all_streams.extend(resp.outflow_streams)

    upserted = 0
    for stream in all_streams:
        stream_id = stream.stream_id
        acct_db_id = account_map.get(stream.account_id)
        if not acct_db_id:
            continue

        freq_str = str(stream.frequency) if hasattr(stream, "frequency") else "UNKNOWN"
        status_str = str(stream.status) if hasattr(stream, "status") else "MATURE"

        existing = (
            db.query(RecurringStream)
            .filter(RecurringStream.plaid_stream_id == stream_id)
            .first()
        )
        if existing and existing.is_user_modified:
            continue

        vals = dict(
            plaid_stream_id=stream_id,
            account_id=acct_db_id,
            merchant_name=getattr(stream, "merchant_name", None) or getattr(stream, "description", "Unknown"),
            description=getattr(stream, "description", None),
            category=getattr(stream, "personal_finance_category", {}).get("primary", None)
            if hasattr(stream, "personal_finance_category") and stream.personal_finance_category
            else None,
            frequency=freq_str if freq_str in dict(_freq_enum_set()) else "UNKNOWN",
            average_amount=float(stream.average_amount.amount)
            if hasattr(stream, "average_amount") and hasattr(stream.average_amount, "amount")
            else float(stream.average_amount) if hasattr(stream, "average_amount") else None,
            last_amount=float(stream.last_amount.amount)
            if hasattr(stream, "last_amount") and hasattr(stream.last_amount, "amount")
            else float(stream.last_amount) if hasattr(stream, "last_amount") else None,
            last_date=stream.last_date if hasattr(stream, "last_date") else None,
            predicted_next_date=getattr(stream, "predicted_next_date", None),
            first_date=stream.first_date if hasattr(stream, "first_date") else None,
            status=status_str if status_str in {"MATURE", "EARLY_DETECTION", "TOMBSTONED"} else "MATURE",
            is_active=status_str != "TOMBSTONED",
            detection_source="plaid",
        )

        if existing:
            for k, v in vals.items():
                if k != "plaid_stream_id":
                    setattr(existing, k, v)
            stream_db_id = existing.id
        else:
            new_stream = RecurringStream(**vals)
            db.add(new_stream)
            db.flush()
            stream_db_id = new_stream.id
        upserted += 1

        txn_ids = getattr(stream, "transaction_ids", [])
        if txn_ids:
            db.query(Transaction).filter(
                Transaction.plaid_transaction_id.in_(txn_ids)
            ).update(
                {Transaction.recurring_stream_id: stream_db_id},
                synchronize_session="fetch",
            )

    db.commit()
    logger.info(
        "Recurring refresh item=%s streams_upserted=%d", item.plaid_item_id, upserted
    )


def refresh_recurring_all(db: Session):
    """Refresh recurring streams for all healthy items."""
    items = db.query(PlaidItem).filter(PlaidItem.status == "healthy").all()
    for item in items:
        refresh_recurring_for_item(item.id, db)
    detect_custom_recurring(db)


def detect_custom_recurring(db: Session):
    """Supplemental detection for streams Plaid misses.

    Groups unlinked transactions by normalized merchant, checks interval
    consistency and amount stability against frequency buckets.
    """
    txns = (
        db.query(Transaction)
        .filter(
            Transaction.recurring_stream_id.is_(None),
            Transaction.merchant_name.isnot(None),
            Transaction.pending == False,
        )
        .order_by(Transaction.date.asc())
        .all()
    )

    groups: dict[tuple[int, str], list] = defaultdict(list)
    for t in txns:
        key = (t.account_id, _normalize_merchant(t.merchant_name))
        groups[key].append((t.date, float(t.amount)))

    new_streams = 0
    for (account_id, merchant), entries in groups.items():
        if len(entries) < 2:
            continue

        entries.sort()
        intervals = [(b[0] - a[0]).days for a, b in zip(entries, entries[1:])]
        amounts = [e[1] for e in entries]

        if not intervals:
            continue

        median_interval = sorted(intervals)[len(intervals) // 2]
        avg_amount = mean(amounts)
        amount_cv = stdev(amounts) / avg_amount if len(amounts) > 1 and avg_amount else 0

        for freq_name, target_days, tolerance in _FREQ_BUCKETS:
            if abs(median_interval - target_days) > tolerance:
                continue
            fits = sum(1 for i in intervals if abs(i - target_days) <= tolerance * 1.5)
            if fits / len(intervals) < 0.7:
                continue
            if amount_cv > 0.15:
                continue

            existing = (
                db.query(RecurringStream)
                .filter(
                    RecurringStream.account_id == account_id,
                    RecurringStream.merchant_name == merchant,
                    RecurringStream.detection_source == "custom",
                )
                .first()
            )
            if existing:
                break

            stream = RecurringStream(
                account_id=account_id,
                merchant_name=merchant,
                frequency=freq_name,
                average_amount=round(avg_amount, 2),
                last_amount=amounts[-1],
                last_date=entries[-1][0],
                predicted_next_date=entries[-1][0] + timedelta(days=target_days),
                first_date=entries[0][0],
                status="MATURE" if len(entries) >= 3 else "EARLY_DETECTION",
                is_active=True,
                detection_source="custom",
            )
            db.add(stream)
            db.flush()

            txn_dates = {e[0] for e in entries}
            db.query(Transaction).filter(
                Transaction.account_id == account_id,
                Transaction.merchant_name.ilike(f"%{merchant}%"),
                Transaction.date.in_(txn_dates),
                Transaction.recurring_stream_id.is_(None),
            ).update(
                {Transaction.recurring_stream_id: stream.id},
                synchronize_session="fetch",
            )
            new_streams += 1
            break

    if new_streams:
        db.commit()
        logger.info("Custom recurring detection found %d new streams", new_streams)


def _normalize_merchant(name: str) -> str:
    """Lowercase, strip trailing numbers/IDs, collapse whitespace."""
    import re
    name = name.lower().strip()
    name = re.sub(r"[#*]\d+$", "", name)
    name = re.sub(r"\s+", " ", name)
    return name.strip()


def _freq_enum_set() -> set[tuple[str, int]]:
    return {(name, days) for name, days, _ in _FREQ_BUCKETS} | {("UNKNOWN", 0)}
