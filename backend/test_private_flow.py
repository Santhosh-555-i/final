"""Run in a separate pytest process with synthetic inputs only."""
import io
import os
import secrets
from concurrent.futures import ThreadPoolExecutor

from PIL import Image
from fastapi.testclient import TestClient


def test_flow(tmp_path, monkeypatch):
    monkeypatch.setenv("DB_MODE", "sqlite")
    monkeypatch.setenv("ADMIN_EMAIL", "test@example.invalid")
    monkeypatch.setenv("ADMIN_PASSWORD", secrets.token_hex(20))
    monkeypatch.setenv("ADMIN_JWT_SECRET", secrets.token_hex(32))
    from app.config import settings
    monkeypatch.setattr(settings, "BASE_DIR", str(tmp_path))
    monkeypatch.setattr(settings, "LOCAL_STORAGE_DIR", str(tmp_path))
    monkeypatch.setattr(settings, "INDEX_CONSENT", True)
    from app.main import app
    from app.storage import storage_service
    from app.ml_engine import ml_engine
    from app.database import db_service, DatabaseService
    from app.google_drive_api import google_drive_helper
    assert db_service.db_path.startswith(str(tmp_path))
    vector = [1.] + [0.] * 511
    monkeypatch.setattr(ml_engine, "extract_faces_and_embeddings", lambda data: [{"embedding": vector}])
    monkeypatch.setattr(ml_engine, "extract_single_selfie_embedding", lambda data: vector)
    with TestClient(app) as c:
        assert c.get("/api/admin/stats/no").status_code == 401
        assert c.post("/api/auth/login", json={"email": settings.ADMIN_EMAIL}).status_code == 422
        token = c.post("/api/auth/login", json={"email": settings.ADMIN_EMAIL,
                                               "password": settings.ADMIN_PASSWORD}).json()["token"]
        admin = {"Authorization": "Bearer " + token}
        password = secrets.token_hex(12)
        def create(code):
            response = c.post("/api/events/create", headers=admin, json={
                "event_code": code, "title": code, "password": password})
            assert response.status_code == 201, response.text
            return response.json()["id"]
        first, second = create("ONE"), create("TWO")
        assert c.get("/api/events").json() == []
        assert len(c.get("/api/events", headers=admin).json()) == 2
        unlock = c.post("/api/events/verify-password", json={"event_code": "ONE", "password": password})
        attendee = {"X-Event-Token": unlock.json()["token"]}
        assert c.get("/api/events/ONE").json()["title"] == "Private event"
        assert c.get("/api/events/ONE", headers=attendee).json()["title"] == "ONE"
        assert c.get("/api/events/ONE/photos").status_code == 401
        assert c.get("/api/events/TWO/photos", headers=attendee).status_code == 403
        buf = io.BytesIO()
        Image.new("RGB", (64, 64), "blue").save(buf, "JPEG")
        data = buf.getvalue()
        def upload(event, content):
            return c.post("/api/photos/upload-batch", headers=admin, data={"event_id": event},
                          files={"files": ("image.jpg", content, "image/jpeg")})
        assert upload(first, b"invalid").status_code == 422
        photo = upload(first, data).json()[0]
        other = upload(second, data).json()[0]
        url = photo["image_url"]
        assert c.get(url).content == data
        assert c.get(url.split("?")[0]).status_code == 403
        assert c.get(storage_service.resolve_image_url(url, expires_in=-1)).status_code == 403
        assert c.get("/static/raw/anything.jpg").status_code == 404
        assert c.post("/api/photos/download-zip", json=[url]).content.startswith(b"PK")
        assert c.post("/api/photos/download-zip", json=["https://example.invalid"]).status_code == 403
        def share(item):
            return c.post("/api/sharing/create", headers=attendee,
                          json={"event_id": first, "photo_ids": [item["id"]]})
        assert share(other).status_code == 403
        link = "/api/sharing/" + share(photo).json()["token"]
        assert len(c.get(link).json()["photos"]) == 1
        assert c.delete(link, headers=admin).is_success
        assert c.get(link).status_code == 404
        def search():
            return c.post("/api/search-face", headers=attendee, data={"event_id": first},
                          files={"selfie": ("selfie.jpg", data, "image/jpeg")})
        assert search().status_code == 403
        attendee["X-Biometric-Consent"] = "yes"
        assert [m["photo_id"] for m in search().json()["matches"]] == [photo["id"]]
        with ThreadPoolExecutor(4) as pool:
            assert all(pool.map(lambda _: c.get("/api/events/ONE/photos", headers=attendee).is_success, range(8)))
        assert len(DatabaseService().get_event_photos(first)) == 1
        monkeypatch.setattr(google_drive_helper, "download_file_bytes", lambda fid: data)
        drive = c.post("/api/events/import-drive", headers=admin, json={
            "event_id": first, "drive_link": "https://drive.google.com/file/d/1234567890abcdefghijklmno/view"})
        assert drive.json()["imported_count"] == 1, drive.text
        assert c.post("/api/events/import-drive", headers=admin, json={
            "event_id": first, "drive_link": "https://drive.google.com/file/d/1234567890abcdefghijklmno/view"}).is_success
        assert len(db_service.get_event_photos(first)) == 2
        assert c.delete("/api/sharing/event/" + first + "/biometrics", headers=admin).is_success
        assert search().json()["count"] == 0
        assert c.delete("/api/events/" + first, headers=admin).is_success
        assert c.get(url).status_code == 404
        assert c.get(other["image_url"]).status_code == 200
