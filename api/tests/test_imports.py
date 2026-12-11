"""CSV import inbox API: date range, payments skip, accept / merge / skip."""

from __future__ import annotations

import uuid
from decimal import Decimal
from io import BytesIO

import pytest
from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app)

CSV = b"""Trans. Date,Post Date,Description,Amount,Category
08/02/2026,08/03/2026,COSTCO WHSE #123,42.18,Supermarkets
08/05/2026,08/06/2026,STARBUCKS STORE 123,5.65,Restaurants
08/10/2026,08/10/2026,INTERNET PAYMENT - THANK YOU,-500.00,Payments and Credits
08/15/2026,08/16/2026,AMAZON.COM*REFUND,-20.00,Merchandise
08/20/2026,08/21/2026,SHELL OIL 123,38.40,Gasoline
08/28/2026,08/29/2026,TRADER JOE'S #456,55.10,Supermarkets
"""


@pytest.fixture
def auth_headers() -> dict[str, str]:
    username = f"imp_{uuid.uuid4().hex[:10]}"
    password = "testpass123"
    email = f"{username}@example.com"
    r = client.post(
        "/api/auth/register",
        json={"username": username, "email": email, "password": password},
    )
    assert r.status_code == 201, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def _csv_file() -> dict:
    return {"file": ("Discover-Statement-20260903.csv", BytesIO(CSV), "text/csv")}


def test_preview_and_date_range_commit(auth_headers: dict[str, str]) -> None:
    h = auth_headers
    preview = client.post("/api/imports/preview", headers=h, files=_csv_file())
    assert preview.status_code == 200, preview.text
    body = preview.json()
    assert body["source"] == "discover"
    assert body["date_min"] == "2026-08-02"
    assert body["date_max"] == "2026-08-28"
    assert body["payment_count"] == 1
    assert body["importable_count"] == 5
    assert body["credit_count"] == 1
    assert all("INTERNET PAYMENT" not in row["description"] for row in body["rows"])

    committed = client.post(
        "/api/imports",
        headers=h,
        files=_csv_file(),
        data={"date_from": "2026-08-01", "date_to": "2026-08-10"},
    )
    assert committed.status_code == 200, committed.text
    payload = committed.json()
    assert payload["batch"]["imported_count"] == 2
    assert payload["batch"]["skipped_payment_count"] == 1
    assert payload["batch"]["skipped_out_of_range_count"] == 3
    descriptions = {row["description"] for row in payload["inbox"]["items"]}
    assert descriptions == {"COSTCO WHSE #123", "STARBUCKS STORE 123"}


def test_accept_skip_and_fingerprint_dedup(auth_headers: dict[str, str]) -> None:
    h = auth_headers
    groceries = client.post(
        "/api/categories",
        headers=h,
        json={"kind": "expense", "name": "Groceries"},
    ).json()

    client.post(
        "/api/imports",
        headers=h,
        files=_csv_file(),
        data={"date_from": "2026-08-01", "date_to": "2026-08-31"},
    )
    inbox = client.get("/api/imports/inbox", headers=h).json()["items"]
    costco = next(i for i in inbox if i["description"].startswith("COSTCO"))
    starbucks = next(i for i in inbox if i["description"].startswith("STARBUCKS"))

    accepted = client.post(
        f"/api/imports/candidates/{costco['id']}/accept",
        headers=h,
        json={"category_id": groceries["id"]},
    )
    assert accepted.status_code == 200, accepted.text
    txs = client.get("/api/transactions", headers=h).json()["items"]
    assert any(
        t["note"] == "COSTCO WHSE #123" and Decimal(t["amount"]) == Decimal("42.18")
        for t in txs
    )

    skipped = client.post(
        f"/api/imports/candidates/{starbucks['id']}/skip",
        headers=h,
    )
    assert skipped.status_code == 200

    again = client.post(
        "/api/imports",
        headers=h,
        files=_csv_file(),
        data={"date_from": "2026-08-01", "date_to": "2026-08-31"},
    )
    assert again.status_code == 200, again.text
    remaining = {i["description"] for i in again.json()["inbox"]["items"]}
    assert "COSTCO WHSE #123" not in remaining
    assert "STARBUCKS STORE 123" not in remaining
    assert "SHELL OIL 123" in remaining


def test_exact_duplicate_lines_are_skipped(auth_headers: dict[str, str]) -> None:
    h = auth_headers
    csv = b"""Trans. Date,Post Date,Description,Amount,Category
09/19/2026,09/19/2026,ST VINCENT DE PAUL CHURC BROOKLYN PARKMN,4.00,Services
09/19/2026,09/19/2026,ST VINCENT DE PAUL CHURC BROOKLYN PARKMN,4.00,Services
09/19/2026,09/19/2026,ST VINCENT DE PAUL CHURC BROOKLYN PARKMN,7.00,Services
"""
    def files() -> dict:
        return {
            "file": (
                "Discover-RecentActivity-20260930.csv",
                BytesIO(csv),
                "text/csv",
            )
        }

    preview = client.post("/api/imports/preview", headers=h, files=files())
    assert preview.status_code == 200, preview.text
    assert any(
        "identical charge will be skipped" in warning
        for warning in preview.json()["warnings"]
    )

    committed = client.post(
        "/api/imports",
        headers=h,
        files=files(),
        data={"date_from": "2026-09-01", "date_to": "2026-09-30"},
    )
    assert committed.status_code == 200, committed.text
    body = committed.json()
    assert body["batch"]["imported_count"] == 2
    assert body["batch"]["skipped_duplicate_count"] == 1
    amounts = sorted(Decimal(item["amount"]) for item in body["inbox"]["items"])
    assert amounts == [Decimal("4.00"), Decimal("7.00")]


def test_fuzzy_merge_replaces_rounded_amount(auth_headers: dict[str, str]) -> None:
    h = auth_headers
    groceries = client.post(
        "/api/categories",
        headers=h,
        json={"kind": "expense", "name": "Groceries"},
    ).json()
    manual = client.post(
        "/api/transactions",
        headers=h,
        json={
            "category_id": groceries["id"],
            "amount": "42.00",
            "date": "2026-08-01",
            "note": "Costco",
        },
    )
    assert manual.status_code == 201, manual.text
    manual_id = manual.json()["id"]

    client.post(
        "/api/imports",
        headers=h,
        files=_csv_file(),
        data={"date_from": "2026-08-02", "date_to": "2026-08-02"},
    )
    inbox = client.get("/api/imports/inbox", headers=h).json()["items"]
    assert len(inbox) == 1
    row = inbox[0]
    assert row["match_kind"] == "fuzzy"
    assert row["match_confidence"] == "high"
    assert row["match_score"] == 80
    assert "similar payee" in row["match_reason"]
    assert row["matched_transaction"]["id"] == manual_id

    merged = client.post(
        f"/api/imports/candidates/{row['id']}/merge",
        headers=h,
        json={},
    )
    assert merged.status_code == 200, merged.text
    updated = client.get(f"/api/transactions/{manual_id}", headers=h).json()
    assert Decimal(updated["amount"]) == Decimal("42.18")
    assert updated["note"] == "Costco"
    assert updated["category_id"] == groceries["id"]

    dashboard = client.get("/api/dashboard/monthly/2026/8", headers=h)
    assert dashboard.status_code == 200
    groceries_row = next(
        r
        for r in dashboard.json()["categories"]
        if r["category_id"] == groceries["id"]
    )
    assert Decimal(groceries_row["actual"]) == Decimal("42.18")


def test_tip_gap_merge_replaces_pretip_amount(auth_headers: dict[str, str]) -> None:
    h = auth_headers
    dining = client.post(
        "/api/categories",
        headers=h,
        json={"kind": "expense", "name": "Dining"},
    ).json()
    manual = client.post(
        "/api/transactions",
        headers=h,
        json={
            "category_id": dining["id"],
            "amount": "40.00",
            "date": "2026-08-02",
            "note": "Olive Garden",
        },
    )
    assert manual.status_code == 201, manual.text
    manual_id = manual.json()["id"]

    csv = b"""Trans. Date,Post Date,Description,Amount,Category
08/02/2026,08/03/2026,OLIVE GARDEN #88,48.00,Restaurants
08/02/2026,08/03/2026,CHIPOTLE 12,48.00,Restaurants
"""
    committed = client.post(
        "/api/imports",
        headers=h,
        files={"file": ("Discover-tips.csv", BytesIO(csv), "text/csv")},
        data={"date_from": "2026-08-01", "date_to": "2026-08-31"},
    )
    assert committed.status_code == 200, committed.text
    items = committed.json()["inbox"]["items"]
    olive = next(i for i in items if i["description"].startswith("OLIVE"))
    chipotle = next(i for i in items if i["description"].startswith("CHIPOTLE"))
    assert olive["match_kind"] == "fuzzy"
    assert olive["match_confidence"] == "medium"
    assert olive["match_score"] == 70
    assert "tip (20% higher)" in olive["match_reason"]
    assert olive["matched_transaction"]["id"] == manual_id
    assert chipotle["match_kind"] == "none"
    assert chipotle["matched_transaction"] is None

    merged = client.post(
        f"/api/imports/candidates/{olive['id']}/merge",
        headers=h,
        json={},
    )
    assert merged.status_code == 200, merged.text
    updated = client.get(f"/api/transactions/{manual_id}", headers=h).json()
    assert Decimal(updated["amount"]) == Decimal("48.00")
    assert updated["note"] == "Olive Garden"
    assert updated["category_id"] == dining["id"]


def test_repeat_merchant_prefills_last_category(auth_headers: dict[str, str]) -> None:
    h = auth_headers
    groceries = client.post(
        "/api/categories",
        headers=h,
        json={"kind": "expense", "name": "Groceries"},
    ).json()
    household = client.post(
        "/api/categories",
        headers=h,
        json={"kind": "expense", "name": "Household"},
    ).json()

    first = client.post(
        "/api/imports",
        headers=h,
        files=_csv_file(),
        data={"date_from": "2026-08-01", "date_to": "2026-08-31"},
    )
    assert first.status_code == 200, first.text
    inbox = first.json()["inbox"]["items"]
    costco = next(i for i in inbox if i["description"].startswith("COSTCO"))
    starbucks = next(i for i in inbox if i["description"].startswith("STARBUCKS"))
    trader = next(i for i in inbox if i["description"].startswith("TRADER"))
    assert costco["category_id"] == groceries["id"]
    assert costco["category_source"] == "label"
    assert starbucks["category_id"] is None
    assert trader["category_id"] == groceries["id"]
    assert trader["category_source"] == "label"

    accepted = client.post(
        f"/api/imports/candidates/{costco['id']}/accept",
        headers=h,
        json={"category_id": groceries["id"]},
    )
    assert accepted.status_code == 200, accepted.text

    leftover = client.get("/api/imports/inbox", headers=h).json()["items"]
    leftover_trader = next(i for i in leftover if i["description"].startswith("TRADER"))
    leftover_starbucks = next(
        i for i in leftover if i["description"].startswith("STARBUCKS")
    )
    assert leftover_trader["category_id"] == groceries["id"]
    assert leftover_starbucks["category_id"] is None

    later = b"""Trans. Date,Post Date,Description,Amount,Category
09/02/2026,09/03/2026,COSTCO WHSE #999,31.40,Supermarkets
09/05/2026,09/06/2026,PEET'S COFFEE 12,4.50,Restaurants
09/08/2026,09/09/2026,TRADER JOE'S #789,22.10,Supermarkets
"""
    again = client.post(
        "/api/imports",
        headers=h,
        files={"file": ("Discover-later.csv", BytesIO(later), "text/csv")},
        data={"date_from": "2026-09-01", "date_to": "2026-09-30"},
    )
    assert again.status_code == 200, again.text
    items = again.json()["inbox"]["items"]
    costco2 = next(i for i in items if i["description"].startswith("COSTCO"))
    peets = next(i for i in items if "PEET" in i["description"])
    assert costco2["category_id"] == groceries["id"]
    assert costco2["category_source"] == "merchant"
    assert peets["category_id"] is None
    traders = [i for i in items if i["description"].startswith("TRADER")]
    assert traders
    assert all(i["category_id"] == groceries["id"] for i in traders)

    changed = client.post(
        f"/api/imports/candidates/{costco2['id']}/accept",
        headers=h,
        json={"category_id": household["id"]},
    )
    assert changed.status_code == 200, changed.text

    third_csv = b"""Trans. Date,Post Date,Description,Amount,Category
10/02/2026,10/03/2026,COSTCO WHSE #1,18.00,Supermarkets
"""
    third = client.post(
        "/api/imports",
        headers=h,
        files={"file": ("Discover-oct.csv", BytesIO(third_csv), "text/csv")},
        data={"date_from": "2026-10-01", "date_to": "2026-10-31"},
    )
    assert third.status_code == 200, third.text
    costco3 = third.json()["inbox"]["items"][0]
    assert costco3["category_id"] == household["id"]


def test_same_batch_repeat_picks_up_accepted_category(
    auth_headers: dict[str, str],
) -> None:
    h = auth_headers
    groceries = client.post(
        "/api/categories",
        headers=h,
        json={"kind": "expense", "name": "Groceries"},
    ).json()
    csv = b"""Trans. Date,Post Date,Description,Amount,Category
08/02/2026,08/03/2026,COSTCO WHSE #123,42.18,Supermarkets
08/04/2026,08/05/2026,COSTCO WHSE #999,10.00,Supermarkets
08/05/2026,08/06/2026,STARBUCKS STORE 123,5.65,Restaurants
"""
    committed = client.post(
        "/api/imports",
        headers=h,
        files={"file": ("Discover-two-costco.csv", BytesIO(csv), "text/csv")},
        data={"date_from": "2026-08-01", "date_to": "2026-08-31"},
    )
    assert committed.status_code == 200, committed.text
    inbox = committed.json()["inbox"]["items"]
    costcos = [i for i in inbox if i["description"].startswith("COSTCO")]
    starbucks = next(i for i in inbox if i["description"].startswith("STARBUCKS"))
    assert len(costcos) == 2
    assert all(i["category_id"] == groceries["id"] for i in costcos)
    assert starbucks["category_id"] is None

    first = next(i for i in costcos if i["description"].endswith("#123"))
    second_id = next(i for i in costcos if i["description"].endswith("#999"))["id"]
    client.post(
        f"/api/imports/candidates/{first['id']}/accept",
        headers=h,
        json={"category_id": groceries["id"]},
    )
    leftover = client.get("/api/imports/inbox", headers=h).json()["items"]
    second = next(i for i in leftover if i["id"] == second_id)
    leftover_sb = next(i for i in leftover if i["description"].startswith("STARBUCKS"))
    assert second["category_id"] == groceries["id"]
    assert leftover_sb["category_id"] is None


def test_tracker_note_suggests_import_category(auth_headers: dict[str, str]) -> None:
    h = auth_headers
    groceries = client.post(
        "/api/categories",
        headers=h,
        json={"kind": "expense", "name": "Groceries"},
    ).json()
    # Far from the statement date so this is memory, not a fuzzy duplicate.
    logged = client.post(
        "/api/transactions",
        headers=h,
        json={
            "category_id": groceries["id"],
            "amount": "80.00",
            "date": "2026-01-15",
            "note": "Costco",
        },
    )
    assert logged.status_code == 201, logged.text

    committed = client.post(
        "/api/imports",
        headers=h,
        files=_csv_file(),
        data={"date_from": "2026-08-02", "date_to": "2026-08-02"},
    )
    assert committed.status_code == 200, committed.text
    items = committed.json()["inbox"]["items"]
    assert len(items) == 1
    assert items[0]["description"].startswith("COSTCO")
    assert items[0]["category_id"] == groceries["id"]
    assert items[0]["match_kind"] == "none"

    starbucks_range = client.post(
        "/api/imports",
        headers=h,
        files=_csv_file(),
        data={"date_from": "2026-08-05", "date_to": "2026-08-05"},
    )
    sb = starbucks_range.json()["inbox"]["items"]
    starbucks = next(i for i in sb if i["description"].startswith("STARBUCKS"))
    assert starbucks["category_id"] is None


def test_issuer_category_history_prefills_new_merchant(
    auth_headers: dict[str, str],
) -> None:
    """A new supermarket inherits Food after Costco was accepted there.

    'Food' does not name-match Discover's Supermarkets label, so this is
    history from other merchants — not a synonym guess.
    """
    h = auth_headers
    food = client.post(
        "/api/categories",
        headers=h,
        json={"kind": "expense", "name": "Food"},
    ).json()

    first = client.post(
        "/api/imports",
        headers=h,
        files=_csv_file(),
        data={"date_from": "2026-08-02", "date_to": "2026-08-02"},
    )
    assert first.status_code == 200, first.text
    costco = first.json()["inbox"]["items"][0]
    assert costco["description"].startswith("COSTCO")
    assert costco["category_id"] is None

    client.post(
        f"/api/imports/candidates/{costco['id']}/accept",
        headers=h,
        json={"category_id": food["id"]},
    )

    later = b"""Trans. Date,Post Date,Description,Amount,Category
09/08/2026,09/09/2026,TRADER JOE'S #789,22.10,Supermarkets
09/09/2026,09/10/2026,PEET'S COFFEE 12,4.50,Restaurants
"""
    again = client.post(
        "/api/imports",
        headers=h,
        files={"file": ("Discover-tj.csv", BytesIO(later), "text/csv")},
        data={"date_from": "2026-09-01", "date_to": "2026-09-30"},
    )
    assert again.status_code == 200, again.text
    items = again.json()["inbox"]["items"]
    trader = next(i for i in items if i["description"].startswith("TRADER"))
    peets = next(i for i in items if "PEET" in i["description"])
    assert trader["category_id"] == food["id"]
    assert trader["category_source"] == "issuer"
    assert peets["category_id"] is None


def test_gasoline_issuer_follows_other_fuel_merchants(
    auth_headers: dict[str, str],
) -> None:
    h = auth_headers
    gas = client.post(
        "/api/categories",
        headers=h,
        json={"kind": "expense", "name": "Car"},
    ).json()
    csv = b"""Trans. Date,Post Date,Description,Amount,Category
08/20/2026,08/21/2026,SHELL OIL 123,38.40,Gasoline
"""
    first = client.post(
        "/api/imports",
        headers=h,
        files={"file": ("Discover-shell.csv", BytesIO(csv), "text/csv")},
        data={"date_from": "2026-08-01", "date_to": "2026-08-31"},
    )
    shell = first.json()["inbox"]["items"][0]
    assert shell["category_id"] is None
    client.post(
        f"/api/imports/candidates/{shell['id']}/accept",
        headers=h,
        json={"category_id": gas["id"]},
    )

    later = b"""Trans. Date,Post Date,Description,Amount,Category
09/20/2026,09/21/2026,CHEVRON 88,44.10,Gasoline
"""
    again = client.post(
        "/api/imports",
        headers=h,
        files={"file": ("Discover-chevron.csv", BytesIO(later), "text/csv")},
        data={"date_from": "2026-09-01", "date_to": "2026-09-30"},
    )
    chevron = again.json()["inbox"]["items"][0]
    assert chevron["description"].startswith("CHEVRON")
    assert chevron["category_id"] == gas["id"]
    assert chevron["category_source"] == "issuer"


def test_keep_both_does_not_offer_the_imported_row_as_the_next_merge(
    auth_headers: dict[str, str],
) -> None:
    """A second similar charge must still merge into the manual entry.

    Keep both stores the posted amount on a new row. That row is closer to the
    next charge than the original log is, and merge would reject it because it
    is already linked to an import.
    """
    h = auth_headers
    groceries = client.post(
        "/api/categories",
        headers=h,
        json={"kind": "expense", "name": "Groceries"},
    ).json()
    manual = client.post(
        "/api/transactions",
        headers=h,
        json={
            "category_id": groceries["id"],
            "amount": "40.00",
            "date": "2026-08-02",
            "note": "Costco",
        },
    )
    assert manual.status_code == 201, manual.text
    manual_id = manual.json()["id"]
    csv = b"""Trans. Date,Post Date,Description,Amount,Category
08/02/2026,08/03/2026,COSTCO WHSE #123,40.10,Supermarkets
08/03/2026,08/04/2026,COSTCO WHSE #999,40.90,Supermarkets
"""
    committed = client.post(
        "/api/imports",
        headers=h,
        files={"file": ("Discover-two-costco.csv", BytesIO(csv), "text/csv")},
        data={"date_from": "2026-08-01", "date_to": "2026-08-31"},
    )
    assert committed.status_code == 200, committed.text
    items = committed.json()["inbox"]["items"]
    first = next(i for i in items if i["description"].endswith("#123"))
    second = next(i for i in items if i["description"].endswith("#999"))
    assert first["matched_transaction"]["id"] == manual_id
    assert second["matched_transaction"] is None

    kept = client.post(
        f"/api/imports/candidates/{first['id']}/accept",
        headers=h,
        json={"category_id": groceries["id"]},
    )
    assert kept.status_code == 200, kept.text

    leftover = client.get("/api/imports/inbox", headers=h).json()["items"]
    assert len(leftover) == 1
    assert leftover[0]["id"] == second["id"]
    assert leftover[0]["matched_transaction"]["id"] == manual_id

    merged = client.post(
        f"/api/imports/candidates/{second['id']}/merge",
        headers=h,
        json={"transaction_id": manual_id},
    )
    assert merged.status_code == 200, merged.text
    updated = client.get(f"/api/transactions/{manual_id}", headers=h).json()
    assert Decimal(updated["amount"]) == Decimal("40.90")


def test_accept_prefills_sibling_labels_without_a_query_per_row(
    auth_headers: dict[str, str],
) -> None:
    h = auth_headers
    groceries = client.post(
        "/api/categories",
        headers=h,
        json={"kind": "expense", "name": "Groceries"},
    ).json()
    household = client.post(
        "/api/categories",
        headers=h,
        json={"kind": "expense", "name": "Household"},
    ).json()
    lines = ["Trans. Date,Post Date,Description,Amount,Category"]
    for i in range(36):
        day = (i % 27) + 1
        lines.append(
            f"08/{day:02d}/2026,08/{day:02d}/2026,VENDOR{i:02d} MARKET,{20 + i}.25,Supermarkets"
        )
    committed = client.post(
        "/api/imports",
        headers=h,
        files={"file": ("Discover-many.csv", BytesIO("\n".join(lines).encode()), "text/csv")},
        data={"date_from": "2026-08-01", "date_to": "2026-08-31"},
    )
    assert committed.status_code == 200, committed.text
    inbox = committed.json()["inbox"]["items"]
    assert len(inbox) == 36
    chosen = inbox[0]

    from sqlalchemy import event

    from app.database import engine

    statements: list[str] = []

    def before_cursor_execute(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", before_cursor_execute)
    try:
        accepted = client.post(
            f"/api/imports/candidates/{chosen['id']}/accept",
            headers=h,
            json={"category_id": household["id"]},
        )
    finally:
        event.remove(engine, "before_cursor_execute", before_cursor_execute)
    assert accepted.status_code == 200, accepted.text
    # Auth, the insert, and a couple of batched prefill lookups. A per-row
    # merchant lookup for the other 35 charges would be well past this.
    assert len(statements) < 45, len(statements)

    leftover = client.get("/api/imports/inbox", headers=h).json()["items"]
    assert len(leftover) == 35
    assert all(row["category_id"] == household["id"] for row in leftover)
    assert groceries["id"] != household["id"]


def test_gas_category_name_guesses_gasoline_label(
    auth_headers: dict[str, str],
) -> None:
    h = auth_headers
    gas = client.post(
        "/api/categories",
        headers=h,
        json={"kind": "expense", "name": "Gas"},
    ).json()
    csv = b"""Trans. Date,Post Date,Description,Amount,Category
08/20/2026,08/21/2026,SHELL OIL 123,38.40,Gasoline
"""
    first = client.post(
        "/api/imports",
        headers=h,
        files={"file": ("Discover-shell.csv", BytesIO(csv), "text/csv")},
        data={"date_from": "2026-08-01", "date_to": "2026-08-31"},
    )
    shell = first.json()["inbox"]["items"][0]
    assert shell["category_id"] == gas["id"]
    assert shell["category_source"] == "label"
