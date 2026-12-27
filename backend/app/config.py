import os
from typing import List
from dotenv import load_dotenv

load_dotenv()

class Settings:
    PROJECT_NAME: str = "EventLens AI API"
    VERSION: str = "1.0.0"
    API_PREFIX: str = "/api"
    
    # Supabase / Database Credentials
    SUPABASE_URL: str = os.getenv("SUPABASE_URL", "").strip()
    SUPABASE_KEY: str = (os.getenv("SUPABASE_SERVICE_ROLE_KEY", "") or os.getenv("SUPABASE_KEY", "")).strip()
    SUPABASE_SERVICE_ROLE_KEY: str = (os.getenv("SUPABASE_SERVICE_ROLE_KEY", "") or os.getenv("SUPABASE_KEY", "")).strip()
    SUPABASE_BUCKET_NAME: str = os.getenv("SUPABASE_BUCKET_NAME", "photos").strip() or "photos"

    # DB Mode: Auto-detect Supabase if credentials are present, or respect explicit DB_MODE
    @property
    def DB_MODE(self) -> str:
        env_mode = os.getenv("DB_MODE", "").strip().lower()
        if env_mode in ["supabase", "postgres", "cloud"]:
            return "supabase"
        if env_mode == "sqlite":
            return "sqlite"
        # Auto-detect: if Supabase URL and Key are provided, default to supabase mode
        if self.SUPABASE_URL and self.SUPABASE_SERVICE_ROLE_KEY:
            return "supabase"
        return "sqlite"
    
    # CORS
    @property
    def CORS_ORIGINS(self) -> List[str]:
        env_origins = os.getenv("CORS_ORIGINS", "")
        if env_origins:
            return [origin.strip() for origin in env_origins.split(",") if origin.strip()]
        return [
            "http://localhost:3000",
            "http://localhost:3001",
            "http://127.0.0.1:3000",
            "http://127.0.0.1:3001",
        ]
    
    # Local Storage fallback directory (Only for local/sqlite)
    BASE_DIR: str = os.getenv("EVENTLENS_DATA_DIR") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    LOCAL_STORAGE_DIR: str = os.path.join(BASE_DIR, "storage_data")
    
    # Vector Search Threshold (Calibrated for 70%+ match accuracy)
    SIMILARITY_THRESHOLD: float = float(os.getenv("SIMILARITY_THRESHOLD", "0.70"))

    # Admin Authentication
    ADMIN_EMAIL = os.getenv("ADMIN_EMAIL", "").strip()
    ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "")
    ADMIN_JWT_SECRET = os.getenv("ADMIN_JWT_SECRET", "")
    INDEX_CONSENT = os.getenv("INDEX_CONSENT") == "confirmed"

    def validate_production(self):
        if not self.ADMIN_EMAIL or len(self.ADMIN_PASSWORD) < 16 or len(self.ADMIN_JWT_SECRET) < 32:
            raise RuntimeError("Configure ADMIN_EMAIL, ADMIN_PASSWORD (16+) and ADMIN_JWT_SECRET (32+)")
        if "*" in self.CORS_ORIGINS:
            raise RuntimeError("Explicit CORS origins required")
        if self.DB_MODE == "supabase":
            if not self.SUPABASE_URL or not self.SUPABASE_SERVICE_ROLE_KEY or not os.getenv("CORS_ORIGINS"):
                raise RuntimeError("Missing Supabase or CORS configuration")
        elif os.getenv("RENDER"):
            raise RuntimeError("Render requires Supabase")

settings = Settings()
settings.validate_production()

if settings.DB_MODE == "sqlite":
    os.makedirs(settings.LOCAL_STORAGE_DIR, exist_ok=True)
    os.makedirs(os.path.join(settings.LOCAL_STORAGE_DIR, "raw"), exist_ok=True)
    os.makedirs(os.path.join(settings.LOCAL_STORAGE_DIR, "thumbnails"), exist_ok=True)
