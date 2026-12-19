import argparse
import json
import os
import sys
from typing import Any, Dict, List

from dotenv import load_dotenv
from sqlalchemy import create_engine, text

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

load_dotenv()

LOCAL_DB_URL = os.getenv("DATABASE_URL", "postgresql://postgres:password@localhost:5432/upsc_ai")
NEON_DB_URL = os.getenv("NEON_DATABASE_URL")

if not NEON_DB_URL:
    raise ValueError("Missing NEON_DATABASE_URL in .env file!")

for prefix in ("postgresql+psycopg://", "postgresql+psycopg2://"):
    if LOCAL_DB_URL.startswith(prefix):
        LOCAL_DB_URL = LOCAL_DB_URL.replace(prefix, "postgresql://")
    if NEON_DB_URL.startswith(prefix):
        NEON_DB_URL = NEON_DB_URL.replace(prefix, "postgresql://")

local_engine = create_engine(LOCAL_DB_URL)
neon_engine = create_engine(NEON_DB_URL)

TABLE_NAME = "dossier_hot_scores"
PK_COLUMN = "issue_slug"
JSONB_COLUMNS = {"signals_json"}


def serialize_hot_row(row_dict: Dict[str, Any]) -> Dict[str, Any]:
    """Normalize values for parameterized Postgres upserts."""
    cleaned: Dict[str, Any] = {}
    for key, value in row_dict.items():
        if key in JSONB_COLUMNS:
            if value is None:
                cleaned[key] = "{}"
            elif isinstance(value, str):
                cleaned[key] = value
            else:
                cleaned[key] = json.dumps(value, ensure_ascii=False)
        else:
            cleaned[key] = value
    return cleaned


def _fetch_titles_by_slug(conn, slugs: List[str]) -> Dict[str, str]:
    if not slugs:
        return {}
    # Check if issue_dossiers exists locally for human-readable titles
    rows = conn.execute(
        text(
            """
            SELECT issue_slug, title
            FROM issue_dossiers
            WHERE issue_slug = ANY(:slugs)
            """
        ),
        {"slugs": slugs},
    ).fetchall()
    return {r[0]: (r[1] or r[0]) for r in rows}


def sync_hot_scores(
    chunk_size: int = 500,
    hot_only: bool = False,
    period_key: str | None = None,
    preserve_neon_reasons: bool = True,
    dry_run: bool = False,
) -> None:
    print("=" * 60)
    print("SYNCING dossier_hot_scores: LOCAL -> NEON")
    print("=" * 60)

    with local_engine.connect() as local_conn, neon_engine.connect() as neon_conn:
        where_clauses = []
        params: Dict[str, Any] = {}
        if hot_only:
            where_clauses.append("is_hot = TRUE")
        if period_key:
            where_clauses.append("signals_json #>> '{fortnight,period_key}' = :period_key")
            params["period_key"] = period_key

        where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""
        local_rows = (
            local_conn.execute(
                text(f"SELECT * FROM {TABLE_NAME} {where_sql} ORDER BY hot_score DESC NULLS LAST"),
                params,
            )
            .mappings()
            .all()
        )

        # Deduplicate by PK in memory to guarantee zero duplicates
        deduped_local: Dict[str, Dict[str, Any]] = {}
        batch_dupes_skipped = 0
        for r in local_rows:
            slug = r[PK_COLUMN]
            if not slug:
                continue
            if slug in deduped_local:
                batch_dupes_skipped += 1
                continue
            deduped_local[slug] = dict(r)

        total_local = len(deduped_local)
        if total_local == 0:
            print(f"[{TABLE_NAME}] No local rows matched filter. Skipped 0 rows.")
            return

        neon_existing = {
            r[0]: {"is_hot": bool(r[1]), "hot_reason": r[2]}
            for r in neon_conn.execute(
                text(f'SELECT "{PK_COLUMN}", is_hot, hot_reason FROM {TABLE_NAME}')
            ).fetchall()
        }

        all_slugs = list(deduped_local.keys())
        titles_by_slug = _fetch_titles_by_slug(local_conn, all_slugs)

        new_rows: List[Dict[str, Any]] = []
        existing_rows: List[Dict[str, Any]] = []
        newly_promoted_hot: List[Dict[str, Any]] = []

        for slug, row in deduped_local.items():
            prev = neon_existing.get(slug)
            if prev is None:
                new_rows.append(row)
                if row.get("is_hot"):
                    newly_promoted_hot.append(row)
            else:
                if preserve_neon_reasons and not row.get("hot_reason") and prev.get("hot_reason"):
                    row["hot_reason"] = prev["hot_reason"]
                existing_rows.append(row)
                if not prev.get("is_hot") and row.get("is_hot"):
                    newly_promoted_hot.append(row)

        print(
            f"[{TABLE_NAME}] Total: {total_local} | BatchDupesSkipped: {batch_dupes_skipped} | "
            f"New: {len(new_rows)} | Updating: {len(existing_rows)}"
        )

        print(f"\n=== NEWLY ADDED TO NEON ({len(new_rows)}) ===")
        for i, row in enumerate(new_rows, start=1):
            slug = row[PK_COLUMN]
            title = titles_by_slug.get(slug, slug)
            print(f"  +{i:03d} | score={row.get('hot_score')} | hot={row.get('is_hot')} | {title} ({slug})")

        print(f"\n=== NEWLY PROMOTED TO IS_HOT=TRUE ON NEON ({len(newly_promoted_hot)}) ===")
        for i, row in enumerate(newly_promoted_hot, start=1):
            slug = row[PK_COLUMN]
            title = titles_by_slug.get(slug, slug)
            print(f"  *{i:03d} | score={row.get('hot_score')} | {title} ({slug})")

        if dry_run:
            print(f"\n[{TABLE_NAME}] Dry-run enabled; no rows written to Neon.")
            return

        target_rows = [serialize_hot_row(r) for r in deduped_local.values()]
        keys = list(target_rows[0].keys())

        cols_str = ", ".join(f'"{k}"' for k in keys)
        vals_str = ", ".join(
            f"CAST(:{k} AS jsonb)" if k in JSONB_COLUMNS else f":{k}" for k in keys
        )

        update_cols = [k for k in keys if k != PK_COLUMN]
        updates_parts = []
        for k in update_cols:
            if k == "hot_reason" and preserve_neon_reasons:
                updates_parts.append(f'"hot_reason" = COALESCE(EXCLUDED."hot_reason", {TABLE_NAME}."hot_reason")')
            else:
                updates_parts.append(f'"{k}" = EXCLUDED."{k}"')

        upsert_sql = text(
            f"""
            INSERT INTO {TABLE_NAME} ({cols_str})
            VALUES ({vals_str})
            ON CONFLICT ("{PK_COLUMN}") DO UPDATE SET
                {", ".join(updates_parts)}
            """
        )

        for i in range(0, len(target_rows), chunk_size):
            batch = target_rows[i : i + chunk_size]
            neon_conn.execute(upsert_sql, batch)
            neon_conn.commit()

        neon_total = neon_conn.execute(text(f"SELECT COUNT(*) FROM {TABLE_NAME}")).scalar()
        neon_hot = neon_conn.execute(
            text(f"SELECT COUNT(*) FROM {TABLE_NAME} WHERE is_hot = TRUE")
        ).scalar()

        print(
            f"\n[{TABLE_NAME}] Completed: {len(new_rows)} inserted, {len(existing_rows)} updated. "
            f"Neon totals -> rows={neon_total}, is_hot={neon_hot}"
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Sync dossier_hot_scores from local Postgres to Neon")
    parser.add_argument("--chunk-size", type=int, default=500)
    parser.add_argument("--hot-only", action="store_true", help="Only export rows where is_hot = TRUE")
    parser.add_argument("--period-key", type=str, default=None, help="Filter by fortnight period_key, e.g. 2026-12-P2")
    parser.add_argument("--no-preserve-neon-reasons", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    sync_hot_scores(
        chunk_size=args.chunk_size,
        hot_only=args.hot_only,
        period_key=args.period_key,
        preserve_neon_reasons=not args.no_preserve_neon_reasons,
        dry_run=args.dry_run,
    )