from collections import defaultdict, deque
from contextlib import asynccontextmanager, contextmanager
from datetime import date as Date
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
import sqlite3
from typing import Literal

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field


BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = BASE_DIR / "data" / "management.db"
TEMPLATE_PATH = BASE_DIR / "templates" / "index.html"
CENT = Decimal("0.01")


class PurchaseInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    purchase_date: Date
    product_name: str = Field(min_length=1, max_length=100)
    qty: int = Field(gt=0, le=100_000)
    unit_cost: Decimal = Field(gt=0, max_digits=12, decimal_places=2)


class SaleInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    sale_date: Date
    marketplace: Literal["Ozon", "Wildberries"]
    product_name: str = Field(min_length=1, max_length=100)
    qty: int = Field(gt=0, le=100_000)
    unit_price: Decimal = Field(gt=0, max_digits=12, decimal_places=2)
    commission: Decimal = Field(default=Decimal("0"), ge=0, max_digits=12, decimal_places=2)
    logistics: Decimal = Field(default=Decimal("0"), ge=0, max_digits=12, decimal_places=2)
    ads: Decimal = Field(default=Decimal("0"), ge=0, max_digits=12, decimal_places=2)


class InsufficientStock(ValueError):
    pass


def to_minor(value: Decimal) -> int:
    return int((value.quantize(CENT, rounding=ROUND_HALF_UP) * 100).to_integral_value())


def calc_margin_percent(profit_cents: int, revenue_cents: int) -> float:
    if not revenue_cents:
        return 0.0
    margin = (Decimal(profit_cents) * Decimal(100) / Decimal(revenue_cents)).quantize(
        CENT, rounding=ROUND_HALF_UP
    )
    return float(margin)


@contextmanager
def connect(db_path: Path):
    connection = sqlite3.connect(db_path, timeout=5)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA busy_timeout = 5000")
    try:
        yield connection
        connection.commit()
    except BaseException:
        connection.rollback()
        raise
    finally:
        connection.close()


def seed_demo_data(db: sqlite3.Connection) -> None:
    db.executemany("INSERT INTO products (name) VALUES (?)", [("Товар А",), ("Товар Б",)])
    products = {row["name"]: row["id"] for row in db.execute("SELECT id, name FROM products")}
    db.executemany(
        "INSERT INTO marketplace_skus (product_id, marketplace, external_sku) VALUES (?, ?, ?)",
        [
            (products["Товар А"], "Ozon", "DEMO-A-OZON"),
            (products["Товар А"], "Wildberries", "DEMO-A-WB"),
            (products["Товар Б"], "Ozon", "DEMO-B-OZON"),
            (products["Товар Б"], "Wildberries", "DEMO-B-WB"),
        ],
    )
    db.executemany(
        "INSERT INTO purchases (purchase_date, product_id, qty, unit_cost_cents) VALUES (?, ?, ?, ?)",
        [
            ("2026-12-01", products["Товар А"], 1, 80_000),
            ("2026-12-03", products["Товар А"], 3, 100_000),
            ("2026-12-04", products["Товар Б"], 5, 60_000),
        ],
    )
    db.executemany(
        """INSERT INTO sales
            (sale_date, marketplace, product_id, qty, unit_price_cents,
             commission_cents, logistics_cents, ads_cents)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        [
            ("2026-12-05", "Ozon", products["Товар А"], 2, 150_000, 30_000, 10_000, 15_000),
            ("2026-12-06", "Wildberries", products["Товар А"], 1, 150_000, 15_000, 5_000, 10_000),
            ("2026-12-07", "Ozon", products["Товар Б"], 2, 120_000, 24_000, 12_000, 8_000),
        ],
    )
    refresh_fifo_allocations(db)


def initialize_database(db_path: Path) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with connect(db_path) as db:
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS products (
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL UNIQUE
            );
            CREATE TABLE IF NOT EXISTS marketplace_skus (
                id INTEGER PRIMARY KEY,
                product_id INTEGER NOT NULL REFERENCES products(id),
                marketplace TEXT NOT NULL,
                external_sku TEXT NOT NULL,
                UNIQUE (marketplace, external_sku),
                UNIQUE (product_id, marketplace)
            );
            CREATE TABLE IF NOT EXISTS purchases (
                id INTEGER PRIMARY KEY,
                purchase_date TEXT NOT NULL,
                product_id INTEGER NOT NULL REFERENCES products(id),
                qty INTEGER NOT NULL CHECK (qty > 0),
                unit_cost_cents INTEGER NOT NULL CHECK (unit_cost_cents > 0)
            );
            CREATE TABLE IF NOT EXISTS sales (
                id INTEGER PRIMARY KEY,
                sale_date TEXT NOT NULL,
                marketplace TEXT NOT NULL CHECK (marketplace IN ('Ozon', 'Wildberries')),
                product_id INTEGER NOT NULL REFERENCES products(id),
                qty INTEGER NOT NULL CHECK (qty > 0),
                unit_price_cents INTEGER NOT NULL CHECK (unit_price_cents > 0),
                commission_cents INTEGER NOT NULL DEFAULT 0 CHECK (commission_cents >= 0),
                logistics_cents INTEGER NOT NULL DEFAULT 0 CHECK (logistics_cents >= 0),
                ads_cents INTEGER NOT NULL DEFAULT 0 CHECK (ads_cents >= 0)
            );
            CREATE TABLE IF NOT EXISTS sale_fifo_allocations (
                sale_id INTEGER NOT NULL REFERENCES sales(id) ON DELETE CASCADE,
                purchase_id INTEGER NOT NULL REFERENCES purchases(id),
                qty INTEGER NOT NULL CHECK (qty > 0),
                unit_cost_cents INTEGER NOT NULL CHECK (unit_cost_cents > 0),
                PRIMARY KEY (sale_id, purchase_id)
            );
            CREATE INDEX IF NOT EXISTS idx_purchases_date_product
                ON purchases (purchase_date, product_id);
            CREATE INDEX IF NOT EXISTS idx_sales_date_product
                ON sales (sale_date, product_id);
            """
        )
        if db.execute("SELECT COUNT(*) FROM products").fetchone()[0]:
            refresh_fifo_allocations(db)
            return

        seed_demo_data(db)


def calculate_fifo(db: sqlite3.Connection, through_date: str | None = None):
    products = {row["id"]: row["name"] for row in db.execute("SELECT id, name FROM products")}
    purchases = db.execute(
        "SELECT id, purchase_date AS event_date, product_id, qty, unit_cost_cents FROM purchases"
    ).fetchall()
    sales = db.execute(
        "SELECT id, sale_date AS event_date, product_id, qty FROM sales"
    ).fetchall()
    events = [(row["event_date"], 0, row["id"], "purchase", row) for row in purchases]
    events += [(row["event_date"], 1, row["id"], "sale", row) for row in sales]
    events.sort(key=lambda event: event[:3])

    lots = defaultdict(deque)
    sale_costs = {}
    for event_date, _, _, event_type, row in events:
        if through_date is not None and event_date > through_date:
            break
        product_id = row["product_id"]
        if event_type == "purchase":
            lots[product_id].append(
                {"purchase_id": row["id"], "qty": row["qty"], "unit_cost_cents": row["unit_cost_cents"]}
            )
            continue

        remaining = row["qty"]
        allocations = []
        cogs_cents = 0
        while remaining:
            if not lots[product_id]:
                raise InsufficientStock(
                    f"Недостаточно остатка товара «{products[product_id]}» на дату {event_date}"
                )
            lot = lots[product_id][0]
            allocated = min(remaining, lot["qty"])
            allocation_cost = allocated * lot["unit_cost_cents"]
            allocations.append(
                {
                    "purchase_id": lot["purchase_id"],
                    "qty": allocated,
                    "unit_cost_cents": lot["unit_cost_cents"],
                    "total_cost_cents": allocation_cost,
                }
            )
            cogs_cents += allocation_cost
            remaining -= allocated
            lot["qty"] -= allocated
            if lot["qty"] == 0:
                lots[product_id].popleft()
        sale_costs[row["id"]] = {"cogs_cents": cogs_cents, "allocations": allocations}

    inventory = []
    for product_id, product_lots in lots.items():
        for lot in product_lots:
            inventory.append(
                {
                    "product_id": product_id,
                    "product_name": products[product_id],
                    "qty": lot["qty"],
                    "unit_cost_cents": lot["unit_cost_cents"],
                    "value_cents": lot["qty"] * lot["unit_cost_cents"],
                    "purchase_id": lot["purchase_id"],
                }
            )
    return sale_costs, inventory


def refresh_fifo_allocations(db: sqlite3.Connection) -> None:
    sale_costs, _ = calculate_fifo(db)
    db.execute("DELETE FROM sale_fifo_allocations")
    db.executemany(
        """INSERT INTO sale_fifo_allocations (sale_id, purchase_id, qty, unit_cost_cents)
           VALUES (?, ?, ?, ?)""",
        [
            (sale_id, allocation["purchase_id"], allocation["qty"], allocation["unit_cost_cents"])
            for sale_id, details in sale_costs.items()
            for allocation in details["allocations"]
        ],
    )


def operation_bounds(db: sqlite3.Connection) -> tuple[str | None, str | None]:
    row = db.execute(
        """SELECT MIN(event_date), MAX(event_date) FROM (
            SELECT purchase_date AS event_date FROM purchases
            UNION ALL SELECT sale_date AS event_date FROM sales
        )"""
    ).fetchone()
    return row[0], row[1]


def build_dashboard(db: sqlite3.Connection, date_from: str | None, date_to: str | None) -> dict:
    sale_costs, inventory = calculate_fifo(db, date_to)
    sales = db.execute(
        """SELECT s.*, p.name AS product_name FROM sales s
           JOIN products p ON p.id = s.product_id
           WHERE (? IS NULL OR s.sale_date >= ?) AND (? IS NULL OR s.sale_date <= ?)
           ORDER BY s.sale_date DESC, s.id DESC""",
        (date_from, date_from, date_to, date_to),
    ).fetchall()
    purchases = db.execute(
        """SELECT p.id, p.purchase_date, p.qty, p.unit_cost_cents, pr.name AS product_name
           FROM purchases p JOIN products pr ON pr.id = p.product_id
           WHERE (? IS NULL OR p.purchase_date >= ?) AND (? IS NULL OR p.purchase_date <= ?)
           ORDER BY p.purchase_date DESC, p.id DESC""",
        (date_from, date_from, date_to, date_to),
    ).fetchall()

    totals = {key: 0 for key in ("revenue_cents", "cogs_cents", "commission_cents", "logistics_cents", "ads_cents")}
    product_stats = defaultdict(lambda: {key: 0 for key in ("qty", "revenue_cents", "cogs_cents", "expenses_cents", "profit_cents")})
    marketplace_stats = defaultdict(lambda: {key: 0 for key in ("qty", "revenue_cents", "expenses_cents", "commission_cents", "logistics_cents", "ads_cents", "profit_cents")})
    sale_rows = []
    for sale in sales:
        cost = sale_costs[sale["id"]]
        revenue = sale["qty"] * sale["unit_price_cents"]
        expenses = sale["commission_cents"] + sale["logistics_cents"] + sale["ads_cents"]
        profit = revenue - cost["cogs_cents"] - expenses
        totals["revenue_cents"] += revenue
        totals["cogs_cents"] += cost["cogs_cents"]
        totals["commission_cents"] += sale["commission_cents"]
        totals["logistics_cents"] += sale["logistics_cents"]
        totals["ads_cents"] += sale["ads_cents"]

        product = product_stats[sale["product_name"]]
        product["qty"] += sale["qty"]
        product["revenue_cents"] += revenue
        product["cogs_cents"] += cost["cogs_cents"]
        product["expenses_cents"] += expenses
        product["profit_cents"] += profit

        marketplace = marketplace_stats[sale["marketplace"]]
        marketplace["qty"] += sale["qty"]
        marketplace["revenue_cents"] += revenue
        marketplace["expenses_cents"] += expenses
        marketplace["commission_cents"] += sale["commission_cents"]
        marketplace["logistics_cents"] += sale["logistics_cents"]
        marketplace["ads_cents"] += sale["ads_cents"]
        marketplace["profit_cents"] += profit

        sale_rows.append(
            {
                "id": sale["id"],
                "date": sale["sale_date"],
                "product_name": sale["product_name"],
                "marketplace": sale["marketplace"],
                "qty": sale["qty"],
                "unit_price_cents": sale["unit_price_cents"],
                "revenue_cents": revenue,
                "commission_cents": sale["commission_cents"],
                "logistics_cents": sale["logistics_cents"],
                "ads_cents": sale["ads_cents"],
                "cogs_cents": cost["cogs_cents"],
                "profit_cents": profit,
                "allocations": cost["allocations"],
            }
        )

    total_expenses = totals["commission_cents"] + totals["logistics_cents"] + totals["ads_cents"]
    totals["expenses_cents"] = total_expenses
    totals["profit_cents"] = totals["revenue_cents"] - totals["cogs_cents"] - total_expenses
    totals["margin_percent"] = calc_margin_percent(totals["profit_cents"], totals["revenue_cents"])

    stock_by_product = defaultdict(lambda: {"qty": 0, "value_cents": 0})
    for lot in inventory:
        stock = stock_by_product[lot["product_name"]]
        stock["qty"] += lot["qty"]
        stock["value_cents"] += lot["value_cents"]
    stock_rows = [
        {"product_name": name, **values}
        for name, values in sorted(stock_by_product.items())
    ]
    products = [
        {"name": row["name"], "id": row["id"]}
        for row in db.execute("SELECT id, name FROM products ORDER BY name")
    ]
    earliest, latest = operation_bounds(db)
    return {
        "totals": totals,
        "products": [
            {"name": name, **values, "margin_percent": calc_margin_percent(values["profit_cents"], values["revenue_cents"])}
            for name, values in sorted(product_stats.items(), key=lambda item: item[1]["profit_cents"], reverse=True)
        ],
        "marketplaces": [
            {"name": name, **values}
            for name, values in sorted(marketplace_stats.items(), key=lambda item: item[1]["revenue_cents"], reverse=True)
        ],
        "stock": stock_rows,
        "stock_qty": sum(row["qty"] for row in inventory),
        "stock_value_cents": sum(row["value_cents"] for row in inventory),
        "stock_lots": inventory,
        "sales": sale_rows,
        "purchases": [
            {
                "id": purchase["id"],
                "date": purchase["purchase_date"],
                "product_name": purchase["product_name"],
                "qty": purchase["qty"],
                "unit_cost_cents": purchase["unit_cost_cents"],
                "total_cost_cents": purchase["qty"] * purchase["unit_cost_cents"],
            }
            for purchase in purchases
        ],
        "products_catalog": products,
        "range": {"from": date_from or earliest, "to": date_to or latest},
    }


def create_app(db_path: Path = DEFAULT_DB_PATH) -> FastAPI:
    @asynccontextmanager
    async def lifespan(_: FastAPI):
        initialize_database(db_path)
        yield

    application = FastAPI(title="expim_SaaS", lifespan=lifespan)
    application.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")

    @application.middleware("http")
    async def protect_write_routes(request, call_next):
        write_routes = {"/api/purchases", "/api/sales", "/api/reset"}
        if request.url.path in write_routes and request.method == "POST":
            origin = request.headers.get("origin")
            expected_origin = f"{request.url.scheme}://{request.url.netloc}"
            if (origin is not None and origin != expected_origin) or request.headers.get("sec-fetch-site") == "cross-site":
                response = JSONResponse(status_code=403, content={"detail": "Cross-origin write requests are not allowed"})
            else:
                response = await call_next(request)
        else:
            response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'self'; form-action 'self'",
        )
        return response

    @application.get("/", response_class=HTMLResponse)
    def index():
        return TEMPLATE_PATH.read_text(encoding="utf-8")

    @application.get("/api/dashboard")
    def dashboard(
        date_from: Date | None = Query(default=None),
        date_to: Date | None = Query(default=None),
    ):
        if date_from and date_to and date_from > date_to:
            raise HTTPException(status_code=422, detail="Начало периода не может быть позже его окончания")
        with connect(db_path) as db:
            return build_dashboard(db, date_from.isoformat() if date_from else None, date_to.isoformat() if date_to else None)

    @application.post("/api/reset")
    def reset_data():
        with connect(db_path) as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM sale_fifo_allocations")
            db.execute("DELETE FROM sales")
            db.execute("DELETE FROM purchases")
            db.execute("DELETE FROM marketplace_skus")
            db.execute("DELETE FROM products")
            seed_demo_data(db)
        return {"message": "Данные возвращены к начальному набору"}

    @application.post("/api/purchases", status_code=201)
    def add_purchase(payload: PurchaseInput):
        try:
            with connect(db_path) as db:
                db.execute("BEGIN IMMEDIATE")
                db.execute("INSERT INTO products (name) VALUES (?) ON CONFLICT(name) DO NOTHING", (payload.product_name,))
                product_id = db.execute("SELECT id FROM products WHERE name = ?", (payload.product_name,)).fetchone()[0]
                db.execute(
                    "INSERT INTO purchases (purchase_date, product_id, qty, unit_cost_cents) VALUES (?, ?, ?, ?)",
                    (payload.purchase_date.isoformat(), product_id, payload.qty, to_minor(payload.unit_cost)),
                )
                refresh_fifo_allocations(db)
        except InsufficientStock as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        return {"message": "Поступление добавлено, FIFO пересчитан"}

    @application.post("/api/sales", status_code=201)
    def add_sale(payload: SaleInput):
        try:
            with connect(db_path) as db:
                db.execute("BEGIN IMMEDIATE")
                product = db.execute("SELECT id FROM products WHERE name = ?", (payload.product_name,)).fetchone()
                if product is None:
                    raise HTTPException(status_code=404, detail="Сначала добавьте поступление этого товара")
                db.execute(
                    """INSERT INTO sales
                        (sale_date, marketplace, product_id, qty, unit_price_cents,
                         commission_cents, logistics_cents, ads_cents)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        payload.sale_date.isoformat(), payload.marketplace, product["id"], payload.qty,
                        to_minor(payload.unit_price), to_minor(payload.commission),
                        to_minor(payload.logistics), to_minor(payload.ads),
                    ),
                )
                refresh_fifo_allocations(db)
        except InsufficientStock as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        return {"message": "Продажа добавлена, FIFO пересчитан"}

    return application


app = create_app()
if __name__ == "__main__":
    import uvicorn

    uvicorn.run("app.main:app", host="127.0.0.1", port=8002, reload=True)
