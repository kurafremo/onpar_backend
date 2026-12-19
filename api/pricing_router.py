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
    SparePartApprovalItem,
    BulkApproveRequest,
    BulkIdsRequest,
    ZeroPriceCleanupRequest,
    PriceHistoryResponse,
)
from services.agent_learning import PriceDecision, load_domain_health, record_price_decisions, record_scan_outcomes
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
    Onay kuyruğu. status_filter:
      PENDING (varsayılan) → yalnız geçerli fiyatlı (> 0 TL) öneriler ("Onaya Sunulan")
      OPEN → PENDING + NOT_FOUND + ERROR (Onay Masası filtreleri için)
      ALL → hepsi; diğer değerler birebir durum.
    """
    query = db.query(models.PendingPriceApproval)
    if status_filter:
        upper_filter = status_filter.upper()
        if upper_filter == "PENDING":
            query = query.filter(
                models.PendingPriceApproval.status == "PENDING",
                models.PendingPriceApproval.market_price > 0,
            )
        elif upper_filter == "OPEN":
            query = query.filter(models.PendingPriceApproval.status.in_(OPEN_APPROVAL_STATUSES))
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
    Onay varsayılan olarak YALNIZ perakende piyasa referansını yazar; alış ve satış fiyatı
    ancak açık işaretle (update_buy_price / update_sell_price / custom_sell_price) değişir.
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
        if approval.status in ("NOT_FOUND", "ERROR") or to_decimal(approval.market_price) <= Decimal("0.00"):
            raise HTTPException(
                status_code=400,
                detail="Fiyatı bulunamayan (NOT_FOUND / 0 TL) kayıt onaylanamaz; lütfen reddedin veya manuel fiyat girin.",
            )
        old_price = to_decimal(part.buy_price)
        market = to_decimal(approval.market_price)
        hist = dict(source="PRICE_AGENT", user_id=current_user.id, approval_id=approval.id,
                    batch_id=f"AP-{approval.id}", note=action_in.note)
        _record_price_change(db, part, "market_reference_price", market, **hist)
        part.market_reference_at = now
        final_prices = {"market_reference_price": market}
        if action_in.update_buy_price:
            _record_price_change(db, part, "buy_price", market, **hist)
            final_prices["buy_price"] = market
        part.needs_manual_review = False
        part.proposed_buy_price = None
        part.updated_at = now

        # Satış fiyatı: elle girilen > piyasa fiyatı > marj koruma (alış değişmediyse marj zaten aynıdır)
        new_sell = None
        if action_in.custom_sell_price is not None and action_in.custom_sell_price > 0:
            new_sell = to_decimal(action_in.custom_sell_price)
        elif action_in.update_sell_price:
            new_sell = market
        elif action_in.apply_to_sell_price and action_in.update_buy_price and old_price > Decimal("0.00"):
            new_sell = to_decimal(market * to_decimal(part.sell_price) / old_price)
        if new_sell is not None:
            _record_price_change(db, part, "sell_price", new_sell, **hist)
            final_prices["sell_price"] = new_sell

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
            details=f"Piyasa referansı: {market} TL, Alış: {old_price} -> {part.buy_price} TL, Satış: {part.sell_price} TL"
        ))
        record_price_decisions(db, [PriceDecision(approval, part, "APPROVE", final_prices)], current_user.id)
        db.commit()

        return {
            "status": "success",
            "message": _approval_message(final_prices),
            "new_buy_price": part.buy_price,
            "new_sell_price": part.sell_price,
            "market_reference_price": part.market_reference_price,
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
        record_price_decisions(db, [PriceDecision(approval, part, "REJECT")], current_user.id)
        db.commit()

        return {"status": "success", "message": "Fiyat değişikliği teklifi reddedildi."}

    else:
        raise HTTPException(status_code=400, detail="Geçersiz işlem. 'APPROVE' veya 'REJECT' kullanınız.")


# =====================================================================
# 1.0 TOPLU ONAY MASASI (Faz 1): bulk-approve / bulk-reject / bulk-delete,
#     0 TL temizliği, fiyat geçmişi (price_history) ve geri alma (revert)
# =====================================================================

OPEN_APPROVAL_STATUSES = ("PENDING", "NOT_FOUND", "ERROR")
PRICE_FIELDS = ("buy_price", "sell_price", "market_reference_price")


def _approval_message(final_prices: dict) -> str:
    """Onayın hangi alanları gerçekten değiştirdiğini söyler."""
    labels = (("buy_price", "alış"), ("sell_price", "satış"))
    changed = [f"{label} {final_prices[key]} TL" for key, label in labels if key in final_prices]
    tail = f"; {', '.join(changed)} olarak güncellendi." if changed else "; alış ve satış fiyatı değişmedi."
    return f"Piyasa referansı kaydedildi: {final_prices['market_reference_price']} TL{tail}"


def _parts_by_id(db: Session, approvals: List[models.PendingPriceApproval]) -> dict:
    ids = {a.spare_part_id for a in approvals}
    if not ids:
        return {}
    rows = db.query(models.SparePart).filter(models.SparePart.id.in_(ids)).with_for_update().all()
    return {p.id: p for p in rows}


def _record_price_change(
    db: Session,
    part: models.SparePart,
    field: str,
    new_value: Optional[Decimal],
    *,
    source: str,
    user_id: Optional[int],
    approval_id: Optional[int] = None,
    batch_id: Optional[str] = None,
    note: Optional[str] = None,
) -> Optional[models.PriceHistory]:
    """Parça fiyat alanını değiştirir ve price_history satırı yazar (değer aynıysa yazmaz)."""
    old_raw = getattr(part, field)
    old_value = to_decimal(old_raw) if old_raw is not None else None
    new_q = to_decimal(new_value) if new_value is not None else None
    if old_value == new_q:
        return None
    setattr(part, field, new_q)
    row = models.PriceHistory(
        spare_part_id=part.id,
        field=field,
        old_price=old_value,
        new_price=new_q,
        source=source,
        approval_id=approval_id,
        batch_id=batch_id,
        user_id=user_id,
        note=(note or None),
        created_at=get_utc_now(),
    )
    db.add(row)
    return row


def _approval_is_outlier(a: models.PendingPriceApproval) -> bool:
    """Kolon dolu değilse (eski kayıt) ±%50 sapmayı change_percentage'tan hesaplar."""
    if a.is_outlier:
        return True
    if to_decimal(a.current_price) <= Decimal("0.00"):
        return False
    return abs(to_decimal(a.change_percentage)) > Decimal("50")


def _zero_price_open_query(db: Session):
    return db.query(models.PendingPriceApproval).filter(
        models.PendingPriceApproval.status.in_(OPEN_APPROVAL_STATUSES),
        models.PendingPriceApproval.market_price <= 0,
    )


@pricing_router.post("/api/pricing/pending-approvals/bulk-approve")
@pricing_router.post("/pricing/pending-approvals/bulk-approve")
def bulk_approve_pending(
    body: BulkApproveRequest,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_admin),
):
    """
    Seçilen önerileri TEK transaction içinde onaylar (hepsi ya da hiçbiri).
    Reddedilenler: PENDING olmayan, fiyatı <= 0 olan, parçası silinmiş, açık onay verilmeden is_outlier=true.
    Varsayılan: yalnız perakende piyasa referansı (market_reference_price) yazılır.
    """
    ids = list(dict.fromkeys(body.ids))
    approvals = (
        db.query(models.PendingPriceApproval)
        .filter(models.PendingPriceApproval.id.in_(ids))
        .with_for_update()
        .all()
    )
    by_id = {a.id: a for a in approvals}
    problems: List[dict] = []
    for i in ids:
        a = by_id.get(i)
        if a is None:
            problems.append({"id": i, "reason": "Kayıt bulunamadı"})
        elif a.status != "PENDING":
            problems.append({"id": i, "reason": f"Durum onaylanamaz ({a.status})"})
        elif to_decimal(a.market_price) <= Decimal("0.00"):
            problems.append({"id": i, "reason": "Fiyat 0 TL veya tanımsız"})
        elif _approval_is_outlier(a) and not body.confirm_outliers:
            problems.append({"id": i, "reason": "Yüksek sapma (±%50): açık onay gerekli"})
    parts = {}
    if not problems:
        part_ids = {by_id[i].spare_part_id for i in ids}
        rows = (
            db.query(models.SparePart)
            .filter(models.SparePart.id.in_(part_ids), models.SparePart.is_deleted == False)
            .with_for_update()
            .all()
        )
        parts = {p.id: p for p in rows}
        for i in ids:
            if by_id[i].spare_part_id not in parts:
                problems.append({"id": i, "reason": "İlgili yedek parça bulunamadı/silinmiş"})
    if problems:
        db.rollback()
        raise HTTPException(
            status_code=422,
            detail={"message": "Toplu onay yapılmadı; sorunlu kayıtlar var.", "problems": problems},
        )

    now = get_utc_now()
    batch_id = f"BA-{now.strftime('%Y%m%d%H%M%S')}-{current_user.id}"
    history_count = 0
    decisions: List[PriceDecision] = []
    for i in ids:
        a = by_id[i]
        part = parts[a.spare_part_id]
        price = to_decimal(a.market_price)
        changes = [("market_reference_price", price)]
        if body.update_buy_price:
            changes.append(("buy_price", price))
        if body.update_sell_price:
            changes.append(("sell_price", price))
        for field, value in changes:
            if _record_price_change(
                db, part, field, value, source="PRICE_AGENT", user_id=current_user.id,
                approval_id=a.id, batch_id=batch_id, note=body.note,
            ):
                history_count += 1
        decisions.append(PriceDecision(a, part, "APPROVE", dict(changes)))
        part.market_reference_at = now
        part.needs_manual_review = False
        part.proposed_buy_price = None
        part.updated_at = now
        a.status = "APPROVED"
        a.reviewed_by = current_user.id
        a.reviewed_at = now
        a.note = f"{a.note or ''} | Toplu onay ({current_user.username}) {body.note or ''}".strip()
    record_price_decisions(db, decisions, current_user.id)
    db.add(models.AuditLog(
        user_id=current_user.id,
        action="BULK_PRICE_APPROVED",
        entity_name="pending_price_approvals",
        entity_id=None,
        details=f"batch={batch_id} ids={ids} buy={body.update_buy_price} sell={body.update_sell_price}",
    ))
    db.commit()
    return {
        "status": "success",
        "approved": len(ids),
        "history_rows": history_count,
        "batch_id": batch_id,
        "message": f"{len(ids)} fiyat önerisi onaylandı.",
    }


@pricing_router.post("/api/pricing/pending-approvals/bulk-reject")
@pricing_router.post("/pricing/pending-approvals/bulk-reject")
def bulk_reject_pending(
    body: BulkIdsRequest,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_admin),
):
    """Açık (PENDING / NOT_FOUND / ERROR) kayıtları tek transaction ile REJECTED yapar."""
    ids = list(dict.fromkeys(body.ids))
    approvals = (
        db.query(models.PendingPriceApproval)
        .filter(
            models.PendingPriceApproval.id.in_(ids),
            models.PendingPriceApproval.status.in_(OPEN_APPROVAL_STATUSES),
        )
        .with_for_update()
        .all()
    )
    now = get_utc_now()
    parts = _parts_by_id(db, approvals)
    for part in parts.values():
        part.needs_manual_review = False
        part.proposed_buy_price = None
        part.updated_at = now
    for a in approvals:
        a.status = "REJECTED"
        a.reviewed_by = current_user.id
        a.reviewed_at = now
        a.note = f"{a.note or ''} | Toplu ret ({current_user.username}) {body.note or ''}".strip()
    record_price_decisions(
        db, [PriceDecision(a, parts.get(a.spare_part_id), "REJECT") for a in approvals], current_user.id
    )
    db.add(models.AuditLog(
        user_id=current_user.id,
        action="BULK_PRICE_REJECTED",
        entity_name="pending_price_approvals",
        entity_id=None,
        details=f"ids={[a.id for a in approvals]}",
    ))
    db.commit()
    skipped = len(ids) - len(approvals)
    return {"status": "success", "rejected": len(approvals), "skipped": skipped,
            "message": f"{len(approvals)} kayıt reddedildi" + (f", {skipped} kayıt atlandı." if skipped else ".")}


@pricing_router.post("/api/pricing/pending-approvals/bulk-delete")
@pricing_router.post("/pricing/pending-approvals/bulk-delete")
def bulk_delete_pending(
    body: BulkIdsRequest,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_admin),
):
    """Açık öneri kayıtlarını kuyruktan siler (APPROVED/REJECTED geçmişi korunur; parça verisine dokunmaz)."""
    ids = list(dict.fromkeys(body.ids))
    approvals = (
        db.query(models.PendingPriceApproval)
        .filter(
            models.PendingPriceApproval.id.in_(ids),
            models.PendingPriceApproval.status.in_(OPEN_APPROVAL_STATUSES),
        )
        .with_for_update()
        .all()
    )
    deleted_ids = [a.id for a in approvals]
    now = get_utc_now()
    parts = _parts_by_id(db, approvals)
    for part in parts.values():
        part.needs_manual_review = False
        part.proposed_buy_price = None
        part.updated_at = now
    record_price_decisions(
        db, [PriceDecision(a, parts.get(a.spare_part_id), "DELETE") for a in approvals], current_user.id
    )
    for a in approvals:
        db.delete(a)
    db.add(models.AuditLog(
        user_id=current_user.id,
        action="BULK_PRICE_QUEUE_DELETED",
        entity_name="pending_price_approvals",
        entity_id=None,
        details=f"ids={deleted_ids} not={body.note or ''}",
    ))
    db.commit()
    skipped = len(ids) - len(deleted_ids)
    return {"status": "success", "deleted": len(deleted_ids), "skipped": skipped,
            "message": f"{len(deleted_ids)} kayıt kuyruktan silindi" + (f", {skipped} kayıt atlandı." if skipped else ".")}


@pricing_router.get("/api/pricing/pending-approvals/zero-price-cleanup")
@pricing_router.get("/pricing/pending-approvals/zero-price-cleanup")
def preview_zero_price_cleanup(
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_admin),
):
    """0 TL / fiyatsız açık kayıtların ÖNİZLEMESİ (hiçbir şey değiştirmez)."""
    rows = _zero_price_open_query(db).order_by(models.PendingPriceApproval.id.asc()).all()
    return {
        "count": len(rows),
        "items": [
            {"id": r.id, "spare_part_id": r.spare_part_id, "part_name": r.part_name,
             "oem_code": r.oem_code, "status": r.status, "market_price": float(to_decimal(r.market_price))}
            for r in rows
        ],
    }


@pricing_router.post("/api/pricing/pending-approvals/zero-price-cleanup")
@pricing_router.post("/pricing/pending-approvals/zero-price-cleanup")
def run_zero_price_cleanup(
    body: ZeroPriceCleanupRequest,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_admin),
):
    """0 TL açık kayıtları temizler. confirm=false → yalnız önizleme. mode: reject | delete."""
    mode = (body.mode or "reject").lower()
    if mode not in ("reject", "delete"):
        raise HTTPException(status_code=400, detail="mode 'reject' veya 'delete' olmalı.")
    rows = _zero_price_open_query(db).with_for_update().all()
    ids = [r.id for r in rows]
    if not body.confirm:
        db.rollback()
        return {"status": "preview", "count": len(ids), "ids": ids, "mode": mode}
    if not ids:
        return {"status": "success", "count": 0, "ids": [], "mode": mode}
    req = BulkIdsRequest(ids=ids, note="0 TL temizliği")
    db.rollback()
    if mode == "delete":
        res = bulk_delete_pending(req, db=db, current_user=current_user)
    else:
        res = bulk_reject_pending(req, db=db, current_user=current_user)
    return {"status": "success", "count": len(ids), "ids": ids, "mode": mode, "result": res}


@pricing_router.get("/api/pricing/price-history", response_model=List[PriceHistoryResponse])
@pricing_router.get("/pricing/price-history", response_model=List[PriceHistoryResponse])
def list_price_history(
    spare_part_id: Optional[int] = None,
    batch_id: Optional[str] = None,
    limit: int = 200,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_admin),
):
    q = db.query(models.PriceHistory)
    if spare_part_id is not None:
        q = q.filter(models.PriceHistory.spare_part_id == spare_part_id)
    if batch_id:
        q = q.filter(models.PriceHistory.batch_id == batch_id)
    return q.order_by(models.PriceHistory.id.desc()).limit(max(1, min(limit, 1000))).all()


def _revert_rows(db: Session, rows: List[models.PriceHistory], user: models.User, force: bool) -> dict:
    if not rows:
        raise HTTPException(status_code=404, detail="Geri alınacak fiyat geçmişi kaydı bulunamadı.")
    already = [r.id for r in rows if r.reverted_at is not None or r.source == "REVERT"]
    if already:
        raise HTTPException(status_code=400, detail=f"Bu kayıtlar zaten geri alınmış / geri alma kaydı: {already}")
    part_ids = {r.spare_part_id for r in rows}
    parts = {
        p.id: p
        for p in db.query(models.SparePart).filter(models.SparePart.id.in_(part_ids)).with_for_update().all()
    }
    conflicts = []
    for r in rows:
        part = parts.get(r.spare_part_id)
        if part is None or r.field not in PRICE_FIELDS:
            conflicts.append({"id": r.id, "reason": "Parça/alan bulunamadı"})
            continue
        cur = getattr(part, r.field)
        cur_d = to_decimal(cur) if cur is not None else None
        new_d = to_decimal(r.new_price) if r.new_price is not None else None
        if cur_d != new_d and not force:
            conflicts.append({"id": r.id, "reason": f"Fiyat sonradan değişmiş (şu an {cur_d}, kayıt {new_d})"})
    if conflicts:
        db.rollback()
        raise HTTPException(status_code=409, detail={"message": "Geri alma yapılmadı.", "conflicts": conflicts})
    now = get_utc_now()
    # Aynı parça/alan için en yeni kayıttan eskiye doğru geri al
    for r in sorted(rows, key=lambda x: x.id, reverse=True):
        part = parts[r.spare_part_id]
        _record_price_change(
            db, part, r.field, to_decimal(r.old_price) if r.old_price is not None else None,
            source="REVERT", user_id=user.id, approval_id=r.approval_id, batch_id=r.batch_id,
            note=f"#{r.id} geri alındı",
        )
        if r.field == "market_reference_price" and r.old_price is None:
            part.market_reference_at = None
        part.updated_at = now
        r.reverted_at = now
        r.reverted_by = user.id
    db.add(models.AuditLog(
        user_id=user.id,
        action="PRICE_HISTORY_REVERTED",
        entity_name="price_history",
        entity_id=rows[0].id if len(rows) == 1 else None,
        details=f"ids={[r.id for r in rows]} force={force}",
    ))
    db.commit()
    return {"status": "success", "reverted": len(rows), "message": f"{len(rows)} fiyat değişikliği geri alındı."}


@pricing_router.post("/api/pricing/price-history/{history_id}/revert")
@pricing_router.post("/pricing/price-history/{history_id}/revert")
def revert_price_history(
    history_id: int,
    force: bool = False,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_admin),
):
    rows = db.query(models.PriceHistory).filter(models.PriceHistory.id == history_id).with_for_update().all()
    return _revert_rows(db, rows, current_user, force)


@pricing_router.post("/api/pricing/price-history/batch/{batch_id}/revert")
@pricing_router.post("/pricing/price-history/batch/{batch_id}/revert")
def revert_price_history_batch(
    batch_id: str,
    force: bool = False,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_admin),
):
    rows = (
        db.query(models.PriceHistory)
        .filter(
            models.PriceHistory.batch_id == batch_id,
            models.PriceHistory.source != "REVERT",
            models.PriceHistory.reverted_at.is_(None),
        )
        .with_for_update()
        .all()
    )
    return _revert_rows(db, rows, current_user, force)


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
    update_buy_price: bool = False,
    apply_to_sell_price: bool = False,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_admin)
):
    """
    Önerilen fiyatı kabul eder. Varsayılan: yalnız market_reference_price yazılır.
    - update_buy_price=true: buy_price = önerilen fiyat
    - apply_to_sell_price=true (update_buy_price ile): satış, kar marjı korunarak güncellenir
    - needs_manual_review = False, proposed_buy_price temizlenir
    """
    part = db.query(models.SparePart).filter(
        models.SparePart.id == part_id,
        models.SparePart.is_deleted == False
    ).with_for_update().first()
    if not part:
        raise HTTPException(status_code=404, detail="Yedek parça bulunamadı.")

    if part.proposed_buy_price is None or part.proposed_buy_price <= 0:
        raise HTTPException(status_code=400, detail="Onaylanacak geçerli bir önerilen fiyat (proposed_buy_price) bulunamadı.")

    old_price = to_decimal(part.buy_price)
    new_price = to_decimal(part.proposed_buy_price)
    cur_sell = to_decimal(part.sell_price)
    now = get_utc_now()
    part.needs_manual_review = False
    part.proposed_buy_price = None
    part.market_reference_at = now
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

    final_prices = {"market_reference_price": new_price}
    if update_buy_price:
        final_prices["buy_price"] = new_price
        if apply_to_sell_price and cur_sell <= Decimal("0.00"):
            final_prices["sell_price"] = to_decimal(new_price * Decimal("1.30"))
        elif apply_to_sell_price and old_price > Decimal("0.00"):
            final_prices["sell_price"] = to_decimal(new_price * cur_sell / old_price)
    for field, value in final_prices.items():
        _record_price_change(
            db, part, field, value, source="PRICE_AGENT", user_id=current_user.id,
            approval_id=pending_appr.id if pending_appr else None, batch_id=f"PP-{part.id}-{now:%Y%m%d%H%M%S}",
        )
    # Kuyruk kaydı 0 TL ise (eski veri) onay hafızası ondan değil, onaylanan öneriden yazılır.
    logged = pending_appr if pending_appr and to_decimal(pending_appr.market_price) > 0 else None
    record_price_decisions(
        db, [PriceDecision(logged, part, "APPROVE", final_prices, proposed_price=new_price)], current_user.id
    )

    db.add(models.AuditLog(
        user_id=current_user.id,
        action="PROPOSED_PRICE_APPROVED",
        entity_name="spare_parts",
        entity_id=part.id,
        details=f"Önerilen fiyat onaylandı: referans {new_price} TL, alış {old_price} -> {part.buy_price} TL, satış {part.sell_price} TL"
    ))
    db.commit()

    return {
        "status": "success",
        "message": _approval_message(final_prices),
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
    ).with_for_update().first()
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
    if pending_appr or rejected_price is not None:
        record_price_decisions(
            db, [PriceDecision(pending_appr, part, "REJECT", proposed_price=rejected_price)], current_user.id
        )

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
        .filter(models.PendingPriceApproval.status == "PENDING", models.PendingPriceApproval.market_price > 0)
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

    domain_health = load_domain_health(db)
    result = await asyncio.to_thread(
        lambda: research_prices(
            oem, brand, name, _settings.GEMINI_API_KEY, not bool(payload.force_refresh),
            mpn=mpn, barcode=barcode, category=category, vehicle=vehicle, buy_price=catalog_buy,
            domain_health=domain_health,
        )
    )
    outcomes = result.pop("domain_outcomes", None)
    if outcomes:
        record_scan_outcomes(db, outcomes)
        db.commit()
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
