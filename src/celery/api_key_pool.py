import os
import redis

# Connects to Redis on configured host/port (defaults to localhost:6380, db=1)
REDIS_HOST = os.getenv("REDIS_HOST", "localhost")
REDIS_PORT = int(os.getenv("REDIS_PORT", 6380))

redis_client = redis.Redis(host=REDIS_HOST, port=REDIS_PORT, db=1, decode_responses=True)

KEY_POOL_LIST = "pool:openrouter:keys"
COOLDOWN_PREFIX = "cooldown:openrouter:"


def _load_env_keys() -> list[str]:
    raw_multi = os.getenv("OPENROUTER_API_KEYS", "")
    raw_single = os.getenv("OPENROUTER_API_KEY", "")
    candidates = []
    for chunk in (raw_multi + "," + raw_single).replace("\n", ",").split(","):
        k = chunk.strip()
        if k and k not in candidates:
            candidates.append(k)
    return candidates


def init_api_key_pool(keys: list[str], reset: bool = False):
    """Initialize Redis round-robin key pool if empty (or when reset=True)."""
    clean_keys = [k.strip() for k in keys if k and k.strip()]
    if not clean_keys:
        return
    if reset or not redis_client.exists(KEY_POOL_LIST):
        if reset:
            redis_client.delete(KEY_POOL_LIST)
        for k in clean_keys:
            redis_client.lpush(KEY_POOL_LIST, k)
        print(f"[OPENROUTER POOL] Initialized round-robin pool with {len(clean_keys)} key(s).")


def get_available_key() -> str | None:
    """
    Round-robin pop and push to cycle OpenRouter API keys.
    Skips keys currently marked in cooldown.
    """
    total_keys = redis_client.llen(KEY_POOL_LIST)
    if total_keys == 0:
        env_keys = _load_env_keys()
        if env_keys:
            init_api_key_pool(env_keys)
            total_keys = redis_client.llen(KEY_POOL_LIST)
        if total_keys == 0:
            return None

    for _ in range(total_keys):
        key = redis_client.rpoplpush(KEY_POOL_LIST, KEY_POOL_LIST)
        if not key:
            continue
        print(f"[ROUND-ROBIN] Dispatched OpenRouter Key: ...{key[-6:]}")
        cooldown_key = f"{COOLDOWN_PREFIX}{key[-8:]}"
        if not redis_client.exists(cooldown_key):
            return key

    return None


def mark_key_rate_limited(key: str, cooldown_seconds: int = 60):
    """Mark an OpenRouter key as rate-limited for cooldown_seconds."""
    if not key:
        return
    key_tag = key[-8:]
    redis_client.set(f"{COOLDOWN_PREFIX}{key_tag}", "rate_limited", ex=cooldown_seconds)
    print(f"[OPENROUTER POOL] Key ending '...{key_tag}' marked in cooldown for {cooldown_seconds}s.")


OPENROUTER_KEYS = _load_env_keys()
if OPENROUTER_KEYS:
    init_api_key_pool(OPENROUTER_KEYS)