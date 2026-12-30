"""PostgreSQL plumbing: connections, roles and disposable databases.

Every warehouse the benchmark touches is its own database on one server:

  <prefix>_clean        the pristine warehouse, rebuilt by `pipebreak build`
  <prefix>_reference    a frozen copy of it; ground truth for grading
  <prefix>_task_<id>    the clean warehouse with exactly one corruption applied
  <prefix>_run_<...>    a disposable copy of a task, one per attempt

Copies are made with ``CREATE DATABASE ... TEMPLATE``, which is the server's
own file-level clone, so a run can never leak into the task it was copied from.

Three identities connect, and the split is the point:

  admin    whoever PIPEBREAK_PG_DSN authenticates as. Owns everything, builds
           the models, grades.
  reader   SELECT only. Everything the agent runs through its investigation
           tools goes through this role.
  writer   SELECT everywhere, INSERT/UPDATE/DELETE/TRUNCATE on raw_* only. The
           agent's apply_fix goes through this role.

The agent's SQL is model-generated and untrusted. Confining it with database
privileges, rather than by inspecting the SQL text, means there is nothing to
bypass: a statement the role may not run is refused by the server.
"""

from __future__ import annotations

import re
import time
from typing import Iterable

import pandas as pd
import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg.types.numeric import FloatLoader

from pipebreak import config

ADMIN = "admin"
READER = "reader"
WRITER = "writer"

# A model-generated query that never returns must not hang a sweep.
STATEMENT_TIMEOUT = "30s"

_IDENT = re.compile(r"^[a-z_][a-z0-9_]*$")


class DatabaseError(RuntimeError):
    """The server refused something the harness itself asked for."""


def role_name(role: str) -> str:
    return f"{config.DB_PREFIX}_{role}"


def db_name(*parts: str) -> str:
    """A legal, prefixed database name built from arbitrary labels."""
    body = "_".join(re.sub(r"[^a-z0-9]+", "_", p.lower()).strip("_") for p in parts)
    name = f"{config.DB_PREFIX}_{body}"
    if len(name) > 63:  # PostgreSQL's identifier limit
        import hashlib
        digest = hashlib.sha1(name.encode()).hexdigest()[:8]
        name = f"{name[:54]}_{digest}"
    return name


CLEAN = db_name("clean")
REFERENCE = db_name("reference")


def _owned(name: str) -> str:
    """Refuse to create or drop anything outside this benchmark's namespace.

    The server is usually shared with unrelated databases, so a bug here must
    not be able to reach them.
    """
    if not _IDENT.match(name) or not name.startswith(f"{config.DB_PREFIX}_"):
        raise DatabaseError(f"refusing to touch database '{name}': not a "
                            f"{config.DB_PREFIX}_* database")
    return name


def connect(dbname: str, role: str = ADMIN,
            read_only: bool = False) -> psycopg.Connection:
    """Open an autocommit connection to one database as one identity."""
    overrides: dict = {"dbname": dbname, "connect_timeout": 10,
                       "application_name": "pipebreak"}
    if role != ADMIN:
        overrides["user"] = role_name(role)
        overrides["password"] = config.ROLE_PASSWORD
    try:
        con = psycopg.connect(make_conninfo(config.pg_dsn(), **overrides),
                              autocommit=True)
    except psycopg.OperationalError as exc:
        raise DatabaseError(
            f"cannot connect to PostgreSQL database '{dbname}' as {role}: "
            f"{str(exc).strip()}\n\nCheck that the server is running and that "
            f"PIPEBREAK_PG_DSN in .env points at it. If the databases do not "
            f"exist yet, run:  python -m pipebreak build"
        ) from exc
    # NUMERIC comes back as float, not Decimal, so results print the way an
    # analyst expects and comparison does not depend on a column's scale.
    con.adapters.register_loader("numeric", FloatLoader)
    if read_only:
        con.read_only = True
    return con


def fetch_df(con: psycopg.Connection, query: str,
             params: Iterable | None = None) -> pd.DataFrame | None:
    """Run a query and return its rows, or None if it returns no result set."""
    with con.cursor() as cur:
        cur.execute(query, params)
        if cur.description is None:
            return None
        cols = [d.name for d in cur.description]
        return pd.DataFrame(cur.fetchall(), columns=cols)


# ------------------------------------------------------------------ databases
def exists(name: str) -> bool:
    with connect(config.admin_db()) as con:
        return con.execute("SELECT 1 FROM pg_database WHERE datname = %s",
                           [name]).fetchone() is not None


def drop(name: str) -> None:
    _owned(name)
    with connect(config.admin_db()) as con:
        con.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(
            sql.Identifier(name)))


def create(name: str, template: str | None = None) -> None:
    """Create a database, replacing any existing one of the same name."""
    _owned(name)
    if template is not None:
        _owned(template)
    drop(name)
    stmt = sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name))
    if template is not None:
        stmt += sql.SQL(" TEMPLATE {}").format(sql.Identifier(template))

    # A template cannot be copied while any session is connected to it, and
    # models are swept in parallel processes that grade against the same task
    # database. Those connections last milliseconds, so wait them out.
    delay = 0.2
    for attempt in range(12):
        try:
            with connect(config.admin_db()) as con:
                con.execute(stmt)
            return
        except psycopg.errors.ObjectInUse as exc:
            if attempt == 11:
                raise DatabaseError(f"could not copy '{template}': "
                                    f"{str(exc).strip()}") from exc
            time.sleep(delay)
            delay = min(2.0, delay * 1.5)


def clone(source: str, dest: str) -> str:
    create(dest, template=source)
    return dest


def list_databases(kind: str = "") -> list[str]:
    """Benchmark databases on the server, optionally only one kind (e.g. 'run')."""
    prefix = f"{config.DB_PREFIX}_{kind}" if kind else f"{config.DB_PREFIX}_"
    with connect(config.admin_db()) as con:
        rows = con.execute(
            "SELECT datname FROM pg_database WHERE starts_with(datname, %s) "
            "ORDER BY datname", [prefix]).fetchall()
    return [r[0] for r in rows]


def in_use(name: str) -> bool:
    """True if any session is connected to the database right now."""
    with connect(config.admin_db()) as con:
        return con.execute("SELECT 1 FROM pg_stat_activity WHERE datname = %s "
                           "LIMIT 1", [name]).fetchone() is not None


# ---------------------------------------------------------------------- roles
def ensure_roles() -> None:
    """Create the two agent roles if they are missing. Idempotent."""
    with connect(config.admin_db()) as con:
        for role in (READER, WRITER):
            name = role_name(role)
            ident = sql.Identifier(name)
            found = con.execute("SELECT 1 FROM pg_roles WHERE rolname = %s",
                                [name]).fetchone()
            verb = "ALTER" if found else "CREATE"
            con.execute(sql.SQL(
                verb + " ROLE {} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE "
                "PASSWORD {}").format(ident, sql.Literal(config.ROLE_PASSWORD)))
            con.execute(sql.SQL("ALTER ROLE {} SET statement_timeout = {}").format(
                ident, sql.Literal(STATEMENT_TIMEOUT)))


def grant(con: psycopg.Connection) -> None:
    """Apply the agent privileges inside one database.

    Called after every build, because rebuilding drops and recreates the
    models and a new table starts with no grants.
    """
    reader = sql.Identifier(role_name(READER))
    writer = sql.Identifier(role_name(WRITER))
    con.execute(sql.SQL("REVOKE CREATE ON SCHEMA public FROM PUBLIC"))
    con.execute(sql.SQL("GRANT USAGE ON SCHEMA public TO {}, {}").format(
        reader, writer))
    con.execute(sql.SQL(
        "GRANT SELECT ON ALL TABLES IN SCHEMA public TO {}, {}").format(
            reader, writer))
    raw = con.execute(
        "SELECT table_name FROM information_schema.tables "
        "WHERE table_schema = 'public' AND table_type = 'BASE TABLE' "
        "AND table_name LIKE 'raw\\_%'").fetchall()
    for (table,) in raw:
        con.execute(sql.SQL(
            "GRANT INSERT, UPDATE, DELETE, TRUNCATE ON {} TO {}").format(
                sql.Identifier(table), writer))
