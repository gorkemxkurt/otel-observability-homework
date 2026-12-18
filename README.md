# End-to-End Observability with OpenTelemetry — FastAPI + PostgreSQL

A small **order service (Orders API)** instrumented with OpenTelemetry. All three signals (metrics, logs, traces)
are sent through the **OpenTelemetry Collector** and shown in **Prometheus + Grafana**, **Grafana Loki** and **Jaeger**.
The whole stack starts with one `docker compose up`, and a traffic generator starts automatically.

| Requirement | How it is done |
|---|---|
| Application | FastAPI + PostgreSQL service written from scratch (`app/`) |
| Metrics → Prometheus → Grafana | 6 custom metrics + an auto-loaded (provisioned) dashboard |
| Logs → Loki (+5 bonus) | OTLP logs with `trace_id`/`span_id` on every record; log ↔ trace links in Grafana |
| Traces → Jaeger | HTTP, SQL (SQLAlchemy) and custom business spans (`payment.charge`) |
| Collector | All signals enter through one OTLP endpoint on the Collector and are routed to the backends |
| Single command | `docker compose up -d` (the `loadgen` service generates traffic) |

![Grafana dashboard](docs/screenshots/grafana-dashboard.png)

---

## 1. Architecture

```mermaid
flowchart LR
    LG[loadgen<br/>scripts/load.py] -->|HTTP| APP
    subgraph APP[orders-api · FastAPI]
      SDK[OpenTelemetry SDK<br/>traces · metrics · logs]
    end
    APP -->|SQL| PG[(PostgreSQL)]
    SDK -->|OTLP gRPC :4317| COL[OpenTelemetry Collector]
    COL -->|traces · OTLP| J[Jaeger]
    COL -->|metrics · /metrics :8889| P[Prometheus]
    COL -->|logs · OTLP HTTP /otlp| L[Loki]
    P --> G[Grafana]
    L --> G
    J --> G
```

**Data flow:**

1. The application produces all three signals with the OpenTelemetry SDK and **only knows about the Collector**
   (`OTEL_EXPORTER_OTLP_ENDPOINT`). If a backend changes, the application code does not change.
2. The Collector (`otel-collector/config.yaml`) runs three separate pipelines:
   - **traces** → `otlp/jaeger` exporter → Jaeger (OTLP)
   - **metrics** → `prometheus` exporter → `:8889/metrics`; Prometheus scrapes it every 10 s
   - **logs** → `otlphttp/loki` exporter → Loki's native OTLP endpoint (`/otlp`)
   Every pipeline uses the `memory_limiter` and `batch` processors.
3. Grafana's three data sources and the dashboard are loaded automatically by **provisioning** (`grafana/provisioning`).
   The data sources are linked to each other:
   - **Loki → Jaeger:** the `trace_id` field of a log line becomes a link to Jaeger (a *derived field*).
   - **Jaeger → Loki:** in the trace view, every span has a *“Logs for this span”* button that opens the logs of that trace.

### Components and ports

| Service | Image | Host address | Role |
|---|---|---|---|
| app | `otel-homework/orders-api` (built locally) | http://localhost:8010/docs | FastAPI application |
| postgres | `postgres:16-alpine` | (not exposed) | Database |
| loadgen | `python:3.12-alpine` | – | Continuous traffic (~6 requests/s) |
| otel-collector | `otel/opentelemetry-collector-contrib:0.115.1` | :4317 / :4318 | Telemetry routing |
| prometheus | `prom/prometheus:v3.0.1` | http://localhost:9090 | Metrics store |
| loki | `grafana/loki:3.3.2` | http://localhost:3100 | Log store |
| jaeger | `jaegertracing/all-in-one:1.64.0` | http://localhost:16686 | Trace store + UI |
| grafana | `grafana/grafana:11.4.0` | http://localhost:3001 | Dashboards (no login, anonymous Admin) |

> Ports can be changed with `.env` (see `.env.example`). Ports 8080/3000/8000 were already used by other things on the
> development machine, so the defaults are 8010 and 3001. Every container has a `mem_limit`; the whole stack used
> about 600 MB of RAM when measured.

---

## 2. The application and its telemetry

### Endpoints

| Endpoint | Behaviour | What it shows for observability |
|---|---|---|
| `GET /products` | List products | Fast, successful request |
| `POST /orders` | Order: stock check → payment (`payment.charge`) → UPDATE + INSERT | Multi-span trace, business metrics; ~8% payment failures (502), unknown product (404) |
| `GET /orders`, `GET /orders/{id}` | List orders / one order | JOIN query, 404s |
| `GET /slow` | Slow query with `pg_sleep` (0.3–1.5 s) | Long DB span, tail latency (p99) in the histogram |
| `GET /error` | Intentional exception | 500, exception event on the span, stack trace in the log |
| `GET /health` | DB ping | Health check (not traced) |

### Metrics (OpenTelemetry Metrics API → Collector → Prometheus)

| Prometheus metric | Type | Labels | Meaning |
|---|---|---|---|
| `app_http_requests_total` | Counter | `method`, `route`, `status` | Request count → **request rate** and **error rate** |
| `app_http_request_duration_seconds` | Histogram | `method`, `route`, `status` | **Latency** → p50/p95/p99 |
| `app_http_inflight_requests` | UpDownCounter (gauge) | – | Requests being processed right now |
| `app_orders_created_total` | Counter | `product` | **Business metric:** successful orders |
| `app_order_revenue_total` | Counter | `product` | **Business metric:** revenue (TRY) |
| `app_order_failures_total` | Counter | `reason` | Failed orders (`payment_declined`, `product_not_found`, `out_of_stock`) |

The standard metrics of the FastAPI auto-instrumentation (`http_server_duration_milliseconds` etc.) are also in Prometheus.

Example queries used in the dashboard:

```promql
sum(rate(app_http_requests_total[1m]))                                                  # requests/s
100 * sum(rate(app_http_requests_total{status=~"5.."}[1m])) / sum(rate(app_http_requests_total[1m]))  # error %
histogram_quantile(0.95, sum by (le) (rate(app_http_request_duration_seconds_bucket[1m])))  # p95
sum by (product) (rate(app_orders_created_total[1m])) * 60                              # orders/min
```

### Logs (Python `logging` → OTel `LoggingHandler` → Collector → Loki)

- Every log record is sent as an OTLP LogRecord; the SDK adds the `trace_id` and `span_id` of the active span automatically.
- With Loki 3's native OTLP ingestion, `service_name` and `deployment_environment` become **labels**, and `trace_id`,
  `span_id`, `severity_text`, `exception_*` etc. become **structured metadata**. Example queries:

```logql
{service_name="orders-api"}
{service_name="orders-api"} | severity_text="ERROR"
{service_name="orders-api"} | trace_id="<trace id>"
sum by (severity_text) (count_over_time({service_name="orders-api"}[1m]))
```

- The console output (`docker compose logs app`) also has `trace_id=` on every line.

### Traces (Collector → Jaeger)

- `opentelemetry-instrumentation-fastapi`: one server span per HTTP request (`POST /orders`).
- `opentelemetry-instrumentation-sqlalchemy`: one client span per SQL query (`db.statement`, `db.system=postgresql`).
- Manual span: `payment.charge` (a simulated payment service; on failure the span status becomes `ERROR`).
- Custom sampler (`DropOrphanClientSpans`): drops DB spans that do not belong to a request (for example health-check
  queries), so Jaeger is not filled with noise.

---

## 3. How to run

Requirements: Docker + Docker Compose v2 (at least 4 GB RAM for Docker Desktop is recommended).

```bash
docker compose up -d --build
```

After a few seconds `loadgen` starts sending traffic and the dashboard fills up. Check the status:

```bash
docker compose ps
```

```bash
docker compose logs -f loadgen
```

To generate traffic by hand (needs only Python 3, no dependencies):

```bash
python3 scripts/load.py --workers 8 --duration 60
```

A single request:

```bash
curl -s -X POST localhost:8010/orders -H 'Content-Type: application/json' -d '{"product_id": 3, "quantity": 2}'
```

Stop / clean up:

```bash
docker compose down
```

```bash
docker compose down -v   # also deletes the data (Postgres, Prometheus, Loki volumes)
```

---

## 4. Live demo steps

Before the demo: start the stack with `docker compose up -d` at least 3–5 minutes earlier so the graphs have data.

| # | Where | What to show |
|---|---|---|
| 1 | Terminal: `docker compose ps` | 8 services running, started with one command. Briefly show the 3 pipelines in `otel-collector/config.yaml`. |
| 2 | http://localhost:8010/docs | The application endpoints (Swagger). You can run `POST /orders` from here. |
| 3 | http://localhost:3001 | The home page is the **“Orders API — OpenTelemetry Observability”** dashboard. The 6 stats at the top: requests/s, error %, p95, orders/min, revenue, in-flight requests. Below: rate by route, status codes, p50/p95/p99, business metrics. |
| 4 | Dashboard → “Latency percentiles” | Show that p99 is high because of `/slow`, and that `/slow` stands out in the “p95 latency by route” panel. |
| 5 | http://localhost:9090 → Query | Query `app_http_requests_total` or `histogram_quantile(...)`: the same metric in raw form. *Status → Targets*: the `otel-collector` target is UP. |
| 6 | Dashboard → “Application logs (Loki)” | Open a **“Payment declined”** line → `trace_id` in the fields → **“Open trace in Jaeger”** link. The trace opens in a split view. |
| 7 | The opened trace | `POST /orders` → `connect`, `SELECT`, and the red **`payment.charge`** span (error). Click a span → **“Logs for this span”** → back to the logs of the same trace (trace → log). |
| 8 | http://localhost:16686 | Jaeger UI: Service `orders-api`, Operation `GET /slow` → the long `SELECT` span has `db.statement = SELECT pg_sleep(...)`. The `GET /error` trace has an exception event. |
| 9 | Live failure | In a terminal: `for i in $(seq 30); do curl -s localhost:8010/error >/dev/null; done` → the error rate rises on the dashboard and the “Errors only” log panel fills up. |

### Screenshots

| | |
|---|---|
| Log → Trace (Grafana Explore, Loki + Jaeger split view) | ![log-to-trace](docs/screenshots/grafana-log-to-trace.png) |
| Jaeger: order trace with a failed payment | ![payment](docs/screenshots/jaeger-trace-payment-error.png) |
| Jaeger: slow DB query and its `db.statement` | ![slow](docs/screenshots/jaeger-trace-slow-db.png) |
| Jaeger search page | ![search](docs/screenshots/jaeger-search.png) |
| Prometheus: request rate by route | ![prometheus](docs/screenshots/prometheus-requests.png) |

---

## 5. Short presentation script (~3 minutes)

> Hello. In this assignment I made a small order service observable with OpenTelemetry.
> The application is written with FastAPI and uses PostgreSQL. It lists products, creates orders, and has some
> endpoints that are slow or fail on purpose. A load script sends realistic traffic all the time.
>
> The **OpenTelemetry Collector** is at the centre of the architecture. The application only speaks OTLP and only knows
> the Collector. The Collector sends metrics to Prometheus, traces to Jaeger and logs to Loki. So if I want to move from
> Jaeger to Tempo tomorrow, I only change the Collector configuration and do not touch the application. The whole stack
> starts with a single `docker compose up`, and the Grafana data sources and dashboard are loaded automatically.
>
> For **metrics** I used the RED method: request rate, error rate and a latency histogram. I also added business
> metrics: orders per product, revenue, and the reasons for failed orders. On the dashboard we can see p95 and p99.
> p99 is high because of the `/slow` endpoint, and we can see this clearly in the per-route panel.
>
> **Logs** go to Loki over OTLP, and every log line has a `trace_id`. For example, I open a “payment declined” error,
> and with one click I jump to the trace of this request in Jaeger. In the trace we see the HTTP span, the SQL queries
> and the red `payment.charge` span, so it is clear that the problem is in the payment step. It also works the other
> way: from a span, “Logs for this span” takes me back to all logs of that request.
>
> **Traces** also show why a request is slow: in the `/slow` trace almost all the time is spent in one
> `SELECT pg_sleep` query, and the query itself is stored in the span's `db.statement` field.
>
> In short: metrics answer “is there a problem?”, traces answer “where is the problem?”, and logs answer
> “what exactly happened?”. All three are connected by the same `trace_id`. Thank you.

---

## 6. Project structure

```
.
├── docker-compose.yml                 # the whole stack
├── app/                               # FastAPI application
│   ├── main.py                        # endpoints, metrics, manual spans
│   ├── telemetry.py                   # OTel SDK setup (traces/metrics/logs → OTLP)
│   ├── requirements.txt
│   └── Dockerfile
├── scripts/load.py                    # traffic generator (standard library only)
├── otel-collector/config.yaml         # receivers → processors → exporters
├── prometheus/prometheus.yml          # scrape config
├── loki/loki.yaml                     # single-node Loki, OTLP structured metadata enabled
├── grafana/
│   ├── provisioning/datasources/      # Prometheus, Loki (→Jaeger), Jaeger (→Loki)
│   ├── provisioning/dashboards/
│   └── dashboards/orders-api.json     # ready-made dashboard
└── docs/screenshots/
```

## 7. Troubleshooting

- **Port conflict:** copy `.env.example` to `.env` and change the ports.
- **Not enough RAM:** if other clusters or projects run in Docker Desktop (for example a k3d cluster), stop them for a
  while (`k3d cluster stop <name>`).
- **No data in Grafana:** check `docker compose logs otel-collector` and http://localhost:9090/targets.
  The application sends metrics every 5 s and Prometheus scrapes every 10 s.
- **No logs in Loki:** `curl -s localhost:3100/loki/api/v1/labels` should list `service_name`.
