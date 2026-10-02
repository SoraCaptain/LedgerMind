"""Transaction image attachments: upload cap, compression, fetch, delete,
txn-delete cascade — against a temporary ATTACHMENT_DIR."""

import io

import pytest
from PIL import Image

from app.core.config import settings
from app.models.account import Account
from app.models.transaction import Transaction, TransactionType
from app.services import attachment_storage


def _jpeg(width=800, height=600, color=(120, 140, 160)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buf, "JPEG", quality=90)
    return buf.getvalue()


@pytest.fixture(autouse=True)
def _tmp_attachment_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "ATTACHMENT_DIR", str(tmp_path / "atts"))
    yield


def _mk_txn(db, name="ATT钱包") -> int:
    acc = Account(user_id=1, name=name, type="cash", default_currency="CNY")
    db.add(acc)
    db.flush()
    tx = Transaction(
        type=TransactionType.expense, ledger_id=1, user_id=1, account_id=acc.id,
        original_amount=10, currency="CNY", base_amount=10, base_currency="CNY",
    )
    db.add(tx)
    db.commit()
    return tx.id


def _upload(client, tx_id, files):
    return client.post(
        f"/api/v1/transactions/{tx_id}/attachments",
        files=[("files", (f"img{i}.jpg", data, "image/jpeg")) for i, data in enumerate(files)],
    )


def test_upload_compresses_and_caps_at_three(client, db):
    tx_id = _mk_txn(db)
    big = _jpeg(width=3000, height=2000)  # gets resized to ≤1600px

    resp = _upload(client, tx_id, [big, _jpeg(200, 100), _jpeg(200, 100)])
    assert resp.status_code == 201, resp.text
    rows = resp.json()
    assert len(rows) == 3
    assert [r["sort_order"] for r in rows] == [1, 2, 3]
    assert rows[0]["mime"] == "image/jpeg"
    # 3000x2000 → shortest edge 1024, aspect kept
    assert (rows[0]["width"], rows[0]["height"]) == (1536, 1024)

    resp = _upload(client, tx_id, [_jpeg(100, 100)])
    assert resp.status_code == 422
    assert "3" in resp.json()["detail"]


def test_fetch_original_and_thumb(client, db):
    tx_id = _mk_txn(db, name="ATT钱包2")
    resp = _upload(client, tx_id, [_jpeg(1200, 900)])
    att = resp.json()[0]

    orig = client.get(f"/api/v1/attachments/key/{att['storage_key']}")
    assert orig.status_code == 200
    assert orig.headers["content-type"] == "image/jpeg"
    assert orig.headers.get("etag")
    w, h = Image.open(io.BytesIO(orig.content)).size
    assert (w, h) == (1200, 900)

    thumb = client.get(f"/api/v1/attachments/key/{att['storage_key']}?size=thumb")
    tw, th = Image.open(io.BytesIO(thumb.content)).size
    assert max(tw, th) == 300  # thumbnail shrunk to ≤300px
    assert len(thumb.content) < len(orig.content)

    # unknown keys 404; the old enumerable numeric-id GET is gone (405)
    assert client.get("/api/v1/attachments/key/nonexistent").status_code == 404
    assert client.get(f"/api/v1/attachments/{att['id']}").status_code == 405


def test_delete_removes_row_and_files(client, db, tmp_path):
    tx_id = _mk_txn(db, name="ATT钱包3")
    resp = _upload(client, tx_id, [_jpeg(400, 300)])
    att = resp.json()[0]

    listing = client.get(f"/api/v1/transactions/{tx_id}/attachments").json()
    assert len(listing) == 1

    assert client.delete(f"/api/v1/attachments/{att['id']}").status_code == 204
    assert client.get(f"/api/v1/attachments/key/{att['storage_key']}").status_code == 404
    assert client.get(f"/api/v1/transactions/{tx_id}/attachments").json() == []
    # both files and the bucket dir are gone
    left = list((tmp_path / "atts").rglob("*"))
    assert left == []


def test_invalid_upload_rejected_and_rolls_back_files(client, db, tmp_path):
    tx_id = _mk_txn(db, name="ATT钱包4")
    # first file valid, second is not an image → whole request fails, no files kept
    resp = _upload(client, tx_id, [_jpeg(100, 100), b"not an image at all"])
    assert resp.status_code == 422
    assert list((tmp_path / "atts").rglob("*")) == []

    resp = client.post(
        f"/api/v1/transactions/{tx_id}/attachments",
        files=[("files", ("doc.pdf", b"x", "application/pdf"))],
    )
    assert resp.status_code == 415


def test_delete_txn_cascades_attachments(client, db):
    tx_id = _mk_txn(db, name="ATT钱包5")
    resp = _upload(client, tx_id, [_jpeg(300, 300), _jpeg(300, 300)])
    att_ids = [r["id"] for r in resp.json()]

    assert client.delete(f"/api/v1/transactions/{tx_id}").status_code == 204
    for aid in att_ids:
        assert client.get(f"/api/v1/attachments/{aid}").status_code == 405  # numeric GET removed


def test_upload_missing_txn_404(client, db):
    resp = _upload(client, 99999, [_jpeg(100, 100)])
    assert resp.status_code == 404


def test_store_image_roundtrip_dimensions():
    # 2000x1500 → shortest edge 1024 (aspect kept); smaller input passes through
    stored = attachment_storage.store_image(_jpeg(2000, 1500))
    assert (stored["width"], stored["height"]) == (1365, 1024)
    kept = attachment_storage.store_image(_jpeg(800, 500))
    assert (kept["width"], kept["height"]) == (800, 500)
    for s in (stored, kept):
        assert attachment_storage.file_path(s["key"]).is_file()
        assert attachment_storage.file_path(s["key"], thumb=True).is_file()
        attachment_storage.delete_files(s["key"])
