"""OpenTelemetry setup: traces + metrics + logs -> OTLP (gRPC) -> OpenTelemetry Collector."""
import logging
import os

from opentelemetry import metrics, trace
from opentelemetry._logs import set_logger_provider
from opentelemetry.exporter.otlp.proto.grpc._log_exporter import OTLPLogExporter
from opentelemetry.exporter.otlp.proto.grpc.metric_exporter import OTLPMetricExporter
from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk._logs import LoggerProvider, LoggingHandler
from opentelemetry.sdk._logs.export import BatchLogRecordProcessor
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.sdk.metrics.view import ExplicitBucketHistogramAggregation, View
from opentelemetry.sdk.resources import SERVICE_NAME, SERVICE_VERSION, Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.sdk.trace.sampling import ALWAYS_ON, Decision, Sampler, SamplingResult
from opentelemetry.trace import SpanKind, get_current_span

SERVICE = os.getenv("OTEL_SERVICE_NAME", "orders-api")
ENDPOINT = os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://otel-collector:4317")


class TraceContextFilter(logging.Filter):
    """Adds trace_id / span_id to console logs too (so they show up in docker logs)."""

    def filter(self, record: logging.LogRecord) -> bool:
        ctx = trace.get_current_span().get_span_context()
        record.trace_id = format(ctx.trace_id, "032x") if ctx.is_valid else "-"
        record.span_id = format(ctx.span_id, "016x") if ctx.is_valid else "-"
        return True


class DropOrphanClientSpans(Sampler):
    """Drop DB spans that do not belong to an HTTP request (spans without a parent).

    The /health request is not traced; its SELECT 1 / connect queries are dropped
    so they do not fill Jaeger with noisy single-span traces.
    """

    def should_sample(self, parent_context, trace_id, name, kind=None, attributes=None, links=None, trace_state=None):
        parent = get_current_span(parent_context).get_span_context()
        if not parent.is_valid and kind == SpanKind.CLIENT:
            return SamplingResult(Decision.DROP)
        return ALWAYS_ON.should_sample(parent_context, trace_id, name, kind, attributes, links, trace_state)

    def get_description(self) -> str:
        return "DropOrphanClientSpans"


def setup_telemetry() -> None:
    resource = Resource.create(
        {
            SERVICE_NAME: SERVICE,
            SERVICE_VERSION: "1.0.0",
            "deployment.environment": os.getenv("DEPLOY_ENV", "demo"),
        }
    )

    # --- Traces ---
    tracer_provider = TracerProvider(resource=resource, sampler=DropOrphanClientSpans())
    tracer_provider.add_span_processor(
        BatchSpanProcessor(OTLPSpanExporter(endpoint=ENDPOINT, insecure=True))
    )
    trace.set_tracer_provider(tracer_provider)

    # --- Metrics (sent to the collector every 5 s) ---
    reader = PeriodicExportingMetricReader(
        OTLPMetricExporter(endpoint=ENDPOINT, insecure=True), export_interval_millis=5000
    )
    # Bucket boundaries for the latency histogram that suit web requests (seconds)
    latency_view = View(
        instrument_name="app_http_request_duration",
        aggregation=ExplicitBucketHistogramAggregation(
            [0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5]
        ),
    )
    metrics.set_meter_provider(
        MeterProvider(resource=resource, metric_readers=[reader], views=[latency_view])
    )

    # --- Logs (Python logging -> OTel LogRecord; trace_id/span_id are added automatically) ---
    logger_provider = LoggerProvider(resource=resource)
    logger_provider.add_log_record_processor(
        BatchLogRecordProcessor(OTLPLogExporter(endpoint=ENDPOINT, insecure=True))
    )
    set_logger_provider(logger_provider)

    root = logging.getLogger()
    root.setLevel(logging.INFO)
    console = logging.StreamHandler()
    console.addFilter(TraceContextFilter())
    console.setFormatter(
        logging.Formatter(
            "%(asctime)s %(levelname)s [%(name)s] trace_id=%(trace_id)s span_id=%(span_id)s %(message)s"
        )
    )
    root.addHandler(console)
    root.addHandler(LoggingHandler(level=logging.INFO, logger_provider=logger_provider))
    # our own middleware already logs every request, so the uvicorn access log is not needed
    logging.getLogger("uvicorn.access").disabled = True
