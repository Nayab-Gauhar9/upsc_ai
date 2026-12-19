import argparse
import calendar
import csv
import hashlib
import json
import math
import os
import re
import zoneinfo
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

import requests
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from src.database.models import DossierHotScoreModel, IssueDossierModel, IssueGraphEdgeModel
from src.database.session import SessionLocal
import sys

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
IST = zoneinfo.ZoneInfo("Asia/Kolkata")
UTC = zoneinfo.ZoneInfo("UTC")

HIGH_YIELD_PATTERNS = re.compile(
    r"\b(amendment|bill|article\s*\d+|tenth\s+schedule|schedule\s+(?:i|ii|iii|iv|v|vi|vii|viii|ix|x|xi|xii)|"
    r"constitution\s+bench|supreme\s+court|collegium|governor|president|"
    r"election\s+commission|finance\s+commission|cag|delimitation|bns|bnss|bsa|"
    r"anti-defection|basic\s+structure|fundamental\s+rights|dpsp|writ|contempt)\b",
    re.IGNORECASE,
)

EXPLICIT_LEGAL_ANCHOR_RE = re.compile(
    r"\b(article\s*\d+|amendment|bill|schedule\s+(?:i|ii|iii|iv|v|vi|vii|viii|ix|x|xi|xii)|"
    r"constitution\s+bench|bns|bnss|bsa|tenth\s+schedule)\b",
    re.IGNORECASE,
)

FRESHNESS_EXCEPTION_RE = re.compile(
    r"\b(amendment|bill|delimitation|constitution\s+bench|tenth\s+schedule)\b",
    re.IGNORECASE,
)

HARD_EXCLUDE_SLUG_RE = re.compile(
    r"\b(uppsc|bpsc|mpsc|tnpsc|kpsc|wbcs|rpsc|gpsc|mppsc|cgpsc|jssc|"
    r"scandal|nepotism|ed-probe|riots|bilkis-bano|modi-25-year)\b",
    re.IGNORECASE,
)

NOISE_SLUG_PATTERNS = re.compile(
    r"\b(rally|protest|boycott|memorial|tribute|award|bjp|congress|tmc|yp|modi-25-year)\b",
    re.IGNORECASE,
)


def current_ist_period_key(now_ist: datetime) -> Tuple[str, str, str]:
    """Derives fortnightly IST period metadata, e.g. 2026-12-P2."""
    year = now_ist.year
    month = now_ist.month
    if now_ist.day <= 15:
        half = "P1"
        start = f"{year:04d}-{month:02d}-01"
        end = f"{year:04d}-{month:02d}-15"
    else:
        half = "P2"
        start = f"{year:04d}-{month:02d}-16"
        last_day = calendar.monthrange(year, month)[1]
        end = f"{year:04d}-{month:02d}-{last_day:02d}"
    return f"{year:04d}-{month:02d}-{half}", start, end


def _count_prelims_statements(facts: Any) -> int:
    if not isinstance(facts, dict):
        return 0
    stmts = facts.get("prelims_statements")
    return len(stmts) if isinstance(stmts, list) else 0


def _collect_text_blob(dossier: IssueDossierModel, edges: List[IssueGraphEdgeModel]) -> str:
    parts: List[str] = [
        dossier.title or "",
        dossier.chapter_name or "",
        dossier.canonical_summary or "",
    ]
    if isinstance(dossier.prelims_factsheet, dict):
        parts.append(json.dumps(dossier.prelims_factsheet, default=str))
    for edge in edges:
        if edge.legal_anchors:
            parts.extend(edge.legal_anchors)
        if isinstance(edge.prelims_event_facts, dict):
            parts.append(json.dumps(edge.prelims_event_facts, default=str))
    return " ".join(parts)


def _state_fingerprint(
    hot_score: float,
    is_hot: bool,
    hot_reason: Optional[str],
    model_version: str,
    signals_json: Dict[str, Any],
) -> str:
    fn = signals_json.get("fortnight") or {}
    canonical = {
        "hot_score": round(float(hot_score), 2),
        "is_hot": bool(is_hot),
        "hot_reason": hot_reason or "",
        "model_version": model_version,
        "period_key": fn.get("period_key"),
        "rank": fn.get("rank"),
        "edge_count": signals_json.get("edge_count"),
        "prelims_statement_count": signals_json.get("prelims_statement_count"),
        "anchor_hits": signals_json.get("anchor_hits"),
        "eligible_hot": signals_json.get("eligible_hot"),
        "fp_cap_applied": signals_json.get("foreign_policy_cap_applied"),
    }
    raw = json.dumps(canonical, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def compute_hot_score(
    dossier: IssueDossierModel,
    edges: List[IssueGraphEdgeModel],
    now_utc: datetime,
    max_age_days: float = 35.0,
) -> Dict[str, Any]:
    article_count = max(int(dossier.article_count or 0), len(edges), 1)
    edge_count = len(edges)

    publications = {
        (e.publication or "").strip().lower()
        for e in edges
        if (e.publication or "").strip()
    }
    distinct_pubs = len(publications)
    prelims_stmt_count = sum(_count_prelims_statements(e.prelims_event_facts) for e in edges)

    blob = _collect_text_blob(dossier, edges)
    anchor_hits = len(set(m.group(0).lower() for m in HIGH_YIELD_PATTERNS.finditer(blob)))

    last_updated = dossier.last_updated_at or now_utc
    if last_updated.tzinfo is None:
        last_updated = last_updated.replace(tzinfo=UTC)
    days_since_update = max(0.0, (now_utc - last_updated).total_seconds() / 86400.0)

    slug = (dossier.issue_slug or "").strip().lower()
    chapter = (dossier.chapter_name or "").strip()
    is_foreign_policy = (
        "foreign policy" in chapter.lower()
        or bool(re.search(r"\b(foreign-policy|diplomatic|bilateral|india-[a-z]+)\b", slug))
    )

    # 1. Constitutional & statutory examinability (0 - 36)
    anchor_pts = min(20.0, anchor_hits * 3.2)
    trap_pts = min(16.0, prelims_stmt_count * 2.5)
    authority_score = anchor_pts + trap_pts

    # 2. Volume & multi-source corroboration (0 - 28)
    volume_pts = min(18.0, math.log1p(article_count) * 5.8)
    pub_pts = min(10.0, distinct_pubs * 3.5)
    volume_score = volume_pts + pub_pts

    # 3. IST recency momentum (0 - 20)
    if days_since_update <= 15:
        recency_score = 20.0
    elif days_since_update <= 30:
        recency_score = 14.0
    elif days_since_update <= max_age_days:
        recency_score = 8.0
    else:
        recency_score = 2.0

    # 4. Status & anti-stub hygiene (0 - 16)
    status_norm = (dossier.status or "active").strip().lower()
    if status_norm == "active":
        status_score = 14.0
    elif status_norm in {"closed", "settled", "resolved"} and days_since_update <= 15:
        status_score = 11.0
    else:
        status_score = 4.0

    if edge_count >= 2 and prelims_stmt_count >= 1:
        status_score += 2.0

    raw_score = authority_score + volume_score + recency_score + status_score

    is_thin_stub = edge_count < 2 and prelims_stmt_count == 0 and anchor_hits == 0
    if is_thin_stub:
        raw_score *= 0.65

    is_noise_slug = bool(NOISE_SLUG_PATTERNS.search(slug))
    if is_noise_slug:
        raw_score *= 0.65

    has_slug_legal_anchor = bool(EXPLICIT_LEGAL_ANCHOR_RE.search(slug))
    is_spsc_chapter = "spsc" in chapter.lower()
    hard_excluded = (is_spsc_chapter or bool(HARD_EXCLUDE_SLUG_RE.search(slug))) and not has_slug_legal_anchor

    has_freshness_exception = bool(FRESHNESS_EXCEPTION_RE.search(f"{slug} {dossier.title or ''}"))
    stale_excluded = (days_since_update > max_age_days) and not has_freshness_exception

    corroboration_ok = prelims_stmt_count >= 1 and (distinct_pubs >= 2 or edge_count >= 3)
    eligible_hot = (not hard_excluded) and (not stale_excluded) and corroboration_ok

    if raw_score > 90.0:
        total_score = 90.0 + (raw_score - 90.0) * 0.5
    else:
        total_score = raw_score
    total_score = round(min(99.95, max(0.0, total_score)), 2)

    signals = {
        "article_count": article_count,
        "edge_count": edge_count,
        "distinct_publications": distinct_pubs,
        "prelims_statement_count": prelims_stmt_count,
        "anchor_hits": anchor_hits,
        "days_since_update": round(days_since_update, 1),
        "is_foreign_policy": is_foreign_policy,
        "thin_stub_penalized": is_thin_stub,
        "noise_penalized": is_noise_slug,
        "hard_excluded": hard_excluded,
        "stale_excluded": stale_excluded,
        "freshness_exception": has_freshness_exception,
        "corroboration_ok": corroboration_ok,
        "eligible_hot": eligible_hot,
        "breakdown": {
            "authority": round(authority_score, 2),
            "volume": round(volume_score, 2),
            "recency": round(recency_score, 2),
            "status": round(min(16.0, status_score), 2),
        },
    }
    return {"hot_score": total_score, "signals_json": signals, "eligible_hot": eligible_hot}


def generate_ai_reason(dossier: IssueDossierModel, signals: Dict[str, Any]) -> Optional[str]:
    openrouter_key = os.getenv("OPENROUTER_API_KEY")
    gemini_key = os.getenv("GEMINI_API_KEY")
    if not openrouter_key and not gemini_key:
        return None

    prompt = (
        "Write one concise UPSC Prelims badge reason (max 8 words, no quotes) "
        "explaining why this dossier is high-yield.\n"
        f"Title: {dossier.title}\n"
        f"Chapter: {dossier.chapter_name}\n"
        f"Signals: {json.dumps(signals)}"
    )

    try:
        if openrouter_key:
            resp = requests.post(
                "https://openrouter.ai/api/v1/chat/completions",
                headers={
                    "Authorization": f"Bearer {openrouter_key}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": os.getenv("HOT_REASON_MODEL", "google/gemini-2.0-flash-001"),
                    "messages": [{"role": "user", "content": prompt}],
                    "max_tokens": 32,
                    "temperature": 0.2,
                },
                timeout=15,
            )
            resp.raise_for_status()
            text = resp.json()["choices"][0]["message"]["content"].strip()
            return text[:250] if text else None

        resp = requests.post(
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{os.getenv('GEMINI_MODEL', 'gemini-2.0-flash')}:generateContent?key={gemini_key}",
            json={"contents": [{"parts": [{"text": prompt}]}]},
            timeout=15,
        )
        resp.raise_for_status()
        candidates = resp.json().get("candidates") or []
        parts = (((candidates[0] or {}).get("content") or {}).get("parts")) or []
        text = (parts[0].get("text") or "").strip() if parts else ""
        return text[:250] if text else None
    except Exception as exc:
        print(f"[!] AI hot_reason skipped for {dossier.issue_slug}: {exc}")
    return None


def _archive_existing_period(
    archive_dir: str,
    active_period_key: str,
    existing_rows: List[DossierHotScoreModel],
    titles_by_slug: Dict[str, str],
    now_utc: datetime,
) -> Optional[str]:
    """Saves a compact JSON + CSV snapshot of prior period rows before overwriting."""
    if not existing_rows:
        return None

    prior_periods = sorted(
        {
            ((r.signals_json or {}).get("fortnight") or {}).get("period_key")
            for r in existing_rows
            if ((r.signals_json or {}).get("fortnight") or {}).get("period_key")
            and ((r.signals_json or {}).get("fortnight") or {}).get("period_key") != active_period_key
        }
    )
    tag = "_".join(prior_periods) if prior_periods else "pre_overwrite"
    stamp = now_utc.strftime("%Y%m%dT%H%M%SZ")
    os.makedirs(archive_dir, exist_ok=True)

    base_path = os.path.join(archive_dir, f"{tag}_{stamp}")
    json_path = f"{base_path}.json"
    csv_path = f"{base_path}.csv"

    records = []
    for r in existing_rows:
        sig = r.signals_json or {}
        fn = sig.get("fortnight") or {}
        records.append(
            {
                "issue_slug": r.issue_slug,
                "title": titles_by_slug.get(r.issue_slug, r.issue_slug),
                "hot_score": float(r.hot_score) if r.hot_score is not None else 0.0,
                "is_hot": bool(r.is_hot),
                "period_key": fn.get("period_key"),
                "rank": fn.get("rank"),
                "model_version": r.model_version,
                "scored_at": r.scored_at.isoformat() if r.scored_at else None,
            }
        )

    with open(json_path, "w", encoding="utf-8") as jf:
        json.dump(
            {
                "archived_at_utc": now_utc.isoformat(),
                "replaced_by_period_key": active_period_key,
                "row_count": len(records),
                "hot_count": sum(1 for x in records if x["is_hot"]),
                "rows": records,
            },
            jf,
            ensure_ascii=False,
        )

    with open(csv_path, "w", newline="", encoding="utf-8") as cf:
        writer = csv.DictWriter(
            cf,
            fieldnames=[
                "issue_slug",
                "title",
                "hot_score",
                "is_hot",
                "period_key",
                "rank",
                "model_version",
                "scored_at",
            ],
        )
        writer.writeheader()
        writer.writerows(records)

    print(f"[ARCHIVE] Saved {len(records)} prior rows to {json_path} and {csv_path}")
    return json_path


def _export_hot_csv(path: str, hot_rows: List[Dict[str, Any]]) -> None:
    fieldnames = [
        "rank",
        "issue_slug",
        "title",
        "chapter_name",
        "hot_score",
        "is_hot",
        "period_key",
        "is_foreign_policy",
        "edge_count",
        "distinct_publications",
        "prelims_statement_count",
        "anchor_hits",
        "days_since_update",
        "freshness_exception",
        "authority",
        "volume",
        "recency",
        "status",
        "noise_penalized",
        "thin_stub_penalized",
    ]
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for rank, p in enumerate(hot_rows, start=1):
            sig = p["signals_json"]
            bd = sig.get("breakdown", {})
            fn = sig.get("fortnight", {})
            writer.writerow(
                {
                    "rank": rank,
                    "issue_slug": p["issue_slug"],
                    "title": p["title"],
                    "chapter_name": p["chapter_name"],
                    "hot_score": p["hot_score"],
                    "is_hot": p["is_hot"],
                    "period_key": fn.get("period_key"),
                    "is_foreign_policy": sig.get("is_foreign_policy"),
                    "edge_count": sig.get("edge_count"),
                    "distinct_publications": sig.get("distinct_publications"),
                    "prelims_statement_count": sig.get("prelims_statement_count"),
                    "anchor_hits": sig.get("anchor_hits"),
                    "days_since_update": sig.get("days_since_update"),
                    "freshness_exception": sig.get("freshness_exception"),
                    "authority": bd.get("authority"),
                    "volume": bd.get("volume"),
                    "recency": bd.get("recency"),
                    "status": bd.get("status"),
                    "noise_penalized": sig.get("noise_penalized"),
                    "thin_stub_penalized": sig.get("thin_stub_penalized"),
                }
            )
    print(f"[EXPORT] Wrote {len(hot_rows)} hot topics to {path}")


def _compare_csv(prev_path: str, hot_rows: List[Dict[str, Any]]) -> None:
    if not os.path.exists(prev_path):
        print(f"[!] Compare CSV not found: {prev_path}")
        return
    prev_ranks: Dict[str, int] = {}
    with open(prev_path, "r", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            slug = (row.get("issue_slug") or "").strip()
            if slug:
                prev_ranks[slug] = int(row["rank"])

    curr_slugs = {p["issue_slug"] for p in hot_rows}
    prev_slugs = set(prev_ranks.keys())
    entered = [p for p in hot_rows if p["issue_slug"] not in prev_slugs]
    dropped = sorted(prev_slugs - curr_slugs)

    print(
        f"[DIFF CSV] vs {prev_path}: overlap={len(curr_slugs & prev_slugs)}/{len(curr_slugs)} | "
        f"entered={len(entered)} | dropped={len(dropped)}"
    )
    for item in entered:
        print(f"  + ENTERED | {item['hot_score']:5.2f} | {item['title']} ({item['issue_slug']})")
    for slug in dropped:
        print(f"  - DROPPED | prev_rank=#{prev_ranks[slug]:03d} | {slug}")


def run_backfill(
    threshold: float = 65.0,
    top_k: Optional[int] = 250,
    max_foreign_policy: int = 12,
    max_age_days: float = 35.0,
    period_key: Optional[str] = None,
    with_ai: bool = False,
    refresh_reasons: bool = False,
    force_heartbeat: bool = False,
    no_archive: bool = False,
    archive_dir: str = "archives/hot_scores",
    dry_run: bool = False,
    preview_limit: int = 0,
    export_csv: Optional[str] = None,
    compare_csv: Optional[str] = None,
    model_version: str = "v3-upsc-tuned",
) -> None:
    now_utc = datetime.now(UTC)
    now_ist = now_utc.astimezone(IST)
    derived_key, period_start, period_end = current_ist_period_key(now_ist)
    active_period_key = period_key or derived_key

    with SessionLocal() as db:
        dossiers = db.scalars(select(IssueDossierModel)).all()
        edges = db.scalars(select(IssueGraphEdgeModel)).all()

        edges_by_slug: Dict[str, List[IssueGraphEdgeModel]] = {}
        for edge in edges:
            edges_by_slug.setdefault(edge.issue_slug, []).append(edge)

        unique_dossiers: Dict[str, IssueDossierModel] = {}
        for d in dossiers:
            if d.issue_slug:
                unique_dossiers[d.issue_slug] = d

        titles_by_slug = {slug: (d.title or slug) for slug, d in unique_dossiers.items()}

        scored_rows: List[Dict[str, Any]] = []
        for slug, d in unique_dossiers.items():
            res = compute_hot_score(d, edges_by_slug.get(slug, []), now_utc, max_age_days=max_age_days)
            signals = dict(res["signals_json"])
            signals["fortnight"] = {
                "period_key": active_period_key,
                "period_start": period_start,
                "period_end": period_end,
            }
            scored_rows.append(
                {
                    "dossier": d,
                    "issue_slug": slug,
                    "title": titles_by_slug[slug],
                    "chapter_name": d.chapter_name or "General Constitutional Issues",
                    "hot_score": res["hot_score"],
                    "eligible_hot": res["eligible_hot"],
                    "signals_json": signals,
                }
            )

        scored_rows.sort(
            key=lambda r: (
                r["eligible_hot"],
                r["hot_score"],
                r["signals_json"]["prelims_statement_count"],
                r["signals_json"]["anchor_hits"],
            ),
            reverse=True,
        )

        selected_hot_slugs = set()
        fp_used = 0
        for row in scored_rows:
            if not row["eligible_hot"] or row["hot_score"] < threshold:
                continue
            if top_k is not None and len(selected_hot_slugs) >= top_k:
                continue
            if row["signals_json"]["is_foreign_policy"]:
                if fp_used >= max_foreign_policy:
                    continue
                fp_used += 1
            selected_hot_slugs.add(row["issue_slug"])

        existing_hot_list = db.scalars(select(DossierHotScoreModel)).all()
        existing_hot_map = {row.issue_slug: row for row in existing_hot_list}
        existing_reasons = {
            slug: row.hot_reason
            for slug, row in existing_hot_map.items()
            if row.hot_reason is not None
        }

        payloads: List[Dict[str, Any]] = []
        batch_dupes_skipped = 0
        seen_slugs = set()

        for idx, row in enumerate(scored_rows, start=1):
            slug = row["issue_slug"]
            if slug in seen_slugs:
                batch_dupes_skipped += 1
                continue
            seen_slugs.add(slug)

            is_hot = slug in selected_hot_slugs
            row["signals_json"]["fortnight"]["rank"] = idx
            row["signals_json"]["foreign_policy_cap_applied"] = (
                row["signals_json"]["is_foreign_policy"] and not is_hot and row["eligible_hot"]
            )

            hot_reason = None if refresh_reasons else existing_reasons.get(slug)
            if is_hot and with_ai and not hot_reason:
                hot_reason = generate_ai_reason(row["dossier"], row["signals_json"])

            fp = _state_fingerprint(
                hot_score=row["hot_score"],
                is_hot=is_hot,
                hot_reason=hot_reason,
                model_version=model_version,
                signals_json=row["signals_json"],
            )
            row["signals_json"]["state_fingerprint"] = fp

            payloads.append(
                {
                    "issue_slug": slug,
                    "title": row["title"],
                    "chapter_name": row["chapter_name"],
                    "hot_score": row["hot_score"],
                    "is_hot": is_hot,
                    "hot_reason": hot_reason,
                    "signals_json": row["signals_json"],
                    "model_version": model_version,
                    "scored_at": now_utc,
                    "_fp": fp,
                }
            )

        hot_rows = [p for p in payloads if p["is_hot"]]
        non_hot_rows = [p for p in payloads if not p["is_hot"]]

        skipped_hard_excl = sum(1 for p in non_hot_rows if p["signals_json"].get("hard_excluded"))
        skipped_stale = sum(
            1
            for p in non_hot_rows
            if not p["signals_json"].get("hard_excluded") and p["signals_json"].get("stale_excluded")
        )
        skipped_corrob = sum(
            1
            for p in non_hot_rows
            if not p["signals_json"].get("hard_excluded")
            and not p["signals_json"].get("stale_excluded")
            and not p["signals_json"].get("corroboration_ok")
        )
        skipped_fp_cap = sum(1 for p in non_hot_rows if p["signals_json"].get("foreign_policy_cap_applied"))
        skipped_score_or_topk = max(
            0,
            len(non_hot_rows) - (skipped_hard_excl + skipped_stale + skipped_corrob + skipped_fp_cap),
        )

        to_insert: List[Dict[str, Any]] = []
        to_update: List[Dict[str, Any]] = []
        unchanged_skipped: List[Dict[str, Any]] = []
        newly_promoted_hot: List[Dict[str, Any]] = []

        for p in payloads:
            slug = p["issue_slug"]
            prev = existing_hot_map.get(slug)
            if prev is None:
                to_insert.append(p)
                if p["is_hot"]:
                    newly_promoted_hot.append(p)
                continue

            prev_sig = prev.signals_json or {}
            prev_fp = prev_sig.get("state_fingerprint")
            prev_fn = prev_sig.get("fortnight") or {}
            curr_fn = p["signals_json"].get("fortnight") or {}

            is_unchanged = (
                (prev_fp is not None and prev_fp == p["_fp"])
                or (
                    float(prev.hot_score) == float(p["hot_score"])
                    and bool(prev.is_hot) == bool(p["is_hot"])
                    and (prev.hot_reason or "") == (p["hot_reason"] or "")
                    and prev.model_version == p["model_version"]
                    and prev_fn.get("period_key") == curr_fn.get("period_key")
                    and prev_fn.get("rank") == curr_fn.get("rank")
                )
            )

            if is_unchanged and not force_heartbeat:
                unchanged_skipped.append(p)
            else:
                to_update.append(p)
                if not prev.is_hot and p["is_hot"]:
                    newly_promoted_hot.append(p)

        print(
            f"Period={active_period_key} | Scored={len(payloads)} | is_hot={len(hot_rows)} | "
            f"skipped_non_hot={len(non_hot_rows)} "
            f"(hard_excl={skipped_hard_excl}, stale={skipped_stale}, "
            f"corrob={skipped_corrob}, fp_cap={skipped_fp_cap}, score_or_topk={skipped_score_or_topk})"
        )
        print(
            f"[IDEMPOTENCY] batch_dupes_skipped={batch_dupes_skipped} | "
            f"to_insert={len(to_insert)} | to_update={len(to_update)} | "
            f"unchanged_skipped={len(unchanged_skipped)}"
        )

        # Print ALL hot topics if preview_limit == 0
        display_hot = hot_rows if preview_limit == 0 else hot_rows[:preview_limit]
        print(f"=== HOT TOPICS ({len(display_hot)} of {len(hot_rows)}) ===")
        for rank, p in enumerate(display_hot, start=1):
            sig = p["signals_json"]
            slug = p["issue_slug"]
            status_tag = "INSERT" if slug not in existing_hot_map else (
                "PROMOTE" if not existing_hot_map[slug].is_hot else "HOT"
            )
            print(
                f"  #{rank:03d} [{status_tag:7s}] | {p['hot_score']:5.2f} | "
                f"fp={int(bool(sig.get('is_foreign_policy')))} edges={sig.get('edge_count', 0):2d} "
                f"stmts={sig.get('prelims_statement_count', 0):2d} age={sig.get('days_since_update', 0):4.1f}d | "
                f"{p['title']} ({slug})"
            )

        print(f"=== NEWLY ADDED TO TABLE ({len(to_insert)}) ===")
        for i, p in enumerate(to_insert, start=1):
            print(f"  +{i:03d} | score={p['hot_score']:5.2f} | hot={p['is_hot']} | {p['title']} ({p['issue_slug']})")

        print(f"=== NEWLY PROMOTED TO IS_HOT=TRUE ({len(newly_promoted_hot)}) ===")
        for i, p in enumerate(newly_promoted_hot, start=1):
            print(f"  *{i:03d} | score={p['hot_score']:5.2f} | {p['title']} ({p['issue_slug']})")

        if export_csv:
            _export_hot_csv(export_csv, hot_rows)
        if compare_csv:
            _compare_csv(compare_csv, hot_rows)

        if dry_run:
            print("[DRY-RUN] No database writes or archives executed.")
            return

        if not no_archive and (to_insert or to_update):
            _archive_existing_period(
                archive_dir=archive_dir,
                active_period_key=active_period_key,
                existing_rows=existing_hot_list,
                titles_by_slug=titles_by_slug,
                now_utc=now_utc,
            )

        # True skip: only write inserted + changed/updated rows (unless force_heartbeat)
        write_rows = to_insert + to_update
        if not write_rows:
            print("[IDEMPOTENCY] Zero rows changed; skipping DB write completely.")
            return

        db_payloads = [
            {
                "issue_slug": p["issue_slug"],
                "hot_score": p["hot_score"],
                "is_hot": p["is_hot"],
                "hot_reason": p["hot_reason"],
                "signals_json": p["signals_json"],
                "model_version": p["model_version"],
                "scored_at": p["scored_at"],
            }
            for p in write_rows
        ]

        chunk_size = 500
        for i in range(0, len(db_payloads), chunk_size):
            batch = db_payloads[i : i + chunk_size]
            stmt = insert(DossierHotScoreModel).values(batch)
            stmt = stmt.on_conflict_do_update(
                index_elements=[DossierHotScoreModel.issue_slug],
                set_={
                    "hot_score": stmt.excluded.hot_score,
                    "is_hot": stmt.excluded.is_hot,
                    "hot_reason": stmt.excluded.hot_reason,
                    "signals_json": stmt.excluded.signals_json,
                    "model_version": stmt.excluded.model_version,
                    "scored_at": stmt.excluded.scored_at,
                },
            )
            db.execute(stmt)

        db.commit()
        print(
            f"[COMMIT] Wrote {len(write_rows)} rows "
            f"(inserted={len(to_insert)}, updated={len(to_update)}, skipped_unchanged={len(unchanged_skipped)})."
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Foolproof idempotent scorer for dossier_hot_scores")
    parser.add_argument("--threshold", type=float, default=65.0)
    parser.add_argument("--top-k", type=int, default=250)
    parser.add_argument("--max-foreign-policy", type=int, default=12)
    parser.add_argument("--max-age-days", type=float, default=35.0)
    parser.add_argument("--period-key", type=str, default=None)
    parser.add_argument("--with-ai", action="store_true")
    parser.add_argument("--refresh-reasons", action="store_true")
    parser.add_argument("--force-heartbeat", action="store_true", help="Rewrite unchanged rows too")
    parser.add_argument("--no-archive", action="store_true", help="Skip pre-overwrite archive snapshot")
    parser.add_argument("--archive-dir", type=str, default="archives/hot_scores")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--preview-limit", type=int, default=0, help="0 = print ALL hot topics")
    parser.add_argument("--export-csv", type=str, default=None)
    parser.add_argument("--compare-csv", type=str, default=None)
    parser.add_argument("--model-version", type=str, default="v3-upsc-tuned")
    args = parser.parse_args()
    run_backfill(
        threshold=args.threshold,
        top_k=args.top_k,
        max_foreign_policy=args.max_foreign_policy,
        max_age_days=args.max_age_days,
        period_key=args.period_key,
        with_ai=args.with_ai,
        refresh_reasons=args.refresh_reasons,
        force_heartbeat=args.force_heartbeat,
        no_archive=args.no_archive,
        archive_dir=args.archive_dir,
        dry_run=args.dry_run,
        preview_limit=args.preview_limit,
        export_csv=args.export_csv,
        compare_csv=args.compare_csv,
        model_version=args.model_version,
    )