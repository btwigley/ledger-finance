"""Shared filters for dashboard pages and CSV exports."""

from datetime import date

from sqlalchemy.orm import Query

from ..models import Transaction


def report_range(
    period: str, date_from: str | None, date_to: str | None, today: date,
) -> tuple[date, date]:
    if period == "month":
        return today.replace(day=1), today
    if period == "quarter":
        first_month = ((today.month - 1) // 3) * 3 + 1
        return today.replace(month=first_month, day=1), today
    year_start = today.replace(month=1, day=1)
    if period == "ytd":
        return year_start, today
    start = date.fromisoformat(date_from) if date_from else year_start
    end = date.fromisoformat(date_to) if date_to else today
    return start, end


def filter_transactions(
    query: Query,
    *,
    date_from: str | None,
    date_to: str | None,
    account_id: str | None,
    business_unit: str | None,
    expense_category: str | None,
    reviewed: str | None,
    q: str | None,
) -> Query:
    query = query.filter(Transaction.pending == False)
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
        query = query.filter(Transaction.merchant_name.ilike(like) | Transaction.name.ilike(like))
    return query
