"""SQLite materialization and validation for administrative historical lineage (levels 1-4).

Stores verified county-level (patches/*/xzqh.json) and township-level
(updates/division-lineage.json) historical evolution edges inside the SQLite
`division_lineage` table defined by `@cndiv/data-protocol`, enforces acyclic
chain convergence to active target-year nodes, and exports lineage edges for
`regionCheck` releases without sidecar ad-hoc alias files.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
import json
from pathlib import Path
import re
import sqlite3

ROOT = Path(__file__).resolve().parents[2]

VALID_CHANGE_TYPES = frozenset({
    'rename',
    'upgrade',
    'merge_whole',
    'reorganize',
    'partial_transfer',
    'split',
})

LINEAGE_DDL = """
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
"""

INSERT_LINEAGE_SQL = """
INSERT OR REPLACE INTO division_lineage (
    effective_year, effective_date, level, change_type,
    from_code, from_name, from_parent_code,
    to_code, to_name, to_parent_code,
    approval_doc, source_url, safe_conversion, point_safe_merge
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""


def _county_events_to_lineage_rows(county_events: list[dict], records: list[dict]) -> list[tuple]:
    """Project verified county-level xzqh events into structured division_lineage rows."""
    parent_by_code: dict[str, str] = {}
    level_by_code: dict[str, int] = {}
    for r in records:
        c = r.get('code')
        if isinstance(c, str):
            if r.get('parent_code'):
                parent_by_code[c] = r['parent_code']
            if isinstance(r.get('level'), int):
                level_by_code[c] = r['level']

    rows: list[tuple] = []
    for ev in county_events:
        old_code = ev.get('old_code') or ''
        old_name = ev.get('old_name') or (
            ev['old_name_candidates'][0] if ev.get('old_name_candidates') else ''
        )
        if not old_code or not old_name:
            continue
        succs = ev.get('successors') or []
        if not succs:
            continue
        reason = ev.get('reason') or ''
        if ev.get('safe_conversion'):
            stem_old = re.sub(r'(?:自治县|县级市|市|县|区)$', '', old_name)
            stem_new = re.sub(r'(?:自治县|县级市|市|县|区)$', '', succs[0]['name'])
            ctype = 'upgrade' if stem_old == stem_new else 'rename'
        elif ev.get('point_safe_merge'):
            ctype = 'merge_whole'
        elif any(tok in reason for tok in ('划归', '部分', '分别')) or len(succs) > 1:
            ctype = 'partial_transfer' if len(succs) == 1 else 'split'
        else:
            ctype = 'reorganize'
        from_parent = parent_by_code.get(old_code) or (old_code[:4] + '00000000')
        lv = level_by_code.get(old_code) or succs[0].get('level') or 3
        for s in succs:
            rows.append((
                int(ev['year']),
                ev.get('effective_date'),
                int(lv),
                ctype,
                old_code,
                old_name,
                from_parent,
                s['code'],
                s['name'],
                s.get('parent_code') or '',
                reason,
                ev.get('source_url'),
                1 if (ev.get('safe_conversion') and len(succs) == 1) else 0,
                1 if (ev.get('point_safe_merge') and len(succs) == 1) else 0,
            ))
    return rows


def _township_manifest_to_lineage_rows(
    repository: Path,
    current_by_code: dict[str, dict],
    all_codes: set[str],
) -> list[tuple]:
    """Load and validate township historical evolution edges from updates/division-lineage.json."""
    path = Path(repository) / 'updates/division-lineage.json'
    if not path.exists():
        return []
    payload = json.loads(path.read_text())
    if payload.get('version') != 1 or not isinstance(payload.get('edges'), list):
        raise ValueError('Invalid updates/division-lineage.json schema')

    active_children_by_parent: dict[str, set[str]] = defaultdict(set)
    for row in current_by_code.values():
        if row.get('parent_code'):
            active_children_by_parent[row['parent_code']].add(row['name'])

    edges = payload['edges']
    # Build intermediate lineage target codes so multi-hop chains (A -> B -> C where B
    # existed in an intermediate year before becoming C in target_year) are permitted!
    non_terminal_sources: set[tuple[str, str]] = set()
    for e in edges:
        if isinstance(e.get('from_code'), str) and e['from_code']:
            non_terminal_sources.add((e['from_code'], e['from_name']))
        non_terminal_sources.add((e.get('from_parent_code', ''), e.get('from_name', '')))

    rows: list[tuple] = []
    for e in edges:
        year = e.get('effective_year')
        lv = e.get('level')
        ctype = e.get('change_type')
        fcode = e.get('from_code') or ''
        fname = (e.get('from_name') or '').strip()
        fparent = (e.get('from_parent_code') or '').strip()
        tcode = (e.get('to_code') or '').strip()
        tname = (e.get('to_name') or '').strip()
        tparent = (e.get('to_parent_code') or '').strip()
        doc = (e.get('approval_doc') or '').strip()
        surl = e.get('source_url')
        safe = 1 if e.get('safe_conversion') else 0
        pmerge = 1 if e.get('point_safe_merge') else 0

        if (type(year) is not int or not 1980 <= year <= 2100
                or lv not in (1, 2, 3, 4)
                or ctype not in VALID_CHANGE_TYPES
                or (fcode and (len(fcode) != 12 or not fcode.isdigit()))
                or not fname or '/' in fname
                or len(fparent) != 12 or not fparent.isdigit()
                or len(tcode) != 12 or not tcode.isdigit()
                or not tname or not doc):
            raise ValueError(f'Invalid division_lineage edge: {e!r}')

        # If parent exists in current catalog (full build), validate no active sibling shadowing
        # and ensure terminal target is active (or continues in a multi-hop lineage chain).
        if current_by_code:
            if fname in active_children_by_parent.get(fparent, set()):
                raise ValueError(f'Lineage from_name shadows active sibling division: {fparent} {fname}')
            is_intermediate = (tcode, tname) in non_terminal_sources or (tparent, tname) in non_terminal_sources
            if not is_intermediate and tcode in current_by_code:
                if current_by_code[tcode]['name'] != tname:
                    raise ValueError(f'Lineage target name mismatch for {tcode}: {tname} != {current_by_code[tcode]["name"]}')
            elif not is_intermediate and all_codes and fparent in current_by_code and tcode not in current_by_code:
                raise ValueError(f'Lineage terminal target {tcode} ({tname}) is not active in target year')

        rows.append((
            year,
            e.get('effective_date'),
            lv,
            ctype,
            fcode,
            fname,
            fparent,
            tcode,
            tname,
            tparent,
            doc,
            surl,
            safe,
            pmerge,
        ))
    return rows


def _verify_acyclic_lineage(conn: sqlite3.Connection) -> None:
    """Verify division_lineage forms a DAG with zero cycles across code and (parent, name) edges."""
    rows = conn.execute(
        'SELECT id, effective_year, from_code, from_name, from_parent_code, to_code, to_name, to_parent_code '
        'FROM division_lineage'
    ).fetchall()
    by_from_key: dict[tuple[str, str], list[ sqlite3.Row]] = defaultdict(list)
    for r in rows:
        if r['from_code']:
            by_from_key[('code', r['from_code'])].append(r)
        by_from_key[('pname', f"{r['from_parent_code']}:{r['from_name']}")].append(r)

    def _walk(r, seen_ids: set[int]) -> None:
        if r['id'] in seen_ids:
            raise ValueError(f"Cycle detected in division_lineage involving {r['from_name']} -> {r['to_name']}")
        next_seen = seen_ids | {r['id']}
        next_edges = []
        for cand in by_from_key.get(('code', r['to_code']), []):
            if cand['effective_year'] > r['effective_year'] or (
                cand['effective_year'] == r['effective_year'] and cand['from_name'] == r['to_name']
                and (cand['from_code'] != cand['to_code'] or cand['from_name'] != cand['to_name'])
            ):
                if cand['id'] != r['id']:
                    next_edges.append(cand)
        for cand in by_from_key.get(('pname', f"{r['to_parent_code']}:{r['to_name']}"), []):
            if cand['id'] != r['id'] and cand not in next_edges and cand['effective_year'] >= r['effective_year']:
                next_edges.append(cand)
        for nxt in next_edges:
            _walk(nxt, next_seen)

    for r in rows:
        _walk(r, set())


def populate_sqlite_lineage(
    conn: sqlite3.Connection,
    *,
    records: list[dict],
    county_events: list[dict],
    target_year: int = 2026,
    repository: Path = ROOT,
    include_townships: bool = True,
) -> int:
    """Create and populate `division_lineage` inside an open SQLite connection."""
    conn.row_factory = sqlite3.Row
    conn.executescript(LINEAGE_DDL)
    conn.execute('DELETE FROM division_lineage')

    current_by_code = {
        r['code']: r for r in records
        if r.get('year') == target_year and r.get('status') == 'active'
    }
    all_codes = {r['code'] for r in records if isinstance(r.get('code'), str)}

    county_rows = _county_events_to_lineage_rows(county_events, records)
    # Only include global township manifest when building full national catalog (31 provinces)
    is_full_catalog = len(current_by_code) >= 40000
    town_rows = (
        _township_manifest_to_lineage_rows(repository, current_by_code, all_codes)
        if (include_townships and is_full_catalog)
        else []
    )
    all_rows = county_rows + town_rows
    if all_rows:
        conn.executemany(INSERT_LINEAGE_SQL, all_rows)
    _verify_acyclic_lineage(conn)
    return len(all_rows)


def export_lineage_from_sqlite(conn: sqlite3.Connection) -> list[dict]:
    """Read `division_lineage` rows from SQLite in deterministic canonical order."""
    conn.row_factory = sqlite3.Row
    has_table = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='division_lineage'"
    ).fetchone()
    if not has_table:
        return []
    rows = conn.execute(
        'SELECT effective_year, effective_date, level, change_type, '
        'from_code, from_name, from_parent_code, to_code, to_name, to_parent_code, '
        'approval_doc, source_url, safe_conversion, point_safe_merge '
        'FROM division_lineage '
        'ORDER BY effective_year, level, from_parent_code, from_code, from_name, to_code'
    ).fetchall()
    return [
        {
            'effective_year': int(r['effective_year']),
            'effective_date': r['effective_date'],
            'level': int(r['level']),
            'change_type': r['change_type'],
            'from_code': r['from_code'],
            'from_name': r['from_name'],
            'from_parent_code': r['from_parent_code'],
            'to_code': r['to_code'],
            'to_name': r['to_name'],
            'to_parent_code': r['to_parent_code'],
            'approval_doc': r['approval_doc'],
            'source_url': r['source_url'],
            'safe_conversion': bool(r['safe_conversion']),
            'point_safe_merge': bool(r['point_safe_merge']),
        }
        for r in rows
    ]


def build_lineage_via_sqlite(
    records: list[dict],
    county_events: list[dict],
    *,
    target_year: int = 2026,
    repository: Path = ROOT,
) -> list[dict]:
    """Materialize and validate `division_lineage` in an isolated SQLite engine and export."""
    conn = sqlite3.connect(':memory:')
    try:
        populate_sqlite_lineage(
            conn,
            records=records,
            county_events=county_events,
            target_year=target_year,
            repository=repository,
        )
        return export_lineage_from_sqlite(conn)
    finally:
        conn.close()


def hydrate_database_file(database_path: Path, repository: Path = ROOT) -> int:
    """Hydrate `division_lineage` directly into an on-disk `cache.db` SQLite file."""
    from build_data import extract_events

    manifest = json.loads((Path(repository) / 'updates/2026-10.sources.json').read_text())
    target = int(manifest['target_year'])
    conn = sqlite3.connect(str(database_path))
    conn.row_factory = sqlite3.Row
    try:
        records = [
            dict(r) for r in conn.execute(
                'SELECT code,name,level,parent_code,year,status FROM divisions WHERE level<=4 ORDER BY year,code'
            )
        ]
        county_events = extract_events(records, repository)
        count = populate_sqlite_lineage(
            conn,
            records=records,
            county_events=county_events,
            target_year=target,
            repository=repository,
        )
        conn.commit()
        return count
    finally:
        conn.close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='Hydrate division_lineage table into SQLite cache.db')
    parser.add_argument('--database', required=True, help='Path to SQLite cache.db')
    parser.add_argument('--repository', default=str(ROOT), help='Repository root')
    args = parser.parse_args()
    total = hydrate_database_file(Path(args.database), Path(args.repository))
    print(f'Hydrated {total} division_lineage edges into {args.database}')
