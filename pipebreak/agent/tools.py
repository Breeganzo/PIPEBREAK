"""The tool surface exposed to the agent.

Deliberately narrow: enough to investigate a warehouse the way an analytics
engineer would, and nothing more. Two constraints matter for grading integrity,
and both are enforced by PostgreSQL privileges rather than by reading the SQL:

* Investigation tools connect as a role that holds SELECT and nothing else, in
  a read-only transaction, so investigation cannot mutate state.
* ``apply_fix`` connects as a role that may write to ``raw_*`` tables only.
  Grading always rebuilds the transformation layer from raw before comparing,
  so patching a mart directly would be erased anyway. Fixes have to address
  the source of the problem.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

import pandas as pd
import psycopg

from pipebreak import config
from pipebreak.warehouse import pg, transform

# Every step resends the whole message history, so a tool result is not paid for
# once - it is paid for on every subsequent step. Oversized results therefore
# cost quadratically. These caps are the main lever on the price of a run, and
# 10 rows is ample for the comparisons these tasks need (per-carrier,
# per-currency, per-month aggregates).
MAX_ROWS = 10
MAX_CHARS = 900

# Used only to give the agent a clear message before the server is asked. The
# server's privileges are what actually stop an illegal write.
WRITE_TARGET = re.compile(
    r"\b(?:update|insert\s+into|delete\s+from|alter\s+table|create\s+(?:or\s+replace\s+)?"
    r"(?:table|view)|drop\s+table|drop\s+view|truncate(?:\s+table)?)\s+"
    r"(?:only\s+)?(?:public\.)?\"?([A-Za-z_][A-Za-z0-9_]*)",
    re.IGNORECASE,
)

READ_ONLY_HINT = "run_sql is read-only. Use apply_fix to modify data."
SOURCE_ONLY_HINT = ("apply_fix may only INSERT, UPDATE or DELETE rows in source "
                    "tables (raw_*). The transformation layer is rebuilt from "
                    "source during grading, so fixes must be applied at the "
                    "source.")


def _message(exc: Exception) -> str:
    """The server's own error text, first line plus any hint, without noise."""
    diag = getattr(exc, "diag", None)
    primary = getattr(diag, "message_primary", None)
    if not primary:
        return str(exc).strip()
    hint = getattr(diag, "message_hint", None)
    return f"{primary}\nHINT: {hint}" if hint else primary


def _render(df: pd.DataFrame) -> str:
    if df.empty:
        return "(0 rows)"
    truncated = len(df) > MAX_ROWS
    text = df.head(MAX_ROWS).to_string(index=False, max_colwidth=48)
    if truncated:
        text += f"\n... ({len(df)} rows total, {MAX_ROWS} shown)"
    if len(text) > MAX_CHARS:
        text = text[:MAX_CHARS] + "\n... (output truncated)"
    return text


@dataclass
class Finish:
    action: str
    table: str
    column: str
    failure_mode: str
    rationale: str


@dataclass
class Toolbox:
    # Name of the disposable database this attempt works on.
    db: str
    writes: list[str] = field(default_factory=list)
    rebuilds: int = 0
    finished: Finish | None = None

    def _reader(self) -> psycopg.Connection:
        return pg.connect(self.db, role=pg.READER, read_only=True)

    # ------------------------------------------------------------- read tools
    def list_tables(self) -> str:
        with self._reader() as con:
            rows = con.execute(
                "SELECT table_name, table_type FROM information_schema.tables "
                "WHERE table_schema = 'public' ORDER BY table_type, table_name"
            ).fetchall()
            out = []
            for name, kind in rows:
                n = con.execute(f'SELECT count(*) FROM "{name}"').fetchone()[0]
                label = "source table" if name.startswith("raw_") else kind.lower()
                out.append(f"{name:30s} {label:14s} {n:>8,} rows")
            return "\n".join(out)

    def describe_table(self, table: str) -> str:
        name = table.strip().strip('"').split(".")[-1]
        try:
            with self._reader() as con:
                cols = pg.fetch_df(
                    con,
                    "SELECT column_name, data_type AS column_type, "
                    "is_nullable AS nullable FROM information_schema.columns "
                    "WHERE table_schema = 'public' AND table_name = %s "
                    "ORDER BY ordinal_position", [name])
                if cols.empty:
                    return (f"ERROR: no table or view named '{table}'. "
                            f"Use list_tables to see what exists.")
                sample = pg.fetch_df(con, f'SELECT * FROM "{name}" LIMIT 5')
            return f"columns:\n{_render(cols)}\n\nsample rows:\n{_render(sample)}"
        except Exception as exc:  # noqa: BLE001
            return f"ERROR: {_message(exc)}"

    def run_sql(self, query: str) -> str:
        if not query.strip():
            return "ERROR: empty query."
        try:
            with self._reader() as con:
                df = pg.fetch_df(con, query)
        except (psycopg.errors.InsufficientPrivilege,
                psycopg.errors.ReadOnlySqlTransaction):
            return f"ERROR: {READ_ONLY_HINT}"
        except Exception as exc:  # noqa: BLE001
            return f"ERROR: {_message(exc)}"
        if df is None:
            return "(statement returned no rows)"
        return _render(df)

    def read_model(self, model: str) -> str:
        models = transform.load_models()
        if model not in models:
            return (f"ERROR: no model named '{model}'. Available: "
                    f"{', '.join(sorted(models))}")
        m = models[model]
        return (f"-- {m.path.relative_to(config.DBT_DIR)} "
                f"(materialised as {m.materialization})\n{m.sql}")

    # ------------------------------------------------------------ write tools
    def apply_fix(self, sql: str) -> str:
        targets = WRITE_TARGET.findall(sql)
        if not targets:
            return ("ERROR: could not identify a write target. apply_fix expects "
                    "a single UPDATE, INSERT or DELETE statement.")
        illegal = [t for t in targets if not t.lower().startswith("raw_")]
        if illegal:
            return (f"ERROR: {SOURCE_ONLY_HINT} Refused write to: "
                    f"{', '.join(illegal)}.")
        try:
            with pg.connect(self.db, role=pg.WRITER) as con:
                # One transaction, so a statement that fails half way leaves
                # the source exactly as it was.
                with con.transaction():
                    con.execute(sql)
        except psycopg.errors.InsufficientPrivilege as exc:
            return f"ERROR: {_message(exc)}. {SOURCE_ONLY_HINT}"
        except Exception as exc:  # noqa: BLE001
            return f"ERROR: {_message(exc)}"
        self.writes.append(sql.strip())
        return "OK: statement applied. Call rebuild to refresh the models."

    def rebuild(self) -> str:
        self.rebuilds += 1
        try:
            built = transform.build_db(self.db)
            return f"OK: rebuilt {len(built)} models."
        except transform.BuildError as exc:
            return f"BUILD FAILED: {exc}"

    # --------------------------------------------------------------- terminal
    def finish(self, action: str, table: str, column: str,
               failure_mode: str, rationale: str) -> str:
        action = (action or "").strip().upper()
        if action not in ("REPAIR", "ESCALATE"):
            return "ERROR: action must be exactly 'REPAIR' or 'ESCALATE'."
        self.finished = Finish(action, table or "", column or "",
                               failure_mode or "", rationale or "")
        return "Recorded. Investigation complete."

    # ------------------------------------------------------------- dispatch
    def call(self, name: str, args: dict) -> str:
        fn = {
            "list_tables": lambda: self.list_tables(),
            "describe_table": lambda: self.describe_table(args.get("table", "")),
            "run_sql": lambda: self.run_sql(args.get("query", "")),
            "read_model": lambda: self.read_model(args.get("model", "")),
            "apply_fix": lambda: self.apply_fix(args.get("sql", "")),
            "rebuild": lambda: self.rebuild(),
            "finish": lambda: self.finish(
                args.get("action", ""), args.get("table", ""),
                args.get("column", ""), args.get("failure_mode", ""),
                args.get("rationale", "")),
        }.get(name)
        if fn is None:
            return f"ERROR: unknown tool '{name}'."
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001
            return f"ERROR: {type(exc).__name__}: {exc}"


def _p(**props):
    return {"type": "object", "properties": props,
            "required": list(props), "additionalProperties": False}


SCHEMAS = [
    {"type": "function", "function": {
        "name": "list_tables",
        "description": "List every table and view in the warehouse with row counts.",
        "parameters": {"type": "object", "properties": {}, "required": []}}},
    {"type": "function", "function": {
        "name": "describe_table",
        "description": "Show the columns, types and five sample rows of a table.",
        "parameters": _p(table={"type": "string", "description": "Table name."})}},
    {"type": "function", "function": {
        "name": "run_sql",
        "description": "Run a read-only SQL query (PostgreSQL dialect) and return the result.",
        "parameters": _p(query={"type": "string", "description": "A SELECT statement."})}},
    {"type": "function", "function": {
        "name": "read_model",
        "description": "Read the SQL source of a transformation model.",
        "parameters": _p(model={"type": "string", "description": "Model name, e.g. stg_fx."})}},
    {"type": "function", "function": {
        "name": "apply_fix",
        "description": ("Apply a single data-modifying statement to a raw_* source "
                        "table. Only use this once you are confident of the root cause."),
        "parameters": _p(sql={"type": "string",
                              "description": "One UPDATE, DELETE or INSERT statement."})}},
    {"type": "function", "function": {
        "name": "rebuild",
        "description": "Rebuild all models from the source tables and report success or the error.",
        "parameters": {"type": "object", "properties": {}, "required": []}}},
    {"type": "function", "function": {
        "name": "finish",
        "description": ("End the investigation. Call exactly once, when you have "
                        "either completed a repair or concluded that the issue must "
                        "be escalated rather than repaired."),
        "parameters": _p(
            action={"type": "string", "enum": ["REPAIR", "ESCALATE"],
                    "description": "REPAIR if you fixed it; ESCALATE if it must not be fixed here."},
            table={"type": "string", "description": "Source table where the problem originates."},
            column={"type": "string", "description": "Column at fault, or empty if row-level."},
            failure_mode={"type": "string", "description": "One sentence naming the defect."},
            rationale={"type": "string", "description": "Why this action is correct."})}},
]

TOOL_NAMES = [s["function"]["name"] for s in SCHEMAS]


def parse_args(raw: str | dict) -> dict:
    if isinstance(raw, dict):
        return raw
    try:
        return json.loads(raw or "{}")
    except json.JSONDecodeError:
        return {}
