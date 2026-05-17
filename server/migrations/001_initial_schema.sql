-- Ledger: Initial schema
-- All tables use InnoDB + utf8mb4 for emoji support.
-- No foreign keys (referential integrity in application code).

CREATE TABLE IF NOT EXISTS plaid_items (
    id BIGINT AUTO_INCREMENT PRIMARY KEY,
    plaid_item_id VARCHAR(64) NOT NULL UNIQUE,
    institution_id VARCHAR(32) NOT NULL,
    institution_name VARCHAR(128) NOT NULL,
    access_token VARBINARY(512) NOT NULL,
    `cursor` VARCHAR(256),
    consent_expires_at DATETIME,
    last_synced_at DATETIME,
    status ENUM('healthy', 'error', 'reauth_required') DEFAULT 'healthy',
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS accounts (
    id BIGINT AUTO_INCREMENT PRIMARY KEY,
    plaid_account_id VARCHAR(64) NOT NULL UNIQUE,
    item_id BIGINT NOT NULL,
    name VARCHAR(128),
    official_name VARCHAR(256),
    type VARCHAR(32),
    subtype VARCHAR(32),
    mask VARCHAR(8),
    current_balance DECIMAL(14,2),
    available_balance DECIMAL(14,2),
    credit_limit DECIMAL(14,2),
    iso_currency_code CHAR(3) DEFAULT 'USD',
    default_business_unit VARCHAR(32),
    is_business_account TINYINT(1) DEFAULT 0
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS transactions (
    id BIGINT AUTO_INCREMENT PRIMARY KEY,
    plaid_transaction_id VARCHAR(64) NOT NULL UNIQUE,
    account_id BIGINT NOT NULL,
    amount DECIMAL(14,2) NOT NULL,
    iso_currency_code CHAR(3) DEFAULT 'USD',
    date DATE NOT NULL,
    datetime DATETIME,
    posted_date DATE,
    name VARCHAR(512),
    merchant_name VARCHAR(256),
    original_description TEXT,
    payment_channel VARCHAR(16),
    pending TINYINT(1) DEFAULT 0,
    pending_transaction_id VARCHAR(64),
    pfc_primary VARCHAR(64),
    pfc_detailed VARCHAR(128),
    pfc_confidence VARCHAR(16),
    counterparty_name VARCHAR(256),
    counterparty_type VARCHAR(32),
    counterparty_logo_url VARCHAR(512),
    counterparty_website VARCHAR(256),
    mcc VARCHAR(64),
    city VARCHAR(64),
    region VARCHAR(64),
    postal_code VARCHAR(16),
    country CHAR(2),
    lat DECIMAL(10,7),
    lon DECIMAL(10,7),
    business_unit VARCHAR(32),
    expense_category VARCHAR(64),
    is_deductible TINYINT(1),
    rule_id BIGINT,
    reviewed TINYINT(1) DEFAULT 0,
    notes TEXT,
    recurring_stream_id BIGINT,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    INDEX idx_date (date),
    INDEX idx_merchant (merchant_name),
    INDEX idx_business_unit (business_unit, date),
    INDEX idx_unreviewed (reviewed, date)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS categorization_rules (
    id BIGINT AUTO_INCREMENT PRIMARY KEY,
    priority INT NOT NULL,
    match_field ENUM('merchant_name', 'name', 'pfc_detailed', 'pfc_primary', 'mcc', 'account_id', 'counterparty_website'),
    match_op ENUM('regex', 'equals', 'in') DEFAULT 'regex',
    match_value VARCHAR(512) NOT NULL,
    account_id_filter BIGINT,
    amount_min DECIMAL(14,2),
    amount_max DECIMAL(14,2),
    business_unit VARCHAR(32),
    expense_category VARCHAR(64),
    is_deductible TINYINT(1),
    enabled TINYINT(1) DEFAULT 1,
    hit_count INT DEFAULT 0,
    last_matched_at DATETIME,
    description VARCHAR(256),
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS recurring_streams (
    id BIGINT AUTO_INCREMENT PRIMARY KEY,
    plaid_stream_id VARCHAR(64) UNIQUE,
    account_id BIGINT NOT NULL,
    merchant_name VARCHAR(256),
    description VARCHAR(512),
    category VARCHAR(64),
    frequency ENUM('WEEKLY', 'BIWEEKLY', 'SEMI_MONTHLY', 'MONTHLY', 'QUARTERLY', 'SEMI_ANNUALLY', 'ANNUALLY', 'UNKNOWN'),
    average_amount DECIMAL(14,2),
    last_amount DECIMAL(14,2),
    last_date DATE,
    predicted_next_date DATE,
    first_date DATE,
    status ENUM('MATURE', 'EARLY_DETECTION', 'TOMBSTONED'),
    is_active TINYINT(1) DEFAULT 1,
    is_user_modified TINYINT(1) DEFAULT 0,
    user_action ENUM('keep', 'cancel_pending', 'cancelled', 'ignore') DEFAULT 'keep',
    business_unit VARCHAR(32),
    expense_category VARCHAR(64),
    detection_source ENUM('plaid', 'custom') DEFAULT 'plaid',
    notes TEXT,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    INDEX idx_active (is_active, last_date)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS sync_logs (
    id BIGINT AUTO_INCREMENT PRIMARY KEY,
    item_id BIGINT NOT NULL,
    started_at DATETIME,
    finished_at DATETIME,
    added_count INT DEFAULT 0,
    modified_count INT DEFAULT 0,
    removed_count INT DEFAULT 0,
    error TEXT
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
