import argparse
import csv
import hashlib
import json
import os
import re
import urllib.request
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import psycopg
from dotenv import load_dotenv

load_dotenv(override=True)

# Scrub malformed proxy env vars immediately so urllib never chokes on [https...
_PROXY_ENV_KEYS = (
    "HTTP_PROXY",
    "http_proxy",
    "HTTPS_PROXY",
    "https_proxy",
    "ALL_PROXY",
    "all_proxy",
    "NO_PROXY",
    "no_proxy",
)
for _k in _PROXY_ENV_KEYS:
    _v = (os.environ.get(_k) or "").strip().strip('"').strip("'")
    if _k.lower().startswith("no_proxy"):
        if not _v or "[" in _v or "]" in _v:
            os.environ.pop(_k, None)
    else:
        if not _v or "[" in _v or "]" in _v or not re.match(r"^(?:https?|socks5h?)://", _v, re.I):
            os.environ.pop(_k, None)

LOW_SIGNAL_NOISE_TOKENS = (
    "bail-refusal",
    "visit-protocols",
    "lighting",
    "infant-mortality",
    "deepathoon",
    "india-bloc-cohesion",
    "internal-organization-assembly-elections-strategy",
)

ANCHOR_TOKENS = (
    "article",
    "amendment",
    "eci-",
    "delimitation",
    "water-dispute",
    "oci-",
    "reservation",
    "anti-defection",
    "basic-structure",
    "finance-commission",
    "president-rule",
    "citizenship",
    "tenth-schedule",
    "gst-council",
)

ALLOWED_TRAPS = {
    "constitutional_amendment_procedure",
    "constitutional_vs_statutory_body",
    "federal_interstate_tribunal",
    "statutory_vs_fundamental_rights",
    "tenth_schedule_speaker_jurisdiction",
    "article_19_vs_privileges",
    "articles_15_16_exceptions",
    "articles_25_26_public_order",
    "treaty_vs_executive_mou",
    "fiscal_federalism_finance_commission",
    "preventive_detention_article_22",
    "seventh_schedule_competence",
    "article_32_226_judicial_review",
    "institutional_mandate_scope",
}

PYQ_KEYWORDS = [
    ("article-13", "Article 13 / scope of law"),
    ("article 13", "Article 13 / scope of law"),
    ("schedule", "Schedules (Fifth/Sixth/Seventh/Tenth)"),
    ("panchayat", "PRIs / local self-government"),
    ("gram swaraj", "PRIs / local self-government"),
    ("parliament", "Parliamentary procedure & committees"),
    ("tribunal", "Tribunals & adjudication"),
    ("election", "Elections & ECI"),
    ("fundamental right", "Fundamental Rights"),
    ("directive principle", "DPSP"),
    ("federal", "Federalism & Centre-State"),
    ("finance commission", "Fiscal federalism / Finance Commission"),
    ("bnss", "Criminal procedure / BNSS"),
    ("fir", "Criminal procedure / BNSS"),
    ("disability", "Rights & statutory welfare"),
    ("scheduled caste", "SC/ST safeguards"),
    ("scheduled tribe", "SC/ST safeguards"),
]

FRAMING_PATTERNS = [
    ("in how many", "How-many-statements/rows elimination"),
    ("consider the following statements", "Multi-statement doctrinal check"),
    ("correctly matched", "Body/Ministry/Function matching"),
    ("no article in the constitution", "Exact constitutional text/omission trap"),
    ("schedule", "Schedule boundary swap"),
]


def infer_month_bucket(dt: Optional[datetime] = None) -> str:
    now = dt or datetime.now(timezone.utc)
    return now.strftime("%Y-%m")


def is_low_signal_slug(slug: str) -> bool:
    if slug.endswith("-dp"):
        return True
    return any(tok in slug for tok in LOW_SIGNAL_NOISE_TOKENS)


def cluster_key(slug: str) -> str:
    if any(
        k in slug
        for k in (
            "delimitation",
            "132nd-amendment",
            "women-reservation",
            "lok-sabha-seat-cap",
            "lok-sabha-expansion",
            "vote-value-disparity",
            "gerrymandering",
        )
    ):
        return "cluster_132nd_delimitation"
    if any(k in slug for k in ("sir-voter", "eci-", "voter", "electoral-rolls")):
        return "cluster_eci_voter_rolls"
    if "anti-defection" in slug or "defections" in slug:
        return "cluster_anti_defection"
    if any(
        k in slug
        for k in (
            "foreign-policy",
            "diplomatic",
            "multilateral",
            "articles-73-253",
            "executive-diplomacy",
        )
    ):
        return "cluster_foreign_policy"
    if any(k in slug for k in ("water-dispute", "cauvery", "krishna", "mekedatu", "bhima")):
        return "cluster_interstate_water"
    if any(k in slug for k in ("chhattisgarh-assembly", "fifth-schedule-governance")):
        return "cluster_chhattisgarh_tribal"
    return slug


def infer_trap_type(slug: str) -> str:
    if any(k in slug for k in ("delimitation", "132nd-amendment", "amendment", "seat-cap", "expansion")):
        return "constitutional_amendment_procedure"
    if any(k in slug for k in ("eci-", "voter", "sir-", "electoral-rolls")):
        return "constitutional_vs_statutory_body"
    if any(k in slug for k in ("water-dispute", "cauvery", "krishna", "mekedatu", "bhima")):
        return "federal_interstate_tribunal"
    if "oci-" in slug or "citizenship" in slug or "passport-impoundment" in slug:
        return "statutory_vs_fundamental_rights"
    if "anti-defection" in slug or "defections" in slug:
        return "tenth_schedule_speaker_jurisdiction"
    if any(k in slug for k in ("privilege", "freedom-of-speech", "article-19-1a")):
        return "article_19_vs_privileges"
    if any(k in slug for k in ("reservation", "merit")):
        return "articles_15_16_exceptions"
    if "religious-freedom" in slug:
        return "articles_25_26_public_order"
    if any(k in slug for k in ("diplomatic", "foreign-policy", "articles-73-253", "executive-diplomacy")):
        return "treaty_vs_executive_mou"
    if any(
        k in slug
        for k in ("gst-council", "finance-commission", "fiscal-assistance", "budgetary-deliberations")
    ):
        return "fiscal_federalism_finance_commission"
    if any(k in slug for k in ("psa-preventive-detention", "nsa-")):
        return "preventive_detention_article_22"
    if any(k in slug for k in ("article-263", "inter-state-executive", "article-371j", "article-3")):
        return "seventh_schedule_competence"
    if any(k in slug for k in ("contempt", "article-21-expansion", "judicial-review", "bail-refusal")):
        return "article_32_226_judicial_review"
    return "institutional_mandate_scope"


def normalize_db_url(raw_url: str) -> str:
    cleaned = raw_url.strip().strip('"').strip("'")
    cleaned = re.sub(r"^postgresql\+(?:psycopg2?|asyncpg)://", "postgresql://", cleaned)
    if cleaned.startswith("postgres://"):
        cleaned = "postgresql://" + cleaned[len("postgres://") :]
    return cleaned


def resolve_input_path(path: Optional[Path]) -> Optional[Path]:
    if path is None:
        return None
    if path.exists():
        return path
    script_rel = Path(__file__).resolve().parent / path
    if script_rel.exists():
        return script_rel
    return path


def parse_hot_csv(path: Path) -> List[Dict]:
    resolved = resolve_input_path(path)
    rows: List[Dict] = []
    if not resolved or not resolved.exists():
        raise FileNotFoundError(f"Hot CSV not found: {path}")
    with resolved.open("r", encoding="utf-8", errors="replace") as f:
        for r in csv.reader(f):
            if len(r) < 3:
                continue
            slug = r[0].strip()
            try:
                score = float(r[1])
            except ValueError:
                continue
            if r[2].strip() != "t":
                continue
            joined = ",".join(r[3:])
            rank_m = re.search(r"rank['\"]?\s*:\s*(\d+)", joined)
            rows.append(
                {
                    "slug": slug,
                    "score": score,
                    "rank": int(rank_m.group(1)) if rank_m else None,
                }
            )
    return rows


def count_edges_csv(path: Optional[Path]) -> Dict[str, int]:
    resolved = resolve_input_path(path)
    counts: Dict[str, int] = {}
    if not resolved or not resolved.exists():
        return counts
    with resolved.open("r", encoding="utf-8", errors="replace") as f:
        for r in csv.reader(f):
            if len(r) >= 2:
                slug = r[1].strip()
                counts[slug] = counts.get(slug, 0) + 1
    return counts


def analyze_pyq_trends(pyq_csv: Optional[Path]) -> Dict:
    resolved = resolve_input_path(pyq_csv)
    if not resolved or not resolved.exists():
        print(f"[PYQ] Warning: file not found at {pyq_csv} (resolved: {resolved})")
        return {
            "total_questions": 0,
            "year_counts": {},
            "top_historical_themes": [],
            "recent_2025_2026_themes": [],
            "framing_styles": [],
        }

    year_counts: Counter = Counter()
    theme_counts: Counter = Counter()
    recent_themes: Counter = Counter()
    framing_counts: Counter = Counter()
    total = 0

    with resolved.open("r", encoding="utf-8", errors="replace") as f:
        for r in csv.reader(f):
            if not r:
                continue
            total += 1
            year = None
            for cell in r[:4]:
                c = cell.strip()
                if c.isdigit() and 2010 <= int(c) <= 2027:
                    year = int(c)
                    break
            if year:
                year_counts[year] += 1

            blob = " ".join(r).lower()
            matched = []
            for needle, label in PYQ_KEYWORDS:
                if needle in blob:
                    theme_counts[label] += 1
                    matched.append(label)
            if year in (2025, 2026):
                for m in matched:
                    recent_themes[m] += 1
            for needle, label in FRAMING_PATTERNS:
                if needle in blob:
                    framing_counts[label] += 1

    print(f"[PYQ] Loaded {total} questions from {resolved}")
    return {
        "total_questions": total,
        "year_counts": dict(sorted(year_counts.items())),
        "top_historical_themes": theme_counts.most_common(8),
        "recent_2025_2026_themes": recent_themes.most_common(6),
        "framing_styles": framing_counts.most_common(5),
    }


def build_picks(
    hot_rows: List[Dict],
    edge_counts: Dict[str, int],
    cohort_year: int,
    month_bucket: str,
    min_draft_hot_score: float,
    min_draft_edges: int,
    min_draft_fit_score: float,
    min_publish_hot_score: float,
    min_publish_edges: int,
    min_publish_fit_score: float,
    default_draft: bool = False,
    drop_low_signal: bool = True,
    max_picks: Optional[int] = None,
    publish_cap: Optional[int] = None,
) -> Tuple[str, List[Dict], List[Dict]]:
    snapshot_hash = hashlib.sha256(
        "|".join(f"{x['slug']}:{x['score']:.2f}" for x in sorted(hot_rows, key=lambda d: d["slug"]))
        .encode("utf-8")
    ).hexdigest()[:16]

    enriched = []
    for row in hot_rows:
        slug = row["slug"]
        low_signal = is_low_signal_slug(slug)
        if drop_low_signal and low_signal:
            continue
        edges = edge_counts.get(slug, 0)
        anchor_bonus = 5.0 if any(k in slug for k in ANCHOR_TOKENS) else 0.0
        noise_penalty = -10.0 if low_signal else 0.0
        fit_score = max(
            0.0,
            min(99.5, round(row["score"] * 0.65 + min(edges, 60) * 0.25 + anchor_bonus + noise_penalty, 2)),
        )
        enriched.append(
            {
                **row,
                "edges": edges,
                "cluster": cluster_key(slug),
                "fit_score": fit_score,
                "low_signal": low_signal,
            }
        )

    enriched.sort(key=lambda d: (d["fit_score"], d["edges"], d["score"]), reverse=True)

    best_by_cluster: Dict[str, Dict] = {}
    for item in enriched:
        best_by_cluster.setdefault(item["cluster"], item)

    qualified = [
        item
        for item in sorted(best_by_cluster.values(), key=lambda d: (d["fit_score"], d["edges"]), reverse=True)
        if item["score"] >= min_draft_hot_score
        and item["edges"] >= min_draft_edges
        and item["fit_score"] >= min_draft_fit_score
    ]
    if max_picks is not None:
        qualified = qualified[:max_picks]

    picks: List[Dict] = []
    published_count = 0
    for idx, item in enumerate(qualified, start=1):
        t_type = infer_trap_type(item["slug"])
        meets_publish_bar = (
            not default_draft
            and not item["low_signal"]
            and (publish_cap is None or published_count < publish_cap)
            and item["score"] >= min_publish_hot_score
            and item["edges"] >= min_publish_edges
            and item["fit_score"] >= min_publish_fit_score
        )
        status = "published" if meets_publish_bar else "draft"
        if status == "published":
            published_count += 1

        picks.append(
            {
                "cohort_year": cohort_year,
                "month_bucket": month_bucket,
                "slot_rank": idx,
                "issue_slug": item["slug"],
                "prelims_fit_score": item["fit_score"],
                "guess_reason": (
                    f"Anchor signal (score {item['score']:.2f}, {item['edges']} edges) "
                    f"under {t_type.replace('_', ' ')}."
                ),
                "likely_trap_type": t_type,
                "status": status,
                "snapshot_hash": snapshot_hash,
                "_source": "anchor",
                "_score": item["score"],
                "_edges": item["edges"],
            }
        )
    return snapshot_hash, picks, enriched


def _build_safe_opener(ignore_proxy: bool = True) -> urllib.request.OpenerDirector:
    if ignore_proxy:
        return urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return urllib.request.build_opener()


def _salvage_truncated_picks(text: str) -> Optional[Dict]:
    decoder = json.JSONDecoder()
    recovered: List[Dict] = []
    for m in re.finditer(r'\{\s*"issue_slug"\s*:', text):
        pos = m.start()
        try:
            obj, _ = decoder.raw_decode(text[pos:])
            if isinstance(obj, dict) and "issue_slug" in obj:
                recovered.append(obj)
        except json.JSONDecodeError:
            continue
    if recovered:
        print(f"[GUESS-LLM] Salvaged {len(recovered)} complete picks from truncated output.")
        return {"picks": recovered}
    return None


def _extract_json_object(raw_text: str) -> Dict:
    text = raw_text.strip()
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass

    marker = text.find('{"picks"')
    if marker == -1:
        marker = text.find('{ "picks"')
    start = marker if marker != -1 else text.find("{")
    end = text.rfind("}")
    if start != -1 and end != -1 and end > start:
        try:
            parsed = json.loads(text[start : end + 1])
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass

    salvaged = _salvage_truncated_picks(text)
    if salvaged is not None:
        return salvaged

    raise ValueError(f"No valid JSON object found in NIM output (first 160 chars): {text[:160]!r}")


def _call_nim_chat(
    api_key: str,
    model: str,
    system_msg: str,
    user_msg: str,
    timeout_s: int,
    max_tokens: int = 12288,
    use_json_mode: bool = True,
    ignore_proxy: bool = True,
) -> Dict:
    payload: Dict = {
        "model": model,
        "temperature": 0.15,
        "max_tokens": max_tokens,
        "messages": [
            {"role": "system", "content": system_msg},
            {"role": "user", "content": user_msg},
        ],
    }
    if use_json_mode:
        payload["response_format"] = {"type": "json_object"}

    req = urllib.request.Request(
        "https://integrate.api.nvidia.com/v1/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "PolityMentor-GuessSeeder/1.0",
        },
        method="POST",
    )
    opener = _build_safe_opener(ignore_proxy=ignore_proxy)
    with opener.open(req, timeout=timeout_s) as resp:
        body = json.loads(resp.read().decode("utf-8"))

    choices = body.get("choices") or []
    if not choices:
        raise ValueError(f"NIM returned no choices: {list(body.keys())}")

    choice = choices[0]
    finish_reason = choice.get("finish_reason")
    msg = choice.get("message") or {}
    content = msg.get("content") or msg.get("reasoning_content")
    if not content or not isinstance(content, str):
        raise ValueError(
            f"Empty/null NIM message content (finish_reason={finish_reason}, keys={list(msg.keys())})"
        )
    return _extract_json_object(content)


def llm_predict_and_merge(
    candidates: List[Dict],
    deterministic_picks: List[Dict],
    pyq_profile: Dict,
    snapshot_hash: str,
    cohort_year: int,
    month_bucket: str,
    default_draft: bool = True,
    cluster_cap: int = 3,
    backfill_high_score: float = 90.0,
    backfill_min_edges: int = 15,
    max_candidates: int = 60,
    model: str = "nvidia/nemotron-3.5-super-vl-120b-a12b",
    fallback_model: Optional[str] = None,
    timeout_s: int = 300,
    ignore_proxy: bool = True,
) -> List[Dict]:
    api_key = (os.getenv("NVIDIA_API_KEY") or os.getenv("NIM_API_KEY") or "").strip().strip('"').strip("'")
    if not api_key:
        print("[GUESS-LLM] No NVIDIA_API_KEY/NIM_API_KEY found; keeping deterministic picks.")
        return deterministic_picks

    filtered_candidates = [c for c in candidates if not c.get("low_signal")][:max_candidates]
    by_slug = {c["slug"]: c for c in filtered_candidates}
    compact = [
        {
            "slug": c["slug"],
            "cluster": c["cluster"],
            "score": c["score"],
            "edges": c["edges"],
            "fit": c["fit_score"],
        }
        for c in filtered_candidates
    ]

    system_msg = "You are a UPSC Prelims trend-forecasting and GS-II curation engine. Output compact valid JSON only."
    user_msg = (
        f"Select all genuinely high-probability UPSC CSE Prelims {cohort_year} GS-II picks for {month_bucket} "
        "from CANDIDATES ONLY (no fixed total cap; exclude pure party/election strategy). "
        "Use PYQ_TREND_PROFILE to avoid repeating 2025-2026 angles verbatim and favor statutory-vs-constitutional "
        "distinctions, Schedule/Article boundary swaps, and inter-institutional friction. "
        f"Cap any single cluster at {cluster_cap} picks. Keep guess_reason concise (<=120 chars). "
        'Return {"picks":[{"issue_slug":str,"status":"draft","likely_trap_type":str,"prelims_fit_score":float,"guess_reason":str}]}.\n'
        f"PYQ_TREND_PROFILE: {json.dumps(pyq_profile)}\n"
        f"CANDIDATES: {json.dumps(compact)}"
    )

    attempts = [
        (model, timeout_s, 12288, True, ignore_proxy),
        (fallback_model or model, timeout_s, 12288, False, True),
    ]

    raw_picks = None
    last_err: Optional[Exception] = None
    for idx, (m_name, t_out, m_tok, json_mode, no_proxy) in enumerate(attempts, start=1):
        try:
            parsed = _call_nim_chat(
                api_key=api_key,
                model=m_name,
                system_msg=system_msg,
                user_msg=user_msg,
                timeout_s=t_out,
                max_tokens=m_tok,
                use_json_mode=json_mode,
                ignore_proxy=no_proxy,
            )
            raw_picks = parsed.get("picks", [])
            if raw_picks:
                break
        except Exception as exc:
            last_err = exc
            print(f"[GUESS-LLM] Attempt {idx} ({m_name}, json_mode={json_mode}) failed: {exc}")

    seen_slugs = set()
    cluster_counts: Counter = Counter()
    merged: List[Dict] = []

    if raw_picks:
        for item in raw_picks:
            slug = (item.get("issue_slug") or "").strip()
            if slug not in by_slug or slug in seen_slugs:
                continue
            cand = by_slug[slug]
            ckey = cand["cluster"]
            if cluster_counts[ckey] >= cluster_cap:
                continue
            seen_slugs.add(slug)
            cluster_counts[ckey] += 1
            trap = (
                item.get("likely_trap_type")
                if item.get("likely_trap_type") in ALLOWED_TRAPS
                else infer_trap_type(slug)
            )
            try:
                fit = float(item.get("prelims_fit_score", cand["fit_score"]))
            except (TypeError, ValueError):
                fit = cand["fit_score"]
            fit = max(0.0, min(99.5, round(fit, 2)))
            reason = (item.get("guess_reason") or "").strip() or (
                f"PYQ-aware Prelims-2027 prediction (score {cand['score']:.2f}, {cand['edges']} edges)."
            )
            merged.append(
                {
                    "cohort_year": cohort_year,
                    "month_bucket": month_bucket,
                    "slot_rank": 0,
                    "issue_slug": slug,
                    "prelims_fit_score": fit,
                    "guess_reason": reason,
                    "likely_trap_type": trap,
                    "status": "draft" if default_draft else (
                        item.get("status") if item.get("status") in ("published", "draft") else "draft"
                    ),
                    "snapshot_hash": snapshot_hash,
                    "_source": "llm",
                    "_score": cand["score"],
                    "_edges": cand["edges"],
                }
            )
    else:
        print(f"[GUESS-LLM] Fallback to deterministic picks ({last_err})")
        return deterministic_picks

    # Backfill missed high-signal active anchors so recall stays strong
    backfilled = 0
    for cand in candidates:
        slug = cand["slug"]
        if cand.get("low_signal") or slug in seen_slugs:
            continue
        if not (cand["score"] >= backfill_high_score or cand["edges"] >= backfill_min_edges):
            continue
        ckey = cand["cluster"]
        if cluster_counts[ckey] >= cluster_cap:
            continue
        seen_slugs.add(slug)
        cluster_counts[ckey] += 1
        backfilled += 1
        t_type = infer_trap_type(slug)
        merged.append(
            {
                "cohort_year": cohort_year,
                "month_bucket": month_bucket,
                "slot_rank": 0,
                "issue_slug": slug,
                "prelims_fit_score": cand["fit_score"],
                "guess_reason": (
                    f"High-signal anchor backfill (score {cand['score']:.2f}, {cand['edges']} edges) "
                    f"for review under {t_type.replace('_', ' ')}."
                ),
                "likely_trap_type": t_type,
                "status": "draft",
                "snapshot_hash": snapshot_hash,
                "_source": "anchor",
                "_score": cand["score"],
                "_edges": cand["edges"],
            }
        )

    print(f"[GUESS-MERGE] llm_kept={len(merged) - backfilled} backfilled_anchors={backfilled}")
    merged.sort(key=lambda d: (d["status"] != "published", -d["prelims_fit_score"], d["issue_slug"]))
    for idx, row in enumerate(merged, start=1):
        row["slot_rank"] = idx
    return merged


UPSERT_SQL = """
INSERT INTO public.prelims_guess_picks (
    cohort_year, month_bucket, slot_rank, issue_slug,
    prelims_fit_score, guess_reason, likely_trap_type,
    status, snapshot_hash
)
SELECT
    %(cohort_year)s::integer,
    %(month_bucket)s::varchar,
    %(slot_rank)s::integer,
    %(issue_slug)s::varchar,
    %(prelims_fit_score)s::double precision,
    %(guess_reason)s::text,
    %(likely_trap_type)s::varchar,
    %(status)s::varchar,
    %(snapshot_hash)s::varchar
WHERE EXISTS (
    SELECT 1 FROM public.issue_dossiers d WHERE d.issue_slug = %(issue_slug)s::varchar
)
ON CONFLICT (cohort_year, month_bucket, issue_slug) DO UPDATE
SET
    prelims_fit_score = EXCLUDED.prelims_fit_score,
    guess_reason      = EXCLUDED.guess_reason,
    likely_trap_type  = EXCLUDED.likely_trap_type,
    snapshot_hash     = EXCLUDED.snapshot_hash
WHERE public.prelims_guess_picks.locked_at IS NULL;
"""

RERANK_UNLOCKED_SQL = """
WITH locked_ranks AS (
    SELECT slot_rank
    FROM public.prelims_guess_picks
    WHERE cohort_year = %(cohort_year)s::integer
      AND month_bucket = %(month_bucket)s::varchar
      AND locked_at IS NOT NULL
),
available_ranks AS (
    SELECT gs AS free_rank,
           ROW_NUMBER() OVER (ORDER BY gs) AS rn
    FROM generate_series(1, 500) gs
    WHERE gs NOT IN (SELECT slot_rank FROM locked_ranks)
),
unlocked_rows AS (
    SELECT id,
           ROW_NUMBER() OVER (ORDER BY prelims_fit_score DESC, id ASC) AS rn
    FROM public.prelims_guess_picks
    WHERE cohort_year = %(cohort_year)s::integer
      AND month_bucket = %(month_bucket)s::varchar
      AND locked_at IS NULL
)
UPDATE public.prelims_guess_picks p
SET slot_rank = a.free_rank
FROM unlocked_rows u
JOIN available_ranks a ON a.rn = u.rn
WHERE p.id = u.id;
"""


def main() -> None:
    parser = argparse.ArgumentParser(description="High-recall PYQ-aware Prelims 2027 Guess shortlister")
    parser.add_argument("--hot-csv", type=Path, required=True)
    parser.add_argument("--edges-csv", type=Path, default=None)
    parser.add_argument("--pyq-csv", type=Path, default=Path("i3.csv"))
    parser.add_argument("--cohort-year", type=int, default=2027)
    parser.add_argument("--month-bucket", type=str, default=None)
    parser.add_argument("--min-draft-hot-score", type=float, default=85.0)
    parser.add_argument("--min-draft-edges", type=int, default=5)
    parser.add_argument("--min-draft-fit-score", type=float, default=58.0)
    parser.add_argument("--min-publish-hot-score", type=float, default=92.0)
    parser.add_argument("--min-publish-edges", type=int, default=10)
    parser.add_argument("--min-publish-fit-score", type=float, default=66.0)
    parser.add_argument("--default-draft", action="store_true")
    parser.add_argument("--cluster-cap", type=int, default=3)
    parser.add_argument("--backfill-high-score", type=float, default=90.0)
    parser.add_argument("--backfill-min-edges", type=int, default=15)
    parser.add_argument("--drop-low-signal", action="store_true", default=True)
    parser.add_argument("--max-picks", type=int, default=None)
    parser.add_argument("--publish-cap", type=int, default=None)
    parser.add_argument("--use-llm", action="store_true")
    parser.add_argument("--llm-model", type=str, default="nvidia/nemotron-3.5-super-vl-120b-a12b")
    parser.add_argument("--llm-fallback-model", type=str, default=None)
    parser.add_argument("--llm-max-candidates", type=int, default=60)
    parser.add_argument("--llm-timeout", type=int, default=300)
    parser.add_argument("--ignore-proxy", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    month_bucket = (args.month_bucket or infer_month_bucket())[:7]
    hot_rows = parse_hot_csv(args.hot_csv)
    edge_counts = count_edges_csv(args.edges_csv)
    pyq_profile = analyze_pyq_trends(args.pyq_csv)

    snapshot_hash, picks, enriched = build_picks(
        hot_rows=hot_rows,
        edge_counts=edge_counts,
        cohort_year=args.cohort_year,
        month_bucket=month_bucket,
        min_draft_hot_score=args.min_draft_hot_score,
        min_draft_edges=args.min_draft_edges,
        min_draft_fit_score=args.min_draft_fit_score,
        min_publish_hot_score=args.min_publish_hot_score,
        min_publish_edges=args.min_publish_edges,
        min_publish_fit_score=args.min_publish_fit_score,
        default_draft=args.default_draft,
        drop_low_signal=args.drop_low_signal,
        max_picks=args.max_picks,
        publish_cap=args.publish_cap,
    )

    if args.use_llm:
        picks = llm_predict_and_merge(
            candidates=enriched,
            deterministic_picks=picks,
            pyq_profile=pyq_profile,
            snapshot_hash=snapshot_hash,
            cohort_year=args.cohort_year,
            month_bucket=month_bucket,
            default_draft=args.default_draft,
            cluster_cap=args.cluster_cap,
            backfill_high_score=args.backfill_high_score,
            backfill_min_edges=args.backfill_min_edges,
            max_candidates=args.llm_max_candidates,
            model=args.llm_model,
            fallback_model=args.llm_fallback_model,
            timeout_s=args.llm_timeout,
            ignore_proxy=True,
        )

    pub_n = sum(1 for p in picks if p["status"] == "published")
    draft_n = len(picks) - pub_n
    print(
        f"[GUESS-SEED] cohort={args.cohort_year} bucket={month_bucket} hash={snapshot_hash} "
        f"qualified={len(picks)} (published={pub_n}, draft={draft_n}) "
        f"pyq_n={pyq_profile.get('total_questions', 0)} use_llm={args.use_llm} dry_run={args.dry_run}"
    )
    if args.dry_run:
        for p in picks:
            print(
                f"  #{p['slot_rank']:02d} [{p.get('_source', 'det'):6s}] [{p['status']:9s}] "
                f"fit={p['prelims_fit_score']:5.2f} sc={p.get('_score', 0):5.2f} ed={p.get('_edges', 0):3d} "
                f"{p['issue_slug']} ({p['likely_trap_type']})"
            )
        return

    raw_db_url = os.getenv("DATABASE_URL") or os.getenv("NEON_DATABASE_URL")
    if not raw_db_url:
        raise RuntimeError("Missing DATABASE_URL or NEON_DATABASE_URL in environment.")

    db_url = normalize_db_url(raw_db_url)
    db_rows = [
        {k: v for k, v in p.items() if not k.startswith("_")}
        for p in picks
    ]

    with psycopg.connect(db_url) as conn:
        with conn.cursor() as cur:
            cur.executemany(UPSERT_SQL, db_rows)
            cur.execute(
                RERANK_UNLOCKED_SQL,
                {"cohort_year": args.cohort_year, "month_bucket": month_bucket},
            )
        conn.commit()
    print(f"[GUESS-SEED] Upserted and re-ranked unlocked rows for {args.cohort_year}/{month_bucket}.")


if __name__ == "__main__":
    main()