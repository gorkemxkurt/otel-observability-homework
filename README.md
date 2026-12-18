# OpenTelemetry ile Uçtan Uca Gözlemlenebilirlik — FastAPI + PostgreSQL

Küçük bir **sipariş servisi (Orders API)** üzerinde OpenTelemetry ile üç sinyalin (metrics, logs, traces) toplanması,
**OpenTelemetry Collector** üzerinden yönlendirilmesi ve **Prometheus + Grafana**, **Grafana Loki** ve **Jaeger** ile
görselleştirilmesi. Her şey tek bir `docker compose up` ile ayağa kalkar; trafik üreteci de otomatik başlar.

| Gereksinim | Karşılığı |
|---|---|
| Uygulama | Sıfırdan yazılmış FastAPI + PostgreSQL servisi (`app/`) |
| Metrics → Prometheus → Grafana | 6 özel metrik + otomatik yüklenen (provisioned) dashboard |
| Logs → Loki (+5 bonus) | OTLP log'ları, her satırda `trace_id`/`span_id`; Grafana'da log ↔ trace geçişi |
| Traces → Jaeger | HTTP, SQL (SQLAlchemy) ve özel iş span'leri (`payment.charge`) |
| Collector | Tüm sinyaller tek OTLP girişinden Collector'a, oradan backend'lere |
| Tek komut | `docker compose up -d` (+ `loadgen` servisi trafiği üretir) |

![Grafana dashboard](docs/screenshots/grafana-dashboard.png)

---

## 1. Mimari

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

**Akış:**

1. Uygulama, OpenTelemetry SDK ile üç sinyali de üretir ve **yalnızca Collector'ı** bilir (`OTEL_EXPORTER_OTLP_ENDPOINT`).
   Backend değişse bile uygulama kodu değişmez.
2. Collector (`otel-collector/config.yaml`) üç ayrı pipeline çalıştırır:
   - **traces** → `otlp/jaeger` exporter → Jaeger (OTLP)
   - **metrics** → `prometheus` exporter → `:8889/metrics`, Prometheus burayı 10 sn'de bir scrape eder
   - **logs** → `otlphttp/loki` exporter → Loki'nin yerel OTLP endpoint'i (`/otlp`)
   Hepsinde `memory_limiter` + `batch` processor'ları var.
3. Grafana'ya üç datasource ve dashboard **provisioning** ile otomatik yüklenir (`grafana/provisioning`).
   Datasource'lar birbirine bağlıdır:
   - **Loki → Jaeger:** log satırındaki `trace_id` alanı bir *derived field* ile Jaeger'a link olur.
   - **Jaeger → Loki:** trace görünümünde her span'de *“Logs for this span”* butonu o trace'in loglarını açar.

### Bileşenler ve portlar

| Servis | İmaj | Host adresi | Görevi |
|---|---|---|---|
| app | `otel-homework/orders-api` (yerelde build) | http://localhost:8010/docs | FastAPI uygulaması |
| postgres | `postgres:16-alpine` | (dışarı açık değil) | Veritabanı |
| loadgen | `python:3.12-alpine` | – | Sürekli trafik (~6 istek/sn) |
| otel-collector | `otel/opentelemetry-collector-contrib:0.115.1` | :4317 / :4318 | Telemetri yönlendirme |
| prometheus | `prom/prometheus:v3.0.1` | http://localhost:9090 | Metrik deposu |
| loki | `grafana/loki:3.3.2` | http://localhost:3100 | Log deposu |
| jaeger | `jaegertracing/all-in-one:1.64.0` | http://localhost:16686 | Trace deposu + UI |
| grafana | `grafana/grafana:11.4.0` | http://localhost:3001 | Dashboard (girişsiz, anonim Admin) |

> Portlar `.env` ile değiştirilebilir (bkz. `.env.example`). 8080/3000/8000 makinede başka işler tarafından
> kullanıldığı için varsayılanlar 8010 ve 3001 seçildi. Tüm konteynerlerde `mem_limit` var; yığının tamamı ölçümde ~600 MB RAM kullandı.

---

## 2. Uygulama ve üretilen telemetri

### Endpoint'ler

| Endpoint | Davranış | Gözlemlenebilirlikte ne gösterir |
|---|---|---|
| `GET /products` | Ürün listesi | Hızlı, başarılı istek |
| `POST /orders` | Sipariş: stok kontrolü → ödeme (`payment.charge`) → UPDATE + INSERT | Çok span'li trace, iş metrikleri; ~%8 ödeme hatası (502), olmayan ürün (404) |
| `GET /orders`, `GET /orders/{id}` | Sipariş listesi / tek sipariş | JOIN sorgusu, 404'ler |
| `GET /slow` | `pg_sleep` ile 0.3–1.5 sn'lik yavaş sorgu | Uzun DB span'i, gecikme histogramında kuyruk (p99) |
| `GET /error` | Kasıtlı exception | 500, span'de exception event'i, log'da stacktrace |
| `GET /health` | DB ping | Healthcheck (trace edilmez) |

### Metrikler (OpenTelemetry Metrics API → Collector → Prometheus)

| Prometheus metriği | Tip | Etiketler | Anlamı |
|---|---|---|---|
| `app_http_requests_total` | Counter | `method`, `route`, `status` | İstek sayısı → **istek oranı** ve **hata oranı** |
| `app_http_request_duration_seconds` | Histogram | `method`, `route`, `status` | **Gecikme** → p50/p95/p99 |
| `app_http_inflight_requests` | UpDownCounter (gauge) | – | O an işlenen istek sayısı |
| `app_orders_created_total` | Counter | `product` | **İş metriği:** başarılı sipariş sayısı |
| `app_order_revenue_total` | Counter | `product` | **İş metriği:** ciro (TRY) |
| `app_order_failures_total` | Counter | `reason` | Başarısız siparişler (`payment_declined`, `product_not_found`, `out_of_stock`) |

Ayrıca FastAPI otomatik enstrümantasyonunun standart `http_server_duration_milliseconds` vb. metrikleri de Prometheus'ta bulunur.

Dashboard'daki örnek sorgular:

```promql
sum(rate(app_http_requests_total[1m]))                                                  # istek/sn
100 * sum(rate(app_http_requests_total{status=~"5.."}[1m])) / sum(rate(app_http_requests_total[1m]))  # hata %
histogram_quantile(0.95, sum by (le) (rate(app_http_request_duration_seconds_bucket[1m])))  # p95
sum by (product) (rate(app_orders_created_total[1m])) * 60                              # sipariş/dk
```

### Loglar (Python `logging` → OTel `LoggingHandler` → Collector → Loki)

- Her log kaydı OTLP LogRecord olarak gönderilir; SDK aktif span'in `trace_id` ve `span_id`'sini otomatik ekler.
- Loki 3'ün yerel OTLP alımı sayesinde `service_name`, `deployment_environment` **label**, `trace_id`, `span_id`,
  `severity_text`, `exception_*` gibi alanlar **structured metadata** olur. Sorgu örnekleri:

```logql
{service_name="orders-api"}
{service_name="orders-api"} | severity_text="ERROR"
{service_name="orders-api"} | trace_id="<trace id>"
sum by (severity_text) (count_over_time({service_name="orders-api"}[1m]))
```

- Konsol çıktısında da (`docker compose logs app`) her satırda `trace_id=` bulunur.

### Trace'ler (Collector → Jaeger)

- `opentelemetry-instrumentation-fastapi`: her HTTP isteği için bir server span'i (`POST /orders`).
- `opentelemetry-instrumentation-sqlalchemy`: her SQL sorgusu için bir client span'i (`db.statement`, `db.system=postgresql`).
- Manuel span: `payment.charge` (ödeme servisi simülasyonu; hata olursa span `ERROR` durumuna geçer).
- Özel sampler (`DropOrphanClientSpans`): bir isteğe bağlı olmayan DB span'lerini (ör. healthcheck sorguları) atar,
  böylece Jaeger gürültüsüz kalır.

---

## 3. Nasıl çalıştırılır

Gereksinim: Docker + Docker Compose v2 (Docker Desktop ≥ 4 GB RAM önerilir).

```bash
docker compose up -d --build
```

Birkaç saniye sonra `loadgen` trafik üretmeye başlar ve dashboard dolar. Durum kontrolü:

```bash
docker compose ps
```

```bash
docker compose logs -f loadgen
```

Elle trafik üretmek için (yalnızca Python 3 gerekir, bağımlılık yok):

```bash
python3 scripts/load.py --workers 8 --duration 60
```

Tek bir istek:

```bash
curl -s -X POST localhost:8010/orders -H 'Content-Type: application/json' -d '{"product_id": 3, "quantity": 2}'
```

Durdurma / temizleme:

```bash
docker compose down
```

```bash
docker compose down -v   # verilerle (Postgres, Prometheus, Loki volume'ları) birlikte
```

---

## 4. Canlı demo adımları

Demo öncesi: `docker compose up -d` ile yığını en az 3–5 dakika önce başlatın ki grafikler dolsun.

| # | Nerede | Ne gösterilecek |
|---|---|---|
| 1 | Terminal: `docker compose ps` | 8 servis ayakta; tek komutla kalktı. `otel-collector/config.yaml`'daki 3 pipeline'ı kısaca göster. |
| 2 | http://localhost:8010/docs | Uygulamanın endpoint'leri (Swagger). İstersen buradan `POST /orders` çalıştır. |
| 3 | http://localhost:3001 | Ana sayfa doğrudan **“Orders API — OpenTelemetry Gözlemlenebilirlik”** dashboard'u. Üstteki 6 stat: istek/sn, hata %, p95, sipariş/dk, ciro, eşzamanlı istek. Altında route bazında oran, durum kodları, p50/p95/p99, iş metrikleri. |
| 4 | Dashboard → “Gecikme yüzdelikleri” | p99'un `/slow` yüzünden yüksek olduğunu, “p95 (route bazında)” panelinde `/slow`'un ayrıştığını göster. |
| 5 | http://localhost:9090 → Query | `app_http_requests_total` veya `histogram_quantile(...)` sorgusu: aynı metriğin ham hali. *Status → Targets*: `otel-collector` hedefi UP. |
| 6 | Dashboard → “Uygulama logları (Loki)” | Bir **“Ödeme reddedildi”** satırını aç → alanlarda `trace_id` → **“Jaeger'da trace'i aç”** linki. Split ekranda trace açılır. |
| 7 | Açılan trace | `POST /orders` → `connect`, `SELECT`, kırmızı **`payment.charge`** span'i (hata). Span'e tıkla → **“Logs for this span”** → aynı trace'in loglarına geri dön (trace → log). |
| 8 | http://localhost:16686 | Jaeger UI: Service `orders-api`, Operation `GET /slow` → uzun `SELECT` span'inde `db.statement = SELECT pg_sleep(...)`. `GET /error` trace'inde exception event'i. |
| 9 | Canlı arıza | Terminalde `for i in $(seq 30); do curl -s localhost:8010/error >/dev/null; done` → dashboard'da hata oranı yükselir, “Sadece hatalar” log paneli dolar. |

### Ekran görüntüleri

| | |
|---|---|
| Log → Trace (Grafana Explore, Loki + Jaeger split) | ![log-to-trace](docs/screenshots/grafana-log-to-trace.png) |
| Jaeger: ödeme hatalı sipariş trace'i | ![payment](docs/screenshots/jaeger-trace-payment-error.png) |
| Jaeger: yavaş DB sorgusu ve `db.statement` | ![slow](docs/screenshots/jaeger-trace-slow-db.png) |
| Jaeger arama ekranı | ![search](docs/screenshots/jaeger-search.png) |
| Prometheus: route bazında istek oranı | ![prometheus](docs/screenshots/prometheus-requests.png) |

---

## 5. Kısa sunum metni (~3 dakika)

> Merhaba. Bu ödevde küçük bir sipariş servisini OpenTelemetry ile gözlemlenebilir hale getirdim.
> Uygulama FastAPI ile yazıldı ve PostgreSQL kullanıyor; ürün listeleme, sipariş oluşturma ve kasıtlı olarak
> yavaş ve hatalı endpoint'leri var. Bir load script'i sürekli gerçekçi trafik üretiyor.
>
> Mimarinin merkezinde **OpenTelemetry Collector** var. Uygulama sadece OTLP konuşuyor ve yalnızca Collector'ı tanıyor;
> Collector metrikleri Prometheus'a, trace'leri Jaeger'a, logları Loki'ye yönlendiriyor. Yani yarın Jaeger yerine
> Tempo'ya geçmek istersem uygulamaya dokunmadan sadece Collector konfigürasyonunu değiştiriyorum. Tüm yığın tek bir
> `docker compose up` ile kalkıyor, Grafana datasource'ları ve dashboard otomatik yükleniyor.
>
> **Metrikler** tarafında RED yaklaşımını uyguladım: istek oranı, hata oranı ve gecikme histogramı. Bunlara ek olarak
> iş metrikleri var: ürün bazında sipariş sayısı, ciro ve başarısız siparişlerin nedenleri. Dashboard'da p95 ve p99'u
> görüyoruz; p99'un yüksek olmasının sebebi `/slow` endpoint'i, bunu route bazlı panelde ayırt edebiliyoruz.
>
> **Loglar** OTLP ile Loki'ye gidiyor ve her log satırında `trace_id` var. Örneğin bir “ödeme reddedildi” hatasını
> açıyorum, tek tıkla bu isteğin trace'ine Jaeger'da geçiyorum. Trace'te HTTP span'ini, SQL sorgularını ve kırmızı
> görünen `payment.charge` span'ini görüyoruz: sorunun ödeme adımında olduğu hemen anlaşılıyor. Ters yönde de,
> span'den “Logs for this span” ile o isteğin tüm loglarına dönebiliyorum.
>
> **Trace'ler** sayesinde yavaş isteğin nedenini de görüyoruz: `/slow` trace'inde zamanın neredeyse tamamı tek bir
> `SELECT pg_sleep` sorgusunda geçiyor ve sorgunun kendisi span'in `db.statement` alanında duruyor.
>
> Özetle: metrikler “bir sorun var mı?”, trace'ler “sorun nerede?”, loglar “tam olarak ne oldu?” sorusunu cevaplıyor;
> üçü de aynı `trace_id` ile birbirine bağlı. Teşekkürler.

---

## 6. Dizin yapısı

```
.
├── docker-compose.yml                 # tüm yığın
├── app/                               # FastAPI uygulaması
│   ├── main.py                        # endpoint'ler, metrikler, manuel span'ler
│   ├── telemetry.py                   # OTel SDK kurulumu (traces/metrics/logs → OTLP)
│   ├── requirements.txt
│   └── Dockerfile
├── scripts/load.py                    # trafik üreteci (stdlib)
├── otel-collector/config.yaml         # receivers → processors → exporters
├── prometheus/prometheus.yml          # scrape config
├── loki/loki.yaml                     # tek-node Loki, OTLP structured metadata açık
├── grafana/
│   ├── provisioning/datasources/      # Prometheus, Loki (→Jaeger), Jaeger (→Loki)
│   ├── provisioning/dashboards/
│   └── dashboards/orders-api.json     # hazır dashboard
└── docs/screenshots/
```

## 7. Sorun giderme

- **Port çakışması:** `.env.example`'ı `.env` olarak kopyalayıp portları değiştirin.
- **RAM yetersiz:** Docker Desktop'ta başka kümeler/projeler çalışıyorsa (ör. bir k3d kümesi) onları geçici olarak durdurun
  (`k3d cluster stop <ad>`).
- **Grafana'da veri yok:** `docker compose logs otel-collector` ve http://localhost:9090/targets kontrol edin;
  uygulama metrikleri 5 sn'de bir gönderir, Prometheus 10 sn'de bir çeker.
- **Loki'de log yok:** `curl -s localhost:3100/loki/api/v1/labels` → `service_name` görünmeli.
