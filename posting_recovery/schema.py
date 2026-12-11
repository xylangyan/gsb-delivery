MYSQL_SCHEMA_STATEMENTS = [
    """
    CREATE TABLE IF NOT EXISTS posting_receipts (
        request_key VARCHAR(96) NOT NULL PRIMARY KEY,
        batch_no VARCHAR(128) NOT NULL,
        payload_digest CHAR(64) NOT NULL,
        detail_count INTEGER NOT NULL,
        total_quantity BIGINT NOT NULL,
        fact_count INTEGER NOT NULL,
        origin VARCHAR(16) NOT NULL,
        status VARCHAR(32) NOT NULL,
        created_at DATETIME(6) NOT NULL,
        committed_at DATETIME(6) NOT NULL,
        INDEX idx_posting_receipts_batch_no (batch_no)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS posting_batch_headers (
        request_key VARCHAR(96) NOT NULL PRIMARY KEY,
        batch_no VARCHAR(128) NOT NULL,
        total_quantity BIGINT NOT NULL,
        created_at DATETIME(6) NOT NULL,
        CONSTRAINT fk_posting_header_receipt
            FOREIGN KEY (request_key) REFERENCES posting_receipts (request_key)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS posting_detail_lines (
        request_key VARCHAR(96) NOT NULL,
        line_no INTEGER NOT NULL,
        item_code VARCHAR(96) NOT NULL,
        quantity BIGINT NOT NULL,
        PRIMARY KEY (request_key, line_no),
        CONSTRAINT fk_posting_detail_receipt
            FOREIGN KEY (request_key) REFERENCES posting_receipts (request_key)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS recovery_events (
        event_id VARCHAR(64) NOT NULL PRIMARY KEY,
        request_key VARCHAR(96) NOT NULL,
        actor VARCHAR(128) NOT NULL,
        outcome VARCHAR(32) NOT NULL,
        detail VARCHAR(512) NULL,
        created_at DATETIME(6) NOT NULL,
        INDEX idx_recovery_events_key (request_key),
        INDEX idx_recovery_events_outcome (outcome)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS replica_observations (
        observation_id VARCHAR(64) NOT NULL PRIMARY KEY,
        replica_id VARCHAR(128) NOT NULL,
        request_key VARCHAR(96) NOT NULL,
        observed_fact_count INTEGER NOT NULL,
        saw_posting BOOLEAN NOT NULL,
        lagging BOOLEAN NOT NULL,
        observed_summary TEXT NULL,
        observed_at DATETIME(6) NOT NULL,
        verification_status VARCHAR(40) NOT NULL,
        verified_at DATETIME(6) NULL,
        primary_fact_count INTEGER NULL,
        verification_detail VARCHAR(512) NULL,
        INDEX idx_replica_observations_key (request_key),
        INDEX idx_replica_observations_status (verification_status)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
]

SQLITE_SCHEMA_STATEMENTS = [
    "PRAGMA foreign_keys = ON",
    """
    CREATE TABLE IF NOT EXISTS posting_receipts (
        request_key TEXT NOT NULL PRIMARY KEY,
        batch_no TEXT NOT NULL,
        payload_digest TEXT NOT NULL,
        detail_count INTEGER NOT NULL,
        total_quantity INTEGER NOT NULL,
        fact_count INTEGER NOT NULL,
        origin TEXT NOT NULL,
        status TEXT NOT NULL,
        created_at TEXT NOT NULL,
        committed_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS posting_batch_headers (
        request_key TEXT NOT NULL PRIMARY KEY,
        batch_no TEXT NOT NULL,
        total_quantity INTEGER NOT NULL,
        created_at TEXT NOT NULL,
        FOREIGN KEY (request_key) REFERENCES posting_receipts (request_key)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS posting_detail_lines (
        request_key TEXT NOT NULL,
        line_no INTEGER NOT NULL,
        item_code TEXT NOT NULL,
        quantity INTEGER NOT NULL,
        PRIMARY KEY (request_key, line_no),
        FOREIGN KEY (request_key) REFERENCES posting_receipts (request_key)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS recovery_events (
        event_id TEXT NOT NULL PRIMARY KEY,
        request_key TEXT NOT NULL,
        actor TEXT NOT NULL,
        outcome TEXT NOT NULL,
        detail TEXT,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS replica_observations (
        observation_id TEXT NOT NULL PRIMARY KEY,
        replica_id TEXT NOT NULL,
        request_key TEXT NOT NULL,
        observed_fact_count INTEGER NOT NULL,
        saw_posting INTEGER NOT NULL,
        lagging INTEGER NOT NULL,
        observed_summary TEXT,
        observed_at TEXT NOT NULL,
        verification_status TEXT NOT NULL,
        verified_at TEXT,
        primary_fact_count INTEGER,
        verification_detail TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_posting_receipts_batch_no "
    "ON posting_receipts (batch_no)",
    "CREATE INDEX IF NOT EXISTS idx_recovery_events_key "
    "ON recovery_events (request_key)",
    "CREATE INDEX IF NOT EXISTS idx_recovery_events_outcome "
    "ON recovery_events (outcome)",
    "CREATE INDEX IF NOT EXISTS idx_replica_observations_key "
    "ON replica_observations (request_key)",
    "CREATE INDEX IF NOT EXISTS idx_replica_observations_status "
    "ON replica_observations (verification_status)",
]
