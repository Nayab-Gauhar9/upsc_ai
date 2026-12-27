import inspect
import os
import sentry_sdk


def init_sentry(service_name: str = "upsc_ai-render") -> None:
    dsn = os.getenv("SENTRY_DSN")
    if not dsn:
        return

    options = {
        "dsn": dsn,
        "environment": os.getenv("ENV") or os.getenv("RENDER_ENV") or "production",
        "release": (
            os.getenv("RENDER_GIT_COMMIT")
            or os.getenv("RENDER_GIT_SHA")
            or os.getenv("GIT_SHA")
            or "dev"
        ),
        "traces_sample_rate": float(os.getenv("SENTRY_TRACES_SAMPLE_RATE", "0.1")),
        "send_default_pii": False,
        "server_name": service_name,
    }

    supported = inspect.signature(sentry_sdk.init).parameters
    filtered = {k: v for k, v in options.items() if k in supported}
    sentry_sdk.init(**filtered)