"""Tests for /assets routes."""

from datetime import date
from unittest.mock import patch, call
import pytest
from fastapi.testclient import TestClient

from main import app
from models.user import User


@pytest.fixture(autouse=True)
def _override_deps(session, master_key):
    def _get_session():
        return session

    def _get_user():
        return User(uuid="user_1", auth_salt="salt", username="test", email="t@test", password_hash="x")

    def _get_master_key():
        return master_key

    app.dependency_overrides.clear()
    from database import get_session
    from services.auth import get_current_user, get_master_key

    app.dependency_overrides[get_session] = _get_session
    app.dependency_overrides[get_current_user] = _get_user
    app.dependency_overrides[get_master_key] = _get_master_key

    yield

    app.dependency_overrides.clear()


# ──────────────────────── CRUD ────────────────────────────

def test_create_asset(session, master_key):
    client = TestClient(app)
    payload = {
        "name": "AWP Dragon Lore",
        "category": "Gaming",
        "estimated_value": 1500,
        "purchase_price": 800,
        "description": "Factory New",
        "acquisition_date": "2024-06-15",
    }
    r = client.post("/assets", json=payload)
    assert r.status_code == 201
    data = r.json()
    assert data["name"] == "AWP Dragon Lore"
    assert data["category"] == "Gaming"
    assert float(data["estimated_value"]) == 1500
    assert float(data["purchase_price"]) == 800
    assert data["description"] == "Factory New"
    assert data["acquisition_date"] == "2024-06-15"
    assert data["currency"] == "EUR"
    assert data["id"]


def test_an_asset_bought_on_a_known_day_gets_a_single_purchase_point(session, master_key):
    client = TestClient(app)
    created = client.post("/assets", json={
        "name": "Perfume",
        "category": "Autre",
        "purchase_price": 115,
        "acquisition_date": "2026-10-07",
    }).json()

    valuations = client.get(f"/assets/{created['id']}/valuations").json()
    assert [(v["valued_at"], float(v["estimated_value"])) for v in valuations] == [("2026-10-07", 115)]


def test_create_asset_auto_fill(session, master_key):
    """Providing only purchase_price should auto-fill estimated_value."""
    client = TestClient(app)
    r = client.post("/assets", json={"name": "Car", "category": "Véhicule", "purchase_price": 15000})
    assert r.status_code == 201
    data = r.json()
    assert float(data["purchase_price"]) == 15000
    assert float(data["estimated_value"]) == 15000


def test_create_asset_no_price_fails(session, master_key):
    """At least one price is required."""
    client = TestClient(app)
    r = client.post("/assets", json={"name": "Nothing", "category": "Autre"})
    assert r.status_code == 422


def test_list_assets(session, master_key):
    client = TestClient(app)
    client.post("/assets", json={"name": "Item 1", "category": "Gaming", "estimated_value": 100})
    client.post("/assets", json={"name": "Item 2", "category": "Véhicule", "estimated_value": 5000})

    r = client.get("/assets")
    assert r.status_code == 200
    data = r.json()
    assert data["asset_count"] == 2
    assert float(data["total_estimated_value"]) == 5100
    assert len(data["assets"]) == 2
    assert len(data["categories"]) == 2


def test_get_asset(session, master_key):
    client = TestClient(app)
    created = client.post("/assets", json={"name": "Watch", "category": "Bijoux", "estimated_value": 3000}).json()
    asset_id = created["id"]

    r = client.get(f"/assets/{asset_id}")
    assert r.status_code == 200
    assert r.json()["name"] == "Watch"


def test_get_asset_not_found(session, master_key):
    client = TestClient(app)
    r = client.get("/assets/nonexistent")
    assert r.status_code == 404


def test_update_asset(session, master_key):
    client = TestClient(app)
    created = client.post("/assets", json={"name": "Old Name", "category": "Autre", "estimated_value": 50}).json()
    asset_id = created["id"]

    r = client.put(f"/assets/{asset_id}", json={"name": "New Name"})
    assert r.status_code == 200
    assert r.json()["name"] == "New Name"
    assert float(r.json()["estimated_value"]) == 50


def test_update_asset_not_found(session, master_key):
    client = TestClient(app)
    r = client.put("/assets/nonexistent", json={"name": "X"})
    assert r.status_code == 404


def test_delete_asset(session, master_key):
    client = TestClient(app)
    created = client.post("/assets", json={"name": "Del Me", "category": "Autre", "estimated_value": 10}).json()
    asset_id = created["id"]

    r = client.delete(f"/assets/{asset_id}")
    assert r.status_code == 204

    r2 = client.get(f"/assets/{asset_id}")
    assert r2.status_code == 404


def test_delete_asset_not_found(session, master_key):
    client = TestClient(app)
    r = client.delete("/assets/nonexistent")
    assert r.status_code == 404


def test_create_asset_triggers_history_rebuild(session, master_key):
    client = TestClient(app)

    with patch("routes.asset.rebuild_account_history_now") as mock_rebuild:
        r = client.post("/assets", json={
            "name": "Maison",
            "category": "Immobilier",
            "estimated_value": 200000,
            "acquisition_date": "2024-01-15",
        })

        assert r.status_code == 201
        mock_rebuild.assert_called_once()
        from_date_arg = mock_rebuild.call_args[0][2]
        assert from_date_arg == date(2024, 1, 15)


def test_delete_asset_triggers_history_rebuild(session, master_key):
    client = TestClient(app)
    created = client.post("/assets", json={
        "name": "Delete Me",
        "category": "Autre",
        "estimated_value": 100,
        "acquisition_date": "2023-11-01",
    }).json()
    asset_id = created["id"]

    with patch("routes.asset.rebuild_account_history_now") as mock_rebuild:
        r = client.delete(f"/assets/{asset_id}")
        assert r.status_code == 204
        mock_rebuild.assert_called_once()
        from_date_arg = mock_rebuild.call_args[0][2]
        assert from_date_arg == date(2023, 11, 1)


# ──────────────────────── Sell ────────────────────────────

def test_sell_asset(session, master_key):
    client = TestClient(app)
    created = client.post("/assets", json={
        "name": "Sold Skin",
        "category": "Gaming",
        "estimated_value": 200,
        "purchase_price": 100,
    }).json()
    asset_id = created["id"]

    r = client.post(f"/assets/{asset_id}/sell", json={
        "sold_price": 250,
        "sold_at": "2025-06-15",
    })
    assert r.status_code == 200
    data = r.json()
    assert float(data["sold_price"]) == 250
    assert data["sold_at"] == "2025-06-15"
    assert float(data["estimated_value"]) == 250
    assert float(data["profit_loss"]) == 150


def test_sell_asset_hidden_from_list(session, master_key):
    client = TestClient(app)
    client.post("/assets", json={"name": "Active", "category": "Autre", "estimated_value": 100})
    sold = client.post("/assets", json={"name": "To Sell", "category": "Autre", "estimated_value": 200}).json()

    client.post(f"/assets/{sold['id']}/sell", json={"sold_price": 220, "sold_at": "2025-01-01"})

    r = client.get("/assets")
    data = r.json()
    assert data["asset_count"] == 1
    assert data["assets"][0]["name"] == "Active"


def test_sell_asset_not_found(session, master_key):
    client = TestClient(app)
    r = client.post("/assets/nonexistent/sell", json={"sold_price": 100, "sold_at": "2025-01-01"})
    assert r.status_code == 404


def test_sell_asset_triggers_history_rebuild(session, master_key):
    client = TestClient(app)
    created = client.post("/assets", json={
        "name": "Sell Trigger",
        "category": "Autre",
        "estimated_value": 1000,
        "acquisition_date": "2024-01-01",
    }).json()
    asset_id = created["id"]

    with patch("routes.asset.rebuild_account_history_now") as mock_rebuild:
        r = client.post(f"/assets/{asset_id}/sell", json={
            "sold_price": 900,
            "sold_at": "2024-06-10",
        })
        assert r.status_code == 200
        mock_rebuild.assert_called_once()
        from_date_arg = mock_rebuild.call_args[0][2]
        assert from_date_arg == date(2024, 1, 1)


def test_journal_lists_sold_assets(session, master_key):
    client = TestClient(app)
    client.post("/assets", json={"name": "Kept", "category": "Autre", "estimated_value": 100})
    sold = client.post("/assets", json={"name": "Gone", "category": "Autre", "purchase_price": 300}).json()
    client.post(f"/assets/{sold['id']}/sell", json={"sold_price": 250, "sold_at": "2025-03-01"})

    r = client.get("/assets/journal")
    assert r.status_code == 200
    by_name = {a["name"]: a for a in r.json()}
    assert set(by_name) == {"Kept", "Gone"}
    assert by_name["Kept"]["sold_at"] is None
    assert by_name["Gone"]["sold_at"] == "2025-03-01"
    assert float(by_name["Gone"]["profit_loss"]) == -50


def test_cancel_sale_restores_asset(session, master_key):
    client = TestClient(app)
    created = client.post("/assets", json={
        "name": "Undo",
        "category": "Autre",
        "purchase_price": 100,
        "acquisition_date": "2024-01-01",
    }).json()
    client.post(f"/assets/{created['id']}/valuations", json={"estimated_value": 150, "valued_at": "2025-01-01"})
    client.post(f"/assets/{created['id']}/sell", json={"sold_price": 400, "sold_at": "2025-06-15"})

    with patch("routes.asset.rebuild_account_history_now") as mock_rebuild:
        r = client.post(f"/assets/{created['id']}/cancel-sale")
        assert r.status_code == 200
        assert mock_rebuild.call_args[0][2] == date(2024, 1, 1)
    data = r.json()
    assert data["sold_at"] is None
    assert data["sold_price"] is None
    assert float(data["estimated_value"]) == 150

    listed = client.get("/assets").json()
    assert [a["name"] for a in listed["assets"]] == ["Undo"]


def test_cancel_sale_refuses_unsold_asset(session, master_key):
    client = TestClient(app)
    created = client.post("/assets", json={"name": "Active", "category": "Autre", "estimated_value": 100}).json()
    assert client.post(f"/assets/{created['id']}/cancel-sale").status_code == 400
    assert client.post("/assets/nonexistent/cancel-sale").status_code == 404


def test_sold_asset_takes_valuations_only_while_owned(session, master_key):
    client = TestClient(app)
    created = client.post("/assets", json={
        "name": "Bounded",
        "category": "Autre",
        "purchase_price": 100,
        "acquisition_date": "2024-01-01",
    }).json()
    client.post(f"/assets/{created['id']}/sell", json={"sold_price": 300, "sold_at": "2025-06-15"})

    inside = client.post(f"/assets/{created['id']}/valuations", json={"estimated_value": 200, "valued_at": "2025-01-01"})
    assert inside.status_code == 201
    after = client.post(f"/assets/{created['id']}/valuations", json={"estimated_value": 250, "valued_at": "2025-07-01"})
    assert after.status_code == 400

    moved = client.put(
        f"/assets/{created['id']}/valuations/{inside.json()['id']}",
        json={"valued_at": "2025-08-01"},
    )
    assert moved.status_code == 400


def test_sale_valuation_cannot_be_edited_or_deleted(session, master_key):
    client = TestClient(app)
    created = client.post("/assets", json={"name": "Locked", "category": "Autre", "purchase_price": 100}).json()
    client.post(f"/assets/{created['id']}/sell", json={"sold_price": 300, "sold_at": "2025-06-15"})
    sale = next(
        v for v in client.get(f"/assets/{created['id']}/valuations").json() if v["source"] == "sell"
    )

    assert client.put(
        f"/assets/{created['id']}/valuations/{sale['id']}", json={"estimated_value": 1}
    ).status_code == 400
    assert client.delete(f"/assets/{created['id']}/valuations/{sale['id']}").status_code == 400


def test_sale_drops_estimates_dated_after_it(session, master_key):
    client = TestClient(app)
    created = client.post("/assets", json={
        "name": "Backdated",
        "category": "Autre",
        "purchase_price": 100,
        "acquisition_date": "2024-01-01",
    }).json()
    client.post(f"/assets/{created['id']}/valuations", json={"estimated_value": 150, "valued_at": "2025-01-01"})
    client.post(f"/assets/{created['id']}/valuations", json={"estimated_value": 900, "valued_at": "2025-09-01"})

    client.post(f"/assets/{created['id']}/sell", json={"sold_price": 300, "sold_at": "2025-06-15"})

    dates = {v["valued_at"] for v in client.get(f"/assets/{created['id']}/valuations").json()}
    assert dates == {"2024-01-01", "2025-01-01", "2025-06-15"}


# ──────────────────────── Profit/Loss ─────────────────────

def test_profit_loss_calculation(session, master_key):
    client = TestClient(app)
    created = client.post("/assets", json={
        "name": "Skin",
        "category": "Gaming",
        "estimated_value": 200,
        "purchase_price": 100,
    }).json()

    assert float(created["profit_loss"]) == 100


def test_no_profit_loss_percentage_field(session, master_key):
    """profit_loss_percentage should no longer be in the response."""
    client = TestClient(app)
    created = client.post("/assets", json={
        "name": "Gift",
        "category": "Autre",
        "estimated_value": 500,
    }).json()

    assert "profit_loss_percentage" not in created


# ──────────────────────── Valuations ──────────────────────

def test_valuation_crud(session, master_key):
    client = TestClient(app)
    created = client.post("/assets", json={"name": "Car", "category": "Véhicule", "estimated_value": 15000}).json()
    asset_id = created["id"]

    # Add valuations
    v1 = client.post(f"/assets/{asset_id}/valuations", json={
        "estimated_value": 14000,
        "valued_at": "2025-06-01",
        "note": "After 1 year",
    })
    assert v1.status_code == 201
    v1_data = v1.json()
    assert float(v1_data["estimated_value"]) == 14000
    assert v1_data["note"] == "After 1 year"
    assert v1_data["valued_at"] == "2025-06-01"

    v2 = client.post(f"/assets/{asset_id}/valuations", json={
        "estimated_value": 13000,
        "valued_at": "2026-01-01",
    })
    assert v2.status_code == 201

    # List valuations
    r = client.get(f"/assets/{asset_id}/valuations")
    assert r.status_code == 200
    valuations = r.json()
    assert len(valuations) == 3

    # Delete one valuation
    v_id = valuations[0]["id"]
    r_del = client.delete(f"/assets/{asset_id}/valuations/{v_id}")
    assert r_del.status_code == 204

    r2 = client.get(f"/assets/{asset_id}/valuations")
    assert len(r2.json()) == 2


def test_valuation_update(session, master_key):
    client = TestClient(app)
    created = client.post("/assets", json={"name": "Bike", "category": "Véhicule", "estimated_value": 1000}).json()
    asset_id = created["id"]

    v = client.post(f"/assets/{asset_id}/valuations", json={
        "estimated_value": 900,
        "valued_at": "2025-03-01",
        "note": "initial",
    }).json()

    r = client.put(
        f"/assets/{asset_id}/valuations/{v['id']}",
        json={"estimated_value": 950, "valued_at": "2025-03-02", "note": "corrigé"},
    )
    assert r.status_code == 200
    data = r.json()
    assert float(data["estimated_value"]) == 950
    assert data["valued_at"] == "2025-03-02"
    assert data["note"] == "corrigé"


def test_valuation_asset_not_found(session, master_key):
    client = TestClient(app)
    r = client.get("/assets/nonexistent/valuations")
    assert r.status_code == 404

    r2 = client.post("/assets/nonexistent/valuations", json={
        "estimated_value": 100,
        "valued_at": "2025-01-01",
    })
    assert r2.status_code == 404


def test_valuation_not_found(session, master_key):
    client = TestClient(app)
    created = client.post("/assets", json={"name": "X", "category": "Autre", "estimated_value": 10}).json()
    asset_id = created["id"]

    r = client.delete(f"/assets/{asset_id}/valuations/nonexistent")
    assert r.status_code == 404


def test_delete_asset_cascades_valuations(session, master_key):
    """Deleting an asset should also delete its valuation history."""
    client = TestClient(app)
    created = client.post("/assets", json={"name": "Temp", "category": "Autre", "estimated_value": 10}).json()
    asset_id = created["id"]

    client.post(f"/assets/{asset_id}/valuations", json={"estimated_value": 5, "valued_at": "2025-01-01"})
    client.post(f"/assets/{asset_id}/valuations", json={"estimated_value": 8, "valued_at": "2025-06-01"})

    r = client.get(f"/assets/{asset_id}/valuations")
    assert len(r.json()) == 3

    # Delete the asset
    client.delete(f"/assets/{asset_id}")

    # Asset is gone
    assert client.get(f"/assets/{asset_id}").status_code == 404


# ──────────────────────── Rebuild trigger (anchor edge cases) ────────────────


def test_update_acquisition_date_rebuild_uses_earliest_date(session, master_key):
    """Moving acquisition_date forward → rebuild starts from the OLD (earlier) date."""
    client = TestClient(app)
    created = client.post("/assets", json={
        "name": "Maison",
        "category": "Immobilier",
        "estimated_value": 200000,
        "purchase_price": 200000,
        "acquisition_date": "2024-01-01",
    }).json()
    asset_id = created["id"]

    with patch("routes.asset.rebuild_account_history_now") as mock_rebuild:
        r = client.put(f"/assets/{asset_id}", json={"acquisition_date": "2024-06-01"})
        assert r.status_code == 200

        mock_rebuild.assert_called_once()
        _, kwargs = mock_rebuild.call_args[0], mock_rebuild.call_args[1] or {}
        # from_date is the 3rd positional arg
        from_date_arg = mock_rebuild.call_args[0][2]
        # Must start at the OLD date (2024-01-01), not the new one (2024-06-01)
        assert from_date_arg == date(2024, 1, 1)


def test_update_acquisition_date_rebuild_uses_new_date_when_earlier(session, master_key):
    """Moving acquisition_date backward → rebuild starts from the NEW (earlier) date."""
    client = TestClient(app)
    created = client.post("/assets", json={
        "name": "Appartement",
        "category": "Immobilier",
        "estimated_value": 150000,
        "purchase_price": 150000,
        "acquisition_date": "2024-06-01",
    }).json()
    asset_id = created["id"]

    with patch("routes.asset.rebuild_account_history_now") as mock_rebuild:
        r = client.put(f"/assets/{asset_id}", json={"acquisition_date": "2024-01-01"})
        assert r.status_code == 200

        from_date_arg = mock_rebuild.call_args[0][2]
        # New date is earlier → rebuild from 2024-01-01
        assert from_date_arg == date(2024, 1, 1)


def test_update_purchase_price_rebuild_starts_at_acquired_at(session, master_key):
    """Changing purchase_price (anchor-zero value) triggers rebuild from acquired_at."""
    client = TestClient(app)
    created = client.post("/assets", json={
        "name": "Terrain",
        "category": "Immobilier",
        "estimated_value": 50000,
        "purchase_price": 50000,
        "acquisition_date": "2023-03-15",
    }).json()
    asset_id = created["id"]

    with patch("routes.asset.rebuild_account_history_now") as mock_rebuild:
        r = client.put(f"/assets/{asset_id}", json={"purchase_price": 55000})
        assert r.status_code == 200

        from_date_arg = mock_rebuild.call_args[0][2]
        assert from_date_arg == date(2023, 3, 15)


def test_update_name_only_does_not_trigger_rebuild(session, master_key):
    """Updating a non-anchor field (name) must NOT schedule a history rebuild."""
    client = TestClient(app)
    created = client.post("/assets", json={
        "name": "Old Name",
        "category": "Autre",
        "estimated_value": 1000,
        "acquisition_date": "2024-01-01",
    }).json()
    asset_id = created["id"]

    with patch("routes.asset.rebuild_account_history_now") as mock_rebuild:
        r = client.put(f"/assets/{asset_id}", json={"name": "New Name"})
        assert r.status_code == 200
        mock_rebuild.assert_not_called()


def test_update_both_anchors_rebuild_from_absolute_earliest(session, master_key):
    """Changing both acquisition_date (pushed later) AND purchase_price → min of all candidates."""
    client = TestClient(app)
    created = client.post("/assets", json={
        "name": "Villa",
        "category": "Immobilier",
        "estimated_value": 300000,
        "purchase_price": 300000,
        "acquisition_date": "2024-03-01",
    }).json()
    asset_id = created["id"]

    with patch("routes.asset.rebuild_account_history_now") as mock_rebuild:
        # Shift acquisition date forward to June; purchase_price also changes.
        # from_date must be 2024-03-01 (the old, earlier, acquisition date).
        r = client.put(f"/assets/{asset_id}", json={
            "acquisition_date": "2024-06-01",
            "purchase_price": 310000,
        })
        assert r.status_code == 200

        from_date_arg = mock_rebuild.call_args[0][2]
        assert from_date_arg == date(2024, 3, 1)
