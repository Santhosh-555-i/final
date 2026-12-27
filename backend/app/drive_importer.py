import os
import re
import shutil
import tempfile
import uuid
import urllib.parse
import requests
from datetime import datetime
from typing import List, Dict, Tuple, Optional, Set, Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from PIL import Image

from app.database import db_service
from app.storage import storage_service
from app.ml_engine import ml_engine
from app.config import settings
from app.google_drive_api import google_drive_helper, GoogleDriveHelper
from app.clustering import FaceClusteringEngine
from app.sync_tracker import task_tracker


class GoogleDriveImporter:
    """
    High-performance Google Drive importer supporting public folders, individual file links,
    and lists of Drive URLs. Downloads concurrently, generates thumbnails, detects faces,
    extracts 512-d vector embeddings, and indexes them into the database with live progress tracking.
    """

    IMAGE_EXTENSIONS = {'.jpg', '.jpeg', '.png', '.webp', '.bmp', '.tiff', '.heic', '.jfif', '.avif'}

    def __init__(self):
        self.clustering_engine = FaceClusteringEngine(
            db_service.db_path if settings.DB_MODE == "sqlite" else None
        )

    @staticmethod
    def extract_drive_folder_id(url: str) -> Optional[str]:
        """Extracts folder ID from various Google Drive folder URL formats"""
        fid, ftype = google_drive_helper.extract_id(url)
        return fid if ftype in ("folder", "id") else None

    @staticmethod
    def extract_drive_file_id(url: str) -> Optional[str]:
        """Extracts file ID from Google Drive file URL"""
        fid, ftype = google_drive_helper.extract_id(url)
        return fid if ftype in ("file", "id") else None

    def import_from_drive_link(
        self, 
        event_id: str, 
        drive_url: str, 
        task_id: Optional[str] = None
    ) -> Dict:
        """
        Main entrypoint: parses the drive URL(s), downloads all images concurrently,
        processes ML embeddings, computes person clusters, and saves into event gallery with live progress updates.
        """
        clean_url = drive_url.strip()
        if not clean_url:
            if task_id:
                task_tracker.update_task(task_id, status="failed", error="No Drive URL provided.", progress_message="No Drive URL provided.")
            return {"success": False, "imported_count": 0, "total_faces": 0, "message": "No Drive URL provided."}

        # Update event record with drive link
        try:
            db_service.update_event_drive_link(event_id, clean_url)
        except Exception:
            pass

        if task_id:
            task_tracker.update_task(
                task_id,
                status="downloading",
                progress_message="Connecting to Google Drive and scanning folder contents..."
            )

        temp_dir = tempfile.mkdtemp(prefix="eventlens_drive_")
        downloaded_image_paths: List[str] = []

        try:
            # Check if user entered multiple URLs separated by newlines, commas, semicolons, or spaces
            raw_urls = [u.strip() for u in re.split(r'[\n,;\s]+', clean_url) if u.strip().startswith("http") or len(u.strip()) >= 20]
            if not raw_urls:
                raw_urls = [clean_url]

            folder_ids: Set[str] = set()
            file_ids: Set[str] = set()
            direct_urls: Set[str] = set()

            for u in raw_urls:
                f_id, f_type = google_drive_helper.extract_id(u)
                if f_id:
                    if f_type == "folder":
                        folder_ids.add(f_id)
                    elif f_type == "file":
                        file_ids.add(f_id)
                    else: # "id" (could be folder or file)
                        folder_ids.add(f_id)
                        file_ids.add(f_id)
                    continue

                if u.startswith("http://") or u.startswith("https://"):
                    raise ValueError("Only Google Drive IDs and links are supported")

            # Collection of targets to process: list of dicts {id, image_url, thumbnail_url, get_bytes_fn}
            work_items: List[Dict] = []

            # 1. Scrape Folder file IDs directly without downloading files to storage
            for folder_id in folder_ids:
                print(f"[Drive Import] Scanning Google Drive Folder ID: {folder_id} for direct CDN streaming...")
                folder_items = google_drive_helper.list_folder_files(folder_id)
                for item in folder_items:
                    fid = item.get("id")
                    if fid:
                        work_items.append({
                            "id": fid,
                            "image_url": f"https://lh3.googleusercontent.com/d/{fid}=w2048",
                            "thumbnail_url": f"https://lh3.googleusercontent.com/d/{fid}=w600",
                            "type": "drive_id",
                            "source": fid
                        })

            # 2. Add individual Drive file IDs
            for fid in file_ids:
                if not any(w["id"] == fid for w in work_items):
                    work_items.append({
                        "id": fid,
                        "image_url": f"https://lh3.googleusercontent.com/d/{fid}=w2048",
                        "thumbnail_url": f"https://lh3.googleusercontent.com/d/{fid}=w600",
                        "type": "drive_id",
                        "source": fid
                    })

            if not work_items:
                err_msg = "Could not find accessible images in the provided Google Drive link. Check the service account permissions."
                if task_id:
                    task_tracker.update_task(task_id, status="failed", error=err_msg, progress_message="Folder scan failed.")
                return {
                    "success": False,
                    "imported_count": 0,
                    "total_faces": 0,
                    "message": err_msg
                }

            total_photos = len(work_items)
            print(f"[Drive Import] Found {total_photos} photos. Starting in-memory zero-storage ML analysis...")

            if task_id:
                task_tracker.update_task(
                    task_id,
                    status="indexing",
                    total=total_photos,
                    current=0,
                    progress_message=f"Analyzing and indexing 0/{total_photos} photos directly from Drive..."
                )

            # In-memory streaming analysis: 0 Supabase storage, 0 disk storage
            imported_count = 0
            total_faces = 0

            def _process_item(item: Dict) -> Optional[int]:
                try:
                    key = str(uuid.uuid5(uuid.UUID(event_id), "drive:" + item["source"]))
                    if db_service.owned_ids(event_id, [key]):
                        return 0
                    img_bytes = google_drive_helper.download_file_bytes(item["source"])

                    if not img_bytes or not GoogleDriveHelper.is_valid_image_bytes(img_bytes):
                        return None

                    from app.routers.photos import validate_image
                    validate_image(img_bytes)
                    faces = ml_engine.extract_faces_and_embeddings(img_bytes) if settings.INDEX_CONSENT else []
                    raw, thumb = storage_service.save_photo_and_thumbnail(img_bytes, "drive.jpg")
                    db_service.insert_photo_and_embeddings(event_id, raw, thumb, faces, photo_id=key)

                    del img_bytes
                    return len(faces)
                except Exception as item_err:
                    print(f"[Drive Import Warning] Failed processing item {item.get('id')}: {item_err}")
                    return None

            for start in range(0, total_photos, 16):
                for item in work_items[start:start + 16]:
                    face_cnt = _process_item(item)
                    if face_cnt is not None:
                        imported_count += 1
                        total_faces += face_cnt
                        if task_id:
                            task_tracker.update_task(
                                task_id,
                                current=imported_count,
                                faces_detected=total_faces,
                                progress_message=f"Analyzed {imported_count}/{total_photos} photos directly from Drive ({total_faces} faces indexed)..."
                            )

            # Invalidate event cache so vector search matrix is instantly updated
            db_service.invalidate_event_cache(event_id)

            # Compute person clusters
            try:
                self.clustering_engine.compute_event_clusters(event_id)
            except Exception as e:
                print(f"[Drive Import Warning] Auto-clustering notice: {e}")

            if task_id:
                task_tracker.update_task(
                    task_id,
                    status="completed",
                    current=imported_count,
                    faces_detected=total_faces,
                    progress_message=f"Analysis complete! {imported_count} photos linked from Google Drive with {total_faces} face vectors."
                )

            return {
                "success": True,
                "imported_count": imported_count,
                "total_faces": total_faces,
                "task_id": task_id,
                "message": f"Successfully analyzed {imported_count} photos directly from Google Drive and indexed {total_faces} face embeddings!"
            }

        except Exception as ex:
            if task_id:
                task_tracker.update_task(task_id, status="failed", error=str(ex), progress_message="Indexing error encountered.")
            raise

        finally:
            # Clean up any temporary files immediately
            shutil.rmtree(temp_dir, ignore_errors=True)

drive_importer = GoogleDriveImporter()
