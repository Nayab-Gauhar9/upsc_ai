from typing import Any, Callable, Optional
from src.celery.api_key_pool import get_available_key, mark_key_rate_limited

DEFAULT_FREE_MODELS = [
    "nvidia/nemotron-3.5-lightning:free",
    "google/gemma-4-26b-a4b-it:free",
    "openrouter/free",
]


def _is_retryable_rate_or_capacity_error(exc: Exception) -> bool:
    err_msg = str(exc).lower()
    markers = (
        "429",
        "rate limit",
        "rate_limit",
        "resource_exhausted",
        "quota",
        "too many requests",
        "temporarily unavailable",
        "overloaded",
        "502",
        "503",
        "504",
    )
    return any(m in err_msg for m in markers)


def execute_with_key_failover(
    func: Callable[..., Any],
    *args,
    models: Optional[list[str]] = None,
    max_attempts: int = 6,
    cooldown_seconds: int = 60,
    **kwargs,
):
    """
    Round-robin key + free-model failover runner for OpenRouter.
    Cycles keys via `get_available_key()` and falls back across `:free` models
    when a key/model encounters rate limits or temporary capacity errors.
    """
    model_candidates = list(models) if models else list(DEFAULT_FREE_MODELS)
    last_exc: Optional[Exception] = None

    for attempt in range(max_attempts):
        api_key = get_available_key()
        if not api_key:
            raise RuntimeError("ALL_KEYS_EXHAUSTED")

        model_name = model_candidates[attempt % len(model_candidates)]

        try:
            return func(*args, api_key=api_key, model_name=model_name, **kwargs)
        except TypeError:
            # Fallback if a custom callable does not accept `model_name`
            try:
                return func(*args, api_key=api_key, **kwargs)
            except Exception as exc:
                last_exc = exc
                if _is_retryable_rate_or_capacity_error(exc):
                    print(
                        f"[KEY ROTATOR] Rate/capacity hit on key ...{api_key[-6:]}. "
                        f"Quarantining for {cooldown_seconds}s..."
                    )
                    mark_key_rate_limited(api_key, cooldown_seconds=cooldown_seconds)
                    continue
                raise exc
        except Exception as exc:
            last_exc = exc
            if _is_retryable_rate_or_capacity_error(exc):
                print(
                    f"[KEY ROTATOR] Rate/capacity hit on key ...{api_key[-6:]} "
                    f"(model={model_name}). Quarantining for {cooldown_seconds}s..."
                )
                mark_key_rate_limited(api_key, cooldown_seconds=cooldown_seconds)
                continue
            raise exc

    if last_exc is not None:
        raise last_exc
    raise RuntimeError("MAX_ROTATION_ATTEMPTS_EXCEEDED")