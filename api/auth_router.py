"""
On-Par Enterprise ERP - Authentication, RBAC & User Account Router
"""

import hmac
import time
from typing import Any, Dict

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy.orm import Session

import models
from api.deps import (
    create_access_token,
    create_refresh_token,
    decode_refresh_token,
    get_client_ip,
    get_current_user,
    get_password_hash,
    log_audit_trail,
    verify_password,
)
from config.settings import settings
from database import get_db
from schemas.onpar import (
    PasswordChangeRequest,
    RefreshTokenRequest,
    Token,
    UserCreate,
    UserResponse,
)

auth_router = APIRouter(tags=["Kimlik Doğrulama & Kullanıcılar"])

ALLOWED_PUBLIC_ROLES = {
    "parts_sales",
    "mechanic",
    "çalışan",
    "calisan",
    "usta",
    "depocu",
}
ADMIN_ROLES = {"admin", "patron", "owner", "yonetici", "yönetici", "manager"}

FAILED_LOGIN_ATTEMPTS: Dict[str, Dict[str, Any]] = {}
RATE_LIMIT_LOGIN_MAX = 5
RATE_LIMIT_LOGIN_WINDOW = 300  # 5 dakika
RATE_LIMIT_MAX_BUCKETS = 2000


@auth_router.post(
    "/register", response_model=UserResponse, status_code=status.HTTP_201_CREATED
)
@auth_router.post(
    "/register/", response_model=UserResponse, status_code=status.HTTP_201_CREATED
)
@auth_router.post(
    "/api/register", response_model=UserResponse, status_code=status.HTTP_201_CREATED
)
@auth_router.post(
    "/api/register/", response_model=UserResponse, status_code=status.HTTP_201_CREATED
)
def register(
    user_in: UserCreate, db: Session = Depends(get_db), req: Request = None
):
    clean_username = user_in.username.strip()
    if len(clean_username) < 3:
        raise HTTPException(
            status_code=400, detail="Kullanici adi en az 3 karakter olmalidir."
        )

    user_count = db.query(models.User).count()
    requested_role = (user_in.role or "parts_sales").strip().lower()
    supplied_master_key = (user_in.master_key or "").strip()

    if user_count == 0:
        assigned_role = "patron"
    elif requested_role in ADMIN_ROLES or supplied_master_key:
        expected_key = settings.ADMIN_MASTER_KEY
        if (
            not expected_key
            or not supplied_master_key
            or not hmac.compare_digest(supplied_master_key, expected_key)
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Yonetici (Patron/Admin) hesabi olusturmak icin gecerli Patron Anahtari zorunludur.",
            )
        assigned_role = "patron"
    elif requested_role in ALLOWED_PUBLIC_ROLES:
        assigned_role = requested_role
    else:
        assigned_role = "parts_sales"

    existing = (
        db.query(models.User).filter(models.User.username == clean_username).first()
    )
    if existing:
        raise HTTPException(
            status_code=400, detail="Bu kullanici adi zaten kullaniliyor."
        )

    clean_email = (
        user_in.email.strip().lower()
        if user_in.email and user_in.email.strip()
        else None
    )
    if clean_email:
        existing_email = (
            db.query(models.User).filter(models.User.email == clean_email).first()
        )
        if existing_email:
            raise HTTPException(
                status_code=400, detail="Bu e-posta adresi zaten kayitli."
            )

    new_user = models.User(
        username=clean_username,
        email=clean_email,
        hashed_password=get_password_hash(user_in.password),
        role=assigned_role,
    )
    db.add(new_user)
    db.commit()
    db.refresh(new_user)

    log_audit_trail(
        db,
        "CREATE",
        "users",
        new_user.id,
        new_user.id,
        f"Kullanici kayit oldu: {new_user.username} (Rol: {new_user.role})",
        get_client_ip(req),
    )
    return new_user


@auth_router.post("/login", response_model=Token)
@auth_router.post("/login/", response_model=Token)
@auth_router.post("/api/login", response_model=Token)
@auth_router.post("/api/login/", response_model=Token)
def login(
    request: Request,
    form_data: OAuth2PasswordRequestForm = Depends(),
    db: Session = Depends(get_db),
):
    ip = get_client_ip(request)
    uname_key = (form_data.username or "").strip().lower()
    rate_key = f"{ip}:{uname_key}"
    now = time.time()

    if len(FAILED_LOGIN_ATTEMPTS) > RATE_LIMIT_MAX_BUCKETS:
        expired = [
            k
            for k, v in FAILED_LOGIN_ATTEMPTS.items()
            if now - v["last_attempt"] >= RATE_LIMIT_LOGIN_WINDOW
        ]
        for k in expired:
            FAILED_LOGIN_ATTEMPTS.pop(k, None)

    if rate_key in FAILED_LOGIN_ATTEMPTS:
        attempt_data = FAILED_LOGIN_ATTEMPTS[rate_key]
        if attempt_data["count"] >= RATE_LIMIT_LOGIN_MAX:
            if now - attempt_data["last_attempt"] < RATE_LIMIT_LOGIN_WINDOW:
                remaining = int(
                    RATE_LIMIT_LOGIN_WINDOW - (now - attempt_data["last_attempt"])
                )
                raise HTTPException(
                    status_code=429,
                    detail=f"Cok fazla hatali deneme yapildi. Lutfen {remaining} saniye bekleyin.",
                )
            else:
                FAILED_LOGIN_ATTEMPTS[rate_key] = {"count": 0, "last_attempt": now}

    user = (
        db.query(models.User)
        .filter(models.User.username == form_data.username.strip())
        .first()
    )
    if not user or not verify_password(form_data.password, user.hashed_password):
        if rate_key not in FAILED_LOGIN_ATTEMPTS:
            FAILED_LOGIN_ATTEMPTS[rate_key] = {"count": 1, "last_attempt": now}
        else:
            FAILED_LOGIN_ATTEMPTS[rate_key]["count"] += 1
            FAILED_LOGIN_ATTEMPTS[rate_key]["last_attempt"] = now
        raise HTTPException(
            status_code=400, detail="Kullanici adi veya sifre hatali."
        )

    if not user.is_active:
        raise HTTPException(status_code=400, detail="Hesabiniz askiya alinmis.")

    if rate_key in FAILED_LOGIN_ATTEMPTS:
        del FAILED_LOGIN_ATTEMPTS[rate_key]

    claims = {"sub": user.username, "role": user.role, "id": user.id}
    token = create_access_token(data=claims)
    refresh = create_refresh_token(data=claims)
    return {
        "access_token": token,
        "refresh_token": refresh,
        "token_type": "bearer",
        "user_info": user,
    }


@auth_router.post("/refresh-token", response_model=Token)
@auth_router.post("/refresh-token/", response_model=Token)
@auth_router.post("/api/refresh-token", response_model=Token)
@auth_router.post("/api/refresh-token/", response_model=Token)
def refresh_access_token(
    payload: RefreshTokenRequest, db: Session = Depends(get_db)
):
    """Süresi dolan access token için güvenli refresh token rotasyonu."""
    decoded = decode_refresh_token(payload.refresh_token)
    username = decoded.get("sub")
    user = db.query(models.User).filter(models.User.username == username).first()
    if not user or not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Kullanici aktif degil veya bulunamadi.",
        )
    claims = {"sub": user.username, "role": user.role, "id": user.id}
    new_access = create_access_token(data=claims)
    new_refresh = create_refresh_token(data=claims)
    return {
        "access_token": new_access,
        "refresh_token": new_refresh,
        "token_type": "bearer",
        "user_info": user,
    }


@auth_router.get("/users/me", response_model=UserResponse)
@auth_router.get("/users/me/", response_model=UserResponse)
@auth_router.get("/api/users/me", response_model=UserResponse)
@auth_router.get("/api/users/me/", response_model=UserResponse)
def get_me(current_user: models.User = Depends(get_current_user)):
    return current_user


@auth_router.post("/auth/change-password")
@auth_router.post("/auth/change-password/")
@auth_router.post("/api/auth/change-password")
@auth_router.post("/api/auth/change-password/")
@auth_router.put("/users/me/password")
@auth_router.put("/api/users/me/password")
def change_password(
    payload: PasswordChangeRequest,
    request: Request,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Giriş yapmış kullanıcının mevcut şifresini doğrulayarak şifresini güvenli biçimde günceller."""
    if not verify_password(payload.current_password, current_user.hashed_password):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Mevcut şifreniz hatalı. Lütfen kontrol edip tekrar deneyin.",
        )

    new_pw = payload.new_password.strip()
    if len(new_pw) < 6:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Yeni şifre en az 6 karakter uzunluğunda olmalıdır.",
        )

    if verify_password(new_pw, current_user.hashed_password):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Yeni şifreniz mevcut şifrenizle aynı olamaz.",
        )

    db_user = (
        db.query(models.User)
        .filter(models.User.id == current_user.id)
        .with_for_update()
        .first()
    )
    if not db_user:
        raise HTTPException(status_code=404, detail="Kullanıcı bulunamadı.")

    db_user.hashed_password = get_password_hash(new_pw)
    db.commit()

    log_audit_trail(
        db,
        "PASSWORD_CHANGE",
        "users",
        db_user.id,
        db_user.id,
        f"Kullanıcı şifresini güncelledi: {db_user.username}",
        get_client_ip(request),
    )
    return {
        "status": "success",
        "message": "Şifreniz başarıyla güncellendi.",
    }
