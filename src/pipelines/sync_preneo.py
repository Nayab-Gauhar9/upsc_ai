import argparse
import os
import sys
from typing import Any, Dict, List, Optional, Tuple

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

TABLE_NAME = "prelims_guess_picks"
UNIQUE_KEY = ("cohort_year", "month_bucket", "issue_slug")


def _fetch_titles_by_slug(conn, slugs: List[str]) -> Dict[str, str]:
    if not slugs:
        return {}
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


def _fetch_neon_valid_slugs(neon_conn, slugs: List[str]) -> set:
    if not slugs:
        return set()
    rows = neon_conn.execute(
        text(
            """
            SELECT issue_slug
            FROM issue_dossiers
            WHERE issue_slug = ANY(:slugs)
            """
        ),
        {"slugs": slugs},
    ).fetchall()
    return {r[0] for r in rows}


def sync_prelims_guess(
    chunk_size: int = 200,
    cohort_year: Optional[int] = None,
    month_bucket: Optional[str] = None,
    published_only: bool = False,
    preserve_neon_locked: bool = True,
    preserve_neon_status: bool = False,
    dry_run: bool = False,
) -> None:
    print("=" * 68)
    print(f"SYNCING {TABLE_NAME}: LOCAL -> NEON")
    print("=" * 68)

    with local_engine.connect() as local_conn, neon_engine.connect() as neon_conn:
        where_clauses = []
        params: Dict[str, Any] = {}

        if cohort_year is not None:
            where_clauses.append("cohort_year = :cohort_year")
            params["cohort_year"] = cohort_year
        if month_bucket:
            where_clauses.append("month_bucket = :month_bucket")
            params["month_bucket"] = month_bucket.strip()
        if published_only:
            where_clauses.append("status = 'published'")

        where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""
        local_rows = (
            local_conn.execute(
                text(
                    f"""
                    SELECT
                        cohort_year,
                        month_bucket,
                        slot_rank,
                        issue_slug,
                        prelims_fit_score,
                        guess_reason,
                        likely_trap_type,
                        status,
                        snapshot_hash,
                        locked_at
                    FROM {TABLE_NAME}
                    {where_sql}
                    ORDER BY cohort_year DESC, month_bucket DESC, slot_rank ASC
                    """
                ),
                params,
            )
            .mappings()
            .all()
        )

        # Deduplicate in memory by natural unique key (cohort_year, month_bucket, issue_slug)
        deduped_local: Dict[Tuple[int, str, str], Dict[str, Any]] = {}
        batch_dupes_skipped = 0
        for r in local_rows:
            key = (int(r["cohort_year"]), str(r["month_bucket"]), str(r["issue_slug"]))
            if not key[2]:
                continue
            if key in deduped_local:
                batch_dupes_skipped += 1
                continue
            deduped_local[key] = dict(r)

        total_local = len(deduped_local)
        if total_local == 0:
            print(f"[{TABLE_NAME}] No local rows matched filter. Skipped 0 rows.")
            return

        all_slugs = list({k[2] for k in deduped_local.keys()})
        titles_by_slug = _fetch_titles_by_slug(local_conn, all_slugs)
        neon_valid_slugs = _fetch_neon_valid_slugs(neon_conn, all_slugs)

        # Guard against FK violations on Neon if issue_dossiers hasn't synced yet
        missing_fk_rows: List[Dict[str, Any]] = []
        valid_local: Dict[Tuple[int, str, str], Dict[str, Any]] = {}
        for key, row in deduped_local.items():
            if row["issue_slug"] not in neon_valid_slugs:
                missing_fk_rows.append(row)
            else:
                valid_local[key] = row

        neon_existing_rows = neon_conn.execute(
            text(
                f"""
                SELECT cohort_year, month_bucket, issue_slug, status, locked_at, slot_rank
                FROM {TABLE_NAME}
                """
            )
        ).fetchall()
        neon_existing = {
            (int(r[0]), str(r[1]), str(r[2])): {
                "status": r[3],
                "locked_at": r[4],
                "slot_rank": r[5],
            }
            for r in neon_existing_rows
        }

        new_rows: List[Dict[str, Any]] = []
        updating_rows: List[Dict[str, Any]] = []
        skipped_locked_rows: List[Dict[str, Any]] = []
        newly_published: List[Dict[str, Any]] = []

        for key, row in valid_local.items():
            prev = neon_existing.get(key)
            if prev is None:
                new_rows.append(row)
                if row.get("status") == "published":
                    newly_published.append(row)
            else:
                if preserve_neon_locked and prev.get("locked_at") is not None:
                    skipped_locked_rows.append(row)
                    continue
                updating_rows.append(row)
                if prev.get("status") != "published" and row.get("status") == "published":
                    newly_published.append(row)

        print(
            f"[{TABLE_NAME}] Local: {total_local} | BatchDupesSkipped: {batch_dupes_skipped} | "
            f"MissingFK(Neon): {len(missing_fk_rows)} | New: {len(new_rows)} | "
            f"Updating: {len(updating_rows)} | ProtectedLocked(Neon): {len(skipped_locked_rows)}"
        )

        if missing_fk_rows:
            print(f"\n=== SKIPPED DUE TO MISSING issue_slug ON NEON ({len(missing_fk_rows)}) ===")
            for i, row in enumerate(missing_fk_rows, start=1):
                print(
                    f"  !{i:03d} | {row['cohort_year']}/{row['month_bucket']} | "
                    f"{row['issue_slug']}"
                )

        print(f"\n=== NEWLY ADDED TO NEON ({len(new_rows)}) ===")
        for i, row in enumerate(new_rows, start=1):
            slug = row["issue_slug"]
            title = titles_by_slug.get(slug, slug)
            print(
                f"  +{i:03d} | #{row['slot_rank']:02d} [{row['status']:9s}] "
                f"fit={row['prelims_fit_score']} | {title} ({slug})"
            )

        print(f"\n=== NEWLY PUBLISHED ON NEON ({len(newly_published)}) ===")
        for i, row in enumerate(newly_published, start=1):
            slug = row["issue_slug"]
            title = titles_by_slug.get(slug, slug)
            print(
                f"  *{i:03d} | {row['cohort_year']}/{row['month_bucket']} | "
                f"#{row['slot_rank']:02d} | {title} ({slug})"
            )

        if dry_run:
            print(f"\n[{TABLE_NAME}] Dry-run enabled; no rows written to Neon.")
            return

        target_rows = new_rows + updating_rows
        if not target_rows:
            print(f"\n[{TABLE_NAME}] Nothing to write to Neon.")
            return

        status_update_sql = (
            f'"status" = {TABLE_NAME}."status"'
            if preserve_neon_status
            else '"status" = EXCLUDED."status"'
        )
        locked_where_sql = (
            f"WHERE {TABLE_NAME}.locked_at IS NULL" if preserve_neon_locked else ""
        )

        upsert_sql = text(
            f"""
            INSERT INTO {TABLE_NAME} (
                cohort_year,
                month_bucket,
                slot_rank,
                issue_slug,
                prelims_fit_score,
                guess_reason,
                likely_trap_type,
                status,
                snapshot_hash,
                locked_at
            )
            VALUES (
                :cohort_year,
                :month_bucket,
                :slot_rank,
                :issue_slug,
                :prelims_fit_score,
                :guess_reason,
                :likely_trap_type,
                :status,
                :snapshot_hash,
                :locked_at
            )
            ON CONFLICT (cohort_year, month_bucket, issue_slug) DO UPDATE SET
                slot_rank         = EXCLUDED.slot_rank,
                prelims_fit_score = EXCLUDED.prelims_fit_score,
                guess_reason      = EXCLUDED.guess_reason,
                likely_trap_type  = EXCLUDED.likely_trap_type,
                {status_update_sql},
                snapshot_hash     = EXCLUDED.snapshot_hash
            {locked_where_sql}
            """
        )

        for i in range(0, len(target_rows), chunk_size):
            batch = target_rows[i : i + chunk_size]
            neon_conn.execute(upsert_sql, batch)
            neon_conn.commit()

        neon_total = neon_conn.execute(text(f"SELECT COUNT(*) FROM {TABLE_NAME}")).scalar()
        neon_pub = neon_conn.execute(
            text(f"SELECT COUNT(*) FROM {TABLE_NAME} WHERE status = 'published'")
        ).scalar()
        neon_draft = neon_conn.execute(
            text(f"SELECT COUNT(*) FROM {TABLE_NAME} WHERE status = 'draft'")
        ).scalar()

        print(
            f"\n[{TABLE_NAME}] Completed: {len(new_rows)} inserted, {len(updating_rows)} updated "
            f"({len(skipped_locked_rows)} locked skipped, {len(missing_fk_rows)} missing FK skipped). "
            f"Neon totals -> rows={neon_total}, published={neon_pub}, draft={neon_draft}"
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Sync prelims_guess_picks from local Postgres to Neon"
    )
    parser.add_argument("--chunk-size", type=int, default=200)
    parser.add_argument("--cohort-year", type=int, default=None, help="e.g. 2027")
    parser.add_argument("--month-bucket", type=str, default=None, help="e.g. 2026-12")
    parser.add_argument(
        "--published-only",
        action="store_true",
        help="Only export rows where status = 'published'",
    )
    parser.add_argument(
        "--overwrite-locked",
        action="store_true",
        help="Allow overwriting Neon rows that have locked_at set",
    )
    parser.add_argument(
        "--preserve-neon-status",
        action="store_true",
        help="Keep existing status on Neon during updates (do not overwrite published/draft)",
    )
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    sync_prelims_guess(
        chunk_size=args.chunk_size,
        cohort_year=args.cohort_year,
        month_bucket=args.month_bucket,
        published_only=args.published_only,
        preserve_neon_locked=not args.overwrite_locked,
        preserve_neon_status=args.preserve_neon_status,
        dry_run=args.dry_run,
    )