"""
On-Par Enterprise ERP - AI Pricing & Opportunity Router
Patron Onay Masası, Fırsat Avcısı ve Ajan Kontrol Uç Noktaları.
"""

from fastapi import APIRouter, Depends, HTTPException, status, BackgroundTasks, File, Form, UploadFile
from sqlalchemy.orm import Session
from typing import List, Optional
from datetime import datetime, timezone

import asyncio
from decimal import Decimal

from pydantic import BaseModel
import models
from models import to_decimal
from database import get_db
from api.deps import get_current_user, require_admin
from schemas.pricing import (
    PendingApprovalResponse,
    OpportunityProductResponse,
    ApprovalActionRequest,
    OpportunityActionRequest,
    AgentStatusResponse,
    SparePartApprovalItem
)
from services.rate_limiter import ai_limiter, bulk_scan_limiter
from services.scheduler import agent_scheduler
from services.upload_security import LIST_EXTENSIONS, MAX_LIST_BYTES, read_validated_upload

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
    %15 kuralına takılan, Patron/Yönetici onayı bekleyen ('PENDING') ve
    fiyatı bulunamayan ('NOT_FOUND') kayıtları listeler.
    """
    query = db.query(models.PendingPriceApproval)
    if status_filter:
        upper_filter = status_filter.upper()
        if upper_filter == "PENDING":
            query = query.filter(models.PendingPriceApproval.status.in_(["PENDING", "NOT_FOUND"]))
        elif upper_filter != "ALL":
            query = query.filter(models.PendingPriceApproval.status == upper_filter)
    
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
    approval = (
        db.query(models.PendingPriceApproval)
        .filter(models.PendingPriceApproval.id == approval_id)
        .with_for_update()
        .first()
    )
    if not approval:
        raise HTTPException(status_code=404, detail="Fiyat onay kaydı bulunamadı.")

    if approval.status in ("APPROVED", "REJECTED"):
        raise HTTPException(
            status_code=400,
            detail=f"Bu fiyat onay kaydı zaten işlenmiş ({approval.status}).",
        )

    part = (
        db.query(models.SparePart)
        .filter(
            models.SparePart.id == approval.spare_part_id,
            models.SparePart.is_deleted == False,
        )
        .with_for_update()
        .first()
    )
    if not part:
        raise HTTPException(status_code=404, detail="İlgili yedek parça bulunamadı.")

    action_type = action_in.action.upper()
    now = get_utc_now()

    if action_type == "APPROVE":
        if approval.status == "NOT_FOUND" or to_decimal(approval.market_price) <= Decimal("0.00"):
            raise HTTPException(
                status_code=400,
                detail="Fiyatı bulunamayan (NOT_FOUND / 0 TL) kayıt onaylanamaz; lütfen reddedin veya manuel fiyat girin.",
            )
        old_price = to_decimal(part.buy_price)
        part.buy_price = to_decimal(approval.market_price)
        part.needs_manual_review = False
        part.proposed_buy_price = None
        part.updated_at = now

        # Satış fiyatı özelleştirmesi
        if action_in.custom_sell_price is not None and action_in.custom_sell_price > 0:
            part.sell_price = to_decimal(action_in.custom_sell_price)
        elif action_in.apply_to_sell_price and old_price > Decimal("0.00"):
            # Mevcut kar marjını koruyarak satış fiyatını otomatik güncelle
            cur_sell = to_decimal(part.sell_price)
            markup = (cur_sell / old_price) if old_price > Decimal("0.00") else Decimal("1.30")
            part.sell_price = to_decimal(part.buy_price * markup)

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
        part.needs_manual_review = False
        part.proposed_buy_price = None
        part.updated_at = now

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
# 1.1 ZERO-TOUCH YEDEK PARÇA MANUEL FİYAT ONAY MASASI
# =====================================================================

@pricing_router.get("/api/spare-parts/pending-approvals", response_model=List[SparePartApprovalItem])
@pricing_router.get("/spare-parts/pending-approvals", response_model=List[SparePartApprovalItem])
def get_spare_parts_pending_approvals(
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_admin)
):
    """
    Zero-Touch Onay Masası: needs_manual_review == True olan tüm yedek parçaları listeler.
    """
    return (
        db.query(models.SparePart)
        .filter(
            models.SparePart.is_deleted == False,
            models.SparePart.needs_manual_review == True
        )
        .order_by(models.SparePart.updated_at.desc())
        .all()
    )


@pricing_router.post("/api/spare-parts/approve-price/{part_id}")
@pricing_router.post("/spare-parts/approve-price/{part_id}")
def approve_proposed_price(
    part_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_admin)
):
    """
    Önerilen alış fiyatını kabul eder:
    - buy_price = proposed_buy_price
    - needs_manual_review = False
    - proposed_buy_price temizlenir
    - Satış fiyatını kar marjını koruyarak günceller
    """
    part = db.query(models.SparePart).filter(
        models.SparePart.id == part_id,
        models.SparePart.is_deleted == False
    ).first()
    if not part:
        raise HTTPException(status_code=404, detail="Yedek parça bulunamadı.")

    if part.proposed_buy_price is None or part.proposed_buy_price <= 0:
        raise HTTPException(status_code=400, detail="Onaylanacak geçerli bir önerilen fiyat (proposed_buy_price) bulunamadı.")

    old_price = to_decimal(part.buy_price)
    new_price = to_decimal(part.proposed_buy_price)
    cur_sell = to_decimal(part.sell_price)

    part.buy_price = new_price
    part.needs_manual_review = False
    part.proposed_buy_price = None

    if old_price > Decimal("0.00") and cur_sell > Decimal("0.00"):
        markup = cur_sell / old_price
        part.sell_price = to_decimal(new_price * markup)
    elif cur_sell <= Decimal("0.00"):
        part.sell_price = to_decimal(new_price * Decimal("1.30"))

    now = get_utc_now()
    part.updated_at = now

    pending_appr = (
        db.query(models.PendingPriceApproval)
        .filter(
            models.PendingPriceApproval.spare_part_id == part.id,
            models.PendingPriceApproval.status == "PENDING"
        )
        .first()
    )
    if pending_appr:
        pending_appr.status = "APPROVED"
        pending_appr.reviewed_by = current_user.id
        pending_appr.reviewed_at = now

    db.add(models.AuditLog(
        user_id=current_user.id,
        action="PROPOSED_PRICE_APPROVED",
        entity_name="spare_parts",
        entity_id=part.id,
        details=f"Önerilen fiyat onaylandı: {old_price} TL -> {new_price} TL (Satış: {part.sell_price} TL)"
    ))
    db.commit()

    return {
        "status": "success",
        "message": f"Fiyat başarıyla onaylandı: {new_price} TL",
        "part_id": part.id,
        "buy_price": part.buy_price,
        "sell_price": part.sell_price,
        "needs_manual_review": part.needs_manual_review
    }


@pricing_router.post("/api/spare-parts/reject-price/{part_id}")
@pricing_router.post("/spare-parts/reject-price/{part_id}")
def reject_proposed_price(
    part_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_admin)
):
    """
    Önerilen alış fiyatını reddeder:
    - proposed_buy_price = None
    - needs_manual_review = False
    - buy_price DEĞİŞMEZ
    """
    part = db.query(models.SparePart).filter(
        models.SparePart.id == part_id,
        models.SparePart.is_deleted == False
    ).first()
    if not part:
        raise HTTPException(status_code=404, detail="Yedek parça bulunamadı.")

    rejected_price = part.proposed_buy_price
    part.proposed_buy_price = None
    part.needs_manual_review = False
    now = get_utc_now()
    part.updated_at = now

    pending_appr = (
        db.query(models.PendingPriceApproval)
        .filter(
            models.PendingPriceApproval.spare_part_id == part.id,
            models.PendingPriceApproval.status == "PENDING"
        )
        .first()
    )
    if pending_appr:
        pending_appr.status = "REJECTED"
        pending_appr.reviewed_by = current_user.id
        pending_appr.reviewed_at = now

    db.add(models.AuditLog(
        user_id=current_user.id,
        action="PROPOSED_PRICE_REJECTED",
        entity_name="spare_parts",
        entity_id=part.id,
        details=f"Önerilen fiyat ({rejected_price} TL) reddedildi ve temizlendi."
    ))
    db.commit()

    return {
        "status": "success",
        "message": "Önerilen fiyat reddedildi ve temizlendi.",
        "part_id": part.id,
        "buy_price": part.buy_price,
        "needs_manual_review": part.needs_manual_review
    }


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
    dry_run: Optional[bool] = None,
    current_user: models.User = Depends(require_admin)
):
    """
    Patron veya yöneticinin mobil uygulamadan ya da web panelden
    istediği an otonom fiyat ve fırsat taramasını anında başlatmasını sağlar.
    dry_run=true parametresi ile veritabanını değiştirmeden test taraması yapılabilir.
    """
    if agent_scheduler.is_running_task:
        return {
            "status": "already_running",
            "message": "Ajan zaten aktif bir tarama yürütüyor. Lütfen tamamlanmasını bekleyin."
        }

    bulk_scan_limiter.hit(f"user:{current_user.id}")
    # Arka plan görevi olarak non-blocking başlat
    background_tasks.add_task(agent_scheduler.execute_agent_job, dry_run=dry_run)
    mode_text = " [DRY-RUN MODU]" if dry_run else ""
    return {
        "status": "started",
        "message": f"Otonom Fiyat ve Fırsat Ajanı arka planda başlatıldı{mode_text}. Sonuçlar bildirimle iletilecektir."
    }


# =====================================================================
# 5. MANUEL CANLI FİYAT ARAŞTIRMASI ("Şimdi Fiyat Tara")
# =====================================================================

class PriceResearchRequest(BaseModel):
    spare_part_id: Optional[int] = None
    oem_code: Optional[str] = None
    brand: Optional[str] = None
    part_name: Optional[str] = None
    force_refresh: Optional[bool] = False
    mpn: Optional[str] = None
    barcode: Optional[str] = None


@pricing_router.post("/api/pricing/research")
@pricing_router.post("/api/pricing/research/")
@pricing_router.post("/pricing/research")
@pricing_router.post("/pricing/research/")
async def research_market_price(
    payload: PriceResearchRequest,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """3 katmanlı ajanla tek parça için canlı Min/Medyan/Max + kaynak raporu (katalog fiyatı değişmez)."""
    ai_limiter.hit(f"user:{current_user.id}")
    oem, brand, name = payload.oem_code, payload.brand, payload.part_name
    mpn, barcode = payload.mpn, payload.barcode
    catalog_buy = catalog_sell = None
    category = vehicle = None
    part = None
    if payload.spare_part_id:
        part = db.query(models.SparePart).filter(models.SparePart.id == payload.spare_part_id).first()
        if not part:
            raise HTTPException(status_code=404, detail="Parça bulunamadı.")
        oem = oem or part.oem_code
        brand = brand or part.brand
        name = name or part.name
        barcode = barcode or part.barcode
        category = part.category
        vehicle = part.compatible_vehicles or part.model
        catalog_buy = float(to_decimal(part.buy_price))
        catalog_sell = float(to_decimal(part.sell_price))
    if not (oem or name or mpn or barcode):
        raise HTTPException(status_code=400, detail="OEM kodu veya parça adı gerekli.")
    from config.settings import settings as _settings
    from services.market_price_agent import MATCH_TYPE_LABELS, research_prices

    result = await asyncio.to_thread(
        lambda: research_prices(
            oem, brand, name, _settings.GEMINI_API_KEY, not bool(payload.force_refresh),
            mpn=mpn, barcode=barcode, category=category, vehicle=vehicle, buy_price=catalog_buy,
        )
    )
    result["catalog_buy_price"] = catalog_buy
    result["catalog_sell_price"] = catalog_sell
    result["spare_part_id"] = part.id if part else None
    if part is not None:
        from services.supplier_price_list import latest_supplier_reference

        ref = latest_supplier_reference(db, part)
        result["supplier_reference"] = ref
        if ref and result.get("match_type") == "NOT_FOUND":
            result["match_type"] = "SUPPLIER_LIST"
            result["match_label"] = MATCH_TYPE_LABELS["SUPPLIER_LIST"]
    if result.get("median") and catalog_buy:
        result["change_percent_vs_buy"] = round((result["median"] - catalog_buy) / catalog_buy * 100, 2)
    return result


# =====================================================================
# 6. TOPTANCI EXCEL / CSV FİYAT LİSTESİ İÇE AKTARIMI (Katman 3)
# =====================================================================

@pricing_router.post("/api/pricing/import-supplier-list")
@pricing_router.post("/api/pricing/import-supplier-list/")
@pricing_router.post("/pricing/import-supplier-list")
@pricing_router.post("/pricing/import-supplier-list/")
async def import_supplier_price_list(
    file: UploadFile = File(...),
    supplier_name: Optional[str] = Form(None),
    supplier_id: Optional[int] = Form(None),
    oem_column: Optional[str] = Form(None),
    price_column: Optional[str] = Form(None),
    brand_column: Optional[str] = Form(None),
    description_column: Optional[str] = Form(None),
    discount_percent: Optional[float] = Form(None),
    preview: Optional[bool] = Form(True),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_admin),
):
    """Toptancı listesini okur, stokla normalize OEM üzerinden eşler.

    preview=true (varsayılan): yalnız rapor. preview=false: satırlar kaydedilir ve fiyatı farklı eşleşmeler
    Fiyat Onay Masası'na PENDING olarak önerilir (alış fiyatı doğrudan DEĞİŞMEZ).
    """
    from services.supplier_price_list import (
        SupplierListError, apply_supplier_list, canonical, match_to_parts, parse_supplier_rows,
    )

    content = await read_validated_upload(file, LIST_EXTENSIONS, MAX_LIST_BYTES)
    if supplier_id is not None:
        sup = db.query(models.Supplier).filter(models.Supplier.id == supplier_id).first()
        if not sup:
            raise HTTPException(status_code=404, detail="Tedarikçi bulunamadı.")
        supplier_name = supplier_name or sup.name
    try:
        parsed = parse_supplier_rows(
            file.filename or "", content, oem_column=oem_column, price_column=price_column,
            brand_column=brand_column, description_column=description_column, discount_percent=discount_percent,
        )
    except SupplierListError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    matches = match_to_parts(db, parsed["items"])
    matched_cans = {canonical(m["oem_code"]) for m in matches}
    response = {
        "status": "preview" if preview else "applied",
        "preview": bool(preview),
        "supplier_name": supplier_name,
        "headers": parsed["headers"],
        "mapping": parsed["mapping"],
        "price_type": parsed["price_type"],
        "discount_percent": parsed["discount_percent"],
        "total_rows": len(parsed["items"]),
        "skipped_rows": parsed["skipped_rows"],
        "matched_count": len(matches),
        "propose_count": sum(1 for m in matches if m["action"] == "PROPOSE"),
        "equivalent_count": sum(1 for m in matches if m["action"] == "EQUIVALENT"),
        "same_count": sum(1 for m in matches if m["action"] == "SAME"),
        "unmatched_count": sum(1 for it in parsed["items"] if it["oem_canonical"] not in matched_cans),
        "matches": matches[:500],
    }
    if not preview:
        try:
            response.update(apply_supplier_list(db, current_user.id, parsed, matches, supplier_id, supplier_name))
        except Exception:
            db.rollback()
            raise
    return response
