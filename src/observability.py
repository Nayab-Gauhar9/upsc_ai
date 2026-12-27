import os
import sentry_sdk

def init_sentry(service_name: str = "upsc_ai-render") -> None:
    dsn = os.getenv("SENTRY_DSN")
    if not dsn:
        return

    sentry_sdk.init(
        dsn=dsn,
        environment=os.getenv("ENV", "production"),
        release=os.getenv("RENDER_GIT_COMMIT") or os.getenv("GIT_SHA") or "dev",
        traces_sample_rate=0.1,
        send_default_pii=False,
        server_name=service_name,
    )