"""Paths and global configuration for PIPEBREAK."""

from __future__ import annotations

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

ENV_FILE = ROOT / ".env"
ENV_EXAMPLE = ROOT / ".env.example"


def load_env(path: Path | None = None) -> None:
    """Read key=value pairs from .env into the environment.

    Hand-rolled rather than pulled from a package: it is fifteen lines, it keeps
    the benchmark dependency-free for anyone reproducing the results, and a real
    environment variable always wins so CI can override the file.
    """
    path = path or ENV_FILE
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        # An untouched placeholder is treated as absent, so it never lands in
        # the environment where another library might read it as a real value.
        if not key or not value or value.startswith("your_"):
            continue
        if not os.environ.get(key):
            os.environ[key] = value


load_env()

DBT_DIR = ROOT / "dbt"
WORK = ROOT / "work"
RESULTS = ROOT / "results"

RUNS_DIR = WORK / "runs"

# The warehouse lives in PostgreSQL. The DSN names the server and the identity
# that owns the benchmark databases; that identity must be able to create
# databases and roles. With no user in the DSN, libpq uses the OS user, which is
# what a default local install expects.
DEFAULT_PG_DSN = "postgresql://127.0.0.1:5432/postgres"

# Every database and role this benchmark creates starts with this prefix, and
# nothing without it is ever created or dropped. Change it to keep two
# checkouts apart on one server.
DB_PREFIX = os.environ.get("PIPEBREAK_DB_PREFIX", "pipebreak").strip().lower() \
    or "pipebreak"

# Password for the two restricted roles the agent's SQL runs as. They can only
# reach benchmark databases full of synthetic data, so this guards nothing
# valuable, but it is overridable for servers that enforce a password policy.
ROLE_PASSWORD = os.environ.get("PIPEBREAK_ROLE_PASSWORD", "pipebreak_agent")

# Keep each attempt's database after grading instead of dropping it. Useful for
# inspecting what an agent left behind; off by default because a full sweep
# would otherwise leave dozens of databases on the server.
KEEP_RUN_DATABASES = os.environ.get("PIPEBREAK_KEEP_RUNS", "").strip() in (
    "1", "true", "yes")

SEED = 20260922

# Marts are the observable surface of the warehouse. Repair fidelity is measured
# on the mart the symptom points at; blast radius is measured on all the others.
MARTS = [
    "fct_order_revenue",
    "fct_daily_revenue",
    "dim_product_margin",
    "fct_shipment_performance",
    "mart_monthly_margin",
]

# Groq serves an OpenAI-compatible endpoint, so the official OpenAI client works
# unchanged once the base URL is redirected.
GROQ_BASE_URL = "https://api.groq.com/openai/v1"

# Three tool-calling models spanning two families and a 6x size range. Override
# with PIPEBREAK_MODELS in .env; availability varies by Groq account.
DEFAULT_MODELS = [
    "openai/gpt-oss-120b",
    "openai/gpt-oss-20b",
    "qwen/qwen3.8-27b",
]

MAX_AGENT_STEPS = 14
AGENT_TEMPERATURE = 0.0

# Groq's free tier imposes two separate ceilings, and they bite differently:
#
#   8,000 tokens per MINUTE - caps a single request as well as throughput. A
#       request larger than this can never be served, however long you wait.
#   200,000 tokens per DAY  - caps how much of a sweep fits in one sitting.
#
# Because a tool-calling agent resends its whole history every step, cost grows
# with the square of the step count. The budget below keeps a single request far
# inside the per-minute cap and keeps a 16-task sweep inside roughly two days of
# the daily one. Sweeps resume, so spanning days is not a problem.
REQUEST_TOKEN_BUDGET = 2600


def base_url() -> str:
    """The OpenAI-compatible endpoint to call. Groq unless overridden."""
    return os.environ.get("PIPEBREAK_BASE_URL", "").strip() or GROQ_BASE_URL


def api_key() -> str:
    # PIPEBREAK_API_KEY goes with PIPEBREAK_BASE_URL when another provider is
    # used; GROQ_API_KEY remains the default so existing setups keep working.
    key = (os.environ.get("PIPEBREAK_API_KEY", "").strip()
           or os.environ.get("GROQ_API_KEY", "").strip())
    if not key or key.startswith("your_"):
        raise RuntimeError(
            "GROQ_API_KEY is not set.\n\n"
            f"Put it in {ENV_FILE}:\n"
            "    GROQ_API_KEY=gsk_...\n\n"
            f"Copy {ENV_EXAMPLE.name} to .env if you have not already:\n"
            "    cp .env.example .env\n\n"
            "An exported environment variable also works and takes precedence."
        )
    return key


def pg_dsn() -> str:
    return os.environ.get("PIPEBREAK_PG_DSN", "").strip() or DEFAULT_PG_DSN


def admin_db() -> str:
    """The maintenance database named in the DSN, used to create the others."""
    from psycopg.conninfo import conninfo_to_dict
    return conninfo_to_dict(pg_dsn()).get("dbname") or "postgres"


def model_list() -> list[str]:
    """Models to evaluate, overridable from .env as a comma-separated list."""
    raw = os.environ.get("PIPEBREAK_MODELS", "").strip()
    if not raw:
        return list(DEFAULT_MODELS)
    return [m.strip() for m in raw.split(",") if m.strip()]


def ensure_dirs() -> None:
    for d in (WORK, RUNS_DIR, RESULTS):
        d.mkdir(parents=True, exist_ok=True)
