"""Comparison of a live mart against the same mart in the reference database.

The reference is a frozen copy of the pristine warehouse, made once by
`pipebreak build` and never written to again.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache

import pandas as pd

from pipebreak import config
from pipebreak.warehouse import pg

ROUND = 2


@dataclass
class MartDiff:
    mart: str
    ok: bool
    jaccard: float
    rows_current: int
    rows_reference: int
    missing: int
    extra: int
    error: str = ""

    @property
    def exact(self) -> bool:
        return self.ok and self.jaccard >= 0.9999


def _normalise(df: pd.DataFrame) -> frozenset[tuple]:
    out = df.copy()
    for col in out.columns:
        if pd.api.types.is_float_dtype(out[col]):
            # Adding 0.0 folds -0.0 into 0.0, which would otherwise print
            # differently and count as a changed row.
            out[col] = out[col].round(ROUND) + 0.0
        out[col] = out[col].astype(str)
    return frozenset(map(tuple, out.itertuples(index=False, name=None)))


def _read(dbname: str, mart: str) -> pd.DataFrame:
    with pg.connect(dbname, read_only=True) as con:
        return pg.fetch_df(con, f"SELECT * FROM {mart}")


@lru_cache(maxsize=None)
def _reference(dbname: str, mart: str) -> tuple[tuple[str, ...], frozenset[tuple]]:
    """Columns and normalised rows of one reference mart.

    Cached because every comparison in a sweep reads the same five tables.
    `pipebreak build` clears it after regenerating the reference.
    """
    df = _read(dbname, mart)
    return tuple(df.columns), _normalise(df)


def clear_cache() -> None:
    _reference.cache_clear()


def compare_mart(dbname: str, mart: str,
                 reference: str | None = None) -> MartDiff:
    reference = reference or pg.REFERENCE
    try:
        ref_cols, b = _reference(reference, mart)
    except Exception as exc:  # noqa: BLE001
        return MartDiff(mart, False, 0.0, 0, 0, 0, 0, f"reference unreadable: {exc}")

    try:
        cur = _read(dbname, mart)
    except Exception as exc:  # noqa: BLE001
        # The model does not exist or will not scan: a total failure, not a diff.
        return MartDiff(mart, False, 0.0, 0, len(b), len(b), 0, str(exc).strip())

    if tuple(cur.columns) != ref_cols:
        return MartDiff(mart, False, 0.0, len(cur), len(b), len(b), len(cur),
                        "column set changed")

    a = _normalise(cur)
    inter = len(a & b)
    union = len(a | b) or 1
    return MartDiff(
        mart=mart, ok=True, jaccard=inter / union,
        rows_current=len(cur), rows_reference=len(b),
        missing=len(b - a), extra=len(a - b),
    )


def compare_all(dbname: str,
                reference: str | None = None) -> dict[str, MartDiff]:
    return {m: compare_mart(dbname, m, reference) for m in config.MARTS}
