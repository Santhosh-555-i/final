import jwt
import time
from urllib.parse import urlsplit
from fastapi import HTTPException
import os
import uuid
import re
from PIL import Image
import io
import requests
from typing import Optional, Tuple
from app.config import settings

class StorageService:
    def __init__(self):
        self.bucket_name = settings.SUPABASE_BUCKET_NAME
        self.supabase = None
        
        if settings.DB_MODE == "supabase" and settings.SUPABASE_URL and settings.SUPABASE_SERVICE_ROLE_KEY:
            try:
                from supabase import create_client
                self.supabase = create_client(settings.SUPABASE_URL, settings.SUPABASE_SERVICE_ROLE_KEY)
                self._ensure_bucket()
                print(f"[Storage] Connected to Supabase Storage (bucket='{self.bucket_name}')")
            except Exception as e:
                print(f"[Storage Warning] Could not initialize Supabase Storage: {e}")
        else:
            print("[Storage] Using local filesystem storage")

    def _ensure_bucket(self):
        """Ensures the photos bucket exists in Supabase Storage."""
        if not self.supabase:
            return
        try:
            # Check if bucket exists or create it
            self.supabase.storage.create_bucket(self.bucket_name, options={"public": False})
        except Exception:
            # Bucket likely already exists
            pass

    def extract_clean_filename(self, path_or_url: str) -> str:
        """Extracts base filename from any path or Supabase / static URL."""
        if not path_or_url:
            return ""
        # Remove query parameters
        clean = path_or_url.split("?")[0].strip()
        # Remove leading prefixes
        clean = re.sub(r"^.*?/(raw|thumbnails|photos)/", "", clean)
        clean = clean.replace("/static/raw/", "").replace("/static/thumbnails/", "").replace("/static/", "")
        clean = os.path.basename(clean)
        return clean

    def resolve_image_url(self, url_or_path, is_thumbnail=False, expires_in=600):
        name = self.extract_clean_filename(url_or_path)
        if not re.fullmatch(r"[a-zA-Z0-9_-]+\.(?:jpg|jpeg|webp|png)", name, re.I):
            return "/placeholder.jpg"
        token = jwt.encode({"object": name, "exp": int(time.time()) + min(600, expires_in)},
                           settings.ADMIN_JWT_SECRET, algorithm="HS256")
        return f"/api/photos/file/{name}?ticket={token}"

    def authorize(self, url):
        from urllib.parse import parse_qs
        parts = urlsplit(url)
        ticket = parse_qs(parts.query).get("ticket", [""])[0]
        try:
            claims = jwt.decode(ticket, settings.ADMIN_JWT_SECRET, algorithms=["HS256"],
                                options={"require": ["exp", "object"]})
        except jwt.PyJWTError:
            raise HTTPException(403, "Expired or invalid photo link")
        name = claims["object"]
        if parts.path != "/api/photos/file/" + name:
            raise HTTPException(403, "Invalid photo link")
        return name

    def save_photo_and_thumbnail(self, image_bytes: bytes, filename: str) -> Tuple[str, str]:
        """
        Saves raw image bytes and generates a thumbnail.
        Returns: (image_url, thumbnail_url)
        """
        file_ext = os.path.splitext(filename)[1].lower()
        if file_ext not in ['.jpg', '.jpeg', '.png', '.webp']:
            file_ext = '.jpg'

        unique_id = str(uuid.uuid4())
        raw_filename = f"photo_{unique_id}{file_ext}"
        thumb_filename = f"thumb_{unique_id}.jpg"

        # Generate optimized thumbnail (400px JPEG)
        try:
            img = Image.open(io.BytesIO(image_bytes)).convert("RGB")
            img.thumbnail((400, 400), Image.Resampling.LANCZOS)
            thumb_io = io.BytesIO()
            img.save(thumb_io, format="JPEG", quality=85)
            thumb_bytes = thumb_io.getvalue()
        except Exception as img_err:
            print(f"[Storage Warning] Thumbnail generation fallback: {img_err}")
            thumb_bytes = image_bytes

        # 1. Supabase Storage Mode
        if settings.DB_MODE == "supabase" and self.supabase:
            try:
                # Upload raw image to Supabase
                self.supabase.storage.from_(self.bucket_name).upload(
                    path=raw_filename,
                    file=image_bytes,
                    file_options={"content-type": "image/jpeg", "upsert": "true"}
                )
                # Upload thumbnail to Supabase
                self.supabase.storage.from_(self.bucket_name).upload(
                    path=thumb_filename,
                    file=thumb_bytes,
                    file_options={"content-type": "image/jpeg", "upsert": "true"}
                )

                return raw_filename, thumb_filename
            except Exception as exc:
                raise RuntimeError("Private storage upload failed") from exc
        if settings.DB_MODE != "sqlite":
            raise RuntimeError("Private storage unavailable")

        # 2. Local Filesystem Storage (for SQLite local development)
        os.makedirs(os.path.join(settings.LOCAL_STORAGE_DIR, "raw"), exist_ok=True)
        os.makedirs(os.path.join(settings.LOCAL_STORAGE_DIR, "thumbnails"), exist_ok=True)

        raw_path = os.path.join(settings.LOCAL_STORAGE_DIR, "raw", raw_filename)
        thumb_path = os.path.join(settings.LOCAL_STORAGE_DIR, "thumbnails", thumb_filename)

        with open(raw_path, "wb") as f:
            f.write(image_bytes)

        with open(thumb_path, "wb") as f:
            f.write(thumb_bytes)

        raw_url = f"/static/raw/{raw_filename}"
        thumb_url = f"/static/thumbnails/{thumb_filename}"
        return raw_url, thumb_url

    def get_photo_bytes(self, url_or_path: str) -> Optional[bytes]:
        """
        Fetches photo binary bytes from Google Drive CDN stream, remote URL, Supabase Storage, or local disk.
        Guarantees that ZIP downloads and image proxy endpoints always receive valid data with zero required disk storage.
        """
        if not url_or_path:
            return None

        clean_filename = self.extract_clean_filename(url_or_path)
        if not re.fullmatch(r"[a-zA-Z0-9_-]+\.(?:jpg|jpeg|webp|png)", clean_filename, re.I):
            return None

        # 3. Check local storage directory if file exists
        if settings.DB_MODE == "sqlite":
            is_thumb = clean_filename.startswith("thumb_")
            sub_folder = "thumbnails" if is_thumb else "raw"
            local_file = os.path.join(settings.LOCAL_STORAGE_DIR, sub_folder, clean_filename)
            if os.path.exists(local_file):
                try:
                    with open(local_file, "rb") as f:
                        return f.read()
                except Exception:
                    pass

        # 4. If Supabase client is available, try downloading via Supabase storage SDK across path candidates
        if self.supabase and clean_filename:
            for candidate in [clean_filename, f"raw/{clean_filename}", f"photos/{clean_filename}"]:
                try:
                    data = self.supabase.storage.from_(self.bucket_name).download(candidate)
                    if data and len(data) > 0:
                        return data
                except Exception:
                    pass

        return None

    def delete_photo_files(self, raw_url: str, thumb_url: str) -> None:
        """Deletes photo files from Supabase or Local Storage."""
        raw_clean = self.extract_clean_filename(raw_url)
        thumb_clean = self.extract_clean_filename(thumb_url)

        if settings.DB_MODE == "supabase" and self.supabase:
            try:
                paths = [p for p in (raw_clean, thumb_clean) if p]
                if paths:
                    self.supabase.storage.from_(self.bucket_name).remove(paths)
            except Exception as e:
                raise RuntimeError("Object deletion failed") from e

        if settings.DB_MODE != "sqlite":
            return
        # Clean local files if present
        for clean, folder in [(raw_clean, "raw"), (thumb_clean, "thumbnails")]:
            if clean:
                full = os.path.join(settings.LOCAL_STORAGE_DIR, folder, clean)
                if os.path.exists(full):
                    try:
                        os.remove(full)
                    except FileNotFoundError:
                        pass

storage_service = StorageService()
