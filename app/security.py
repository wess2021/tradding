from datetime import datetime, timedelta, timezone
from jose import jwt, JWTError
from passlib.context import CryptContext
from cryptography.fernet import Fernet, InvalidToken
from fastapi import Depends, HTTPException, Request
from sqlalchemy.orm import Session
from .config import settings
from .db import SessionLocal
from .models import User

pwd = CryptContext(schemes=["bcrypt"], deprecated="auto")
def db_session():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def hash_password(password: str) -> str:
    return pwd.hash(password)


def verify_password(password: str, encoded: str) -> bool:
    return pwd.verify(password, encoded)


def make_token(user_id: int, session_version: int = 0) -> str:
    expiry = datetime.now(timezone.utc) + timedelta(minutes=settings.access_token_minutes)
    return jwt.encode({"sub": str(user_id), "ver": session_version, "exp": expiry}, settings.jwt_secret, algorithm="HS256")


def current_user(request: Request, db: Session = Depends(db_session)) -> User:
    try:
        session_token = request.cookies.get("trade_session")
        if not session_token:
            raise ValueError("Missing session")
        claims = jwt.decode(session_token, settings.jwt_secret, algorithms=["HS256"])
        user_id = int(claims["sub"])
    except (JWTError, KeyError, ValueError):
        raise HTTPException(401, "Invalid or expired session")
    user = db.get(User, user_id)
    if not user:
        raise HTTPException(401, "Account not found")
    if claims.get("ver", 0) != user.session_version:
        raise HTTPException(401, "Session was revoked; sign in again")
    return user


def cipher() -> Fernet:
    if not settings.credential_encryption_key:
        raise HTTPException(503, "Set CREDENTIAL_ENCRYPTION_KEY before connecting an exchange")
    try:
        return Fernet(settings.credential_encryption_key.encode())
    except (ValueError, TypeError):
        raise HTTPException(503, "CREDENTIAL_ENCRYPTION_KEY is invalid")


def require_secure_live_config() -> None:
    """Prevent live exchange access while the app still uses its public development JWT secret."""
    if (settings.jwt_secret == "development-only-change-me" or len(settings.jwt_secret) < 32
            or settings.jwt_secret.startswith("replace-with-")):
        raise HTTPException(503, "Set a unique JWT_SECRET of at least 32 characters before using exchange credentials or Pro mode")
    cipher()


def encrypt(value: str) -> str:
    return cipher().encrypt(value.encode()).decode()


def decrypt(value: str) -> str:
    try:
        return cipher().decrypt(value.encode()).decode()
    except InvalidToken:
        raise HTTPException(503, "Cannot decrypt saved exchange credentials; check the encryption key")
