"""
On-Par / Toros ERP - Patron Arşivi (Silinenler & Geri Yükle) ve ERP İndirim Politikası Ayarları.

- GET  /api/archive?entity=all|parts|customers|toros_customers|vehicles|work_orders
- POST /api/archive/{entity}/{id}/restore
- GET/PUT /api/settings/discount-policy
"""

from datetime import datetime, timezone
from decimal import Decimal
import json
import re
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

import models
from api.deps import (
    get_app_setting,
    get_current_user,
    get_staff_max_discount_percent,
    is_manager_or_owner,
    require_admin,
    set_app_setting,
)
from database import get_db
from models import to_decimal
from schemas.onpar import DiscountPolicy

archive_router = APIRouter(tags=["Patron Arşivi & ERP Ayarları"])

ENTITY_TYPES = ("parts", "customers", "toros_customers", "vehicles", "work_orders")


def _iso(dt) -> Optional[str]:
    return dt.isoformat() if dt else None


def _archived_rows(db: Session, entity: str, limit: int) -> List[dict]:
    rows: List[dict] = []
    if entity in ("all", "parts"):
        for p in (
            db.query(models.SparePart)
            .filter(models.SparePart.is_deleted == True)  # noqa: E712
            .order_by(models.SparePart.deleted_at.desc())
            .limit(limit)
            .all()
        ):
            rows.append({
                "entity": "parts",
                "id": p.id,
                "title": p.name,
                "subtitle": " • ".join(x for x in [p.brand, p.oem_code, _strip_del_prefix(p.barcode)] if x),
                "deleted_at": _iso(p.deleted_at),
            })
    if entity in ("all", "customers"):
        for c in (
            db.query(models.Customer)
            .filter(models.Customer.is_deleted == True)  # noqa: E712
            .order_by(models.Customer.id.desc())
            .limit(limit)
            .all()
        ):
            rows.append({
                "entity": "customers",
                "id": c.id,
                "title": c.name,
                "subtitle": f"OnPar Cari • Bakiye {to_decimal(c.onpar_balance)} TL" + (f" • {c.phone}" if c.phone else ""),
                "deleted_at": _iso(getattr(c, "deleted_at", None)),
            })
    if entity in ("all", "toros_customers"):
        for tc in (
            db.query(models.TorosCustomer)
            .filter(models.TorosCustomer.is_deleted == True)  # noqa: E712
            .order_by(models.TorosCustomer.deleted_at.desc())
            .limit(limit)
            .all()
        ):
            rows.append({
                "entity": "toros_customers",
                "id": tc.id,
                "title": tc.full_name,
                "subtitle": "Toros Servis Müşterisi" + (f" • {tc.phone}" if tc.phone else ""),
                "deleted_at": _iso(tc.deleted_at),
            })
    if entity in ("all", "vehicles"):
        for v in (
            db.query(models.TorosVehicle)
            .execution_options(include_deleted=True)
            .filter(models.TorosVehicle.is_deleted == True)  # noqa: E712
            .order_by(models.TorosVehicle.deleted_at.desc())
            .limit(limit)
            .all()
        ):
            rows.append({
                "entity": "vehicles",
                "id": v.id,
                "title": v.plate,
                "subtitle": f"{v.brand} {v.model}".strip(),
                "deleted_at": _iso(v.deleted_at),
            })
    if entity in ("all", "work_orders"):
        for wo in (
            db.query(models.WorkOrder)
            .execution_options(include_deleted=True)
            .filter(models.WorkOrder.is_deleted == True)  # noqa: E712
            .order_by(models.WorkOrder.deleted_at.desc())
            .limit(limit)
            .all()
        ):
            rows.append({
                "entity": "work_orders",
                "id": wo.id,
                "title": f"İş Emri #{wo.order_number}",
                "subtitle": f"{wo.vehicle_plate or '-'} • {to_decimal(wo.grand_total)} TL • {wo.status}",
                "deleted_at": _iso(wo.deleted_at),
            })
    rows.sort(key=lambda r: r.get("deleted_at") or "", reverse=True)
    return rows


def _strip_del_prefix(barcode: Optional[str]) -> Optional[str]:
    if not barcode:
        return barcode
    m = re.match(r"^DEL_\d+_(.*)$", barcode)
    return m.group(1) if m else barcode


@archive_router.get("/api/archive")
@archive_router.get("/api/archive/")
@archive_router.get("/archive")
def list_archive(
    entity: str = Query("all", description="all, parts, customers, toros_customers, vehicles, work_orders"),
    limit: int = Query(200, ge=1, le=1000),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_admin),
):
    """Patron: Silinen (arşivlenen) ürün, müşteri, araç ve iş emirlerini listeler."""
    ent = (entity or "all").strip().lower()
    if ent != "all" and ent not in ENTITY_TYPES:
        raise HTTPException(status_code=400, detail="Geçersiz arşiv türü.")
    return {"items": _archived_rows(db, ent, limit)}


@archive_router.post("/api/archive/{entity}/{item_id}/restore")
@archive_router.post("/api/archive/{entity}/{item_id}/restore/")
@archive_router.post("/archive/{entity}/{item_id}/restore")
def restore_archived(
    entity: str,
    item_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_admin),
):
    """Patron: Arşivdeki kaydı tek tıkla geri yükler (Audit Log'a yazılır)."""
    ent = (entity or "").strip().lower()
    now = datetime.now(timezone.utc)
    label = ""
    extra: dict = {}

    if ent == "parts":
        p = db.query(models.SparePart).filter(models.SparePart.id == item_id).with_for_update().first()
        if not p or not p.is_deleted:
            raise HTTPException(status_code=404, detail="Arşivde ürün bulunamadı.")
        original = _strip_del_prefix(p.barcode)
        if original and original != p.barcode:
            clash = (
                db.query(models.SparePart)
                .filter(models.SparePart.barcode == original, models.SparePart.id != p.id)
                .first()
            )
            if clash:
                extra["barcode_note"] = f"'{original}' barkodu başka bir üründe kullanıldığı için barkod boş bırakıldı."
                p.barcode = None
            else:
                p.barcode = original
        p.is_deleted = False
        p.deleted_at = None
        p.updated_at = now
        label = p.name
    elif ent == "customers":
        c = db.query(models.Customer).filter(models.Customer.id == item_id).with_for_update().first()
        if not c or not c.is_deleted:
            raise HTTPException(status_code=404, detail="Arşivde müşteri bulunamadı.")
        c.is_deleted = False
        c.deleted_at = None
        label = c.name
    elif ent == "toros_customers":
        tc = db.query(models.TorosCustomer).filter(models.TorosCustomer.id == item_id).with_for_update().first()
        if not tc or not tc.is_deleted:
            raise HTTPException(status_code=404, detail="Arşivde servis müşterisi bulunamadı.")
        tc.is_deleted = False
        tc.deleted_at = None
        tc.updated_at = now
        label = tc.full_name
    elif ent == "vehicles":
        v = (
            db.query(models.TorosVehicle)
            .execution_options(include_deleted=True)
            .filter(models.TorosVehicle.id == item_id)
            .with_for_update()
            .first()
        )
        if not v or not v.is_deleted:
            raise HTTPException(status_code=404, detail="Arşivde araç bulunamadı.")
        v.is_deleted = False
        v.deleted_at = None
        v.updated_at = now
        label = v.plate
    elif ent == "work_orders":
        wo = (
            db.query(models.WorkOrder)
            .execution_options(include_deleted=True)
            .filter(models.WorkOrder.id == item_id)
            .with_for_update()
            .first()
        )
        if not wo or not wo.is_deleted:
            raise HTTPException(status_code=404, detail="Arşivde iş emri bulunamadı.")
        items = (
            db.query(models.WorkOrderItem)
            .filter(models.WorkOrderItem.work_order_id == wo.id)
            .order_by(models.WorkOrderItem.spare_part_id)
            .all()
        )
        # Silinirken stoğa iade edilen parçalar yeniden stoktan düşülür (yetersizse geri yükleme reddedilir)
        rededucted = 0
        for it in items:
            pid = it.spare_part_id or it.product_id
            if it.item_type != "PART" or it.stock_deducted or not pid:
                continue
            part = db.query(models.SparePart).filter(models.SparePart.id == pid).with_for_update().first()
            if part is None:
                continue
            qty = int(to_decimal(it.quantity))
            if part.stock_quantity < qty:
                db.rollback()
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"Geri yükleme için yetersiz stok: '{part.name}' mevcut {part.stock_quantity}, "
                        f"gereken {qty}. Önce stok girişi yapın."
                    ),
                )
            part.stock_quantity -= qty
            part.updated_at = now
            it.stock_deducted = True
            rededucted += qty
        if wo.vehicle_id:
            veh = (
                db.query(models.TorosVehicle)
                .execution_options(include_deleted=True)
                .filter(models.TorosVehicle.id == wo.vehicle_id)
                .first()
            )
            if veh is not None and veh.is_deleted:
                veh.is_deleted = False
                veh.deleted_at = None
        wo.is_deleted = False
        wo.deleted_at = None
        wo.deleted_by_user_id = None
        wo.updated_at = now
        label = f"İş Emri #{wo.order_number}"
        extra["rededucted_stock_units"] = rededucted
        extra["note"] = "Tahsilatlar silme sırasında ters kayıtla iptal edildiyse iş emri ödenmemiş olarak döner."
    else:
        raise HTTPException(status_code=400, detail="Geçersiz arşiv türü.")

    db.add(models.AuditLog(
        user_id=current_user.id,
        action="ARCHIVE_RESTORED",
        entity_name=ent,
        entity_id=item_id,
        details=json.dumps({"label": label, **extra}, ensure_ascii=False),
        created_at=now,
    ))
    db.commit()
    return {"status": "success", "message": f"{label} geri yüklendi.", "entity": ent, "id": item_id, **extra}


@archive_router.get("/api/settings/discount-policy", response_model=DiscountPolicy)
@archive_router.get("/settings/discount-policy", response_model=DiscountPolicy)
def get_discount_policy(
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Personel azami indirim limiti ve belge iskonto satırı varsayılanı (tüm kullanıcılar okur)."""
    limit = get_staff_max_discount_percent(db)
    show = (get_app_setting(db, "show_discount_on_documents", "1") or "1").strip() not in ("0", "false", "False")
    return DiscountPolicy(
        staff_max_discount_percent=float(limit) if limit is not None else None,
        show_discount_on_documents=show,
    )


@archive_router.put("/api/settings/discount-policy", response_model=DiscountPolicy)
@archive_router.put("/settings/discount-policy", response_model=DiscountPolicy)
def update_discount_policy(
    policy: DiscountPolicy,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_admin),
):
    """Patron: Personel Maksimum İndirim Limiti (%) — boş = sınırsız. Patron/Admin her zaman sınırsız."""
    set_app_setting(
        db,
        "staff_max_discount_percent",
        None if policy.staff_max_discount_percent is None else str(Decimal(str(policy.staff_max_discount_percent))),
        current_user.id,
    )
    if policy.show_discount_on_documents is not None:
        set_app_setting(db, "show_discount_on_documents", "1" if policy.show_discount_on_documents else "0", current_user.id)
    db.add(models.AuditLog(
        user_id=current_user.id,
        action="DISCOUNT_POLICY_UPDATED",
        entity_name="app_settings",
        details=f"Personel azami indirim: {policy.staff_max_discount_percent}% | Belgede iskonto: {policy.show_discount_on_documents}",
    ))
    db.commit()
    return get_discount_policy(db=db, current_user=current_user)


@archive_router.get("/api/auth/permissions")
def my_permissions(current_user: models.User = Depends(get_current_user)):
    """İstemci için merkezi yetki özeti (isManagerOrOwner)."""
    return {
        "username": current_user.username,
        "role": current_user.role,
        "is_manager_or_owner": is_manager_or_owner(current_user),
    }
