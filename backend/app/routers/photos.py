from fastapi import Request
from app.routers.auth import event_access
from PIL import Image
import io
import zipfile
import requests
import os
import tempfile
from typing import List, Optional
from pydantic import BaseModel
from fastapi import APIRouter, UploadFile, File, Form, HTTPException, status, Response, Depends
from fastapi.responses import StreamingResponse
from fastapi.concurrency import run_in_threadpool
from app.schemas import PhotoOut, MatchResponse, PhotoMatchResult
from app.database import db_service
from app.storage import storage_service
from app.ml_engine import ml_engine
from app.config import settings
from app.routers.auth import get_current_admin

router = APIRouter(prefix="/photos", tags=["Photos"])

def validate_image(data):
    if len(data) > 10 * 1024**2:
        raise HTTPException(413, "Maximum image size is 10 MiB")
    try:
        with Image.open(io.BytesIO(data), formats=["JPEG", "PNG", "WEBP"]) as image:
            if image.width * image.height > 16000000 or getattr(image, "is_animated", False):
                raise ValueError()
            image.verify()
    except Exception:
        raise HTTPException(422, "Use a valid JPEG, PNG or WebP up to 16 megapixels")


@router.post("/upload-batch", response_model=List[PhotoOut], status_code=201)
def upload_photos_batch(event_id: str = Form(...), files: List[UploadFile] = File(...),
                        admin_email: str = Depends(get_current_admin)):
    if not 1 <= len(files) <= 4:
        raise HTTPException(422, "Upload one to four photos")
    event = db_service.get_event_by_id(event_id)
    if not event:
        raise HTTPException(404, "Unknown event")
    result = []
    for file in files:
        data = file.file.read(10 * 1024**2 + 1)
        validate_image(data)
        faces = ml_engine.extract_faces_and_embeddings(data) if settings.INDEX_CONSENT else []
        raw, thumb = storage_service.save_photo_and_thumbnail(data, file.filename or "photo.jpg")
        result.append(db_service.insert_photo_and_embeddings(event["id"], raw, thumb, faces))
    return result


@router.post("/match", response_model=MatchResponse)
def match_attendee_selfie(
    request: Request,
    event_id: str = Form(...),
    selfie: UploadFile = File(...)
):
    """
    Accepts selfie image + event_id.
    Extracts 512-d embedding in-memory, DOES NOT save selfie to disk or DB,
    and performs Cosine Similarity Vector Search in database.
    """
    event_id = event_access(request, event_id)
    require_consent(request, event_id)
    content = selfie.file.read(10 * 1024**2 + 1)
    validate_image(content)
    if not content or len(content) < 100:
        raise HTTPException(status_code=400, detail="Invalid image file provided.")

    # Extract 512-d embedding from selfie
    selfie_vector = ml_engine.extract_single_selfie_embedding(content)
    if not selfie_vector:
        raise HTTPException(
            status_code=400,
            detail="No face detected in your selfie. Please ensure good lighting, face the camera directly, and try again."
        )

    # Perform vector similarity search
    matches_raw = db_service.match_selfie_vector(
        event_id=event_id,
        selfie_vector=selfie_vector,
        threshold=settings.SIMILARITY_THRESHOLD
    )

    matches = [PhotoMatchResult(**m) for m in matches_raw]

    message = f"Found {len(matches)} matching photo(s) of you!" if matches else "No photos matched your selfie in this event gallery."
    return MatchResponse(
        count=len(matches),
        matches=matches,
        message=message
    )


def require_consent(request, event_id):
    if not settings.INDEX_CONSENT or request.headers.get("x-biometric-consent") != "yes":
        raise HTTPException(403, "Face search requires consent and enabled indexing")
    if not db_service.get_event_settings(event_id).get("selfie_search_enabled"):
        raise HTTPException(403, "Selfie search disabled")


@router.get("/file/{filename}")
def get_photo_file(request: Request, filename: str):
    name = storage_service.authorize(str(request.url))
    content = storage_service.get_photo_bytes(name)
    if not content:
        raise HTTPException(404, "Photo unavailable")
    import mimetypes
    return Response(content, media_type=mimetypes.guess_type(name)[0] or "application/octet-stream")


@router.post("/download-zip")
def download_photos_zip(
    photo_urls: List[str]
):
    """
    Downloads photos and streams a .zip archive without holding it entirely in RAM.
    """
    if not photo_urls:
        raise HTTPException(status_code=400, detail="No photo URLs provided for download.")
    
    if len(photo_urls) > 100:
        raise HTTPException(status_code=400, detail="Too many photos requested. Max 100.")

    photo_urls = [storage_service.authorize(url) for url in photo_urls]
    # Use SpooledTemporaryFile to spill to disk if > 10MB
    zip_buffer = tempfile.SpooledTemporaryFile(max_size=10 * 1024 * 1024)
    try:
        with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_STORED) as zf:
            for idx, url in enumerate(photo_urls, 1):
                photo_bytes = storage_service.get_photo_bytes(url)
                if not photo_bytes:
                    raise HTTPException(404, "Photo unavailable. Refresh the gallery.")
                if zip_buffer.tell() + len(photo_bytes) > 128 * 1024**2:
                    raise HTTPException(413, "Select fewer photos. ZIP limit is 128 MiB.")
                zf.writestr(f"event_photo_{idx}{os.path.splitext(url)[1]}", photo_bytes)
    except Exception:
        zip_buffer.close()
        raise
    zip_buffer.seek(0)
    
    def file_iterator():
        try:
            while True:
                chunk = zip_buffer.read(65536)
                if not chunk:
                    break
                yield chunk
        finally:
            zip_buffer.close()
            
    return StreamingResponse(
        file_iterator(),
        media_type="application/zip",
        headers={"Content-Disposition": "attachment; filename=EventLens_My_Photos.zip"}
    )

class DeleteBatchRequest(BaseModel):
    photo_ids: List[str]

@router.delete("/{photo_id}")
def delete_photo(photo_id: str, admin_email: str = Depends(get_current_admin)):
    """
    Deletes a photo and its associated face embeddings.
    """
    success = db_service.delete_photo(photo_id)
    return {"success": success, "message": f"Photo {photo_id} deleted successfully."}

@router.post("/delete-batch")
def delete_photos_batch(req: DeleteBatchRequest, admin_email: str = Depends(get_current_admin)):
    """
    Deletes a batch of photos and their associated face embeddings in bulk.
    """
    count = db_service.delete_photos_batch(req.photo_ids)
    return {"success": True, "count": count, "message": f"Successfully deleted {count} photo(s)."}
