"""
On-Par Enterprise ERP - System Health, App Version, Audit Logs, FCM Notifications & Agent Trigger Router
"""

from datetime import datetime, timezone
from typing import Dict

from fastapi import APIRouter, BackgroundTasks, Depends, Query, status
from sqlalchemy.orm import Session

import models
from api.deps import get_current_user, require_admin
from config.settings import settings
from database import get_db
from schemas.onpar import DeviceTokenCreate
from services.agent_learning import agent_metrics
from services.rate_limiter import bulk_scan_limiter
from services.scheduler import agent_scheduler

system_router = APIRouter(tags=["Sistem, Sağlık, Sürüm & Denetim"])


@system_router.get("/api/app/version")
@system_router.get("/app/version")
def get_app_version_info():
    """Herkese açık (auth gerektirmeyen) kurumsal sürüm kontrol ucu."""
    return {
        "latest_version": settings.APP_LATEST_VERSION,
        "min_supported_version": settings.APP_MIN_SUPPORTED_VERSION,
        "release_notes": settings.APP_RELEASE_NOTES,
        "download_url": settings.APP_DOWNLOAD_URL,
    }


@system_router.get("/api/system/version")
@system_router.get("/api/system/version/")
@system_router.get("/system/version")
@system_router.get("/system/version/")
def get_system_version():
    """İstemci-sunucu uyumluluk ucu. Auth istemez; ortam, model veya altyapı bilgisi döndürmez."""
    return {
        "server_version": settings.VERSION,
        "api_version": settings.API_VERSION,
        "min_client_version": settings.APP_MIN_SUPPORTED_VERSION,
        "latest_client_version": settings.APP_LATEST_VERSION,
        "release_notes": settings.APP_RELEASE_NOTES,
        "download_url": settings.APP_DOWNLOAD_URL,
    }


@system_router.get("/health")
@system_router.get("/health/")
@system_router.get("/api/health")
@system_router.get("/api/health/")
def health_check():
    return {
        "status": "healthy",
        "version": settings.APP_LATEST_VERSION,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


@system_router.post(
    "/api/notifications/register-device", status_code=status.HTTP_200_OK
)
@system_router.post(
    "/api/notifications/register-device/", status_code=status.HTTP_200_OK
)
def register_device_token(
    token_in: DeviceTokenCreate,
    current_user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Mobil/masaüstü cihaz FCM token'ını kullanıcıyla eşleştirir."""
    existing = (
        db.query(models.DeviceToken)
        .filter(models.DeviceToken.token == token_in.token)
        .first()
    )
    if existing:
        existing.user_id = current_user.id
        existing.platform = token_in.platform
        existing.updated_at = datetime.now(timezone.utc)
    else:
        new_token = models.DeviceToken(
            user_id=current_user.id,
            token=token_in.token,
            platform=token_in.platform,
        )
        db.add(new_token)
    db.commit()
    return {
        "status": "success",
        "message": "Cihaz bildirimi basariyla kaydedildi.",
    }


@system_router.get("/api/admin/agents/metrics")
@system_router.get("/api/admin/agents/metrics/")
@system_router.get("/admin/agents/metrics")
@system_router.get("/admin/agents/metrics/")
def get_agent_metrics(
    days: int = Query(7, ge=1, le=90),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_admin),
):
    """Ajanların son `days` gündeki isabet, onay ve düzeltme özeti (salt okunur)."""
    return agent_metrics(db, days)


@system_router.get("/api/audit-logs")
@system_router.get("/api/audit-logs/")
@system_router.get("/audit-logs")
@system_router.get("/audit-logs/")
def get_audit_logs(
    limit: int = Query(100, ge=1, le=500),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_admin),
):
    logs = (
        db.query(models.AuditLog)
        .order_by(models.AuditLog.created_at.desc())
        .limit(limit)
        .all()
    )

    user_ids = {lg.user_id for lg in logs if lg.user_id is not None}
    users_map: Dict[int, str] = {}
    if user_ids:
        for usr in db.query(models.User).filter(models.User.id.in_(user_ids)).all():
            users_map[usr.id] = usr.username

    return [
        {
            "id": lg.id,
            "username": users_map.get(lg.user_id, "Sistem")
            if lg.user_id
            else "Sistem",
            "action": lg.action,
            "entity": lg.entity_name,
            "details": lg.details,
            "date": lg.created_at,
        }
        for lg in logs
    ]


@system_router.post("/api/test-ajan")
@system_router.get("/api/test-ajan")
async def manuel_ajan_tetikle(
    background_tasks: BackgroundTasks,
    current_user: models.User = Depends(require_admin),
):
    """Ajanı zamanlayıcıyı beklemeden manuel olarak anında tetikler (Yalnızca Patron/Yönetici)."""
    bulk_scan_limiter.hit(f"user:{current_user.id}")
    background_tasks.add_task(agent_scheduler.execute_agent_job)
    return {
        "status": "success",
        "message": "Ajan uyandırıldı! Tarama arka planda başladı.",
    }
