"""Deterministic synthetic retail / logistics warehouse.

The schema is deliberately ordinary: orders, line items, products, customers,
shipments and FX rates. Every corruption in the catalogue is injected into this
raw layer, so realism of the *schema* matters more than realism of the values.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from pipebreak import config
from pipebreak.warehouse import pg

START = pd.Timestamp("2024-01-01")
END = pd.Timestamp("2024-09-30")

CURRENCIES = ["USD", "EUR", "GBP", "SGD", "INR"]
BASE_RATE = {"USD": 1.0, "EUR": 1.09, "GBP": 1.27, "SGD": 0.74, "INR": 0.012}
COUNTRY_CCY = {
    "US": "USD", "DE": "EUR", "FR": "EUR", "GB": "GBP",
    "SG": "SGD", "IN": "INR", "NL": "EUR",
}
CATEGORIES = ["Apparel", "Home", "Electronics", "Grocery", "Outdoor", "Beauty"]
CARRIERS = ["NORDEX", "SEALINK", "AIRBRIDGE", "METROPOST"]
SOURCES = ["web", "mobile", "partner_api"]


def _customers(rng: np.random.Generator, n: int) -> pd.DataFrame:
    countries = rng.choice(list(COUNTRY_CCY), size=n, p=[.34, .16, .11, .15, .09, .09, .06])
    signup = START - pd.to_timedelta(rng.integers(30, 1200, n), unit="D")
    return pd.DataFrame({
        "customer_id": np.arange(1, n + 1),
        "country": countries,
        "signup_date": signup.normalize(),
        "segment": rng.choice(["consumer", "smb", "enterprise"], n, p=[.7, .22, .08]),
    })


def _products(rng: np.random.Generator, n: int) -> pd.DataFrame:
    cost = np.round(rng.lognormal(2.4, 0.7, n), 2)
    return pd.DataFrame({
        "sku": [f"SKU-{i:05d}" for i in range(1, n + 1)],
        "category": rng.choice(CATEGORIES, n),
        "cost_usd": cost,
        "weight_kg": np.round(rng.gamma(2.0, 0.6, n) + 0.05, 3),
    })


def _fx(rng: np.random.Generator) -> pd.DataFrame:
    days = pd.date_range(START - pd.Timedelta(days=5), END + pd.Timedelta(days=5), freq="D")
    rows = []
    for ccy in CURRENCIES:
        base = BASE_RATE[ccy]
        walk = np.cumsum(rng.normal(0, 0.0015, len(days))) if ccy != "USD" else np.zeros(len(days))
        rows.append(pd.DataFrame({
            "currency": ccy,
            "rate_date": days,
            "rate_to_usd": np.round(base * (1 + walk), 6),
        }))
    return pd.concat(rows, ignore_index=True)


def _orders(rng: np.random.Generator, n: int, customers: pd.DataFrame) -> pd.DataFrame:
    cust = rng.integers(1, len(customers) + 1, n)
    country = customers.set_index("customer_id").loc[cust, "country"].to_numpy()
    span = int((END - START).days)
    # Mild weekly seasonality so daily aggregates are not flat.
    offsets = rng.integers(0, span, n)
    ts = START + pd.to_timedelta(offsets, unit="D") \
        + pd.to_timedelta(rng.integers(0, 86400, n), unit="s")
    return pd.DataFrame({
        "order_id": np.arange(1, n + 1),
        "customer_id": cust,
        "order_ts": ts,
        "status": rng.choice(["completed", "refunded", "cancelled"], n, p=[.88, .07, .05]),
        "currency": [COUNTRY_CCY[c] for c in country],
        "ship_country": country,
        "source_system": rng.choice(SOURCES, n, p=[.52, .34, .14]),
    })


def _order_items(rng: np.random.Generator, orders: pd.DataFrame,
                 products: pd.DataFrame) -> pd.DataFrame:
    counts = rng.integers(1, 5, len(orders))
    order_ids = np.repeat(orders["order_id"].to_numpy(), counts)
    m = len(order_ids)
    idx = rng.integers(0, len(products), m)
    cost = products["cost_usd"].to_numpy()[idx]
    markup = rng.uniform(1.25, 2.8, m)
    ccy = orders.set_index("order_id").loc[order_ids, "currency"].to_numpy()
    rate = np.array([BASE_RATE[c] for c in ccy])
    # unit_price is stated in the order's own currency.
    unit_price = np.round(cost * markup / rate, 2)
    return pd.DataFrame({
        "item_id": np.arange(1, m + 1),
        "order_id": order_ids,
        "sku": products["sku"].to_numpy()[idx],
        "quantity": rng.integers(1, 6, m),
        "unit_price": unit_price,
        "discount_pct": np.round(rng.choice([0, 0, 0, 5, 10, 15, 20], m) / 100, 3),
    })


def _shipments(rng: np.random.Generator, orders: pd.DataFrame,
               items: pd.DataFrame, products: pd.DataFrame) -> pd.DataFrame:
    shipped = orders[orders["status"] != "cancelled"].copy()
    weight = (items.merge(products[["sku", "weight_kg"]], on="sku")
              .assign(w=lambda d: d["weight_kg"] * d["quantity"])
              .groupby("order_id")["w"].sum())
    w = shipped["order_id"].map(weight).fillna(1.0).to_numpy()
    n = len(shipped)
    dispatch = shipped["order_ts"].to_numpy() + pd.to_timedelta(rng.integers(2, 48, n), unit="h")
    transit = rng.gamma(3.0, 18.0, n) + 6
    return pd.DataFrame({
        "shipment_id": np.arange(1, n + 1),
        "order_id": shipped["order_id"].to_numpy(),
        "carrier": rng.choice(CARRIERS, n, p=[.31, .27, .18, .24]),
        "dispatch_ts": dispatch,
        "delivery_ts": dispatch + pd.to_timedelta(transit.round(), unit="h"),
        "weight_kg": np.round(w, 3),
        "cost_usd": np.round(3.5 + w * rng.uniform(0.8, 1.9, n), 2),
    })


# Column types are declared rather than inferred. Money and measures are
# NUMERIC, as they would be in a real warehouse: arithmetic on them is exact,
# so a corruption that multiplies by 1000 is undone exactly by dividing by 1000
# and grading never depends on floating-point summation order.
SCHEMA: dict[str, list[tuple[str, str]]] = {
    "raw_customers": [("customer_id", "BIGINT"), ("country", "TEXT"),
                      ("signup_date", "DATE"), ("segment", "TEXT")],
    "raw_products": [("sku", "TEXT"), ("category", "TEXT"),
                     ("cost_usd", "NUMERIC"), ("weight_kg", "NUMERIC")],
    "raw_orders": [("order_id", "BIGINT"), ("customer_id", "BIGINT"),
                   ("order_ts", "TIMESTAMP"), ("status", "TEXT"),
                   ("currency", "TEXT"), ("ship_country", "TEXT"),
                   ("source_system", "TEXT")],
    "raw_order_items": [("item_id", "BIGINT"), ("order_id", "BIGINT"),
                        ("sku", "TEXT"), ("quantity", "INTEGER"),
                        ("unit_price", "NUMERIC"), ("discount_pct", "NUMERIC")],
    "raw_shipments": [("shipment_id", "BIGINT"), ("order_id", "BIGINT"),
                      ("carrier", "TEXT"), ("dispatch_ts", "TIMESTAMP"),
                      ("delivery_ts", "TIMESTAMP"), ("weight_kg", "NUMERIC"),
                      ("cost_usd", "NUMERIC")],
    "raw_fx_rates": [("currency", "TEXT"), ("rate_date", "DATE"),
                     ("rate_to_usd", "NUMERIC")],
}

# Plain lookup indexes on the join keys. Deliberately not unique and not
# primary keys: several incidents are duplicate loads, and a source system that
# enforced uniqueness could not have produced them.
INDEXES = [
    ("raw_orders", "order_id"), ("raw_orders", "customer_id"),
    ("raw_order_items", "order_id"), ("raw_order_items", "sku"),
    ("raw_products", "sku"), ("raw_shipments", "order_id"),
    ("raw_customers", "customer_id"),
]


def _cell(value, kind: str):
    """One value in the form COPY should receive it."""
    if value is None or (not isinstance(value, str) and pd.isna(value)):
        return None
    if kind == "NUMERIC":
        # repr() is the shortest string that round-trips the float, so 12.34
        # is loaded as exactly 12.34 rather than 12.339999999999999857...
        return repr(float(value))
    if kind in ("BIGINT", "INTEGER"):
        return int(value)
    if kind == "DATE":
        return pd.Timestamp(value).date()
    if kind == "TIMESTAMP":
        return pd.Timestamp(value).to_pydatetime()
    return str(value)


def _load(con, table: str, df: pd.DataFrame) -> None:
    columns = SCHEMA[table]
    if [c for c, _ in columns] != list(df.columns):
        raise RuntimeError(f"{table}: generator columns {list(df.columns)} do "
                           f"not match the declared schema")
    ddl = ", ".join(f"{name} {kind}" for name, kind in columns)
    con.execute(f"CREATE TABLE {table} ({ddl})")
    kinds = [kind for _, kind in columns]
    with con.cursor() as cur:
        with cur.copy(f"COPY {table} FROM STDIN") as copy:
            for row in df.itertuples(index=False, name=None):
                copy.write_row([_cell(v, k) for v, k in zip(row, kinds)])


def build(dbname: str | None = None, n_orders: int = 6000) -> str:
    """Create a pristine warehouse. Replaces any existing database."""
    dbname = dbname or pg.CLEAN

    rng = np.random.default_rng(config.SEED)
    customers = _customers(rng, 1800)
    products = _products(rng, 600)
    orders = _orders(rng, n_orders, customers)
    items = _order_items(rng, orders, products)
    shipments = _shipments(rng, orders, items, products)
    fx = _fx(rng)

    pg.ensure_roles()
    pg.create(dbname)
    with pg.connect(dbname) as con:
        for name, df in [
            ("raw_customers", customers), ("raw_products", products),
            ("raw_orders", orders), ("raw_order_items", items),
            ("raw_shipments", shipments), ("raw_fx_rates", fx),
        ]:
            _load(con, name, df)
        for table, column in INDEXES:
            con.execute(f"CREATE INDEX {table}_{column}_idx ON {table} ({column})")
        con.execute("ANALYZE")
        pg.grant(con)
    return dbname


def copy_clean(dest: str) -> str:
    """Clone the pristine warehouse into a task-specific database."""
    return pg.clone(pg.CLEAN, dest)
