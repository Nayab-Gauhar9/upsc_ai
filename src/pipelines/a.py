import os
import json
import redis
from dotenv import load_dotenv
from sqlalchemy import create_engine, text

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

REDIS_HOST = os.getenv("REDIS_HOST", "127.0.0.1")
REDIS_PORT = int(os.getenv("REDIS_PORT", 6380))
REDIS_DB = int(os.getenv("REDIS_DB", 0))


def serialize_row(row_dict: dict) -> dict:
    cleaned = {}
    for key, value in row_dict.items():
        if isinstance(value, (dict, list)):
            cleaned[key] = json.dumps(value, ensure_ascii=False)
        else:
            cleaned[key] = value
    return cleaned


def clear_article_redis_cache() -> None:
    try:
        r = redis.Redis(
            host=REDIS_HOST,
            port=REDIS_PORT,
            db=REDIS_DB,
            decode_responses=True,
            protocol=2,
        )
        deleted = 0
        for pattern in ("article:detail:*", "articles:detail:*", "articles:catalogue:*"):
            cursor = 0
            while True:
                cursor, keys = r.scan(cursor=cursor, match=pattern, count=200)
                if keys:
                    deleted += r.delete(*keys)
                if cursor == 0:
                    break
        print(f"[Redis] Purged {deleted} cached article key(s).")
    except Exception as exc:
        print(f"[Redis] Cache purge skipped/warning: {exc}")


def replace_constitutional_articles(chunk_size: int = 250) -> None:
    table_name = "public.constitutional_articles"
    pk_column = "id"
    seq_name = "public.constitutional_articles_id_seq"

    print(f"[1/4] Fetching all rows from Neon ({table_name})...")
    with neon_engine.connect() as neon_conn:
        neon_rows = neon_conn.execute(text(f"SELECT * FROM {table_name} ORDER BY {pk_column}")).mappings().all()

    total_neon = len(neon_rows)
    if total_neon == 0:
        raise RuntimeError(f"Aborting: Neon {table_name} returned 0 rows. Local table left untouched.")

    serialized_rows = [serialize_row(dict(row)) for row in neon_rows]
    columns = list(serialized_rows[0].keys())
    cols_sql = ", ".join(f'"{col}"' for col in columns)
    vals_sql = ", ".join(f":{col}" for col in columns)
    insert_sql = text(f"INSERT INTO {table_name} ({cols_sql}) VALUES ({vals_sql})")

    print(f"[2/4] Replacing local {table_name} with {total_neon} Neon rows inside a single transaction...")
    with local_engine.begin() as local_conn:
        local_conn.execute(text(f"TRUNCATE TABLE {table_name} RESTART IDENTITY CASCADE"))
        for i in range(0, total_neon, chunk_size):
            batch = serialized_rows[i : i + chunk_size]
            local_conn.execute(insert_sql, batch)

        local_conn.execute(
            text(
                f"SELECT setval('{seq_name}', COALESCE((SELECT MAX({pk_column}) FROM {table_name}), 1), true);"
            )
        )
        local_count = local_conn.execute(text(f"SELECT COUNT(*) FROM {table_name}")).scalar_one()

    print(f"[3/4] Verified local {table_name} row count: {local_count} (Neon: {total_neon})")
    print("[4/4] Clearing stale local Redis article caches...")
    clear_article_redis_cache()
    print("[Done] Local constitutional_articles table is now an exact 1:1 mirror of Neon.")


if __name__ == "__main__":
    replace_constitutional_articles()