"""Dashboard HTML routes with session-based authentication."""

import logging
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Query
from fastapi.requests import Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import func
from sqlalchemy.orm import Session

from ..config import get_settings
from ..database import get_db
from ..models import Account, CategorizationRule, PlaidItem, RecurringStream, Transaction
from .auth import (
    check_credentials,
    clear_login_attempts,
    clear_session_cookie,
    create_session,
    destroy_session,
    is_locked_out,
    record_failed_login,
    require_auth,
    set_session_cookie,
    validate_session,
)

logger = logging.getLogger(__name__)
router = APIRouter()

_TEMPLATE_DIR = Path(__file__).resolve().parent / "templates"
templates = Jinja2Templates(directory=str(_TEMPLATE_DIR))

ALL_BUSINESS_UNITS = [
    "BUSINESS", "MARKETING", "PERSONAL", "TRANSFER", "INCOME",
]


def _to_local(dt, fmt: str = "%Y-%m-%d %H:%M") -> str:
    if dt is None:
        return ""
    settings = get_settings()
    tz = ZoneInfo(settings.display_timezone)
    if isinstance(dt, datetime):
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(tz).strftime(fmt)
    return str(dt)


templates.env.filters["localtime"] = _to_local


# ── Auth ─────────────────────────────────────────────────────────

@router.get("/login", response_class=HTMLResponse)
def login_page(request: Request, error: Optional[str] = None):
    if validate_session(request):
        return RedirectResponse("/", status_code=302)
    return templates.TemplateResponse("login.html", {"request": request, "error": error})


@router.post("/login")
async def login_submit(request: Request):
    client_ip = request.client.host if request.client else "unknown"
    if is_locked_out(client_ip):
        return templates.TemplateResponse(
            "login.html", {"request": request, "error": "Too many attempts. Try again later."}
        )
    form = await request.form()
    username = form.get("username", "")
    password = form.get("password", "")
    if check_credentials(username, password):
        clear_login_attempts(client_ip)
        token = create_session()
        if token is None:
            return templates.TemplateResponse(
                request=request,
                name="login.html",
                context={"error": "Sign-in is temporarily unavailable. Try again later."},
                status_code=503,
            )
        resp = RedirectResponse("/", status_code=302)
        return set_session_cookie(resp, token)
    record_failed_login(client_ip)
    return templates.TemplateResponse(
        "login.html", {"request": request, "error": "Invalid credentials"}
    )


@router.get("/logout")
def logout(request: Request):
    destroy_session(request)
    resp = RedirectResponse("/login", status_code=302)
    return clear_session_cookie(resp)


# ── Dashboard Home ───────────────────────────────────────────────

@router.get("/", response_class=HTMLResponse)
def home(request: Request, db: Session = Depends(get_db)):
    auth = require_auth(request)
    if auth:
        return auth

    settings = get_settings()
    today = date.today()
    month_start = today.replace(day=1)
    prev_month_end = month_start - timedelta(days=1)
    prev_month_start = prev_month_end.replace(day=1)

    item_count = db.query(func.count(PlaidItem.id)).scalar() or 0
    account_count = db.query(func.count(Account.id)).scalar() or 0
    unreviewed_count = db.query(func.count(Transaction.id)).filter(
        Transaction.reviewed == False, Transaction.pending == False
    ).scalar() or 0

    month_spend = db.query(func.coalesce(func.sum(Transaction.amount), 0)).filter(
        Transaction.date >= month_start, Transaction.amount > 0, Transaction.pending == False
    ).scalar() or 0
    prev_month_spend = db.query(func.coalesce(func.sum(Transaction.amount), 0)).filter(
        Transaction.date >= prev_month_start, Transaction.date < month_start,
        Transaction.amount > 0, Transaction.pending == False
    ).scalar() or 0

    active_streams = db.query(func.count(RecurringStream.id)).filter(
        RecurringStream.is_active == True, RecurringStream.user_action != "ignore"
    ).scalar() or 0
    upcoming = db.query(func.coalesce(func.sum(RecurringStream.average_amount), 0)).filter(
        RecurringStream.is_active == True,
        RecurringStream.predicted_next_date <= today + timedelta(days=30),
        RecurringStream.user_action.in_(["keep", "cancel_pending"]),
    ).scalar() or 0

    last_sync_row = db.query(func.max(PlaidItem.last_synced_at)).scalar()

    recent_txns_raw = (
        db.query(Transaction, Account.name.label("account_name"))
        .join(Account, Account.id == Transaction.account_id)
        .filter(Transaction.pending == False)
        .order_by(Transaction.date.desc())
        .limit(10)
        .all()
    )
    recent_txns = []
    for t, acct_name in recent_txns_raw:
        recent_txns.append({
            "date": str(t.date),
            "name": t.name,
            "merchant_name": t.merchant_name,
            "expense_category": t.expense_category,
            "amount": float(t.amount) if t.amount else 0,
            "account_name": acct_name,
        })

    cat_rows = (
        db.query(Transaction.expense_category, func.sum(Transaction.amount))
        .filter(Transaction.date >= month_start, Transaction.amount > 0, Transaction.expense_category.isnot(None))
        .group_by(Transaction.expense_category)
        .order_by(func.sum(Transaction.amount).desc())
        .limit(10)
        .all()
    )
    category_data = {"labels": [r[0] for r in cat_rows], "values": [float(r[1]) for r in cat_rows]}

    bu_rows = (
        db.query(Transaction.business_unit, func.sum(Transaction.amount))
        .filter(Transaction.date >= month_start, Transaction.amount > 0, Transaction.business_unit.isnot(None))
        .group_by(Transaction.business_unit)
        .order_by(func.sum(Transaction.amount).desc())
        .all()
    )
    business_data = {"labels": [r[0] for r in bu_rows], "values": [float(r[1]) for r in bu_rows]}

    items = db.query(PlaidItem).all()
    item_health = []
    for item in items:
        acct_count = db.query(func.count(Account.id)).filter(Account.item_id == item.id).scalar()
        item_health.append({
            "name": item.institution_name,
            "status": item.status,
            "last_synced": _to_local(item.last_synced_at),
            "account_count": acct_count,
        })

    return templates.TemplateResponse("home.html", {
        "request": request,
        "active_page": "home",
        "item_count": item_count,
        "max_items": settings.plaid_max_items,
        "account_count": account_count,
        "unreviewed_count": unreviewed_count,
        "month_spend": float(month_spend),
        "prev_month_spend": float(prev_month_spend),
        "active_streams": active_streams,
        "upcoming_recurring": float(upcoming),
        "last_sync": _to_local(last_sync_row),
        "recent_txns": recent_txns,
        "category_data": category_data,
        "business_data": business_data,
        "item_health": item_health,
    })


# ── Transactions Page ────────────────────────────────────────────

@router.get("/transactions", response_class=HTMLResponse)
def transactions_page(
    request: Request,
    db: Session = Depends(get_db),
    page: int = Query(1, ge=1),
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    account_id: Optional[str] = None,
    business_unit: Optional[str] = None,
    expense_category: Optional[str] = None,
    reviewed: Optional[str] = None,
    q: Optional[str] = None,
):
    auth = require_auth(request)
    if auth:
        return auth

    per_page = 50
    query = db.query(Transaction).filter(Transaction.pending == False)

    if date_from:
        query = query.filter(Transaction.date >= date_from)
    if date_to:
        query = query.filter(Transaction.date <= date_to)
    if account_id:
        query = query.filter(Transaction.account_id == int(account_id))
    if business_unit:
        query = query.filter(Transaction.business_unit == business_unit)
    if expense_category:
        query = query.filter(Transaction.expense_category == expense_category)
    if reviewed in ("0", "1"):
        query = query.filter(Transaction.reviewed == (reviewed == "1"))
    if q:
        like = f"%{q}%"
        query = query.filter(
            (Transaction.merchant_name.ilike(like)) | (Transaction.name.ilike(like))
        )

    total = query.count()
    total_pages = max(1, (total + per_page - 1) // per_page)
    txns_raw = (
        query.order_by(Transaction.date.desc(), Transaction.id.desc())
        .offset((page - 1) * per_page)
        .limit(per_page)
        .all()
    )

    acct_map = {a.id: a for a in db.query(Account).all()}
    transactions = []
    for t in txns_raw:
        acct = acct_map.get(t.account_id)
        transactions.append({
            "id": t.id,
            "date": str(t.date),
            "name": t.name,
            "merchant_name": t.merchant_name,
            "expense_category": t.expense_category,
            "business_unit": t.business_unit,
            "is_deductible": t.is_deductible,
            "amount": float(t.amount) if t.amount else 0,
            "account_name": acct.name if acct else "?",
            "reviewed": t.reviewed,
        })

    accounts = db.query(Account).order_by(Account.name).all()
    bus = sorted({t.business_unit for t in db.query(Transaction.business_unit).filter(Transaction.business_unit.isnot(None)).distinct()})
    cats = sorted({t.expense_category for t in db.query(Transaction.expense_category).filter(Transaction.expense_category.isnot(None)).distinct()})

    params = request.query_params
    qs_parts = [f"{k}={v}" for k, v in params.items() if k != "page"]
    query_string = "&".join(qs_parts)

    return templates.TemplateResponse("transactions.html", {
        "request": request,
        "active_page": "transactions",
        "transactions": transactions,
        "page": page,
        "total_pages": total_pages,
        "accounts": accounts,
        "business_units": bus,
        "categories": cats,
        "all_business_units": ALL_BUSINESS_UNITS,
        "filters": {
            "date_from": date_from, "date_to": date_to,
            "account_id": account_id, "business_unit": business_unit,
            "expense_category": expense_category, "reviewed": reviewed, "q": q,
        },
        "query_string": query_string,
    })


# ── Recurring Page ───────────────────────────────────────────────

# Charges per month for each stored frequency, on a 52-weeks / 12-months year.
# UNKNOWN (or anything unlisted) is left out of the monthly total rather than
# guessed; the page says how many streams that left out.
MONTHLY_FACTORS = {
    "WEEKLY": 52 / 12,
    "BIWEEKLY": 26 / 12,
    "SEMI_MONTHLY": 2.0,
    "MONTHLY": 1.0,
    "QUARTERLY": 1 / 3,
    "SEMI_ANNUALLY": 1 / 6,
    "ANNUALLY": 1 / 12,
}


def monthly_equivalent(amount: float, frequency) -> Optional[float]:
    """Monthly cost of one recurring charge, or None when its frequency is unknown."""
    factor = MONTHLY_FACTORS.get(str(frequency or "").upper())
    return None if factor is None else amount * factor

@router.get("/recurring", response_class=HTMLResponse)
def recurring_page(request: Request, db: Session = Depends(get_db), status: Optional[str] = None):
    auth = require_auth(request)
    if auth:
        return auth

    streams_raw = db.query(RecurringStream, Account.name.label("account_name")).join(
        Account, Account.id == RecurringStream.account_id
    ).order_by(RecurringStream.average_amount.desc()).all()

    streams = []
    monthly_total = 0.0
    unknown_frequency = 0
    for s, acct_name in streams_raw:
        amt = float(s.average_amount) if s.average_amount else 0
        if s.is_active and s.user_action in ("keep", "cancel_pending"):
            monthly = monthly_equivalent(amt, s.frequency)
            if monthly is None:
                unknown_frequency += 1
            else:
                monthly_total += monthly
        streams.append({
            "id": s.id,
            "merchant_name": s.merchant_name,
            "frequency": s.frequency,
            "average_amount": amt,
            "last_date": str(s.last_date) if s.last_date else None,
            "predicted_next_date": str(s.predicted_next_date) if s.predicted_next_date else None,
            "status": s.status,
            "user_action": s.user_action,
            "detection_source": s.detection_source,
            "account_name": acct_name,
        })

    return templates.TemplateResponse("recurring.html", {
        "request": request,
        "active_page": "recurring",
        "streams": streams,
        "monthly_total": monthly_total,
        "unknown_frequency": unknown_frequency,
        "filter_status": status,
    })


# ── Reports Page ─────────────────────────────────────────────────

@router.get("/reports", response_class=HTMLResponse)
def reports_page(
    request: Request,
    db: Session = Depends(get_db),
    period: str = Query("month"),
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
):
    auth = require_auth(request)
    if auth:
        return auth

    today = date.today()
    if period == "month":
        start = today.replace(day=1)
        end = today
    elif period == "quarter":
        q_month = ((today.month - 1) // 3) * 3 + 1
        start = today.replace(month=q_month, day=1)
        end = today
    elif period == "ytd":
        start = today.replace(month=1, day=1)
        end = today
    else:
        start = date.fromisoformat(date_from) if date_from else today.replace(month=1, day=1)
        end = date.fromisoformat(date_to) if date_to else today

    txns = (
        db.query(Transaction)
        .filter(
            Transaction.date >= start,
            Transaction.date <= end,
            Transaction.amount > 0,
            Transaction.pending == False,
        )
        .all()
    )

    total_spend = sum(float(t.amount) for t in txns)
    deductible_total = sum(float(t.amount) for t in txns if t.is_deductible)
    non_deductible_total = total_spend - deductible_total

    breakdown = defaultdict(lambda: {"total": 0.0, "categories": defaultdict(lambda: {"amount": 0.0, "count": 0, "deductible": False})})
    for t in txns:
        bu = t.business_unit or "UNCATEGORIZED"
        cat = t.expense_category or "uncategorized"
        amt = float(t.amount)
        breakdown[bu]["total"] += amt
        breakdown[bu]["categories"][cat]["amount"] += amt
        breakdown[bu]["categories"][cat]["count"] += 1
        if t.is_deductible:
            breakdown[bu]["categories"][cat]["deductible"] = True

    breakdown_final = {}
    for bu in sorted(breakdown.keys(), key=lambda x: breakdown[x]["total"], reverse=True):
        cats = []
        for cat_name in sorted(breakdown[bu]["categories"].keys(), key=lambda x: breakdown[bu]["categories"][x]["amount"], reverse=True):
            c = breakdown[bu]["categories"][cat_name]
            cats.append({"name": cat_name, "amount": c["amount"], "count": c["count"], "deductible": c["deductible"]})
        breakdown_final[bu] = {"total": breakdown[bu]["total"], "categories": cats}

    bu_chart = {"labels": list(breakdown_final.keys())[:10], "values": [breakdown_final[k]["total"] for k in list(breakdown_final.keys())[:10]]}
    cat_totals = defaultdict(float)
    for t in txns:
        if t.expense_category:
            cat_totals[t.expense_category] += float(t.amount)
    top_cats = sorted(cat_totals.items(), key=lambda x: x[1], reverse=True)[:10]
    cat_chart = {"labels": [c[0] for c in top_cats], "values": [c[1] for c in top_cats]}

    params = request.query_params
    qs = "&".join(f"{k}={v}" for k, v in params.items())

    return templates.TemplateResponse("reports.html", {
        "request": request,
        "active_page": "reports",
        "period": period,
        "date_from": str(start),
        "date_to": str(end),
        "total_spend": total_spend,
        "deductible_total": deductible_total,
        "non_deductible_total": non_deductible_total,
        "breakdown": breakdown_final,
        "bu_chart_data": bu_chart,
        "cat_chart_data": cat_chart,
        "query_string": qs,
    })


# ── Rules Page ───────────────────────────────────────────────────

@router.get("/rules", response_class=HTMLResponse)
def rules_page(request: Request, db: Session = Depends(get_db)):
    auth = require_auth(request)
    if auth:
        return auth

    rules = db.query(CategorizationRule).order_by(CategorizationRule.priority.asc()).all()
    rules_data = []
    for r in rules:
        lm = _to_local(r.last_matched_at) if r.last_matched_at else None
        rules_data.append({
            "id": r.id,
            "priority": r.priority,
            "description": r.description,
            "match_field": r.match_field,
            "match_op": r.match_op,
            "match_value": r.match_value,
            "business_unit": r.business_unit,
            "expense_category": r.expense_category,
            "is_deductible": r.is_deductible,
            "enabled": r.enabled,
            "hit_count": r.hit_count,
            "last_matched_at": str(lm) if lm else None,
        })

    return templates.TemplateResponse("rules.html", {
        "request": request,
        "active_page": "rules",
        "rules": rules_data,
        "all_business_units": ALL_BUSINESS_UNITS,
    })


# ── Accounts Page ────────────────────────────────────────────────

@router.get("/accounts", response_class=HTMLResponse)
def accounts_page(request: Request, db: Session = Depends(get_db)):
    auth = require_auth(request)
    if auth:
        return auth

    settings = get_settings()
    items_raw = db.query(PlaidItem).order_by(PlaidItem.created_at.asc()).all()
    items = []
    for item in items_raw:
        accounts = db.query(Account).filter(Account.item_id == item.id).order_by(Account.name).all()
        items.append({
            "id": item.id,
            "institution_name": item.institution_name,
            "status": item.status,
            "created_at": _to_local(item.created_at, "%Y-%m-%d"),
            "last_synced_at": _to_local(item.last_synced_at) if item.last_synced_at else None,
            "accounts": [{
                "id": a.id,
                "name": a.name,
                "type": a.type,
                "subtype": a.subtype,
                "mask": a.mask,
                "current_balance": float(a.current_balance) if a.current_balance is not None else 0,
                "available_balance": float(a.available_balance) if a.available_balance is not None else 0,
                "credit_limit": float(a.credit_limit) if a.credit_limit is not None else None,
                "default_business_unit": a.default_business_unit,
                "is_business_account": a.is_business_account,
            } for a in accounts],
        })

    return templates.TemplateResponse("accounts.html", {
        "request": request,
        "active_page": "accounts",
        "items": items,
        "item_count": len(items_raw),
        "max_items": settings.plaid_max_items,
        "all_business_units": ALL_BUSINESS_UNITS,
    })
