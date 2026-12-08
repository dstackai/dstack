"""
Environment variables read by the dstack server. Documented in reference/env.md
"""

import os
from enum import Enum
from pathlib import Path
from typing import Optional

from dstack._internal.core.models.backends.orphans import OrphanCleanupMode
from dstack._internal.server.utils.settings import parse_hostname_port
from dstack._internal.utils.env import environ
from dstack._internal.utils.logging import get_logger

logger = get_logger(__name__)

DSTACK_DIR_PATH = Path("~/.dstack/").expanduser()

SERVER_DIR_PATH = Path(os.getenv("DSTACK_SERVER_DIR", DSTACK_DIR_PATH / "server")).resolve()


# Paths under `SERVER_DIR_PATH` are derived on access rather than at import time, so that
# patching `SERVER_DIR_PATH` redirects all of them. Tests rely on this to keep each worker's
# server state out of the real `~/.dstack`.
#
# TODO: Turn module level-constants into a ServerSettings class instance so that
# all settings can be properties and there is no constant/function distinction.


def get_server_config_file_path() -> Path:
    return SERVER_DIR_PATH / "config.yml"


def get_server_data_dir_path() -> Path:
    return SERVER_DIR_PATH / "data"


def init_server_data_dir() -> Path:
    """
    Creates the server data dir. Call before connecting to the default SQLite database.
    """
    data_dir = get_server_data_dir_path()
    data_dir.mkdir(parents=True, exist_ok=True)
    return data_dir


def get_database_url() -> str:
    return os.getenv(
        "DSTACK_DATABASE_URL",
        f"sqlite+aiosqlite:///{get_server_data_dir_path()}/sqlite.db",
    )


SERVER_HOST = os.getenv("DSTACK_SERVER_HOST", "localhost")
SERVER_PORT = int(os.getenv("DSTACK_SERVER_PORT", "8000"))
SERVER_URL = os.getenv("DSTACK_SERVER_URL", f"http://{SERVER_HOST}:{SERVER_PORT}")

SERVER_ENVIRONMENT = os.getenv("DSTACK_SERVER_ENVIRONMENT", "dev")

ROOT_LOG_LEVEL = os.getenv("DSTACK_SERVER_ROOT_LOG_LEVEL", "ERROR").upper()
LOG_LEVEL = os.getenv("DSTACK_SERVER_LOG_LEVEL", "WARNING").upper()
LOG_FORMAT = os.getenv("DSTACK_SERVER_LOG_FORMAT", "rich").lower()

ALEMBIC_MIGRATIONS_LOCATION = os.getenv(
    "DSTACK_ALEMBIC_MIGRATIONS_LOCATION", "dstack._internal.server:migrations"
)

# Users may want to decrease client pool size to run on small DB instances
# or increase client pool size to support more concurrent requests.
DB_POOL_SIZE = int(os.getenv("DSTACK_DB_POOL_SIZE", 20))
DB_MAX_OVERFLOW = int(os.getenv("DSTACK_DB_MAX_OVERFLOW", 20))
DB_COMMAND_TIMEOUT: Optional[float] = float(os.getenv("DSTACK_DB_COMMAND_TIMEOUT", 300)) or None
"""Bounds every operation on a Postgres connection so that a connection whose
socket died silently is released back to the pool instead of being held forever. 0 disables the timeout."""

SERVER_BACKGROUND_PROCESSING_DISABLED = (
    os.getenv("DSTACK_SERVER_BACKGROUND_PROCESSING_DISABLED") is not None
)
SERVER_BACKGROUND_PROCESSING_ENABLED = not SERVER_BACKGROUND_PROCESSING_DISABLED

SERVER_EXECUTOR_MAX_WORKERS = int(os.getenv("DSTACK_SERVER_EXECUTOR_MAX_WORKERS", 128))

MAX_OFFERS_TRIED = int(os.getenv("DSTACK_SERVER_MAX_OFFERS_TRIED", 25))
MAX_PROBES_PER_JOB = int(os.getenv("DSTACK_SERVER_MAX_PROBES_PER_JOB", 10))
MAX_PROBE_TIMEOUT = int(os.getenv("DSTACK_SERVER_MAX_PROBE_TIMEOUT", 60 * 5))

GATEWAY_MAX_REPLICAS = int(os.getenv("DSTACK_SERVER_GATEWAY_MAX_REPLICAS", 9))

SERVER_CONFIG_DISABLED = os.getenv("DSTACK_SERVER_CONFIG_DISABLED") is not None
SERVER_CONFIG_ENABLED = not SERVER_CONFIG_DISABLED

# TODO: remove deprecated DSTACK_SERVER_BUCKET and DSTACK_SERVER_BUCKET_REGION env var usage
SERVER_S3_BUCKET = os.getenv("DSTACK_SERVER_S3_BUCKET", os.getenv("DSTACK_SERVER_BUCKET"))
SERVER_S3_BUCKET_REGION = os.getenv(
    "DSTACK_SERVER_S3_BUCKET_REGION", os.getenv("DSTACK_SERVER_BUCKET_REGION")
)

SERVER_GCS_BUCKET = os.getenv("DSTACK_SERVER_GCS_BUCKET")

SERVER_CLOUDWATCH_LOG_GROUP = os.getenv("DSTACK_SERVER_CLOUDWATCH_LOG_GROUP")
SERVER_CLOUDWATCH_LOG_REGION = os.getenv("DSTACK_SERVER_CLOUDWATCH_LOG_REGION")

SERVER_GCP_LOGGING_PROJECT = os.getenv("DSTACK_SERVER_GCP_LOGGING_PROJECT")

SERVER_FLUENTBIT_HOST = os.getenv("DSTACK_SERVER_FLUENTBIT_HOST")
SERVER_FLUENTBIT_PORT = int(os.getenv("DSTACK_SERVER_FLUENTBIT_PORT", "24224"))
SERVER_FLUENTBIT_PROTOCOL = os.getenv("DSTACK_SERVER_FLUENTBIT_PROTOCOL", "forward")
SERVER_FLUENTBIT_TAG_PREFIX = os.getenv("DSTACK_SERVER_FLUENTBIT_TAG_PREFIX", "dstack")

SERVER_ELASTICSEARCH_HOST = os.getenv("DSTACK_SERVER_ELASTICSEARCH_HOST")
SERVER_ELASTICSEARCH_INDEX = os.getenv("DSTACK_SERVER_ELASTICSEARCH_INDEX", "dstack-logs")
SERVER_ELASTICSEARCH_API_KEY = os.getenv("DSTACK_SERVER_ELASTICSEARCH_API_KEY")

SERVER_METRICS_RUNNING_TTL_SECONDS = environ.get_int(
    "DSTACK_SERVER_METRICS_RUNNING_TTL_SECONDS", default=3600
)
SERVER_METRICS_FINISHED_TTL_SECONDS = environ.get_int(
    "DSTACK_SERVER_METRICS_FINISHED_TTL_SECONDS", default=7 * 24 * 3600
)
SERVER_INSTANCE_HEALTH_TTL_SECONDS = environ.get_int(
    "DSTACK_SERVER_INSTANCE_HEALTH_TTL_SECONDS", default=7 * 24 * 3600
)
SERVER_INSTANCE_HEALTH_MIN_COLLECT_INTERVAL_SECONDS = environ.get_int(
    "DSTACK_SERVER_INSTANCE_HEALTH_MIN_COLLECT_INTERVAL_SECONDS", default=60
)
SERVER_JOB_DISCONNECTED_RETRY_TIMEOUT_SECONDS = environ.get_int(
    "DSTACK_SERVER_JOB_DISCONNECTED_RETRY_TIMEOUT_SECONDS", default=120
)

SERVER_EVENTS_TTL_SECONDS = int(
    # default documented in reference/env.md, keep in sync
    os.getenv("DSTACK_SERVER_EVENTS_TTL_SECONDS", 30 * 24 * 3600)
)

SSHPROXY_API_TOKEN = environ.get("DSTACK_SSHPROXY_API_TOKEN") or None
SSHPROXY_HOSTNAME, SSHPROXY_PORT = environ.get_callback(
    "DSTACK_SERVER_SSHPROXY_ADDRESS", parse_hostname_port, default=(None, None)
)
SSHPROXY_ENABLED = SSHPROXY_API_TOKEN is not None and SSHPROXY_HOSTNAME is not None
SSHPROXY_ENFORCED = os.getenv("DSTACK_SERVER_SSHPROXY_ENFORCED") is not None
if SSHPROXY_ENFORCED and not SSHPROXY_ENABLED:
    logger.warning("sshproxy is not enabled, ignoring DSTACK_SERVER_SSHPROXY_ENFORCED")
    SSHPROXY_ENFORCED = False

SERVER_KEEP_SHIM_TASKS = os.getenv("DSTACK_SERVER_KEEP_SHIM_TASKS") is not None

DEFAULT_PROJECT_NAME = "main"

SENTRY_DSN = os.getenv("DSTACK_SENTRY_DSN")
SENTRY_TRACES_SAMPLE_RATE = float(os.getenv("DSTACK_SENTRY_TRACES_SAMPLE_RATE", 0.1))
SENTRY_TRACES_BACKGROUND_SAMPLE_RATE = float(
    os.getenv("DSTACK_SENTRY_TRACES_BACKGROUND_SAMPLE_RATE", 0.01)
)
SENTRY_PROFILES_SAMPLE_RATE = float(os.getenv("DSTACK_SENTRY_PROFILES_SAMPLE_RATE", 0))

OTEL_TRACES_ENABLED = os.getenv("DSTACK_OTEL_TRACES_ENABLED") is not None
"""Enables OpenTelemetry tracing. Requires the `otel` extra to be installed.
The exporter is configured via standard `OTEL_*` env vars, e.g. `OTEL_EXPORTER_OTLP_ENDPOINT`.
"""
OTEL_TRACES_SAMPLE_RATE = float(os.getenv("DSTACK_OTEL_TRACES_SAMPLE_RATE", 1.0))
"""Head sampling rate for traces. The default assumes sampling is done in an OTel collector."""
OTEL_TRACES_BACKGROUND_SAMPLE_RATE = float(
    os.getenv("DSTACK_OTEL_TRACES_BACKGROUND_SAMPLE_RATE", 1.0)
)
"""Head sampling rate for background task traces."""
OTEL_LOGS_ENABLED = os.getenv("DSTACK_OTEL_LOGS_ENABLED") is not None
"""Enables log export via OTLP. Requires the `otel` extra to be installed.
The exporter is configured via standard `OTEL_*` env vars, e.g. `OTEL_EXPORTER_OTLP_ENDPOINT`.
"""
OTEL_METRICS_ENABLED = os.getenv("DSTACK_OTEL_METRICS_ENABLED") is not None
"""Enables OpenTelemetry metrics. Requires the `otel` extra to be installed."""
OTEL_METRICS_EXPORTERS = os.getenv("DSTACK_OTEL_METRICS_EXPORTERS")
"""A comma-separated list of metrics exporters: `otlp` (push via OTLP, configured by
standard `OTEL_*` env vars) and/or `prometheus` (expose via the /metrics endpoint).
Defaults to `otlp`.
"""

DEFAULT_CREDS_DISABLED = os.getenv("DSTACK_DEFAULT_CREDS_DISABLED") is not None
DEFAULT_CREDS_ENABLED = not DEFAULT_CREDS_DISABLED

ACME_SERVER = os.getenv("DSTACK_ACME_SERVER")
ACME_EAB_KID = os.getenv("DSTACK_ACME_EAB_KID")
ACME_EAB_HMAC_KEY = os.getenv("DSTACK_ACME_EAB_HMAC_KEY")
DEFAULT_SERVICE_CLIENT_MAX_BODY_SIZE = int(
    os.getenv("DSTACK_DEFAULT_SERVICE_CLIENT_MAX_BODY_SIZE", 64 * 1024 * 1024)
)
SERVICE_CLIENT_TIMEOUT = environ.get_int("DSTACK_SERVICE_CLIENT_TIMEOUT", default=300)

SERVER_DEFAULT_DOCKER_REGISTRY = os.getenv("DSTACK_SERVER_DEFAULT_DOCKER_REGISTRY") or None
SERVER_DEFAULT_DOCKER_REGISTRY_USERNAME = (
    os.getenv("DSTACK_SERVER_DEFAULT_DOCKER_REGISTRY_USERNAME") or None
)
SERVER_DEFAULT_DOCKER_REGISTRY_PASSWORD = (
    os.getenv("DSTACK_SERVER_DEFAULT_DOCKER_REGISTRY_PASSWORD") or None
)

USER_PROJECT_DEFAULT_QUOTA = int(os.getenv("DSTACK_USER_PROJECT_DEFAULT_QUOTA", 10))
SERVER_FLEETS_PER_PROJECT_LIMIT = environ.get_int("DSTACK_SERVER_FLEETS_PER_PROJECT_LIMIT")
FORBID_SERVICES_WITHOUT_GATEWAY = os.getenv("DSTACK_FORBID_SERVICES_WITHOUT_GATEWAY") is not None
FORBID_DSTACK_IN_RUNS = os.getenv("DSTACK_FORBID_DSTACK_IN_RUNS") is not None

SERVER_CODE_UPLOAD_LIMIT = int(os.getenv("DSTACK_SERVER_CODE_UPLOAD_LIMIT", 2 * 2**20))

SERVER_TEMPLATES_REPO = os.getenv("DSTACK_SERVER_TEMPLATES_REPO")

# Per-job log quota: maximum bytes of log output per calendar hour. 0 = unlimited.
SERVER_LOG_QUOTA_PER_JOB_HOUR = int(
    os.getenv("DSTACK_SERVER_LOG_QUOTA_PER_JOB_HOUR", 50 * 1024 * 1024)  # 50 MB
)

SERVER_SSH_POOL_DISABLED = os.getenv("DSTACK_SERVER_SSH_POOL_DISABLED") is not None
SERVER_SSH_POOL_ENABLED = not SERVER_SSH_POOL_DISABLED
SERVER_SSH_CONNECT_TIMEOUT = int(os.getenv("DSTACK_SERVER_SSH_CONNECT_TIMEOUT", 3))

# Development settings

SQL_ECHO_ENABLED = os.getenv("DSTACK_SQL_ECHO_ENABLED") is not None

SERVER_PROFILING_ENABLED = os.getenv("DSTACK_SERVER_PROFILING_ENABLED") is not None

UPDATE_DEFAULT_PROJECT = os.getenv("DSTACK_UPDATE_DEFAULT_PROJECT") is not None
DO_NOT_UPDATE_DEFAULT_PROJECT = os.getenv("DSTACK_DO_NOT_UPDATE_DEFAULT_PROJECT") is not None
SKIP_GATEWAY_UPDATE = os.getenv("DSTACK_SKIP_GATEWAY_UPDATE") is not None
ENABLE_PROMETHEUS_METRICS = os.getenv("DSTACK_ENABLE_PROMETHEUS_METRICS") is not None


class JobNetworkMode(Enum):
    # "host" for multinode runs only, "bridge" otherwise. Opt-in new defaut
    HOST_FOR_MULTINODE_ONLY = 1
    # "bridge" if the job occupies only a part of the instance, "host" otherswise. Current default
    HOST_WHEN_POSSIBLE = 2
    # Always "bridge", even for multinode runs. Same as legacy DSTACK_FORCE_BRIDGE_NETWORK=true
    FORCED_BRIDGE = 3


DEFAULT_JOB_NETWORK_MODE = JobNetworkMode.HOST_WHEN_POSSIBLE
JOB_NETWORK_MODE = environ.get_enum(
    "DSTACK_SERVER_JOB_NETWORK_MODE",
    JobNetworkMode,
    value_type=int,
    default=DEFAULT_JOB_NETWORK_MODE,
)

ORPHAN_CLEANUP_INTERVAL_SECONDS = environ.get_int(
    "DSTACK_SERVER_ORPHAN_CLEANUP_INTERVAL_SECONDS", default=3600
)
DEFAULT_ORPHAN_CLEANUP_MODE = OrphanCleanupMode.REPORT
ORPHAN_CLEANUP_MODE = environ.get_enum(
    "DSTACK_SERVER_ORPHAN_CLEANUP_MODE", OrphanCleanupMode, default=DEFAULT_ORPHAN_CLEANUP_MODE
)
ORPHAN_CLEANUP_ENROLLMENT_INTERVAL_SECONDS = environ.get_int(
    "DSTACK_SERVER_ORPHAN_CLEANUP_ENROLLMENT_INTERVAL_SECONDS", default=600
)
"""Internal, e.g. for e2e tests"""

# Endpoint Controller (per-container static URLs via Cloudflare wildcard + gateway).
# Off by default so upstream service behavior is unchanged until enabled.
ENDPOINTS_ENABLED = os.getenv("DSTACK_SERVER_ENDPOINTS_ENABLED") is not None
ENDPOINT_DOMAIN = os.getenv("DSTACK_ENDPOINT_DOMAIN") or None
CF_ZONE_ID = os.getenv("DSTACK_CF_ZONE_ID") or None
CF_API_TOKEN = os.getenv("DSTACK_CF_API_TOKEN") or None
ENDPOINT_QUARANTINE_SECONDS = environ.get_int(
    "DSTACK_ENDPOINT_QUARANTINE_SECONDS", default=600
)
ENDPOINT_RESERVATION_SECONDS = environ.get_int(
    "DSTACK_ENDPOINT_RESERVATION_SECONDS", default=600
)
ENDPOINT_RECOVERY_GRACE_SECONDS = environ.get_int(
    "DSTACK_ENDPOINT_RECOVERY_GRACE_SECONDS", default=180
)

# Direct-Origin Endpoint Controller (exact Cloudflare DNS + host Caddy).
# Parallel to ENDPOINTS_ENABLED; off by default. Requires PostgreSQL.
DIRECT_ORIGINS_ENABLED = os.getenv("DSTACK_DIRECT_ORIGINS_ENABLED") is not None
DIRECT_ORIGIN_DOMAIN = os.getenv("DSTACK_DIRECT_ORIGIN_DOMAIN") or ENDPOINT_DOMAIN
DIRECT_ORIGIN_DNS_SOFT_LIMIT = environ.get_int(
    "DSTACK_DIRECT_ORIGIN_DNS_SOFT_LIMIT", default=150
)
DIRECT_ORIGIN_HEALTH_LOCAL_INTERVAL_SECONDS = environ.get_int(
    "DSTACK_DIRECT_ORIGIN_HEALTH_LOCAL_INTERVAL_SECONDS", default=30
)
DIRECT_ORIGIN_HEALTH_PUBLIC_INTERVAL_SECONDS = environ.get_int(
    "DSTACK_DIRECT_ORIGIN_HEALTH_PUBLIC_INTERVAL_SECONDS", default=60
)
DIRECT_ORIGIN_HEALTH_TIMEOUT_SECONDS = environ.get_int(
    "DSTACK_DIRECT_ORIGIN_HEALTH_TIMEOUT_SECONDS", default=5
)
DIRECT_ORIGIN_HEALTH_FAILURE_THRESHOLD = environ.get_int(
    "DSTACK_DIRECT_ORIGIN_HEALTH_FAILURE_THRESHOLD", default=3
)
DIRECT_ORIGIN_QUARANTINE_SECONDS = environ.get_int(
    "DSTACK_DIRECT_ORIGIN_QUARANTINE_SECONDS", default=600
)
# Host agent control URL template (SSH tunnel / local agent). Override per machine later.
DIRECT_ORIGIN_HOST_AGENT_BASE_URL = os.getenv(
    "DSTACK_DIRECT_ORIGIN_HOST_AGENT_BASE_URL", "http://127.0.0.1:7420"
)
# Cloudflare credentials reused from legacy endpoint controller when unset.
DIRECT_ORIGIN_CF_ZONE_ID = os.getenv("DSTACK_DIRECT_ORIGIN_CF_ZONE_ID") or CF_ZONE_ID
DIRECT_ORIGIN_CF_API_TOKEN = os.getenv("DSTACK_DIRECT_ORIGIN_CF_API_TOKEN") or CF_API_TOKEN
DIRECT_ORIGIN_PUBLIC_HEALTH_TIMEOUT = float(DIRECT_ORIGIN_HEALTH_TIMEOUT_SECONDS)

