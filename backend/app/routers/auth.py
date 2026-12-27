import hmac
import jwt
from datetime import datetime, timedelta, timezone
from fastapi import APIRouter, HTTPException, status, Depends
from fastapi.security import OAuth2PasswordBearer
from typing import Optional
from app.schemas import AdminLoginRequest, AdminLoginResponse
from app.config import settings

router = APIRouter(prefix="/auth", tags=["Admin Auth"])

ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 60  # one hour

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/auth/login")

def create_access_token(data: dict, expires_delta: Optional[timedelta] = None):
    to_encode = data.copy()
    if expires_delta:
        expire = datetime.now(timezone.utc) + expires_delta
    else:
        expire = datetime.now(timezone.utc) + timedelta(minutes=15)
    to_encode.update({"exp": expire})
    encoded_jwt = jwt.encode(to_encode, settings.ADMIN_JWT_SECRET, algorithm=ALGORITHM)
    return encoded_jwt

def get_current_admin(token: str = Depends(oauth2_scheme)) -> str:
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )
    try:
        payload = jwt.decode(token, settings.ADMIN_JWT_SECRET, algorithms=[ALGORITHM], options={"require": ["exp", "sub"]})
        email: str = payload.get("sub")
        if email is None or email.lower() != settings.ADMIN_EMAIL.lower():
            raise credentials_exception
    except jwt.PyJWTError:
        raise credentials_exception
    return email

@router.post("/login", response_model=AdminLoginResponse)
def admin_login(req: AdminLoginRequest):
    clean_email = req.email.strip().lower()

    valid = hmac.compare_digest(req.password.encode(), settings.ADMIN_PASSWORD.encode())
    if not valid or clean_email != settings.ADMIN_EMAIL.lower():
        raise HTTPException(401, "Invalid credentials")

    access_token_expires = timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    access_token = create_access_token(
        data={"sub": clean_email}, expires_delta=access_token_expires
    )

    return AdminLoginResponse(
        success=True,
        email=clean_email,
        role="Super Admin",
        token=access_token,
        message=f"Welcome back, Administrator ({clean_email})!"
    )

@router.get("/profile")
def get_admin_profile(admin_email: str = Depends(get_current_admin)):
    return {
        "admin_email": admin_email,
        "role": "Super Admin",
        "status": "Active"
    }

def event_access(request, lookup):
    from app.database import db_service
    event = db_service.get_event_by_code(lookup)
    if not event:
        raise HTTPException(404, "Event unavailable")
    if request.headers.get("authorization"):
        get_current_admin(request.headers["authorization"].removeprefix("Bearer "))
    else:
        try:
            claims = jwt.decode(request.headers.get("x-event-token", ""), settings.ADMIN_JWT_SECRET,
                                algorithms=[ALGORITHM], options={"require": ["exp", "event"]})
            if claims["event"] != event["id"]:
                raise HTTPException(403, "Wrong event")
        except jwt.PyJWTError:
            raise HTTPException(401, "Unlock the event again")
    return event["id"]
