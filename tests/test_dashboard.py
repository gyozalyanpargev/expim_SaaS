from contextlib import closing
from pathlib import Path
import sqlite3

import pytest
from fastapi.testclient import TestClient

from app.main import create_app


@pytest.fixture
def client(tmp_path: Path):
    with TestClient(create_app(tmp_path / "test.db")) as test_client:
        yield test_client


def test_seeded_dashboard_matches_assignment_math(client: TestClient):
    response = client.get("/api/dashboard")

    assert response.status_code == 200
    data = response.json()
    assert data["totals"]["revenue_cents"] == 690_000
    assert data["totals"]["cogs_cents"] == 400_000
    assert data["totals"]["expenses_cents"] == 129_000
    assert data["totals"]["profit_cents"] == 161_000
    assert data["totals"]["margin_percent"] == 23.33
    assert data["stock_qty"] == 4
    assert data["stock_value_cents"] == 280_000
    assert len(data["purchases"]) == 3
    assert sum(item["total_cost_cents"] for item in data["purchases"]) == 680_000
    first_sale = next(sale for sale in data["sales"] if sale["date"] == "2026-12-05")
    assert first_sale["cogs_cents"] == 180_000
    assert [(item["qty"], item["unit_cost_cents"]) for item in first_sale["allocations"]] == [
        (1, 80_000),
        (1, 100_000),
    ]


def test_money_is_displayed_as_whole_rubles_but_kept_in_cents(client: TestClient):
    page = client.get("/")
    assert "maximumFractionDigits: 0" in page.text

    response = client.post(
        "/api/purchases",
        json={
            "purchase_date": "2026-12-08",
            "product_name": "Товар с копейками",
            "qty": 1,
            "unit_cost": 123.45,
        },
    )

    assert response.status_code == 201
    purchase = next(
        item for item in client.get("/api/dashboard").json()["purchases"]
        if item["product_name"] == "Товар с копейками"
    )
    assert purchase["unit_cost_cents"] == 12_345
    assert purchase["total_cost_cents"] == 12_345


def test_backdated_purchase_recalculates_fifo_allocations(client: TestClient):
    response = client.post(
        "/api/purchases",
        json={
            "purchase_date": "2026-12-02",
            "product_name": "Товар А",
            "qty": 1,
            "unit_cost": 500,
        },
    )

    assert response.status_code == 201
    data = client.get("/api/dashboard").json()
    first_sale = next(sale for sale in data["sales"] if sale["date"] == "2026-12-05")
    assert first_sale["cogs_cents"] == 130_000
    assert [item["unit_cost_cents"] for item in first_sale["allocations"]] == [80_000, 50_000]
    assert data["totals"]["profit_cents"] == 211_000


def test_sale_over_stock_is_rejected_without_changing_report(client: TestClient):
    before = client.get("/api/dashboard").json()["totals"]
    response = client.post(
        "/api/sales",
        json={
            "sale_date": "2026-12-08",
            "marketplace": "Ozon",
            "product_name": "Товар А",
            "qty": 99,
            "unit_price": 100,
        },
    )

    assert response.status_code == 409
    assert "Недостаточно" in response.json()["detail"]
    assert client.get("/api/dashboard").json()["totals"] == before


def test_date_filter_changes_sales_totals_and_stock_snapshot(client: TestClient):
    response = client.get("/api/dashboard?date_from=2026-12-06&date_to=2026-12-07")

    assert response.status_code == 200
    data = response.json()
    assert data["totals"]["revenue_cents"] == 390_000
    assert data["totals"]["cogs_cents"] == 220_000
    assert data["totals"]["expenses_cents"] == 74_000
    assert data["totals"]["profit_cents"] == 96_000
    assert data["stock_value_cents"] == 280_000


def test_reset_restores_initial_demo_data(client: TestClient):
    initial_data = client.get("/api/dashboard").json()
    purchase_response = client.post(
        "/api/purchases",
        json={
            "purchase_date": "2026-12-08",
            "product_name": "Новый товар",
            "qty": 1,
            "unit_cost": 50,
        },
    )
    assert purchase_response.status_code == 201
    sale_response = client.post(
        "/api/sales",
        json={
            "sale_date": "2026-12-08",
            "marketplace": "Ozon",
            "product_name": "Новый товар",
            "qty": 1,
            "unit_price": 100,
        },
    )
    assert sale_response.status_code == 201

    response = client.post("/api/reset")

    assert response.status_code == 200
    data = client.get("/api/dashboard").json()
    assert data == initial_data


def test_dashboard_is_single_screen_without_tabs(client: TestClient):
    response = client.get("/")

    assert response.status_code == 200
    assert 'role="tab"' not in response.text
    assert 'role="tabpanel"' not in response.text
    assert 'id="dashboardScreen"' in response.text
    assert 'grid-template-rows: auto auto minmax(145px, .78fr) minmax(0, 1.32fr) auto;' in response.text
    assert 'grid-template-columns: repeat(5, minmax(0, 1fr));' in response.text
    assert 'id="resetData"' in response.text
    assert 'Сброс данных</button>' in response.text
    assert 'Все добавленные продажи, поступления и товары будут удалены.' in response.text


def test_single_screen_shows_analytics_stock_and_both_tables_with_dialogs(client: TestClient):
    response = client.get("/")

    assert response.status_code == 200
    assert '<div class="operation-actions" aria-label="Добавить операцию">' in response.text
    assert response.text.index('id="toggleSaleForm"') < response.text.index('id="togglePurchaseForm"')
    assert response.text.index('<article class="panel" id="stock">') < response.text.index('<section class="operations-grid"')
    assert response.text.index('<section class="panel" id="sales">') < response.text.index('<section class="panel" id="purchases">')
    assert 'id="productOptions"></datalist>' in response.text
    assert 'id="toggleSaleForm" aria-controls="saleDialog" aria-haspopup="dialog" aria-expanded="false"' in response.text
    assert '− Продажа</button>' in response.text
    assert '<dialog class="operation-dialog" id="saleDialog" aria-labelledby="saleDialogTitle">' in response.text
    assert 'id="saleForm"' in response.text
    assert 'connectOperationDialog(saleDialog, saleForm, saleFormToggle);' in response.text
    assert 'id="togglePurchaseForm" aria-controls="purchaseDialog" aria-haspopup="dialog" aria-expanded="false"' in response.text
    assert '＋ Поступление</button>' in response.text
    assert '<dialog class="operation-dialog" id="purchaseDialog" aria-labelledby="purchaseDialogTitle">' in response.text
    assert 'id="purchaseForm"' in response.text
    assert 'connectOperationDialog(purchaseDialog, purchaseForm, purchaseFormToggle);' in response.text
    assert 'dialog.showModal()' in response.text
    assert "dialog.addEventListener('close'" in response.text
    assert '@media (min-width: 1520px)' in response.text


def test_write_endpoints_reject_cross_origin_requests(client: TestClient):
    response = client.post(
        "/api/purchases",
        json={
            "purchase_date": "2026-12-08",
            "product_name": "Товар А",
            "qty": 1,
            "unit_cost": 500,
        },
        headers={"Origin": "https://attacker.example"},
    )

    assert response.status_code == 403
    reset_response = client.post("/api/reset", headers={"Origin": "https://attacker.example"})
    assert reset_response.status_code == 403


def test_sql_report_groups_financials_without_duplicate_costs(tmp_path: Path):
    db_path = tmp_path / "report.db"
    with TestClient(create_app(db_path)):
        query = (Path(__file__).parents[1] / "sql" / "analytics-report.sql").read_text(encoding="utf-8")
        with closing(sqlite3.connect(db_path)) as db:
            rows = db.execute(query, {"date_from": None, "date_to": None}).fetchall()

    report = {(row[0], row[1]): row for row in rows}
    assert report[("Товар А", "Ozon")][4:10] == (300_000, 180_000, 30_000, 10_000, 15_000, 65_000)
    assert report[("Товар А", "Wildberries")][4:10] == (150_000, 100_000, 15_000, 5_000, 10_000, 20_000)
    assert sum(row[9] for row in rows) == 161_000


def test_whitespace_product_name_is_rejected(client: TestClient):
    purchase_response = client.post(
        "/api/purchases",
        json={
            "purchase_date": "2026-12-08",
            "product_name": "   ",
            "qty": 1,
            "unit_cost": "100.00",
        },
    )
    sale_response = client.post(
        "/api/sales",
        json={
            "sale_date": "2026-12-08",
            "marketplace": "Ozon",
            "product_name": "   ",
            "qty": 1,
            "unit_price": "100.00",
        },
    )

    assert purchase_response.status_code == 422
    assert sale_response.status_code == 422
    assert all(item["name"].strip() for item in client.get("/api/dashboard").json()["products_catalog"])


def test_date_from_after_date_to_returns_422(client: TestClient):
    response = client.get("/api/dashboard?date_from=2026-12-10&date_to=2026-12-01")

    assert response.status_code == 422
    assert "не может быть позже" in response.json()["detail"]


def test_sale_for_unknown_product_returns_404(client: TestClient):
    response = client.post(
        "/api/sales",
        json={
            "sale_date": "2026-12-08",
            "marketplace": "Ozon",
            "product_name": "Несуществующий товар",
            "qty": 1,
            "unit_price": "100.00",
        },
    )

    assert response.status_code == 404


def test_backdated_sale_causing_future_shortfall_rolls_back(client: TestClient):
    before = client.get("/api/dashboard").json()["totals"]
    response = client.post(
        "/api/sales",
        json={
            "sale_date": "2026-12-03",
            "marketplace": "Ozon",
            "product_name": "Товар А",
            "qty": 2,
            "unit_price": "1500.00",
        },
    )

    assert response.status_code == 409
    assert "2026-12-06" in response.json()["detail"]
    assert client.get("/api/dashboard").json()["totals"] == before


def test_decimal_strings_and_omitted_expenses(client: TestClient):
    purchase_response = client.post(
        "/api/purchases",
        json={
            "purchase_date": "2026-12-08",
            "product_name": "Точный товар",
            "qty": 1,
            "unit_cost": "19.99",
        },
    )
    assert purchase_response.status_code == 201

    sale_response = client.post(
        "/api/sales",
        json={
            "sale_date": "2026-12-08",
            "marketplace": "Wildberries",
            "product_name": "Точный товар",
            "qty": 1,
            "unit_price": "100.30",
        },
    )
    assert sale_response.status_code == 201

    data = client.get("/api/dashboard?date_from=2026-12-08&date_to=2026-12-08").json()
    assert data["totals"]["revenue_cents"] == 10_030
    assert data["totals"]["cogs_cents"] == 1_999
    assert data["totals"]["expenses_cents"] == 0
    assert data["totals"]["profit_cents"] == 8_031


def test_sec_fetch_site_cross_site_is_rejected(client: TestClient):
    response = client.post(
        "/api/purchases",
        json={
            "purchase_date": "2026-12-08",
            "product_name": "Товар А",
            "qty": 1,
            "unit_cost": "500.00",
        },
        headers={"Sec-Fetch-Site": "cross-site"},
    )

    assert response.status_code == 403


def test_negative_profit_and_margin_half_up_rounding(client: TestClient):
    from app.main import calc_margin_percent

    assert calc_margin_percent(1, 20_000) == 0.01  # 0.005 -> ROUND_HALF_UP 0.01
    assert calc_margin_percent(0, 0) == 0.0

    response = client.post(
        "/api/sales",
        json={
            "sale_date": "2026-12-09",
            "marketplace": "Ozon",
            "product_name": "Товар Б",
            "qty": 1,
            "unit_price": "100.00",
            "commission": "500.00",
        },
    )
    assert response.status_code == 201

    data = client.get("/api/dashboard?date_from=2026-12-09&date_to=2026-12-09").json()
    assert data["totals"]["profit_cents"] == -100_000
    assert data["totals"]["margin_percent"] == -1000.0


def test_sql_report_with_date_filter_matches_api(tmp_path: Path):
    db_path = tmp_path / "filtered_report.db"
    with TestClient(create_app(db_path)) as client:
        api_profit = client.get("/api/dashboard?date_from=2026-12-06&date_to=2026-12-07").json()["totals"]["profit_cents"]
        query = (Path(__file__).parents[1] / "sql" / "analytics-report.sql").read_text(encoding="utf-8")
        with closing(sqlite3.connect(db_path)) as db:
            rows = db.execute(query, {"date_from": "2026-12-06", "date_to": "2026-12-07"}).fetchall()

    assert sum(row[9] for row in rows) == api_profit


def test_security_headers_and_ui_fixes(client: TestClient):
    response = client.get("/")

    assert response.status_code == 200
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["X-Frame-Options"] == "DENY"
    assert "Content-Security-Policy" in response.headers
    assert "function extractErrorDetail(" in response.text
    assert ".loss { color: var(--red); }" in response.text
    assert "overflow-y: auto;" in response.text
    assert "width: 124px;" in response.text
    assert "values[key] = values[key].trim() || '0';" in response.text
    assert "setFormMessage(form, result.message, false);" not in response.text
    assert "rubExact(" in response.text


def test_light_and_dark_theme_toggle_present(client: TestClient):
    response = client.get("/")

    assert response.status_code == 200
    assert 'id="themeToggle"' in response.text
    assert '[data-theme="dark"]' in response.text
    assert "color-scheme: dark;" in response.text
    assert "expim-theme" in response.text
    assert 'class="icon-sun"' in response.text
    assert 'class="icon-moon"' in response.text
    assert "--primary-fg:" in response.text

