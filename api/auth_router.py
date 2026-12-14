"""
On-Par Enterprise ERP - Authentication, RBAC & User Account Router
"""

import hmac
import time
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.security import OAuth2PasswordBearer, OAuth2PasswordRequestForm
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
    require_admin,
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
    UserStatusUpdate,
)
from services.rate_limiter import login_limiter, password_limiter

auth_router = APIRouter(tags=["Kimlik Doğrulama & Kullanıcılar"])

STAFF_ROLES = {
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

_optional_oauth2 = OAuth2PasswordBearer(tokenUrl="login", auto_error=False)


def _master_key_valid(supplied: str) -> bool:
    expected = settings.ADMIN_MASTER_KEY
    return bool(expected and supplied) and hmac.compare_digest(
        supplied.encode("utf-8"), expected.encode("utf-8")
    )


def get_register_actor(
    token: Optional[str] = Depends(_optional_oauth2), db: Session = Depends(get_db)
) -> Optional[models.User]:
    """Hesabı açan Patron/Yönetici. Yalnız hiç kullanıcı yokken (ilk kurulum) None döner."""
    if token:
        return require_admin(get_current_user(token=token, db=db))
    if db.query(models.User.id).first() is None:
        return None
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Yeni hesapları yalnızca giriş yapmış Patron/Yönetici açabilir. Lütfen yöneticinize başvurun.",
        headers={"WWW-Authenticate": "Bearer"},
    )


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
    user_in: UserCreate,
    db: Session = Depends(get_db),
    actor: Optional[models.User] = Depends(get_register_actor),
    req: Request = None,
):
    """Patron/Yönetici yeni personel hesabı açar. İlk kurulumda (boş tablo) Patron Anahtarı ile ilk patron açılır."""
    clean_username = user_in.username.strip()
    if len(clean_username) < 3:
        raise HTTPException(
            status_code=400, detail="Kullanici adi en az 3 karakter olmalidir."
        )

    requested_role = (user_in.role or "parts_sales").strip().lower()
    supplied_master_key = (user_in.master_key or "").strip()

    if actor is None or requested_role in ADMIN_ROLES or supplied_master_key:
        if not _master_key_valid(supplied_master_key):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Yonetici (Patron/Admin) hesabi olusturmak icin gecerli Patron Anahtari zorunludur.",
            )
        assigned_role = "patron"
    elif requested_role in STAFF_ROLES:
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
        actor.id if actor else new_user.id,
        new_user.id,
        f"Kullanici hesabi acildi: {new_user.username} (Rol: {new_user.role})",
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
    # Eşzamanlı denemeler sınırı aşamasın diye baştan sayılır, başarılı girişte geri alınır.
    login_limiter.hit(ip)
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

    login_limiter.release(ip)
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


@auth_router.get("/users", response_model=List[UserResponse])
@auth_router.get("/users/", response_model=List[UserResponse])
@auth_router.get("/api/users", response_model=List[UserResponse])
@auth_router.get("/api/users/", response_model=List[UserResponse])
def list_users(
    db: Session = Depends(get_db), current_user: models.User = Depends(require_admin)
):
    """Patron: aktif ve pasif tüm personel hesapları."""
    return (
        db.query(models.User)
        .order_by(models.User.is_active.desc(), models.User.username.asc())
        .all()
    )


@auth_router.put("/users/{user_id}/status", response_model=UserResponse)
@auth_router.put("/users/{user_id}/status/", response_model=UserResponse)
@auth_router.put("/api/users/{user_id}/status", response_model=UserResponse)
@auth_router.put("/api/users/{user_id}/status/", response_model=UserResponse)
def update_user_status(
    user_id: int,
    payload: UserStatusUpdate,
    request: Request,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_admin),
):
    """Patron: personeli pasife alır / yeniden açar. Pasif hesabın açık oturumu da anında geçersizleşir."""
    if user_id == current_user.id and not payload.is_active:
        raise HTTPException(status_code=400, detail="Kendi hesabınızı pasife alamazsınız.")
    target = (
        db.query(models.User).filter(models.User.id == user_id).with_for_update().first()
    )
    if not target:
        raise HTTPException(status_code=404, detail="Kullanıcı bulunamadı.")
    target.is_active = payload.is_active
    db.commit()
    db.refresh(target)
    log_audit_trail(
        db,
        "UPDATE",
        "users",
        current_user.id,
        target.id,
        f"Personel {'aktif edildi' if target.is_active else 'pasife alındı'}: {target.username}",
        get_client_ip(request),
    )
    return target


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
    password_limiter.hit(f"user:{current_user.id}")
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
