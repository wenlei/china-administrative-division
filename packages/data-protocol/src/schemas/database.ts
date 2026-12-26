/**
 * Database Schema Definitions
 *
 * SQLite schema for storing division data.
 */

/** SQLite table creation statements */
export const DATABASE_SCHEMA = `
CREATE TABLE IF NOT EXISTS divisions (
    code TEXT NOT NULL,
    name TEXT NOT NULL,
    level INTEGER NOT NULL,
    parent_code TEXT,
    year INTEGER NOT NULL,
    status TEXT DEFAULT 'active',
    source_type TEXT,
    confidence_score INTEGER,
    urban_rural_code TEXT,
    -- 复合主键：同一区划码可跨多个年份并存（年份版本化的真相源）
    PRIMARY KEY (code, year)
);

CREATE INDEX IF NOT EXISTS idx_parent ON divisions(parent_code);
CREATE INDEX IF NOT EXISTS idx_year ON divisions(year);
CREATE INDEX IF NOT EXISTS idx_level ON divisions(level);
CREATE INDEX IF NOT EXISTS idx_source ON divisions(source_type);

-- Metadata table for tracking data sources
CREATE TABLE IF NOT EXISTS metadata (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT DEFAULT (datetime('now'))
);

-- Patch history table for audit trail
CREATE TABLE IF NOT EXISTS patch_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    patch_file TEXT NOT NULL,
    applied_at TEXT DEFAULT (datetime('now')),
    author TEXT NOT NULL,
    operations_count INTEGER NOT NULL,
    notes TEXT
);

-- Historical administrative evolution / lineage edges (levels 1-4: rename, upgrade, merge_whole, partial_transfer, split)
CREATE TABLE IF NOT EXISTS division_lineage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    effective_year INTEGER NOT NULL,
    effective_date TEXT,
    level INTEGER NOT NULL,
    change_type TEXT NOT NULL,
    from_code TEXT NOT NULL DEFAULT '',
    from_name TEXT NOT NULL,
    from_parent_code TEXT NOT NULL DEFAULT '',
    to_code TEXT NOT NULL,
    to_name TEXT NOT NULL,
    to_parent_code TEXT NOT NULL DEFAULT '',
    approval_doc TEXT NOT NULL,
    source_url TEXT,
    safe_conversion INTEGER NOT NULL DEFAULT 0,
    point_safe_merge INTEGER NOT NULL DEFAULT 0,
    UNIQUE (effective_year, from_parent_code, from_code, from_name, to_code)
);

CREATE INDEX IF NOT EXISTS idx_lineage_from_code ON division_lineage(from_code);
CREATE INDEX IF NOT EXISTS idx_lineage_from_parent_name ON division_lineage(from_parent_code, from_name);
CREATE INDEX IF NOT EXISTS idx_lineage_to_code ON division_lineage(to_code);
`;

/** Batch insert for migrations */
export const INSERT_DIVISIONS_BATCH = `
INSERT OR REPLACE INTO divisions (
    code, name, level, parent_code, year,
    status, source_type, confidence_score, urban_rural_code
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
`;

/** Batch insert for administrative lineage edges */
export const INSERT_LINEAGE_BATCH = `
INSERT OR REPLACE INTO division_lineage (
    effective_year, effective_date, level, change_type,
    from_code, from_name, from_parent_code,
    to_code, to_name, to_parent_code,
    approval_doc, source_url, safe_conversion, point_safe_merge
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
`;
