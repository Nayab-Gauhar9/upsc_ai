import time
from fastapi import Request, Response
from prometheus_client import (
    CONTENT_TYPE_LATEST,
    Counter,
    Histogram,
    generate_latest,
)
from starlette.middleware.base import BaseHTTPMiddleware

HTTP_REQUESTS_TOTAL = Counter(
    "upsc_http_requests_total",
    "Total HTTP requests handled by upsc_ai",
    ["method", "route", "status"],
)

HTTP_REQUEST_DURATION_SECONDS = Histogram(
    "upsc_http_request_duration_seconds",
    "HTTP request latency in seconds",
    ["method", "route"],
    buckets=(0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0),
)

CACHE_EVENTS_TOTAL = Counter(
    "upsc_cache_events_total",
    "Cache hits and misses across Redis/Upstash and object storage",
    ["tier", "result"],  # tier: redis|upstash|r2|minio, result: hit|miss
)

PYQ_QUERIES_TOTAL = Counter(
    "upsc_pyq_queries_total",
    "PYQ and RAG lookup queries",
    ["status"],  # ok|empty|error
)


class PrometheusMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next) -> Response:
        path = request.url.path
        if path in {"/health", "/metrics"}:
            return await call_next(request)

        start = time.perf_counter()
        response = await call_next(request)
        elapsed = time.perf_counter() - start

        route_obj = request.scope.get("route")
        route_label = getattr(route_obj, "path", path)
        status_label = str(response.status_code)

        HTTP_REQUESTS_TOTAL.labels(
            method=request.method,
            route=route_label,
            status=status_label,
        ).inc()
        HTTP_REQUEST_DURATION_SECONDS.labels(
            method=request.method,
            route=route_label,
        ).observe(elapsed)

        return response


def metrics_response() -> Response:
    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)