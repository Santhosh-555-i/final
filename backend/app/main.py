import asyncio
import os
from fastapi import FastAPI, Response, HTTPException
from fastapi.middleware.cors import CORSMiddleware

from app.config import settings

from app.routers import events, photos, auth, clusters, sharing, admin_sync, search_face

app = FastAPI(
    title=settings.PROJECT_NAME,
    version=settings.VERSION,
    docs_url="/docs",
    redoc_url="/redoc"
)

from fastapi import Depends, Request
from time import monotonic

# Per-process window for the single-worker free deployment.
windows = {}
media_slot = asyncio.Semaphore(1)

@app.middleware("http")
async def limits(request: Request, call_next):
    if request.method in {"POST", "PUT", "DELETE"}:
        path = request.url.path
        maximum = 12 * 1024**2 if path.endswith(("/upload-batch", "/match", "/search-face")) else 256 * 1024
        length = request.headers.get("content-length", "0" if request.method == "DELETE" else "")
        if not length.isdigit() or len(length) > 10 or int(length) > maximum:
            return Response(status_code=413)
        minute = int(monotonic() // 60)
        if minute not in windows:
            windows.clear()
            windows[minute] = {}
        counts = windows[minute]
        login = path.endswith(("/login", "/verify-password"))
        key = (request.client.host if request.client else "", login)
        if len(counts) >= 4096 or counts.get(key, 0) >= (8 if login else 90):
            return Response(status_code=429, headers={"Retry-After": "60"})
        counts[key] = counts.get(key, 0) + 1
    heavy = request.url.path.endswith(("/upload-batch", "/match", "/search-face", "/download-zip", "/import-drive"))
    if heavy:
        if media_slot.locked():
            return Response(status_code=429, headers={"Retry-After": "3"})
        async with media_slot:
            response = await call_next(request)
    else:
        response = await call_next(request)
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS", "HEAD", "PATCH"],
    allow_headers=["*"],
    expose_headers=["*"],
)

from fastapi.middleware.gzip import GZipMiddleware

# Configure High-Speed GZip Compression
app.add_middleware(GZipMiddleware, minimum_size=800)

# Include API Routers
app.include_router(auth.router, prefix=settings.API_PREFIX)
app.include_router(events.router, prefix=settings.API_PREFIX)
app.include_router(photos.router, prefix=settings.API_PREFIX)
app.include_router(admin_sync.router, dependencies=[Depends(auth.get_current_admin)], prefix=settings.API_PREFIX)
app.include_router(search_face.router, prefix=settings.API_PREFIX)
app.include_router(clusters.router, prefix=settings.API_PREFIX)
app.include_router(sharing.router, prefix=settings.API_PREFIX)

@app.get("/api")
def root():
    return {
        "message": "Welcome to EventLens AI Facial Recognition & Photo Distribution API",
        "docs": "/docs",
        "health": "/api/health",
        "endpoints": {
            "admin_sync_drive": "/api/admin/sync-drive",
            "admin_index_faces": "/api/admin/index-faces",
            "admin_backfill_embeddings": "/api/admin/backfill-embeddings",
            "search_face": "/api/search-face",
            "events": "/api/events",
            "photos": "/api/photos/upload-batch"
        }
    }

@app.get("/health")
@app.get("/api/health")
def health_check():
    return {
        "status": "healthy",
        "project": settings.PROJECT_NAME,
        "version": settings.VERSION,
        "supabase_configured": bool(settings.SUPABASE_URL),
        "db_mode": settings.DB_MODE
    }
