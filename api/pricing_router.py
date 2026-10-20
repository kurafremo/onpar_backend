"""
On-Par Enterprise ERP - AI Pricing & Opportunity Router
Patron Onay Masası, Fırsat Avcısı ve Ajan Kontrol Uç Noktaları.
"""

from fastapi import APIRouter, Depends, HTTPException, status, BackgroundTasks
from sqlalchemy.orm import Session
from typing import List, Optional
from datetime import datetime, timezone

import models
from database import get_db
from api.deps import get_current_user, require_admin
from schemas.pricing import (
    PendingApprovalResponse,
    OpportunityProductResponse,
    ApprovalActionRequest,
    OpportunityActionRequest,
    AgentStatusResponse
)
from services.scheduler import agent_scheduler

pricing_router = APIRouter(tags=["AI Fiyatlandırma & Fırsat Ajanı"])


def get_utc_now():
    return datetime.now(timezone.utc)


# =====================================================================
# 1. GÜVENLİK DUVARI: ONAY BEKLEYEN FİYATLAR (PENDING APPROVALS)
# =====================================================================

@pricing_router.get("/api/pricing/pending-approvals", response_model=List[PendingApprovalResponse])
@pricing_router.get("/pricing/pending-approvals", response_model=List[PendingApprovalResponse])
def get_pending_approvals(
    status_filter: Optional[str] = "PENDING",
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_admin)
):
    """
    %15 kuralına takılan ve Patron/Yönetici onayı bekleyen fiyat değişikliklerini listeler.
    """
    query = db.query(models.PendingPriceApproval)
    if status_filter:
        query = query.filter(models.PendingPriceApproval.status == status_filter.upper())
    
    return query.order_by(models.PendingPriceApproval.created_at.desc()).all()


@pricing_router.post("/api/pricing/pending-approvals/{approval_id}/action")
@pricing_router.post("/pricing/pending-approvals/{approval_id}/action")
def take_approval_action(
    approval_id: int,
    action_in: ApprovalActionRequest,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_admin)
):
    """
    Patron onay masası: Değişimi onayla ('APPROVE') veya reddet ('REJECT').
    Onaylanırsa yedek parçanın ana alış (ve istenirse satış) fiyatı güvenle güncellenir.
    """
    approval = db.query(models.PendingPriceApproval).filter(models.PendingPriceApproval.id == approval_id).first()
    if not approval:
        raise HTTPException(status_code=404, detail="Fiyat onay kaydı bulunamadı.")

    part = db.query(models.SparePart).filter(models.SparePart.id == approval.spare_part_id).first()
    if not part:
        raise HTTPException(status_code=404, detail="İlgili yedek parça bulunamadı.")

    action_type = action_in.action.upper()
    now = get_utc_now()

    if action_type == "APPROVE":
        old_price = part.buy_price
        part.buy_price = approval.market_price
        part.updated_at = now

        # Satış fiyatı özelleştirmesi
        if action_in.custom_sell_price is not None and action_in.custom_sell_price > 0:
            part.sell_price = action_in.custom_sell_price
        elif action_in.apply_to_sell_price and old_price > 0:
            # Mevcut kar marjını koruyarak satış fiyatını otomatik güncelle
            markup = part.sell_price / old_price if old_price > 0 else 1.3
            part.sell_price = round(part.buy_price * markup, 2)

        approval.status = "APPROVED"
        approval.reviewed_by = current_user.id
        approval.reviewed_at = now
        approval.note = f"{approval.note or ''} | Patron ({current_user.username}) tarafından ONAYLANDI: {action_in.note or ''}"

        # Audit Log
        db.add(models.AuditLog(
            user_id=current_user.id,
            action="MANUAL_PRICE_APPROVED",
            entity_name="spare_parts",
            entity_id=part.id,
            details=f"Eski: {old_price} TL -> Yeni Alış: {part.buy_price} TL, Satış: {part.sell_price} TL"
        ))
        db.commit()

        return {
            "status": "success",
            "message": f"Fiyat başarıyla güncellendi: {part.buy_price} TL",
            "new_buy_price": part.buy_price,
            "new_sell_price": part.sell_price
        }

    elif action_type == "REJECT":
        approval.status = "REJECTED"
        approval.reviewed_by = current_user.id
        approval.reviewed_at = now
        approval.note = f"{approval.note or ''} | Patron ({current_user.username}) tarafından REDDEDİLDİ: {action_in.note or ''}"

        db.add(models.AuditLog(
            user_id=current_user.id,
            action="MANUAL_PRICE_REJECTED",
            entity_name="pending_price_approvals",
            entity_id=approval.id,
            details=f"Teklif reddedildi: {approval.market_price} TL ({action_in.note or 'Sebep belirtilmedi'})"
        ))
        db.commit()

        return {"status": "success", "message": "Fiyat değişikliği teklifi reddedildi."}

    else:
        raise HTTPException(status_code=400, detail="Geçersiz işlem. 'APPROVE' veya 'REJECT' kullanınız.")


# =====================================================================
# 2. FIRSAT ÜRÜNÜ (OPPORTUNITY PRODUCTS) - FLUTTER MOBİL UYGULAMASI
# =====================================================================

@pricing_router.get("/api/pricing/opportunities", response_model=List[OpportunityProductResponse])
@pricing_router.get("/pricing/opportunities", response_model=List[OpportunityProductResponse])
def get_opportunity_products(
    active_only: bool = True,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user)
):
    """
    Flutter mobil uygulamasının ana akışında veya 'Fırsatlar' sekmesinde gösterilecek
    olağanüstü indirimli ve sipariş verilebilir ürünleri döndürür.
    """
    query = db.query(models.OpportunityProduct)
    if active_only:
        query = query.filter(models.OpportunityProduct.is_active == True)
    
    return query.order_by(models.OpportunityProduct.discount_percentage.desc()).all()


@pricing_router.post("/api/pricing/opportunities/{opportunity_id}/action")
@pricing_router.post("/pricing/opportunities/{opportunity_id}/action")
def update_opportunity_status(
    opportunity_id: int,
    action_in: OpportunityActionRequest,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user)
):
    """
    Mobil uygulamadan fırsat ürünü için 'Sipariş Edildi' veya 'Kapatıldı' aksiyonu alır.
    """
    opp = db.query(models.OpportunityProduct).filter(models.OpportunityProduct.id == opportunity_id).first()
    if not opp:
        raise HTTPException(status_code=404, detail="Fırsat ürünü bulunamadı.")

    opp.status = action_in.status
    if action_in.is_active is not None:
        opp.is_active = action_in.is_active
    if action_in.details:
        opp.details = f"{opp.details or ''} | Güncelleme: {action_in.details}"

    opp.updated_at = get_utc_now()
    db.commit()

    return {"status": "success", "message": f"Fırsat durumu güncellendi: {opp.status}"}


# =====================================================================
# 3. OTONOM AJAN YÖNETİMİ & MANUEL TETİKLEME
# =====================================================================

@pricing_router.get("/api/pricing/agent/status", response_model=AgentStatusResponse)
@pricing_router.get("/pricing/agent/status", response_model=AgentStatusResponse)
def get_pricing_agent_status(
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_admin)
):
    """
    Ajanın çalışma durumunu, son tarama özetini ve bekleyen onay adetlerini getirir.
    """
    status_info = agent_scheduler.get_status()
    
    pending_count = (
        db.query(models.PendingPriceApproval)
        .filter(models.PendingPriceApproval.status == "PENDING")
        .count()
    )
    
    active_opps_count = (
        db.query(models.OpportunityProduct)
        .filter(models.OpportunityProduct.is_active == True)
        .count()
    )

    return AgentStatusResponse(
        is_running=status_info.get("is_running_task", False),
        last_run_time=status_info.get("last_run_time"),
        last_summary=status_info.get("last_summary"),
        pending_approvals_count=pending_count,
        active_opportunities_count=active_opps_count
    )


@pricing_router.post("/api/pricing/agent/run")
@pricing_router.post("/pricing/agent/run")
def trigger_agent_manual_run(
    background_tasks: BackgroundTasks,
    current_user: models.User = Depends(require_admin)
):
    """
    Patron veya yöneticinin mobil uygulamadan ya da web panelden
    istediği an otonom fiyat ve fırsat taramasını anında başlatmasını sağlar.
    """
    if agent_scheduler.is_running_task:
        return {
            "status": "already_running",
            "message": "Ajan zaten aktif bir tarama yürütüyor. Lütfen tamamlanmasını bekleyin."
        }

    # Arka plan görevi olarak non-blocking başlat
    background_tasks.add_task(agent_scheduler.execute_agent_job)
    return {
        "status": "started",
        "message": "Otonom Fiyat ve Fırsat Ajanı arka planda başlatıldı. Sonuçlar bildirimle iletilecektir."
    }
