"""SQLAlchemy ORM models for the Ledger database."""

from datetime import datetime, date
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    Boolean,
    Column,
    Date,
    DateTime,
    Enum,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    LargeBinary,
    func,
)
from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    pass


class PlaidItem(Base):
    __tablename__ = "plaid_items"

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    plaid_item_id = Column(String(64), nullable=False, unique=True)
    institution_id = Column(String(32), nullable=False)
    institution_name = Column(String(128), nullable=False)
    access_token = Column(LargeBinary(512), nullable=False)
    cursor = Column(String(256), nullable=True)
    consent_expires_at = Column(DateTime, nullable=True)
    last_synced_at = Column(DateTime, nullable=True)
    status = Column(
        Enum("healthy", "error", "reauth_required", name="item_status"),
        server_default="healthy",
    )
    created_at = Column(DateTime, server_default=func.now())


class Account(Base):
    __tablename__ = "accounts"

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    plaid_account_id = Column(String(64), nullable=False, unique=True)
    item_id = Column(BigInteger, nullable=False)
    name = Column(String(128))
    official_name = Column(String(256))
    type = Column(String(32))
    subtype = Column(String(32))
    mask = Column(String(8))
    current_balance = Column(Numeric(14, 2))
    available_balance = Column(Numeric(14, 2))
    credit_limit = Column(Numeric(14, 2))
    iso_currency_code = Column(String(3), server_default="USD")
    default_business_unit = Column(String(32), nullable=True)
    is_business_account = Column(Boolean, server_default="0")


class Transaction(Base):
    __tablename__ = "transactions"
    __table_args__ = (
        Index("idx_date", "date"),
        Index("idx_merchant", "merchant_name"),
        Index("idx_business_unit", "business_unit", "date"),
        Index("idx_unreviewed", "reviewed", "date"),
    )

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    plaid_transaction_id = Column(String(64), nullable=False, unique=True)
    account_id = Column(BigInteger, nullable=False)
    amount = Column(Numeric(14, 2), nullable=False)
    iso_currency_code = Column(String(3), server_default="USD")
    date = Column(Date, nullable=False)
    datetime = Column(DateTime, nullable=True)
    posted_date = Column(Date, nullable=True)
    name = Column(String(512))
    merchant_name = Column(String(256))
    original_description = Column(Text)
    payment_channel = Column(String(16))
    pending = Column(Boolean, server_default="0")
    pending_transaction_id = Column(String(64), nullable=True)
    pfc_primary = Column(String(64))
    pfc_detailed = Column(String(128))
    pfc_confidence = Column(String(16))
    counterparty_name = Column(String(256))
    counterparty_type = Column(String(32))
    counterparty_logo_url = Column(String(512))
    counterparty_website = Column(String(256))
    mcc = Column(String(8))
    city = Column(String(64))
    region = Column(String(64))
    postal_code = Column(String(16))
    country = Column(String(2))
    lat = Column(Numeric(10, 7))
    lon = Column(Numeric(10, 7))
    business_unit = Column(String(32), nullable=True)
    expense_category = Column(String(64), nullable=True)
    is_deductible = Column(Boolean, nullable=True)
    rule_id = Column(BigInteger, nullable=True)
    reviewed = Column(Boolean, server_default="0")
    notes = Column(Text, nullable=True)
    recurring_stream_id = Column(BigInteger, nullable=True)
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )


class CategorizationRule(Base):
    __tablename__ = "categorization_rules"

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    priority = Column(Integer, nullable=False)
    match_field = Column(
        Enum(
            "merchant_name",
            "name",
            "pfc_detailed",
            "pfc_primary",
            "mcc",
            "account_id",
            "counterparty_website",
            name="rule_match_field",
        ),
    )
    match_op = Column(
        Enum("regex", "equals", "in", name="rule_match_op"),
        server_default="regex",
    )
    match_value = Column(String(512), nullable=False)
    account_id_filter = Column(BigInteger, nullable=True)
    amount_min = Column(Numeric(14, 2), nullable=True)
    amount_max = Column(Numeric(14, 2), nullable=True)
    business_unit = Column(String(32))
    expense_category = Column(String(64))
    is_deductible = Column(Boolean, nullable=True)
    enabled = Column(Boolean, server_default="1")
    hit_count = Column(Integer, server_default="0")
    last_matched_at = Column(DateTime, nullable=True)
    description = Column(String(256), nullable=True)
    created_at = Column(DateTime, server_default=func.now())


class RecurringStream(Base):
    __tablename__ = "recurring_streams"

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    plaid_stream_id = Column(String(64), unique=True, nullable=True)
    account_id = Column(BigInteger, nullable=False)
    merchant_name = Column(String(256))
    description = Column(String(512))
    category = Column(String(64))
    frequency = Column(
        Enum(
            "WEEKLY",
            "BIWEEKLY",
            "SEMI_MONTHLY",
            "MONTHLY",
            "QUARTERLY",
            "SEMI_ANNUALLY",
            "ANNUALLY",
            "UNKNOWN",
            name="stream_frequency",
        ),
    )
    average_amount = Column(Numeric(14, 2))
    last_amount = Column(Numeric(14, 2))
    last_date = Column(Date)
    predicted_next_date = Column(Date)
    first_date = Column(Date)
    status = Column(
        Enum("MATURE", "EARLY_DETECTION", "TOMBSTONED", name="stream_status"),
    )
    is_active = Column(Boolean, server_default="1")
    is_user_modified = Column(Boolean, server_default="0")
    user_action = Column(
        Enum("keep", "cancel_pending", "cancelled", "ignore", name="user_action"),
        server_default="keep",
    )
    business_unit = Column(String(32), nullable=True)
    expense_category = Column(String(64), nullable=True)
    detection_source = Column(
        Enum("plaid", "custom", name="detection_source"),
        server_default="plaid",
    )
    notes = Column(Text, nullable=True)
    updated_at = Column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )

    __table_args__ = (Index("idx_active", "is_active", "last_date"),)


class SyncLog(Base):
    __tablename__ = "sync_logs"

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    item_id = Column(BigInteger, nullable=False)
    started_at = Column(DateTime)
    finished_at = Column(DateTime)
    added_count = Column(Integer, server_default="0")
    modified_count = Column(Integer, server_default="0")
    removed_count = Column(Integer, server_default="0")
    error = Column(Text, nullable=True)
