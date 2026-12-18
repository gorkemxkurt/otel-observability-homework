"""Orders API: a small FastAPI + PostgreSQL service instrumented with OpenTelemetry."""
import logging
import os
import random
import time
from decimal import Decimal

from telemetry import setup_telemetry

setup_telemetry()  # providers must be set up before the instrumentations

from fastapi import FastAPI, HTTPException, Request  # noqa: E402
from fastapi.responses import JSONResponse  # noqa: E402
from opentelemetry import metrics, trace  # noqa: E402
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor  # noqa: E402
from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor  # noqa: E402
from opentelemetry.trace import Status, StatusCode  # noqa: E402
from pydantic import BaseModel, Field  # noqa: E402
from sqlalchemy import create_engine, text  # noqa: E402

log = logging.getLogger("orders-api")
tracer = trace.get_tracer("orders-api")
meter = metrics.get_meter("orders-api")

# ---------------------------------------------------------------- Metrics
# In Prometheus: app_http_requests_total
REQUESTS = meter.create_counter(
    "app_http_requests", unit="{request}", description="Number of HTTP requests (method, route, status)"
)
# In Prometheus: app_http_request_duration_seconds_{bucket,sum,count}
LATENCY = meter.create_histogram(
    "app_http_request_duration",
    unit="s",
    description="HTTP request latency (bucket boundaries are set by the View in telemetry.py)",
)
# In Prometheus: app_http_inflight_requests
INFLIGHT = meter.create_up_down_counter(
    "app_http_inflight_requests", unit="{request}", description="Number of requests being processed right now"
)
# Business metrics -> app_orders_created_total, app_order_revenue_total, app_order_failures_total
ORDERS = meter.create_counter("app_orders_created", unit="{order}", description="Number of orders created")
REVENUE = meter.create_counter("app_order_revenue", description="Order revenue (TRY)")
ORDER_FAILURES = meter.create_counter(
    "app_order_failures", unit="{order}", description="Failed order attempts (reason)"
)

# ---------------------------------------------------------------- Database
DATABASE_URL = os.getenv("DATABASE_URL", "postgresql+psycopg://app:app@postgres:5432/orders")
engine = create_engine(DATABASE_URL, pool_size=5, max_overflow=5, pool_pre_ping=True)
SQLAlchemyInstrumentor().instrument(engine=engine)  # every SQL query becomes a span

PRODUCTS = [
    ("Keyboard", Decimal("1250.00")),
    ("Mouse", Decimal("450.00")),
    ("Monitor", Decimal("7800.00")),
    ("Headphones", Decimal("1900.00")),
    ("Webcam", Decimal("1100.00")),
]


def init_db(retries: int = 30) -> None:
    for attempt in range(1, retries + 1):
        try:
            with engine.begin() as conn:
                conn.execute(text("""
                    CREATE TABLE IF NOT EXISTS products (
                        id SERIAL PRIMARY KEY,
                        name TEXT UNIQUE NOT NULL,
                        price NUMERIC(10,2) NOT NULL,
                        stock INT NOT NULL DEFAULT 1000)"""))
                conn.execute(text("""
                    CREATE TABLE IF NOT EXISTS orders (
                        id SERIAL PRIMARY KEY,
                        product_id INT NOT NULL REFERENCES products(id),
                        quantity INT NOT NULL,
                        total NUMERIC(12,2) NOT NULL,
                        created_at TIMESTAMPTZ NOT NULL DEFAULT now())"""))
                for name, price in PRODUCTS:
                    conn.execute(
                        text("INSERT INTO products (name, price) VALUES (:n, :p) ON CONFLICT (name) DO NOTHING"),
                        {"n": name, "p": price},
                    )
            log.info("Database ready")
            return
        except Exception as exc:  # noqa: BLE001
            log.warning("Waiting for DB (%s/%s): %s", attempt, retries, exc)
            time.sleep(2)
    raise RuntimeError("Could not connect to the database")


# ---------------------------------------------------------------- Application
app = FastAPI(title="Orders API", version="1.0.0")


@app.on_event("startup")
def on_startup() -> None:
    init_db()


@app.middleware("http")
async def telemetry_middleware(request: Request, call_next):
    """RED metrics (Rate, Errors, Duration) and one access log line for every request."""
    start = time.perf_counter()
    INFLIGHT.add(1)
    status = 500
    try:
        response = await call_next(request)
        status = response.status_code
        return response
    except Exception as exc:  # unexpected error -> 500
        span = trace.get_current_span()
        span.record_exception(exc)
        span.set_status(Status(StatusCode.ERROR, str(exc)))
        log.exception("Unexpected error: %s", exc)
        return JSONResponse({"detail": "internal error"}, status_code=500)
    finally:
        elapsed = time.perf_counter() - start
        route = request.scope.get("route")
        route_path = getattr(route, "path", "unmatched")
        attrs = {"method": request.method, "route": route_path, "status": str(status)}
        REQUESTS.add(1, attrs)
        LATENCY.record(elapsed, attrs)
        INFLIGHT.add(-1)
        if route_path not in ("/health",):
            level = logging.ERROR if status >= 500 else logging.WARNING if status >= 400 else logging.INFO
            log.log(level, "%s %s -> %s (%.1f ms)", request.method, request.url.path, status, elapsed * 1000)


class OrderIn(BaseModel):
    product_id: int = Field(ge=1)
    quantity: int = Field(ge=1, le=10)


@app.get("/health")
def health():
    with engine.connect() as conn:
        conn.execute(text("SELECT 1"))
    return {"status": "ok"}


@app.get("/products")
def list_products():
    with engine.connect() as conn:
        rows = conn.execute(text("SELECT id, name, price, stock FROM products ORDER BY id")).mappings().all()
    return [dict(r) for r in rows]


def charge_payment(amount: Decimal) -> None:
    """Fake payment service call: its own span, random delay and ~8% failures."""
    with tracer.start_as_current_span("payment.charge") as span:
        span.set_attribute("payment.amount", float(amount))
        time.sleep(random.uniform(0.02, 0.25))
        if random.random() < 0.08:
            span.set_status(Status(StatusCode.ERROR, "card declined"))
            raise RuntimeError("payment declined by provider")


@app.post("/orders", status_code=201)
def create_order(order: OrderIn):
    with engine.begin() as conn:
        product = conn.execute(
            text("SELECT id, name, price, stock FROM products WHERE id = :id FOR UPDATE"),
            {"id": order.product_id},
        ).mappings().first()
        if product is None:
            ORDER_FAILURES.add(1, {"reason": "product_not_found"})
            raise HTTPException(status_code=404, detail="product not found")
        if product["stock"] < order.quantity:
            ORDER_FAILURES.add(1, {"reason": "out_of_stock"})
            raise HTTPException(status_code=409, detail="out of stock")

        total = product["price"] * order.quantity
        span = trace.get_current_span()
        span.set_attribute("order.product", product["name"])
        span.set_attribute("order.total", float(total))

        try:
            charge_payment(total)
        except RuntimeError as exc:
            ORDER_FAILURES.add(1, {"reason": "payment_declined"})
            log.error("Payment declined: product=%s total=%s", product["name"], total)
            raise HTTPException(status_code=502, detail=str(exc)) from exc

        conn.execute(
            text("UPDATE products SET stock = stock - :q WHERE id = :id"),
            {"q": order.quantity, "id": order.product_id},
        )
        order_id = conn.execute(
            text("INSERT INTO orders (product_id, quantity, total) VALUES (:p, :q, :t) RETURNING id"),
            {"p": order.product_id, "q": order.quantity, "t": total},
        ).scalar_one()

    ORDERS.add(1, {"product": product["name"]})
    REVENUE.add(float(total), {"product": product["name"]})
    log.info("Order created: id=%s product=%s qty=%s total=%s", order_id, product["name"], order.quantity, total)
    return {"id": order_id, "product": product["name"], "quantity": order.quantity, "total": float(total)}


@app.get("/orders")
def list_orders(limit: int = 20):
    with engine.connect() as conn:
        rows = conn.execute(
            text("""SELECT o.id, p.name AS product, o.quantity, o.total, o.created_at
                    FROM orders o JOIN products p ON p.id = o.product_id
                    ORDER BY o.id DESC LIMIT :l"""),
            {"l": min(limit, 100)},
        ).mappings().all()
    return [dict(r) for r in rows]


@app.get("/orders/{order_id}")
def get_order(order_id: int):
    with engine.connect() as conn:
        row = conn.execute(
            text("""SELECT o.id, p.name AS product, o.quantity, o.total, o.created_at
                    FROM orders o JOIN products p ON p.id = o.product_id WHERE o.id = :id"""),
            {"id": order_id},
        ).mappings().first()
    if row is None:
        raise HTTPException(status_code=404, detail="order not found")
    return dict(row)


@app.get("/slow")
def slow():
    """A slow report query: pg_sleep delays it on the DB side -> a long DB span in the trace."""
    delay = round(random.uniform(0.3, 1.5), 2)
    with engine.connect() as conn:
        conn.execute(text("SELECT pg_sleep(:d)"), {"d": delay})
        count = conn.execute(text("SELECT count(*) FROM orders")).scalar_one()
    log.warning("Slow report query took %.2f s", delay)
    return {"orders": count, "db_seconds": delay}


@app.get("/error")
def error():
    """Intentional error: returns 500; the exception is recorded on the span and in the log."""
    raise ValueError("intentional demo error")


# Hide the internal ASGI "http send/receive" spans so traces are easier to read
FastAPIInstrumentor.instrument_app(app, excluded_urls="health", exclude_spans=["receive", "send"])
