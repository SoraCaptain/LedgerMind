import pytest


def _make_category(client, name="饮食", cat_type="expense"):
    resp = client.post(
        "/api/v1/categories/",
        json={"name": name, "type": cat_type},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


class TestCategoryCRUD:
    def test_create_category(self, client):
        cat = _make_category(client)
        assert cat["name"] == "饮食"
        assert cat["type"] == "expense"
        assert "id" in cat

    def test_create_duplicate_category_returns_409(self, client):
        _make_category(client, name="UniqueCategory")
        resp = client.post(
            "/api/v1/categories/",
            json={"name": "UniqueCategory", "type": "expense"},
        )
        assert resp.status_code == 409

    def test_create_income_category(self, client):
        cat = _make_category(client, name="工资", cat_type="income")
        assert cat["type"] == "income"

    def test_create_transfer_category(self, client):
        cat = _make_category(client, name="转账费", cat_type="transfer")
        assert cat["type"] == "transfer"

    def test_invalid_type_rejected(self, client):
        resp = client.post(
            "/api/v1/categories/",
            json={"name": "BadType", "type": "invalid_type"},
        )
        assert resp.status_code == 422

    def test_list_categories(self, client):
        _make_category(client, name="ListCat1")
        _make_category(client, name="ListCat2")
        resp = client.get("/api/v1/categories/")
        assert resp.status_code == 200
        names = [c["name"] for c in resp.json()]
        assert "ListCat1" in names
        assert "ListCat2" in names

    def test_get_category(self, client):
        cat = _make_category(client, name="GetCat")
        resp = client.get(f"/api/v1/categories/{cat['id']}")
        assert resp.status_code == 200
        assert resp.json()["name"] == "GetCat"

    def test_get_nonexistent_category_returns_404(self, client):
        resp = client.get("/api/v1/categories/999999")
        assert resp.status_code == 404

    def test_update_category(self, client):
        cat = _make_category(client, name="UpdateCat")
        resp = client.put(
            f"/api/v1/categories/{cat['id']}",
            json={"type": "income"},
        )
        assert resp.status_code == 200
        assert resp.json()["type"] == "income"

    def test_update_category_rename_to_existing_name_returns_409(self, client):
        """UNIQUE(user_id, name) must surface as 409, not a raw IntegrityError."""
        _make_category(client, name="RenameTaken")
        cat = _make_category(client, name="RenameFree")
        resp = client.put(f"/api/v1/categories/{cat['id']}", json={"name": "RenameTaken"})
        assert resp.status_code == 409
        # no-op rename (same name) stays legal
        resp2 = client.put(f"/api/v1/categories/{cat['id']}", json={"name": "RenameFree"})
        assert resp2.status_code == 200

    def test_delete_category_in_use_returns_409(self, client):
        """A category referenced by transactions must not be deletable —
        the FK would raise a raw IntegrityError (500 on PostgreSQL)."""
        cat = _make_category(client, name="InUseCat")
        acc = client.post(
            "/api/v1/accounts/",
            json={"name": "InUseCat_acc", "type": "cash", "default_currency": "CNY"},
        )
        assert acc.status_code == 201, acc.text
        tx = client.post(
            "/api/v1/transactions/",
            json={
                "type": "expense",
                "ledger_id": 1,
                "account_id": acc.json()["id"],
                "category_id": cat["id"],
                "original_amount": "10",
                "currency": "CNY",
            },
        )
        assert tx.status_code == 201, tx.text

        resp = client.delete(f"/api/v1/categories/{cat['id']}")
        assert resp.status_code == 409
        assert "1" in resp.json()["detail"]
        # still there
        assert client.get(f"/api/v1/categories/{cat['id']}").status_code == 200

    def test_delete_category(self, client):
        cat = _make_category(client, name="DeleteCat")
        resp = client.delete(f"/api/v1/categories/{cat['id']}")
        assert resp.status_code == 204
        resp2 = client.get(f"/api/v1/categories/{cat['id']}")
        assert resp2.status_code == 404


def test_category_aliases_column_round_trips(db):
    """aliases (JSON list) persists — the ledger-import flow writes confirmed
    source-category mappings here (LEDGER_IMPORT_DESIGN.md §6)."""
    from app.models.category import Category

    cat = Category(user_id=1, name="餐饮", type="expense", aliases=["蔬菜", "水果"])
    db.add(cat)
    db.commit()
    db.refresh(cat)

    loaded = db.get(Category, cat.id)
    assert loaded.aliases == ["蔬菜", "水果"]

    loaded.aliases = (loaded.aliases or []) + ["买菜"]
    db.commit()
    db.refresh(loaded)
    assert "买菜" in (loaded.aliases or [])
