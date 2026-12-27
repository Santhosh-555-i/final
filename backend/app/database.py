import os
import json
import uuid
import sqlite3
import hashlib
import urllib.parse
import numpy as np
from datetime import datetime, timezone
from typing import List, Dict, Optional, Tuple, Any

from app.config import settings



def is_valid_uuid(val) -> bool:
    if not val:
        return False
    try:
        uuid.UUID(str(val).strip())
        return True
    except (ValueError, AttributeError, TypeError):
        return False

class DatabaseService:
    def __init__(self):
        if settings.DB_MODE == "supabase":
            try:
                from supabase import create_client
                self.supabase = create_client(settings.SUPABASE_URL, settings.SUPABASE_SERVICE_ROLE_KEY)
                print("[Database] Connected to Supabase PostgreSQL database")
            except Exception as e:
                raise RuntimeError(f"[Database Error] Supabase client init failed: {e}")
        else:
            self.supabase = None
            self.db_path = os.path.join(settings.BASE_DIR, "eventlens.db")
            self._vector_cache = {}  # event_id -> {"matrix": np.ndarray, "metadata": List[Dict]}
            self._init_sqlite()
            print("[Database] Connected to SQLite database")

    def invalidate_event_cache(self, event_id: Optional[str] = None):
        """Invalidates in-memory vector cache for an event or all events"""
        if settings.DB_MODE != "sqlite":
            return
        if event_id:
            actual_id = self.resolve_event_id(event_id) or event_id
            self._vector_cache.pop(actual_id, None)
            self._vector_cache.pop(event_id, None)
        else:
            self._vector_cache.clear()

    def _init_sqlite(self):
        """Creates SQLite tables if not exists and auto-migrates columns for local vector matching"""
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS events (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                event_code TEXT UNIQUE NOT NULL,
                password_hash TEXT,
                is_protected INTEGER DEFAULT 0,
                drive_link TEXT,
                created_at TEXT NOT NULL
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS photos (
                id TEXT PRIMARY KEY,
                event_id TEXT NOT NULL,
                image_url TEXT NOT NULL,
                thumbnail_url TEXT NOT NULL,
                created_at TEXT NOT NULL,
                FOREIGN KEY (event_id) REFERENCES events(id) ON DELETE CASCADE
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS face_embeddings (
                id TEXT PRIMARY KEY,
                photo_id TEXT NOT NULL,
                event_id TEXT NOT NULL,
                cluster_id TEXT,
                embedding_json TEXT NOT NULL,
                bounding_box_json TEXT NOT NULL,
                FOREIGN KEY (photo_id) REFERENCES photos(id) ON DELETE CASCADE,
                FOREIGN KEY (event_id) REFERENCES events(id) ON DELETE CASCADE
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS person_clusters (
                id TEXT PRIMARY KEY,
                event_id TEXT NOT NULL,
                name TEXT NOT NULL,
                thumbnail_url TEXT,
                created_at TEXT NOT NULL,
                FOREIGN KEY (event_id) REFERENCES events(id) ON DELETE CASCADE
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS share_tokens (
                token TEXT PRIMARY KEY,
                event_id TEXT NOT NULL,
                photo_ids_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                is_revoked INTEGER DEFAULT 0,
                FOREIGN KEY (event_id) REFERENCES events(id) ON DELETE CASCADE
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS audit_logs (
                id TEXT PRIMARY KEY,
                event_id TEXT,
                action TEXT NOT NULL,
                details_json TEXT,
                timestamp TEXT NOT NULL
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS event_settings (
                event_id TEXT PRIMARY KEY,
                similarity_threshold REAL DEFAULT 0.35,
                retention_days INTEGER DEFAULT 90,
                selfie_search_enabled INTEGER DEFAULT 1,
                downloads_enabled INTEGER DEFAULT 1,
                FOREIGN KEY (event_id) REFERENCES events(id) ON DELETE CASCADE
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS sync_jobs (
                id TEXT PRIMARY KEY,
                status TEXT NOT NULL,
                total_files INTEGER DEFAULT 0,
                processed_files INTEGER DEFAULT 0,
                error TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
        """)
        conn.commit()

        cursor.execute("PRAGMA table_info(events)")
        existing_cols = [row[1] for row in cursor.fetchall()]
        if "password_hash" not in existing_cols:
            cursor.execute("ALTER TABLE events ADD COLUMN password_hash TEXT")
        if "is_protected" not in existing_cols:
            cursor.execute("ALTER TABLE events ADD COLUMN is_protected INTEGER DEFAULT 0")
        if "drive_link" not in existing_cols:
            cursor.execute("ALTER TABLE events ADD COLUMN drive_link TEXT")

        cursor.execute("PRAGMA table_info(face_embeddings)")
        fe_cols = [row[1] for row in cursor.fetchall()]
        if "cluster_id" not in fe_cols:
            cursor.execute("ALTER TABLE face_embeddings ADD COLUMN cluster_id TEXT")

        conn.commit()
        conn.close()

    def _hash_password(self, password: str) -> str:
        """Hash password using bcrypt directly (compatible with bcrypt 4.x+)."""
        import bcrypt
        pw = password.strip().encode("utf-8")
        if len(pw) > 72:
            pw = pw[:72]
        return bcrypt.hashpw(pw, bcrypt.gensalt()).decode("utf-8")
        
    def _verify_password(self, plain_password: str, hashed_password: str) -> bool:
        """Verify password using bcrypt directly, with SHA-256 fallback for legacy hashes."""
        import bcrypt
        try:
            pw = plain_password.strip().encode("utf-8")
            if len(pw) > 72:
                pw = pw[:72]
            return bcrypt.checkpw(pw, hashed_password.encode("utf-8"))
        except Exception:
            # Legacy SHA-256 fallback for old hashes
            old_hash = hashlib.sha256(plain_password.strip().encode("utf-8")).hexdigest()
            return old_hash == hashed_password

    def create_event(
        self,
        title: str,
        event_code: Optional[str] = None,
        password: Optional[str] = None,
        drive_link: Optional[str] = None
    ) -> Dict:
        event_id = str(uuid.uuid4())
        if not event_code:
            code_suffix = uuid.uuid4().hex[:6].upper()
            event_code = f"EVT-{code_suffix}"
        else:
            event_code = event_code.strip().upper()

        created_at = datetime.now(timezone.utc).isoformat()
        is_protected = bool(password and password.strip())
        password_hash = self._hash_password(password) if is_protected else None
        clean_drive_link = drive_link.strip() if drive_link and drive_link.strip() else None

        if settings.DB_MODE == "supabase":
            payload = {
                "id": event_id,
                "title": title,
                "event_code": event_code,
                "password_hash": password_hash,
                "is_protected": is_protected,
                "drive_link": clean_drive_link,
                "created_at": created_at
            }
            try:
                res = self.supabase.table("events").insert(payload).execute()
                if res.data:
                    item = res.data[0]
                    item["photo_count"] = 0
                    item.pop("password_hash", None)
                    return item
                raise RuntimeError("Supabase returned empty data for event creation.")
            except Exception as e:
                err_str = str(e)
                if "drive_link" in err_str or "PGRST204" in err_str:
                    payload.pop("drive_link", None)
                    try:
                        res = self.supabase.table("events").insert(payload).execute()
                        if res.data:
                            item = res.data[0]
                            item["photo_count"] = 0
                            item["drive_link"] = clean_drive_link
                            item.pop("password_hash", None)
                            return item
                    except Exception as ex:
                        raise RuntimeError(f"[Database Error] Supabase create_event failed: {ex}")
                raise RuntimeError(f"[Database Error] Supabase create_event failed: {e}")
        else:
            conn = sqlite3.connect(self.db_path)
            cursor = conn.cursor()
            cursor.execute(
                """INSERT INTO events 
                   (id, title, event_code, password_hash, is_protected, drive_link, created_at) 
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (event_id, title, event_code, password_hash, 1 if is_protected else 0, clean_drive_link, created_at)
            )
            conn.commit()
            conn.close()

            return {
                "id": event_id,
                "title": title,
                "event_code": event_code,
                "is_protected": is_protected,
                "drive_link": clean_drive_link,
                "created_at": created_at,
                "photo_count": 0
            }

    def update_event_drive_link(self, event_id: str, drive_link: str) -> bool:
        if settings.DB_MODE == "supabase":
            try:
                self.supabase.table("events").update({"drive_link": drive_link}).eq("id", event_id).execute()
                return True
            except Exception as e:
                print(f"[Database Warning] Supabase update_event_drive_link notice: {e}")
                return False
        else:
            conn = sqlite3.connect(self.db_path)
            cursor = conn.cursor()
            cursor.execute("UPDATE events SET drive_link = ? WHERE id = ?", (drive_link, event_id))
            conn.commit()
            conn.close()
            return True

    def resolve_event_id(self, value):
        if is_valid_uuid(value):
            return str(uuid.UUID(str(value)))
        event = self.get_event_by_code(value)
        return event["id"] if event else None

    def owned_ids(self, event_id, ids):
        if not ids:
            return set()
        if self.supabase:
            rows = self.supabase.table("photos").select("id").eq("event_id", event_id).in_("id", ids).execute()
            return {row["id"] for row in rows.data}
        with sqlite3.connect(self.db_path) as conn:
            params = ",".join("?" for _ in ids)
            return {row[0] for row in conn.execute(
                f"SELECT id FROM photos WHERE event_id=? AND id IN ({params})", [event_id, *ids])}

    def verify_event_password(self, event_code_or_title: str, password: str) -> bool:
        event = self.get_event_by_code(event_code_or_title)
        if not event:
            return False
        if not event.get("is_protected"):
            return False

        actual_id = event["id"]
        if settings.DB_MODE == "supabase":
            res = self.supabase.table("events").select("password_hash").eq("id", actual_id).execute()
            if res.data and res.data[0].get("password_hash"):
                return self._verify_password(password, res.data[0]["password_hash"])
            return False
        else:
            conn = sqlite3.connect(self.db_path)
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute("SELECT password_hash FROM events WHERE id = ?", (actual_id,))
            row = cursor.fetchone()
            conn.close()

            if not row or not row["password_hash"]:
                return False

            return self._verify_password(password, row["password_hash"])

    def get_event_by_code(self, event_code_or_title: str) -> Optional[Dict]:
        value = event_code_or_title.strip()
        column = "id" if is_valid_uuid(value) else "event_code"
        value = str(uuid.UUID(value)) if column == "id" else value.upper()
        if self.supabase:
            rows = self.supabase.table("events").select("*").eq(column, value).limit(1).execute().data
            if not rows:
                return None
            event = rows[0]
            event["photo_count"] = self.supabase.table("photos").select(
                "id", count="exact", head=True).eq("event_id", event["id"]).execute().count or 0
        else:
            with sqlite3.connect(self.db_path) as conn:
                conn.row_factory = sqlite3.Row
                row = conn.execute(f"SELECT * FROM events WHERE {column}=? COLLATE NOCASE", (value,)).fetchone()
                if not row:
                    return None
                event = dict(row)
                event["photo_count"] = conn.execute("SELECT count(*) FROM photos WHERE event_id=?", (event["id"],)).fetchone()[0]
        event.pop("password_hash", None)
        event["is_protected"] = bool(event.get("is_protected"))
        return event

    def get_event_by_id(self, event_id: str) -> Optional[Dict]:
        return self.get_event_by_code(event_id)

    def get_all_events(self) -> List[Dict]:
        if settings.DB_MODE == "supabase":
            try:
                res = self.supabase.table("events").select("id,title,event_code,created_at,is_protected,drive_link,photos(count)").order("created_at", desc=True).execute()
                if res.data:
                    events = res.data
                    for ev in events:
                        ev["photo_count"] = ev.pop("photos")[0]["count"]
                        ev.pop("password_hash", None)
                        ev["is_protected"] = bool(ev.get("is_protected"))
                    return events
                return []
            except Exception as e:
                raise RuntimeError(f"[Database Error] Supabase get_all_events failed: {e}")
        else:
            conn = sqlite3.connect(self.db_path)
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute("""
                SELECT e.id, e.title, e.event_code, e.created_at, e.is_protected, e.drive_link,
                       COUNT(p.id) as photo_count
                FROM events e
                LEFT JOIN photos p ON e.id = p.event_id
                GROUP BY e.id
                ORDER BY e.created_at DESC
            """)
            rows = cursor.fetchall()
            events = []
            for r in rows:
                ev = dict(r)
                ev["is_protected"] = bool(ev.get("is_protected", 0))
                events.append(ev)
            conn.close()
            return events

    def _format_photo_record(self, p: Dict) -> Dict:
        if not p:
            return p
        from app.storage import storage_service
        raw_img = p.get("image_url", "")
        raw_thumb = p.get("thumbnail_url", "")
        p["image_url"] = storage_service.resolve_image_url(raw_img, is_thumbnail=False)
        p["thumbnail_url"] = storage_service.resolve_image_url(raw_thumb or raw_img, is_thumbnail=True)
        return p

    def get_event_photos(self, event_id: str, limit: int = 200, offset: int = 0) -> List[Dict]:
        actual_event_id = self.resolve_event_id(event_id) or event_id

        if settings.DB_MODE == "supabase":
            try:
                res = self.supabase.table("photos").select("*").eq("event_id", actual_event_id).order("created_at", desc=True).order("id").range(offset, offset + limit - 1).execute()
                photos = res.data or []
                formatted = [self._format_photo_record(p) for p in photos]
                
                # Strict deduplication by normalized image key / photo id
                unique_photos = {}
                for p in formatted:
                    raw_img = p.get("image_url") or ""
                    key = os.path.basename(raw_img).lower().strip() if raw_img else str(p.get("id", ""))
                    if key not in unique_photos:
                        unique_photos[key] = p
                return list(unique_photos.values())[:limit]
            except Exception as e:
                raise RuntimeError(f"[Database Error] Supabase get_event_photos failed: {e}")
        else:
            conn = sqlite3.connect(self.db_path)
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute(
                """SELECT id, event_id, image_url, thumbnail_url, created_at 
                   FROM photos 
                   WHERE event_id = ? 
                   ORDER BY created_at DESC, id LIMIT ? OFFSET ?""",
                (actual_event_id, limit, offset)
            )
            rows = cursor.fetchall()
            conn.close()
            formatted = [self._format_photo_record(dict(r)) for r in rows]
            
            # Strict deduplication by normalized image key / photo id
            unique_photos = {}
            for p in formatted:
                raw_img = p.get("image_url") or ""
                key = os.path.basename(raw_img).lower().strip() if raw_img else str(p.get("id", ""))
                if key not in unique_photos:
                    unique_photos[key] = p
            all_unique = list(unique_photos.values())
            return all_unique[:limit]

    def insert_face_embeddings_for_photo(
        self, photo_id: str, event_id: str, faces: List[Dict], image_url: str = ""
    ) -> int:
        """
        Inserts 512-d facial embeddings for a photo with schema resilience.
        Supports both modern schema (photo_id, event_id, embedding, bounding_box)
        and legacy schema (image_name, image_url, embedding).
        """
        if not faces:
            return 0

        actual_event_id = self.resolve_event_id(event_id) or event_id
        clean_img_name = os.path.basename(image_url) if image_url else f"photo_{photo_id}.jpg"

        if settings.DB_MODE == "supabase":
            embedding_rows = []
            for face in faces:
                emb = face.get("embedding")
                if not emb or len(emb) != 512:
                    continue
                row = {
                    "photo_id": photo_id,
                    "event_id": actual_event_id,
                    "embedding": emb,
                    "bounding_box": face.get("bounding_box")
                }
                embedding_rows.append(row)

            if not embedding_rows:
                return 0

            # Attempt 1: Full modern schema (id, photo_id, event_id, embedding, bounding_box)
            try:
                self.supabase.table("face_embeddings").insert(embedding_rows).execute()
                print(f"[Face Indexing Pipeline] Inserted {len(embedding_rows)} face embedding(s) into Supabase for photo {photo_id}")
                return len(embedding_rows)
            except Exception as e1:
                print(f"[Face Indexing Notice] Full schema insert attempt: {e1}. Retrying with adapted schema...")

            # Attempt 2: Minimal modern schema (photo_id, event_id, embedding)
            try:
                minimal_rows = [
                    {"photo_id": r["photo_id"], "event_id": r["event_id"], "embedding": r["embedding"]}
                    for r in embedding_rows
                ]
                self.supabase.table("face_embeddings").insert(minimal_rows).execute()
                print(f"[Face Indexing Pipeline] Inserted {len(minimal_rows)} face embedding(s) (minimal modern) for photo {photo_id}")
                return len(minimal_rows)
            except Exception as e2:
                print(f"[Face Indexing Notice] Minimal modern schema insert attempt: {e2}")

            # Attempt 3: Legacy schema with image_name / image_url
            try:
                legacy_rows = [
                    {
                        "image_name": clean_img_name,
                        "image_url": image_url or clean_img_name,
                        "embedding": r["embedding"]
                    }
                    for r in embedding_rows
                ]
                self.supabase.table("face_embeddings").insert(legacy_rows).execute()
                print(f"[Face Indexing Pipeline] Inserted {len(legacy_rows)} face embedding(s) (legacy format) for photo {photo_id}")
                return len(legacy_rows)
            except Exception as e3:
                print(f"[Face Indexing Error] All Supabase face_embeddings insert attempts failed: {e3}")
                return 0
        else:
            conn = sqlite3.connect(self.db_path)
            cursor = conn.cursor()
            count = 0
            for face in faces:
                emb = face.get("embedding")
                if not emb or len(emb) != 512:
                    continue
                emb_id = str(uuid.uuid4())
                cursor.execute(
                    "INSERT INTO face_embeddings (id, photo_id, event_id, embedding_json, bounding_box_json) VALUES (?, ?, ?, ?, ?)",
                    (emb_id, photo_id, actual_event_id, json.dumps(emb), json.dumps(face.get("bounding_box")))
                )
                count += 1
            conn.commit()
            conn.close()
            self.invalidate_event_cache(actual_event_id)
            return count

    def backfill_missing_embeddings(self, event_id: Optional[str] = None) -> Dict[str, Any]:
        """
        Scans all photos (or photos in a specific event), detects photos that lack
        face embeddings in public.face_embeddings, downloads their image bytes,
        extracts 512-d FaceNet embeddings, and stores them in public.face_embeddings.
        """
        from app.storage import storage_service
        from app.ml_engine import ml_engine

        print(f"[Face Backfill] Starting face embedding audit and backfill (event_id={event_id})...")
        actual_event_id = self.resolve_event_id(event_id) if event_id else None

        photos_to_process = []
        if settings.DB_MODE == "supabase":
            try:
                query = self.supabase.table("photos").select(
                    "id,event_id,image_url,thumbnail_url,face_embeddings()").is_("face_embeddings", "null")
                if actual_event_id:
                    query = query.eq("event_id", actual_event_id)
                photos_to_process = query.order("created_at").limit(100).execute().data or []
            except Exception as e:
                print(f"[Face Backfill Error] Supabase photo scan failed: {e}")
        else:
            conn = sqlite3.connect(self.db_path)
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            if actual_event_id:
                cursor.execute("""
                    SELECT p.id, p.event_id, p.image_url, p.thumbnail_url
                    FROM photos p
                    LEFT JOIN face_embeddings fe ON p.id = fe.photo_id
                    WHERE p.event_id = ? AND fe.id IS NULL
                """, (actual_event_id,))
            else:
                cursor.execute("""
                    SELECT p.id, p.event_id, p.image_url, p.thumbnail_url
                    FROM photos p
                    LEFT JOIN face_embeddings fe ON p.id = fe.photo_id
                    WHERE fe.id IS NULL
                """)
            photos_to_process = [dict(r) for r in cursor.fetchall()]
            conn.close()

        total_scanned = len(photos_to_process)
        print(f"[Face Backfill] Found {total_scanned} photo(s) without face embeddings. Beginning processing...")

        processed_count = 0
        total_faces_detected = 0
        total_embeddings_stored = 0
        skipped_count = 0
        errors = []
        diagnostics_log = []

        for idx, p in enumerate(photos_to_process, 1):
            pid = p["id"]
            pevt = p["event_id"]
            pimg = p["image_url"]
            diag = {
                "photo_id": pid,
                "image_url": pimg,
                "download_success": False,
                "download_bytes": 0,
                "pil_decode_success": False,
                "image_size": None,
                "channel_mode": None,
                "opencv_shape": None,
                "faces_detected": 0,
                "embeddings_stored": 0,
                "error": None
            }
            try:
                # 1. Storage Download
                img_bytes = storage_service.get_photo_bytes(pimg)
                if not img_bytes or len(img_bytes) < 100:
                    skipped_count += 1
                    diag["error"] = f"Failed to load image bytes (byte count: {len(img_bytes) if img_bytes else 0})"
                    print(f"[Photo Diagnostic {idx}/{total_scanned}] FAILED download | ID={pid} | URL={pimg}")
                    diagnostics_log.append(diag)
                    continue

                diag["download_success"] = True
                diag["download_bytes"] = len(img_bytes)

                # 2. PIL & OpenCV Decode Diagnostics
                try:
                    pil_img = Image.open(io.BytesIO(img_bytes))
                    diag["pil_decode_success"] = True
                    diag["image_size"] = f"{pil_img.width}x{pil_img.height}"
                    diag["channel_mode"] = pil_img.mode
                except Exception as p_err:
                    diag["pil_decode_error"] = str(p_err)

                try:
                    cv_img = cv2.imdecode(np.frombuffer(img_bytes, np.uint8), cv2.IMREAD_COLOR)
                    if cv_img is not None:
                        diag["opencv_shape"] = f"{cv_img.shape[1]}x{cv_img.shape[0]}x{cv_img.shape[2]}"
                except Exception as c_err:
                    diag["opencv_decode_error"] = str(c_err)

                # 3. Face Detection & Embedding Extraction
                faces = ml_engine.extract_faces_and_embeddings(img_bytes, allow_fallback=False)
                diag["faces_detected"] = len(faces)
                total_faces_detected += len(faces)

                # 4. Insert into database
                stored = self.insert_face_embeddings_for_photo(
                    photo_id=pid,
                    event_id=pevt,
                    faces=faces,
                    image_url=pimg
                )
                diag["embeddings_stored"] = stored
                total_embeddings_stored += stored
                processed_count += 1

                print(
                    f"[Photo Diagnostic {idx}/{total_scanned}] ID={pid} | URL={pimg} | "
                    f"Bytes={len(img_bytes)} | Dim={diag['image_size']} | Mode={diag['channel_mode']} | "
                    f"Faces={len(faces)} | Stored={stored}"
                )

            except Exception as proc_err:
                diag["error"] = str(proc_err)
                errors.append(f"Photo {pid}: {proc_err}")
                print(f"[Photo Diagnostic Error {idx}/{total_scanned}] Photo {pid}: {proc_err}")

            diagnostics_log.append(diag)

        summary = {
            "success": True,
            "total_scanned": total_scanned,
            "photos_processed": processed_count,
            "faces_detected": total_faces_detected,
            "embeddings_created": total_embeddings_stored,
            "photos_skipped": skipped_count,
            "errors": errors,
            "diagnostics": diagnostics_log
        }
        print(f"[Face Backfill Completed] Summary: {summary}")
        return summary

    def insert_photo_and_embeddings(
        self, event_id: str, image_url: str, thumbnail_url: str, faces: List[Dict], photo_id=None
    ) -> Dict:
        actual_event_id = self.resolve_event_id(event_id) or event_id
        photo_id = photo_id or str(uuid.uuid4())
        created_at = datetime.now(timezone.utc).isoformat()

        if settings.DB_MODE == "supabase":
            try:
                self.supabase.table("photos").insert({
                    "id": photo_id,
                    "event_id": actual_event_id,
                    "image_url": image_url,
                    "thumbnail_url": thumbnail_url,
                    "created_at": created_at
                }).execute()

                # Insert facial embeddings using multi-schema resilient pipeline
                self.insert_face_embeddings_for_photo(
                    photo_id=photo_id,
                    event_id=actual_event_id,
                    faces=faces,
                    image_url=image_url
                )

                record = {
                    "id": photo_id,
                    "event_id": actual_event_id,
                    "image_url": image_url,
                    "thumbnail_url": thumbnail_url,
                    "created_at": created_at,
                    "faces_detected": len(faces)
                }
                return self._format_photo_record(record)
            except Exception as e:
                raise RuntimeError(f"[Database Error] Supabase insert photo failed: {e}")
        else:
            conn = sqlite3.connect(self.db_path)
            cursor = conn.cursor()
            cursor.execute(
                "INSERT INTO photos (id, event_id, image_url, thumbnail_url, created_at) VALUES (?, ?, ?, ?, ?)",
                (photo_id, actual_event_id, image_url, thumbnail_url, created_at)
            )
            for face in faces:
                emb = face.get("embedding")
                if not emb or len(emb) != 512:
                    continue
                emb_id = str(uuid.uuid4())
                cursor.execute(
                    "INSERT INTO face_embeddings (id, photo_id, event_id, embedding_json, bounding_box_json) VALUES (?, ?, ?, ?, ?)",
                    (emb_id, photo_id, actual_event_id, json.dumps(emb), json.dumps(face.get("bounding_box")))
                )
            conn.commit()
            conn.close()

            self.invalidate_event_cache(actual_event_id)

            return self._format_photo_record(dict(id=photo_id, event_id=actual_event_id, image_url=image_url, thumbnail_url=thumbnail_url, created_at=created_at, faces_detected=len(faces)))

    def _get_or_load_event_vector_matrix(self, actual_event_id: str) -> Optional[Dict]:
        if len(self._vector_cache) >= 4 and actual_event_id not in self._vector_cache:
            self._vector_cache.pop(next(iter(self._vector_cache)))
        if actual_event_id in self._vector_cache:
            return self._vector_cache[actual_event_id]

        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        cursor.execute("""
            SELECT fe.id as emb_id, fe.photo_id, fe.embedding_json, fe.bounding_box_json, p.image_url, p.thumbnail_url
            FROM face_embeddings fe
            JOIN photos p ON fe.photo_id = p.id AND p.event_id = fe.event_id
            WHERE fe.event_id = ?
        """, (actual_event_id,))
        rows = cursor.fetchall()
        conn.close()

        if not rows:
            return None

        vectors = []
        metas = []

        for r in rows:
            try:
                emb = np.array(json.loads(r["embedding_json"]), dtype=np.float32)
                norm = np.linalg.norm(emb)
                if norm > 0:
                    emb = emb / norm
                vectors.append(emb)
                metas.append({
                    "photo_id": r["photo_id"],
                    "image_url": r["image_url"],
                    "thumbnail_url": r["thumbnail_url"],
                    "bounding_box": json.loads(r["bounding_box_json"]) if r["bounding_box_json"] else None
                })
            except Exception:
                pass

        if not vectors:
            return None

        cache_entry = {
            "matrix": np.vstack(vectors),
            "metas": metas
        }
        self._vector_cache[actual_event_id] = cache_entry
        return cache_entry

    def match_selfie_vector(
        self, event_id: str, selfie_vector: List[float], threshold: float = 0.55
    ) -> List[Dict]:
        from app.storage import storage_service
        actual_event_id = self.resolve_event_id(event_id) or event_id

        # Normalize selfie vector
        v_selfie = np.array(selfie_vector, dtype=np.float32)
        norm_selfie = np.linalg.norm(v_selfie)
        if norm_selfie > 0:
            v_selfie = v_selfie / norm_selfie
        selfie_list = v_selfie.tolist()

        if settings.DB_MODE == "supabase":
            matches = []
            rows = self.supabase.rpc("match_face_embeddings", {
                "target_event_id": actual_event_id, "query_embedding": selfie_list,
                "match_threshold": float(threshold), "match_count": 50
            }).execute().data
            if not rows:
                return []
            photos = self.supabase.table("photos").select("id,image_url,thumbnail_url").eq(
                "event_id", actual_event_id).in_("id", [row["photo_id"] for row in rows]).execute()
            by_id = {p["id"]: self._format_photo_record(p) for p in photos.data}
            matches = [dict(by_id[row["photo_id"]], **row) for row in rows if row["photo_id"] in by_id]

            # Deduplicate by normalized image key / photo_id taking highest similarity
            unique_matches = {}
            for m in matches:
                raw_img = m.get("image_url") or ""
                key = (os.path.basename(raw_img).lower().strip() if raw_img else "") or str(m.get("photo_id", ""))
                if key not in unique_matches or m["similarity"] > unique_matches[key]["similarity"]:
                    unique_matches[key] = m

            return sorted(unique_matches.values(), key=lambda x: x["similarity"], reverse=True)
        else:
            actual_event_id = self.resolve_event_id(event_id) or event_id
            cache_entry = self._get_or_load_event_vector_matrix(actual_event_id)

            if not cache_entry:
                return []

            matrix = cache_entry["matrix"]
            metas = cache_entry["metas"]

            sims = np.dot(matrix, v_selfie)
            strict_matches_by_photo = {}

            for idx, similarity in enumerate(sims):
                sim_val = float(similarity)
                if sim_val < threshold:
                    continue
                m = metas[idx]
                pid = m["photo_id"]
                resolved_img = storage_service.resolve_image_url(m["image_url"], is_thumbnail=False)
                resolved_thumb = storage_service.resolve_image_url(m["thumbnail_url"] or m["image_url"], is_thumbnail=True)
                photo_key = os.path.basename(resolved_img).lower().strip() if resolved_img else pid

                if sim_val >= threshold:
                    if photo_key not in strict_matches_by_photo or sim_val > strict_matches_by_photo[photo_key]["similarity"]:
                        strict_matches_by_photo[photo_key] = {
                            "photo_id": pid,
                            "image_url": resolved_img,
                            "thumbnail_url": resolved_thumb,
                            "similarity": round(sim_val, 4),
                            "bounding_box": m["bounding_box"]
                        }

            sorted_matches = sorted(strict_matches_by_photo.values(), key=lambda x: x["similarity"], reverse=True)
            return sorted_matches

    def delete_photo(self, photo_id: str) -> bool:
        return self.delete_photos_batch([photo_id]) == 1

    def delete_photos_batch(self, photo_ids: List[str]) -> int:
        from app.storage import storage_service
        self.invalidate_event_cache()
        removed = 0
        for index in range(0, len(photo_ids), 50):
            ids = photo_ids[index:index+50]
            marks = ",".join("?" for _ in ids)
            if self.supabase:
                rows = self.supabase.table("photos").select("image_url,thumbnail_url").in_("id", ids).execute().data
            else:
                with sqlite3.connect(self.db_path) as conn:
                    conn.row_factory = sqlite3.Row
                    rows = conn.execute(f"SELECT image_url,thumbnail_url FROM photos WHERE id IN ({marks})", ids).fetchall()
            for row in rows:
                storage_service.delete_photo_files(row["image_url"], row["thumbnail_url"])
            if self.supabase:
                self.supabase.table("photos").delete().in_("id", ids).execute()
            else:
                with sqlite3.connect(self.db_path) as conn:
                    conn.execute(f"DELETE FROM face_embeddings WHERE photo_id IN ({marks})", ids)
                    conn.execute(f"DELETE FROM photos WHERE id IN ({marks})", ids)
            removed += len(rows)
        return removed

    def delete_event(self, event_id_or_code: str) -> bool:
        actual_id = self.resolve_event_id(event_id_or_code)
        if not actual_id:
            return False
        while True:
            photos = self.get_event_photos(actual_id, limit=50)
            if not photos:
                break
            if not self.delete_photos_batch([p["id"] for p in photos]):
                raise RuntimeError("Deletion made no progress")
        self.invalidate_event_cache(actual_id)
        if settings.DB_MODE == "supabase":
            try:
                self.supabase.table("face_embeddings").delete().eq("event_id", actual_id).execute()
                self.supabase.table("photos").delete().eq("event_id", actual_id).execute()
                self.supabase.table("person_clusters").delete().eq("event_id", actual_id).execute()
                self.supabase.table("share_tokens").delete().eq("event_id", actual_id).execute()
                self.supabase.table("audit_logs").delete().eq("event_id", actual_id).execute()
                self.supabase.table("event_settings").delete().eq("event_id", actual_id).execute()
                self.supabase.table("events").delete().eq("id", actual_id).execute()
                return True
            except Exception as e:
                raise RuntimeError(f"[Database Error] Supabase delete_event failed: {e}")
        else:
            conn = sqlite3.connect(self.db_path)
            cursor = conn.cursor()
            cursor.execute("DELETE FROM face_embeddings WHERE event_id = ?", (actual_id,))
            cursor.execute("DELETE FROM photos WHERE event_id = ?", (actual_id,))
            cursor.execute("DELETE FROM person_clusters WHERE event_id = ?", (actual_id,))
            cursor.execute("DELETE FROM share_tokens WHERE event_id = ?", (actual_id,))
            cursor.execute("DELETE FROM audit_logs WHERE event_id = ?", (actual_id,))
            cursor.execute("DELETE FROM event_settings WHERE event_id = ?", (actual_id,))
            cursor.execute("DELETE FROM events WHERE id = ?", (actual_id,))
            conn.commit()
            conn.close()
            return True

    # --- PERSON CLUSTERS (Safe Fallback Methods) ---
    def get_clusters_for_event(self, event_id: str) -> List[Dict]:
        actual_id = self.resolve_event_id(event_id) or event_id
        if settings.DB_MODE == "supabase":
            try:
                res = self.supabase.table("person_clusters").select("*").eq("event_id", actual_id).execute()
                return res.data or []
            except Exception:
                return []
        else:
            try:
                conn = sqlite3.connect(self.db_path)
                conn.row_factory = sqlite3.Row
                cursor = conn.cursor()
                cursor.execute("SELECT * FROM person_clusters WHERE event_id = ?", (actual_id,))
                rows = cursor.fetchall()
                conn.close()
                return [dict(r) for r in rows]
            except Exception:
                return []

    def get_event_clusters(self, event_id: str) -> List[Dict]:
        return self.get_clusters_for_event(event_id)

    # --- SECURE TEMPORARY SHARING TOKENS ---
    def create_share_token(self, event_id: str, photo_ids: List[str], expiry_hours: int = 48) -> str:
        import secrets
        from datetime import timedelta
        token = secrets.token_urlsafe(32)
        created_at = datetime.now(timezone.utc)
        expires_at = created_at + timedelta(hours=expiry_hours)
        actual_event_id = self.resolve_event_id(event_id) or event_id

        if settings.DB_MODE == "supabase":
            try:
                self.supabase.table("share_tokens").insert({
                    "token": token,
                    "event_id": actual_event_id,
                    "photo_ids_json": json.dumps(photo_ids),
                    "created_at": created_at.isoformat(),
                    "expires_at": expires_at.isoformat(),
                    "is_revoked": 0
                }).execute()
                return token
            except Exception as e:
                raise RuntimeError(f"[Database Error] Supabase create_share_token failed: {e}")
        else:
            conn = sqlite3.connect(self.db_path)
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO share_tokens (token, event_id, photo_ids_json, created_at, expires_at, is_revoked)
                VALUES (?, ?, ?, ?, ?, 0)
            """, (token, actual_event_id, json.dumps(photo_ids), created_at.isoformat(), expires_at.isoformat()))
            conn.commit()
            conn.close()
            return token

    def get_share_token_photos(self, token: str) -> Optional[Dict]:
        if settings.DB_MODE == "supabase":
            try:
                res = self.supabase.table("share_tokens").select("*").eq("token", token).maybe_single().execute()
                if not res.data or res.data.get("is_revoked"):
                    return None
                
                row = res.data
                expires_at = datetime.fromisoformat(row["expires_at"])
                if datetime.now(timezone.utc) > expires_at:
                    return None

                ev_res = self.supabase.table("events").select("id, title, event_code").eq("id", row["event_id"]).maybe_single().execute()
                ev_row = ev_res.data

                photo_ids = json.loads(row["photo_ids_json"]) if isinstance(row["photo_ids_json"], str) else row["photo_ids_json"]
                
                photos = []
                if photo_ids:
                    result = self.supabase.table("photos").select("*").eq(
                        "event_id", row["event_id"]).in_("id", photo_ids).execute()
                    photos = [self._format_photo_record(p) for p in result.data]

                return {
                    "token": token,
                    "event_id": row["event_id"],
                    "event_title": ev_row["title"] if ev_row else "Event Gallery",
                    "event_code": ev_row["event_code"] if ev_row else "",
                    "expires_at": row["expires_at"],
                    "photos": photos
                }
            except Exception as e:
                raise RuntimeError(f"[Database Error] Supabase get_share_token_photos failed: {e}")
        else:
            conn = sqlite3.connect(self.db_path)
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM share_tokens WHERE token = ?", (token,))
            row = cursor.fetchone()
            if not row or row["is_revoked"]:
                conn.close()
                return None

            expires_at = datetime.fromisoformat(row["expires_at"])
            if datetime.now(timezone.utc) > expires_at:
                conn.close()
                return None

            cursor.execute("SELECT id, title, event_code FROM events WHERE id = ?", (row["event_id"],))
            ev_row = cursor.fetchone()

            photo_ids = json.loads(row["photo_ids_json"])
            photos = []
            for pid in photo_ids:
                cursor.execute("SELECT id, image_url, thumbnail_url, created_at FROM photos WHERE id = ? AND event_id = ?", (pid, row["event_id"]))
                p = cursor.fetchone()
                if p:
                    photos.append(self._format_photo_record(dict(p)))

            conn.close()
            return {
                "token": token,
                "event_id": row["event_id"],
                "event_title": ev_row["title"] if ev_row else "Event Gallery",
                "event_code": ev_row["event_code"] if ev_row else "",
                "expires_at": row["expires_at"],
                "photos": photos
            }

    def revoke_share_token(self, token: str) -> bool:
        if settings.DB_MODE == "supabase":
            try:
                self.supabase.table("share_tokens").update({"is_revoked": 1}).eq("token", token).execute()
                return True
            except Exception as e:
                raise RuntimeError(f"[Database Error] Supabase revoke_share_token failed: {e}")
        else:
            conn = sqlite3.connect(self.db_path)
            cursor = conn.cursor()
            cursor.execute("UPDATE share_tokens SET is_revoked = 1 WHERE token = ?", (token,))
            conn.commit()
            conn.close()
            return True

    # --- PRIVACY & BIOMETRIC DELETION ---
    def delete_event_biometrics(self, event_id: str) -> bool:
        self.invalidate_event_cache(event_id)
        actual_id = self.resolve_event_id(event_id) or event_id
        if settings.DB_MODE == "supabase":
            try:
                self.supabase.table("face_embeddings").delete().eq("event_id", actual_id).execute()
                self.supabase.table("person_clusters").delete().eq("event_id", actual_id).execute()
                return True
            except Exception as e:
                raise RuntimeError(f"[Database Error] Supabase delete_event_biometrics failed: {e}")
        else:
            conn = sqlite3.connect(self.db_path)
            cursor = conn.cursor()
            cursor.execute("DELETE FROM face_embeddings WHERE event_id = ?", (actual_id,))
            cursor.execute("DELETE FROM person_clusters WHERE event_id = ?", (actual_id,))
            conn.commit()
            conn.close()
            return True

    # --- AUDIT LOGS ---
    def log_audit_action(self, event_id: Optional[str], action: str, details: Optional[Dict] = None):
        log_id = str(uuid.uuid4())
        ts = datetime.now(timezone.utc).isoformat()
        details_str = json.dumps(details or {})
        
        if settings.DB_MODE == "supabase":
            try:
                self.supabase.table("audit_logs").insert({
                    "id": log_id,
                    "event_id": event_id,
                    "action": action,
                    "details_json": details_str,
                    "timestamp": ts
                }).execute()
            except Exception as e:
                print(f"[Audit Log Error] {e}")
        else:
            try:
                conn = sqlite3.connect(self.db_path)
                cursor = conn.cursor()
                cursor.execute("""
                    INSERT INTO audit_logs (id, event_id, action, details_json, timestamp)
                    VALUES (?, ?, ?, ?, ?)
                """, (log_id, event_id, action, details_str, ts))
                conn.commit()
                conn.close()
            except Exception as e:
                print(f"[Audit Log Error] {e}")

    def get_audit_logs(self, event_id: Optional[str] = None, limit: int = 50) -> List[Dict]:
        if settings.DB_MODE == "supabase":
            try:
                q = self.supabase.table("audit_logs").select("*")
                if event_id:
                    q = q.eq("event_id", event_id)
                res = q.order("timestamp", desc=True).limit(limit).execute()
                
                logs = []
                for d in (res.data or []):
                    details_str = d.get("details_json")
                    d["details"] = json.loads(details_str) if isinstance(details_str, str) else details_str
                    logs.append(d)
                return logs
            except Exception as e:
                raise RuntimeError(f"[Database Error] Supabase get_audit_logs failed: {e}")
        else:
            conn = sqlite3.connect(self.db_path)
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            if event_id:
                cursor.execute("""
                    SELECT * FROM audit_logs 
                    WHERE event_id = ? 
                    ORDER BY timestamp DESC LIMIT ?
                """, (event_id, limit))
            else:
                cursor.execute("""
                    SELECT * FROM audit_logs 
                    ORDER BY timestamp DESC LIMIT ?
                """, (limit,))
            rows = cursor.fetchall()
            conn.close()
            logs = []
            for r in rows:
                d = dict(r)
                d["details"] = json.loads(d["details_json"]) if d.get("details_json") else {}
                logs.append(d)
            return logs

    # --- EVENT SETTINGS (PGRST116 Safe Fallback) ---
    def get_event_settings(self, event_id: str) -> Dict:
        actual_event_id = self.resolve_event_id(event_id) or event_id
        default_settings = {
            "event_id": actual_event_id,
            "similarity_threshold": settings.SIMILARITY_THRESHOLD,
            "retention_days": 90,
            "selfie_search_enabled": 1,
            "downloads_enabled": 1
        }
        if settings.DB_MODE == "supabase":
            try:
                res = self.supabase.table("event_settings").select("*").eq("event_id", actual_event_id).maybe_single().execute()
                if res.data:
                    return res.data
                return default_settings
            except Exception:
                return default_settings
        else:
            try:
                conn = sqlite3.connect(self.db_path)
                conn.row_factory = sqlite3.Row
                cursor = conn.cursor()
                cursor.execute("SELECT * FROM event_settings WHERE event_id = ?", (actual_event_id,))
                row = cursor.fetchone()
                conn.close()
                if row:
                    return dict(row)
                return default_settings
            except Exception:
                return default_settings

    def update_event_settings(self, event_id: str, similarity_threshold: float, retention_days: int, selfie_search_enabled: bool, downloads_enabled: bool) -> Dict:
        actual_event_id = self.resolve_event_id(event_id) or event_id
        if settings.DB_MODE == "supabase":
            try:
                self.supabase.table("event_settings").upsert({
                    "event_id": actual_event_id,
                    "similarity_threshold": similarity_threshold,
                    "retention_days": retention_days,
                    "selfie_search_enabled": int(selfie_search_enabled),
                    "downloads_enabled": int(downloads_enabled)
                }).execute()
                return self.get_event_settings(actual_event_id)
            except Exception as e:
                raise RuntimeError(f"[Database Error] Supabase update_event_settings failed: {e}")
        else:
            conn = sqlite3.connect(self.db_path)
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO event_settings (event_id, similarity_threshold, retention_days, selfie_search_enabled, downloads_enabled)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(event_id) DO UPDATE SET
                    similarity_threshold = excluded.similarity_threshold,
                    retention_days = excluded.retention_days,
                    selfie_search_enabled = excluded.selfie_search_enabled,
                    downloads_enabled = excluded.downloads_enabled
            """, (actual_event_id, similarity_threshold, retention_days, int(selfie_search_enabled), int(downloads_enabled)))
            conn.commit()
            conn.close()
            return self.get_event_settings(actual_event_id)

db_service = DatabaseService()