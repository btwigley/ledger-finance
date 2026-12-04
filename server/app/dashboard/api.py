"""Dashboard JSON API endpoints (AJAX calls from the frontend)."""

import csv
import io
import logging
from datetime import date, timedelta
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.requests import Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlalchemy.orm import Session

from ..config import get_settings
from ..database import get_db
from ..encryption import encrypt_token, decrypt_token
from ..models import Account, CategorizationRule, PlaidItem, RecurringStream, Transaction
from ..plaid_client import get_plaid_client
from ..rules import apply_rules, preview_rule
from ..sync import posted_successors, store_accounts_from_plaid, sync_item
from .auth import require_auth, validate_session

logger = logging.getLogger(__name__)
router = APIRouter()


def _require_api_auth(request: Request):
    if not validate_session(request):
        raise HTTPException(status_code=401, detail="Not authenticated")


# ── Plaid Link ───────────────────────────────────────────────────

@router.get("/link-token")
def create_link_token(request: Request, item_id: Optional[int] = None, db: Session = Depends(get_db)):
    _require_api_auth(request)
    settings = get_settings()

    from plaid.model.products import Products
    from plaid.model.country_code import CountryCode
    from plaid.model.link_token_create_request import LinkTokenCreateRequest
    from plaid.model.link_token_create_request_user import LinkTokenCreateRequestUser

    kwargs = dict(
        client_name="Ledger",
        country_codes=[CountryCode("US")],
        language="en",
        user=LinkTokenCreateRequestUser(client_user_id="brandon"),
    )

    if item_id:
        item = db.query(PlaidItem).filter(PlaidItem.id == item_id).first()
        if not item:
            raise HTTPException(404, "Item not found")
        kwargs["access_token"] = decrypt_token(item.access_token)
    else:
        current_count = db.query(func.count(PlaidItem.id)).scalar() or 0
        if current_count >= settings.plaid_max_items:
            raise HTTPException(400, f"Item limit reached ({settings.plaid_max_items})")
        kwargs["products"] = [Products("transactions")]

    req = LinkTokenCreateRequest(**kwargs)
    client = get_plaid_client()
    resp = client.link_token_create(req)
    return {"link_token": resp.link_token}


class ExchangeRequest(BaseModel):
    public_token: str = Field(min_length=1)
    institution_id: str = Field(min_length=1)
    institution_name: str = Field(min_length=1)


@router.post("/exchange")
def exchange_token(request: Request, body: ExchangeRequest, db: Session = Depends(get_db)):
    _require_api_auth(request)

    from plaid.model.item_public_token_exchange_request import ItemPublicTokenExchangeRequest

    client = get_plaid_client()
    resp = client.item_public_token_exchange(
        ItemPublicTokenExchangeRequest(public_token=body.public_token)
    )
    access_token = resp.access_token
    item_id_plaid = resp.item_id

    existing = db.query(PlaidItem).filter(PlaidItem.plaid_item_id == item_id_plaid).first()
    if existing:
        return {"status": "already_linked", "item_id": existing.id}

    encrypted = encrypt_token(access_token)
    item = PlaidItem(
        plaid_item_id=item_id_plaid,
        institution_id=body.institution_id,
        institution_name=body.institution_name,
        access_token=encrypted,
        status="healthy",
    )
    db.add(item)
    db.flush()
    item_db_id = item.id

    store_accounts_from_plaid(access_token, item_db_id, db)

    try:
        sync_item(item_db_id, db)
    except Exception:
        logger.exception("Initial sync failed for new item %d", item_db_id)

    from ..scheduler import schedule_delayed_sync
    settings = get_settings()
    schedule_delayed_sync(item_db_id, delay_seconds=settings.sync_initial_delay_seconds)

    return {"status": "linked", "item_id": item_db_id}


# ── Sync ─────────────────────────────────────────────────────────

class SyncRequest(BaseModel):
    item_id: int


@router.post("/sync")
def manual_sync(request: Request, body: SyncRequest, db: Session = Depends(get_db)):
    _require_api_auth(request)
    try:
        result = sync_item(body.item_id, db)
        apply_rules(db)
        from ..recurring import refresh_recurring_for_item
        refresh_recurring_for_item(body.item_id, db)
        return result
    except Exception:
        logger.exception("Manual sync failed for item %d", body.item_id)
        raise HTTPException(500, "Sync failed")


# ── Transaction Actions ──────────────────────────────────────────

class CategorizeRequest(BaseModel):
    business_unit: Optional[str] = None
    expense_category: Optional[str] = None
    is_deductible: bool = False


@router.post("/transactions/{txn_id}/categorize")
def categorize_transaction(
    request: Request, txn_id: int, body: CategorizeRequest, db: Session = Depends(get_db)
):
    _require_api_auth(request)
    _write_owner_edit(db, txn_id, {
        Transaction.business_unit: body.business_unit,
        Transaction.expense_category: body.expense_category,
        Transaction.is_deductible: body.is_deductible,
        Transaction.reviewed: True,
    })
    return {"status": "ok"}


@router.post("/transactions/{txn_id}/review")
def review_transaction(request: Request, txn_id: int, db: Session = Depends(get_db)):
    _require_api_auth(request)
    _write_owner_edit(db, txn_id, {Transaction.reviewed: True})
    return {"status": "ok"}


def _write_owner_edit(db: Session, txn_id: int, values: dict) -> None:
    original = (
        db.query(Transaction.plaid_transaction_id, Transaction.account_id, Transaction.pending)
        .filter(Transaction.id == txn_id)
        .first()
    )
    if original is None:
        raise HTTPException(404, "Transaction not found")

    written = db.query(Transaction).filter(Transaction.id == txn_id).update(
        values, synchronize_session=False,
    )
    if not written and original.pending:
        # A posting can delete the pending row while this UPDATE waits. End the
        # original read snapshot before looking for the committed replacement.
        db.rollback()
        successors = posted_successors(db, original.account_id, original.plaid_transaction_id)
        candidates = successors.with_entities(Transaction.id).limit(2).all()
        if len(candidates) > 1:
            raise HTTPException(409, "This charge posted as more than one transaction. Refresh and edit the posted one.")
        if candidates:
            written = successors.filter(Transaction.id == candidates[0].id).update(
                values, synchronize_session=False,
            )
    if not written:
        raise HTTPException(404, "Transaction not found")
    db.commit()


# ── Recurring Actions ────────────────────────────────────────────

class RecurringActionRequest(BaseModel):
    user_action: str = Field(pattern="^(keep|cancel_pending|cancelled|ignore)$")


@router.post("/recurring/{stream_id}/action")
def set_recurring_action(
    request: Request, stream_id: int, body: RecurringActionRequest, db: Session = Depends(get_db)
):
    _require_api_auth(request)
    stream = db.query(RecurringStream).filter(RecurringStream.id == stream_id).first()
    if not stream:
        raise HTTPException(404, "Stream not found")
    stream.user_action = body.user_action
    stream.is_user_modified = True
    db.commit()
    return {"status": "ok"}


# ── Rules CRUD ───────────────────────────────────────────────────

class RuleRequest(BaseModel):
    priority: int = 100
    description: Optional[str] = None
    match_field: str = "merchant_name"
    match_op: str = "regex"
    match_value: str = Field(min_length=1)
    business_unit: Optional[str] = None
    expense_category: Optional[str] = None
    is_deductible: bool = False


class PreviewRequest(BaseModel):
    match_field: str
    match_op: str
    match_value: str = Field(min_length=1)


class ToggleRequest(BaseModel):
    enabled: bool


@router.post("/rules/preview")
def preview_rule_endpoint(request: Request, body: PreviewRequest, db: Session = Depends(get_db)):
    _require_api_auth(request)
    hits = preview_rule(db, body.match_field, body.match_op, body.match_value)
    return {"hits": hits, "count": len(hits)}


@router.post("/rules/apply")
def apply_rules_endpoint(request: Request, db: Session = Depends(get_db)):
    """Re-apply all enabled rules to uncategorized transactions."""
    _require_api_auth(request)
    from ..rules import apply_rules as _apply
    from ..models import Transaction
    before = db.query(Transaction).filter(Transaction.business_unit.is_(None)).count()
    _apply(db)
    after = db.query(Transaction).filter(Transaction.business_unit.is_(None)).count()
    matched = before - after
    return {"status": "ok", "matched": matched, "remaining": after}


@router.post("/rules")
def create_rule(request: Request, body: RuleRequest, db: Session = Depends(get_db)):
    _require_api_auth(request)
    rule = CategorizationRule(
        priority=body.priority,
        description=body.description,
        match_field=body.match_field,
        match_op=body.match_op,
        match_value=body.match_value,
        business_unit=body.business_unit,
        expense_category=body.expense_category,
        is_deductible=body.is_deductible,
    )
    db.add(rule)
    db.commit()
    return {"status": "ok", "id": rule.id}


@router.post("/rules/{rule_id}")
def update_rule(request: Request, rule_id: int, body: RuleRequest, db: Session = Depends(get_db)):
    _require_api_auth(request)
    rule = db.query(CategorizationRule).filter(CategorizationRule.id == rule_id).first()
    if not rule:
        raise HTTPException(404, "Rule not found")
    rule.priority = body.priority
    rule.description = body.description
    rule.match_field = body.match_field
    rule.match_op = body.match_op
    rule.match_value = body.match_value
    rule.business_unit = body.business_unit
    rule.expense_category = body.expense_category
    rule.is_deductible = body.is_deductible
    db.commit()
    return {"status": "ok"}


@router.delete("/rules/{rule_id}")
def delete_rule(request: Request, rule_id: int, db: Session = Depends(get_db)):
    _require_api_auth(request)
    rule = db.query(CategorizationRule).filter(CategorizationRule.id == rule_id).first()
    if not rule:
        raise HTTPException(404, "Rule not found")
    db.delete(rule)
    db.commit()
    return {"status": "ok"}


@router.post("/rules/{rule_id}/toggle")
def toggle_rule(request: Request, rule_id: int, body: ToggleRequest, db: Session = Depends(get_db)):
    _require_api_auth(request)
    rule = db.query(CategorizationRule).filter(CategorizationRule.id == rule_id).first()
    if not rule:
        raise HTTPException(404, "Rule not found")
    rule.enabled = body.enabled
    db.commit()
    return {"status": "ok"}


# ── Account Settings ─────────────────────────────────────────────

class AccountSettingsRequest(BaseModel):
    default_business_unit: Optional[str] = None
    is_business_account: Optional[bool] = None


@router.post("/accounts/{account_id}/settings")
def update_account_settings(
    request: Request, account_id: int, body: AccountSettingsRequest, db: Session = Depends(get_db)
):
    _require_api_auth(request)
    acct = db.query(Account).filter(Account.id == account_id).first()
    if not acct:
        raise HTTPException(404, "Account not found")
    if "default_business_unit" in body.model_fields_set:
        acct.default_business_unit = body.default_business_unit or None
    if body.is_business_account is not None:
        acct.is_business_account = body.is_business_account
    db.commit()
    return {"status": "ok"}


# ── CSV Exports ──────────────────────────────────────────────────

def _csv_safe(value):
    """Keep imported text as text in a spreadsheet and leave numeric values numeric."""
    if isinstance(value, str) and (value.startswith(("\t", "\r", "\n")) or value.lstrip().startswith(("=", "+", "-", "@"))):
        return "'" + value
    return value


@router.get("/export/transactions")
def export_transactions(
    request: Request,
    db: Session = Depends(get_db),
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    business_unit: Optional[str] = None,
):
    _require_api_auth(request)
    query = db.query(Transaction, Account.name.label("account_name")).join(
        Account, Account.id == Transaction.account_id
    ).filter(Transaction.pending == False)
    if date_from:
        query = query.filter(Transaction.date >= date_from)
    if date_to:
        query = query.filter(Transaction.date <= date_to)
    if business_unit:
        query = query.filter(Transaction.business_unit == business_unit)
    rows = query.order_by(Transaction.date.desc()).all()

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["Date", "Merchant", "Description", "Amount", "Account", "Business Unit", "Category", "Deductible", "Reviewed"])
    for t, acct_name in rows:
        writer.writerow([_csv_safe(value) for value in (
            str(t.date), t.merchant_name or "", t.name or "", float(t.amount) if t.amount else 0,
            acct_name, t.business_unit or "", t.expense_category or "",
            "Yes" if t.is_deductible else "No", "Yes" if t.reviewed else "No",
        )])

    output.seek(0)
    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename=ledger_transactions_{date.today()}.csv"},
    )


@router.get("/export/reports")
def export_reports(
    request: Request,
    db: Session = Depends(get_db),
    period: str = "ytd",
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
):
    _require_api_auth(request)
    today = date.today()
    if period == "month":
        start = today.replace(day=1)
    elif period == "quarter":
        q_month = ((today.month - 1) // 3) * 3 + 1
        start = today.replace(month=q_month, day=1)
    elif period == "custom" and date_from:
        start = date.fromisoformat(date_from)
    else:
        start = today.replace(month=1, day=1)
    end = date.fromisoformat(date_to) if date_to else today

    rows = (
        db.query(Transaction, Account.name.label("account_name"))
        .join(Account, Account.id == Transaction.account_id)
        .filter(Transaction.date >= start, Transaction.date <= end, Transaction.amount > 0, Transaction.pending == False)
        .order_by(Transaction.business_unit, Transaction.expense_category, Transaction.date)
        .all()
    )

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["Date", "Merchant", "Amount", "Account", "Business Unit", "Category", "Deductible"])
    for t, acct_name in rows:
        writer.writerow([_csv_safe(value) for value in (
            str(t.date), t.merchant_name or t.name or "", float(t.amount),
            acct_name, t.business_unit or "", t.expense_category or "",
            "Yes" if t.is_deductible else "No",
        )])

    output.seek(0)
    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename=ledger_report_{start}_to_{end}.csv"},
    )
