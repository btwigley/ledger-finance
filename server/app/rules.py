"""Categorization rules engine.

Priority-ordered rule walker with compiled regex cache.
Precedence: matched rule > accounts.default_business_unit > NULL (unreviewed).
"""

import logging
import re
from functools import lru_cache

from sqlalchemy import text
from sqlalchemy.orm import Session

from .models import Account, CategorizationRule, Transaction

logger = logging.getLogger(__name__)


@lru_cache(maxsize=512)
def _compile_regex(pattern: str) -> re.Pattern:
    return re.compile(pattern, re.IGNORECASE)


def apply_rules(
    db: Session,
    transaction_ids: list[int] | None = None,
):
    """Apply categorization rules to transactions.

    If transaction_ids is provided, only those are processed.
    Otherwise, processes all transactions with business_unit IS NULL.
    """
    rules = (
        db.query(CategorizationRule)
        .filter(CategorizationRule.enabled == True)
        .order_by(CategorizationRule.priority.asc())
        .all()
    )
    if not rules:
        return

    if transaction_ids:
        txns = (
            db.query(Transaction)
            .filter(Transaction.id.in_(transaction_ids))
            .all()
        )
    else:
        txns = (
            db.query(Transaction)
            .filter(Transaction.business_unit.is_(None))
            .all()
        )

    if not txns:
        return

    account_defaults = {
        a.id: a.default_business_unit
        for a in db.query(Account).filter(Account.default_business_unit.isnot(None)).all()
    }

    matched_count = 0
    fallback_count = 0

    for txn in txns:
        rule_matched = False
        for rule in rules:
            if not _rule_matches(rule, txn):
                continue

            txn.business_unit = rule.business_unit
            txn.expense_category = rule.expense_category
            txn.is_deductible = rule.is_deductible
            txn.rule_id = rule.id
            rule.hit_count = (rule.hit_count or 0) + 1
            rule.last_matched_at = text("NOW()")
            rule_matched = True
            matched_count += 1
            break

        if not rule_matched:
            default_bu = account_defaults.get(txn.account_id)
            if default_bu:
                txn.business_unit = default_bu
                fallback_count += 1

    db.commit()
    logger.info(
        "Rules applied: %d matched, %d account-default fallback, %d total",
        matched_count,
        fallback_count,
        len(txns),
    )


def _rule_matches(rule: CategorizationRule, txn: Transaction) -> bool:
    """Check if a single rule matches a transaction."""
    if rule.account_id_filter and rule.account_id_filter != txn.account_id:
        return False
    if rule.amount_min is not None and (txn.amount is None or txn.amount < rule.amount_min):
        return False
    if rule.amount_max is not None and (txn.amount is None or txn.amount > rule.amount_max):
        return False

    field_val = _get_field_value(rule.match_field, txn)
    if not field_val:
        return False

    if rule.match_op == "regex":
        try:
            return bool(_compile_regex(rule.match_value).search(field_val))
        except re.error:
            logger.warning("Invalid regex in rule %d: %s", rule.id, rule.match_value)
            return False
    elif rule.match_op == "equals":
        return field_val.lower() == rule.match_value.lower()
    elif rule.match_op == "in":
        values = {v.strip().lower() for v in rule.match_value.split(",")}
        return field_val.lower() in values

    return False


def _get_field_value(field_name: str, txn: Transaction) -> str | None:
    """Extract the field value from a transaction for rule matching."""
    mapping = {
        "merchant_name": txn.merchant_name,
        "name": txn.name,
        "pfc_detailed": txn.pfc_detailed,
        "pfc_primary": txn.pfc_primary,
        "mcc": txn.mcc,
        "account_id": str(txn.account_id) if txn.account_id else None,
        "counterparty_website": txn.counterparty_website,
    }
    val = mapping.get(field_name)
    return str(val) if val is not None else None


def preview_rule(
    db: Session,
    match_field: str,
    match_op: str,
    match_value: str,
    limit: int = 50,
) -> list[dict]:
    """Preview which unmatched transactions a rule would hit."""
    txns = (
        db.query(Transaction)
        .filter(Transaction.business_unit.is_(None))
        .order_by(Transaction.date.desc())
        .limit(500)
        .all()
    )

    dummy_rule = CategorizationRule(
        match_field=match_field,
        match_op=match_op,
        match_value=match_value,
    )

    hits = []
    for txn in txns:
        if _rule_matches(dummy_rule, txn):
            hits.append({
                "id": txn.id,
                "date": str(txn.date),
                "merchant_name": txn.merchant_name,
                "name": txn.name,
                "amount": float(txn.amount) if txn.amount else 0,
                "pfc_detailed": txn.pfc_detailed,
            })
            if len(hits) >= limit:
                break
    return hits
