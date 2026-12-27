from fastapi import Request, Query
from app.routers.auth import event_access, create_access_token
from fastapi import APIRouter, HTTPException, status, BackgroundTasks, Depends
from typing import List, Optional
from app.schemas import (
    EventCreate, EventOut, VerifyPasswordRequest, 
    VerifyPasswordResponse, DriveImportRequest, DriveImportResponse, PhotoOut
)
from app.database import db_service
from app.drive_importer import drive_importer, task_tracker
from app.routers.auth import get_current_admin

router = APIRouter(prefix="/events", tags=["Events"])

@router.post("/create", response_model=EventOut, status_code=status.HTTP_201_CREATED)
def create_event(event_in: EventCreate, background_tasks: BackgroundTasks, admin_email: str = Depends(get_current_admin)):
    """
    Creates a new event record with optional password protection and Google Drive link.
    """
    if not event_in.password or len(event_in.password.strip()) < 8:
        raise HTTPException(422, "Set an event password of at least 8 characters")
    if event_in.event_code:
        import re
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", event_in.event_code):
            raise HTTPException(422, "Use 1-32 letters, digits, underscores or hyphens")
        existing = db_service.get_event_by_code(event_in.event_code)
        if existing:
            raise HTTPException(
                status_code=400,
                detail=f"Event code '{event_in.event_code}' already exists. Please choose a different code."
            )
            
    try:
        created = db_service.create_event(
            title=event_in.title,
            event_code=event_in.event_code,
            password=event_in.password,
            drive_link=event_in.drive_link
        )
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Failed to create event: {str(e)}"
        )

    # If drive link is specified, trigger drive import in background with tracking
    if event_in.drive_link and event_in.drive_link.strip():
        from app.routers.admin_sync import enqueue_sync
        enqueue_sync(created["id"], event_in.drive_link.strip())

    return created

@router.post("/verify-password", response_model=VerifyPasswordResponse)
def verify_password(req: VerifyPasswordRequest):
    """
    Verifies attendee access password for protected events.
    """
    event = db_service.get_event_by_code(req.event_code)
    if not event:
        raise HTTPException(status_code=404, detail="Event not found.")

    is_valid = event.get("is_protected") and db_service.verify_event_password(event["id"], req.password)
    if not is_valid:
        raise HTTPException(
            status_code=401,
            detail="Incorrect event password. Please check and try again."
        )

    return VerifyPasswordResponse(token=create_access_token({"event": event["id"]}), event_id=event["id"], event_code=event["event_code"], success=True, message="Event access unlocked successfully.")

@router.post("/import-drive", response_model=DriveImportResponse)
def import_google_drive(req: DriveImportRequest, admin_email: str = Depends(get_current_admin)):
    """
    Imports all images from a Google Drive folder/files link, generates embeddings, and saves to event gallery.
    """
    event = db_service.get_event_by_id(req.event_id)
    if not event:
        raise HTTPException(status_code=404, detail="Target event not found.")

    res = drive_importer.import_from_drive_link(req.event_id, req.drive_link)
    if not res.get("success"):
        raise HTTPException(status_code=400, detail=res.get("message", "Failed to import from Google Drive."))

    return DriveImportResponse(**res)

@router.get("", response_model=List[EventOut])
def list_events(request: Request):
    """
    Restrict the event directory to administrators.
    """
    if request.headers.get("authorization"):
        get_current_admin(request.headers["authorization"].removeprefix("Bearer "))
        return db_service.get_all_events()
    return []

@router.get("/{code}", response_model=EventOut)
def get_event(request: Request, code: str):
    """
    Retrieves event details by event_code.
    """
    event = db_service.get_event_by_code(code)
    if not event:
        raise HTTPException(
            status_code=404,
            detail=f"Event with code '{code}' not found."
        )
    if request.headers.get("x-event-token") or request.headers.get("authorization"):
        event_access(request, code)
        return dict(event, drive_link=None, is_protected=True)
    return dict(id=event["id"], event_code=event["event_code"], title="Private event",
                created_at="", photo_count=0, is_protected=True)

@router.get("/{code}/photos", response_model=List[PhotoOut])
def get_event_photos(request: Request, code: str, limit: int = Query(100, ge=1, le=100), offset: int = Query(0, ge=0)):
    return db_service.get_event_photos(event_access(request, code), limit=limit, offset=offset)

@router.delete("/{event_id_or_code}")
def delete_event(event_id_or_code: str, admin_email: str = Depends(get_current_admin)):
    """
    Permanently deletes an event, all its photos, face embeddings, clusters, and data.
    """
    success = db_service.delete_event(event_id_or_code)
    return {"success": success, "message": f"Event '{event_id_or_code}' and all associated photos/embeddings were deleted successfully."}

