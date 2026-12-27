"""Serve the static Next export and API on one origin in a single container."""
import os
from pathlib import Path
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

root = Path(__file__).parent / "public"
if not root.exists():
    root = Path(__file__).resolve().parents[1] / "frontend" / "out"
if os.getenv("STAGING_PREVIEW") == "true":
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/api/health")
    def preview_health():
        return {"status": "preview", "data_access": False}

    @app.get("/api/events")
    def empty():
        return []

    @app.api_route("/api/{path:path}", methods=["GET", "POST", "PUT", "DELETE"])
    def unavailable(path: str):
        raise HTTPException(503, "Preview only. Event data and sign-in are disabled.")
else:
    from app.main import app

app.mount("/_next", StaticFiles(directory=root / "_next"), name="next")


@app.get("/event/{code}")
def event(code: str):
    return FileResponse(root / "event/EVENT.html")


@app.get("/event/{code}/gallery")
def gallery(code: str):
    return FileResponse(root / "event/EVENT/gallery.html")


@app.get("/my-photos/{token}")
def shared(token: str):
    return FileResponse(root / "my-photos/preview.html", headers={"Referrer-Policy": "no-referrer"})


@app.get("/")
def home():
    return FileResponse(root / "index.html")


@app.get("/admin")
def admin():
    return FileResponse(root / "admin.html")


app.mount("/", StaticFiles(directory=root), name="site")
