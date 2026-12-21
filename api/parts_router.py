"""
On-Par Enterprise ERP - Spare Parts, Brands, Categories & Catalog Maintenance Router
"""

from datetime import datetime, timezone
import logging
import re
import time
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy import desc, func, or_
from sqlalchemy.orm import Session

import models
from api.deps import (
    get_client_ip,
    get_current_user,
    log_audit_trail,
    require_admin,
    sanitize_search_query,
)
from database import get_db
from schemas.onpar import BrandRenameRequest, SparePartCreate, SparePartResponse
from services.agent_learning import record_barcode_decision

logger = logging.getLogger("on_par_api.parts_router")

parts_router = APIRouter(tags=["OnPar Yedek Parça & Stok Kataloğu"])


def _canonical_code_expr(column):
    """SQLite & PostgreSQL uyumlu: boşluk, tire, eğik çizgi ve alt çizgiyi temizleyip küçük harfe çevirir."""
    return func.lower(
        func.replace(
            func.replace(
                func.replace(
                    func.replace(func.coalesce(column, ""), "-", ""),
                    " ",
                    "",
                ),
                "/",
                "",
            ),
            "_",
            "",
        )
    )


def _canonical_code_value(raw: str) -> str:
    return re.sub(r"[\s\-/_]+", "", (raw or "").strip()).lower()


@parts_router.get("/spare-parts", response_model=List[SparePartResponse])
@parts_router.get("/spare-parts/", response_model=List[SparePartResponse])
@parts_router.get("/api/spare-parts", response_model=List[SparePartResponse])
@parts_router.get("/api/spare-parts/", response_model=List[SparePartResponse])
def list_spare_parts(
    skip: int = 0,
    limit: int = Query(100, ge=1, le=2000),
    search: Optional[str] = None,
    q: Optional[str] = None,
    brand: Optional[str] = None,
    category: Optional[str] = None,
    critical_only: bool = False,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    query = db.query(models.SparePart).filter(models.SparePart.is_deleted == False)

    effective_search = search if search is not None else q
    search_clean = sanitize_search_query(effective_search)
    if search_clean:
        pattern = f"%{search_clean}%"
        canonical_q = _canonical_code_value(search_clean)
        conditions = [
            models.SparePart.name.ilike(pattern),
            models.SparePart.brand.ilike(pattern),
            models.SparePart.barcode.ilike(pattern),
            models.SparePart.oem_code.ilike(pattern),
            models.SparePart.location.ilike(pattern),
            models.SparePart.compatible_vehicles.ilike(pattern),
            models.SparePart.model.ilike(pattern),
        ]
        if len(canonical_q) >= 3:
            conditions.append(_canonical_code_expr(models.SparePart.barcode) == canonical_q)
            conditions.append(_canonical_code_expr(models.SparePart.oem_code) == canonical_q)
        query = query.filter(or_(*conditions))

    if brand and brand.strip() and brand.strip() != "Tümü":
        if brand.strip() == "Diğer / Markasız":
            query = query.filter(
                or_(
                    models.SparePart.brand == None,
                    models.SparePart.brand == "",
                    models.SparePart.brand.ilike("%Diğer%"),
                    models.SparePart.brand.ilike("%Markasız%"),
                )
            )
        else:
            query = query.filter(models.SparePart.brand.ilike(f"%{brand.strip()}%"))

    if category and category.strip() and category.strip() != "Tümü":
        query = query.filter(models.SparePart.category.ilike(f"%{category.strip()}%"))

    if critical_only:
        query = query.filter(
            models.SparePart.stock_quantity <= models.SparePart.min_stock_alert
        )
        return (
            query.order_by(models.SparePart.stock_quantity.asc(), desc(models.SparePart.id))
            .offset(skip)
            .limit(limit)
            .all()
        )

    return query.order_by(desc(models.SparePart.id)).offset(skip).limit(limit).all()


# DİKKAT: /brands, /categories ve /brand rotaları /{barcode} ve /{part_id} yollarından ÖNCE tanımlanmalıdır!
@parts_router.get("/spare-parts/brands", response_model=List[str])
@parts_router.get("/spare-parts/brands/", response_model=List[str])
@parts_router.get("/api/spare-parts/brands", response_model=List[str])
@parts_router.get("/api/spare-parts/brands/", response_model=List[str])
def get_spare_part_brands(
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Frontend filtre çipleri için veritabanındaki benzersiz parça markalarını alfabetik döndürür."""
    results = (
        db.query(models.SparePart.brand)
        .filter(
            models.SparePart.is_deleted == False,
            models.SparePart.brand.isnot(None),
            models.SparePart.brand != "",
        )
        .distinct()
        .order_by(models.SparePart.brand)
        .all()
    )
    brands = [r[0].strip() for r in results if r[0] and r[0].strip()]
    return sorted(list(set(brands)), key=lambda s: s.casefold())


@parts_router.get("/spare-parts/categories", response_model=List[str])
@parts_router.get("/spare-parts/categories/", response_model=List[str])
@parts_router.get("/api/spare-parts/categories", response_model=List[str])
@parts_router.get("/api/spare-parts/categories/", response_model=List[str])
def get_spare_part_categories(
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Frontend filtre çipleri için veritabanındaki benzersiz parça kategorilerini alfabetik döndürür."""
    results = (
        db.query(models.SparePart.category)
        .filter(
            models.SparePart.is_deleted == False,
            models.SparePart.category.isnot(None),
            models.SparePart.category != "",
        )
        .distinct()
        .order_by(models.SparePart.category)
        .all()
    )
    categories = [r[0].strip() for r in results if r[0] and r[0].strip()]
    return sorted(list(set(categories)), key=lambda s: s.casefold())


@parts_router.put("/spare-parts/brand")
@parts_router.put("/api/spare-parts/brand")
def rename_spare_part_brand(
    payload: BrandRenameRequest,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_admin),
    req: Request = None,
):
    """Belirli bir markaya ait tüm aktif parçaların marka adını atomik olarak günceller (Yalnızca Patron)."""
    old_b = payload.old_brand.strip()
    new_b = payload.new_brand.strip()
    if not old_b or not new_b:
        raise HTTPException(
            status_code=400, detail="Eski ve yeni marka adı boş olamaz."
        )

    parts = (
        db.query(models.SparePart)
        .filter(models.SparePart.is_deleted == False, models.SparePart.brand == old_b)
        .all()
    )
    now = datetime.now(timezone.utc)
    for p in parts:
        p.brand = new_b
        p.updated_at = now
    db.commit()
    log_audit_trail(
        db,
        "UPDATE",
        "spare_parts",
        current_user.id,
        None,
        f"Marka adı değiştirildi: '{old_b}' -> '{new_b}' ({len(parts)} ürün)",
        get_client_ip(req),
    )
    return {"status": "success", "updated_count": len(parts)}


@parts_router.delete("/spare-parts/brand/{brand_name}")
@parts_router.delete("/api/spare-parts/brand/{brand_name}")
def delete_spare_part_brand(
    brand_name: str,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_admin),
    req: Request = None,
):
    """Belirli bir markaya ait tüm aktif parçaları soft-delete ile arşivler (Yalnızca Patron)."""
    clean_brand = brand_name.strip()
    parts = (
        db.query(models.SparePart)
        .filter(
            models.SparePart.is_deleted == False,
            models.SparePart.brand == clean_brand,
        )
        .all()
    )
    now = datetime.now(timezone.utc)
    ts = int(time.time())
    for p in parts:
        if p.barcode:
            p.barcode = f"DEL_{ts}_{p.barcode}"[:50]
        p.is_deleted = True
        p.deleted_at = now
    db.commit()
    log_audit_trail(
        db,
        "DELETE",
        "spare_parts",
        current_user.id,
        None,
        f"Marka arşivlendi (soft-delete): '{clean_brand}' ({len(parts)} ürün)",
        get_client_ip(req),
    )
    return {"status": "success", "deleted_count": len(parts)}


@parts_router.get("/spare-parts/{barcode}", response_model=SparePartResponse)
@parts_router.get("/spare-parts/{barcode}/", response_model=SparePartResponse)
@parts_router.get("/api/spare-parts/{barcode}", response_model=SparePartResponse)
@parts_router.get("/api/spare-parts/{barcode}/", response_model=SparePartResponse)
def get_spare_part_by_barcode(
    barcode: str,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    clean_code = barcode.strip()
    lower_code = clean_code.lower()
    canonical_code = _canonical_code_value(clean_code)

    # 1. Büyük/küçük harf duyarsız tam Barkod eşleşmesi
    part = (
        db.query(models.SparePart)
        .filter(
            func.lower(models.SparePart.barcode) == lower_code,
            models.SparePart.is_deleted == False,
        )
        .first()
    )
    # 2. Büyük/küçük harf duyarsız tam OEM Kodu eşleşmesi
    if not part:
        part = (
            db.query(models.SparePart)
            .filter(
                func.lower(models.SparePart.oem_code) == lower_code,
                models.SparePart.is_deleted == False,
            )
            .first()
        )
    # 3. Ayraç (-, /, _, boşluk) duyarsız kanonik Barkod / OEM eşleşmesi
    if not part and len(canonical_code) >= 3:
        part = (
            db.query(models.SparePart)
            .filter(
                models.SparePart.is_deleted == False,
                or_(
                    _canonical_code_expr(models.SparePart.barcode) == canonical_code,
                    _canonical_code_expr(models.SparePart.oem_code) == canonical_code,
                ),
            )
            .first()
        )
    if not part:
        raise HTTPException(status_code=404, detail="Yedek parca bulunamadi.")
    return part


@parts_router.post(
    "/spare-parts",
    response_model=SparePartResponse,
    status_code=status.HTTP_201_CREATED,
)
@parts_router.post(
    "/spare-parts/",
    response_model=SparePartResponse,
    status_code=status.HTTP_201_CREATED,
)
@parts_router.post(
    "/api/spare-parts",
    response_model=SparePartResponse,
    status_code=status.HTTP_201_CREATED,
)
@parts_router.post(
    "/api/spare-parts/",
    response_model=SparePartResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_spare_part(
    part_in: SparePartCreate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
    req: Request = None,
):
    if part_in.barcode and part_in.barcode.strip():
        clean_bc = part_in.barcode.strip()
        existing = (
            db.query(models.SparePart)
            .filter(
                func.lower(models.SparePart.barcode) == clean_bc.lower(),
                models.SparePart.is_deleted == False,
            )
            .first()
        )
        if existing:
            raise HTTPException(
                status_code=400, detail="Bu barkoda sahip bir parca zaten mevcut."
            )

    part_data = part_in.model_dump(exclude={"barcode_selection"})
    for text_field in ("barcode", "oem_code", "name", "brand", "category", "location"):
        val = part_data.get(text_field)
        if isinstance(val, str):
            trimmed = val.strip()
            part_data[text_field] = trimmed if trimmed else None
    supplier_name_val = part_data.pop("supplier_name", None)
    if not part_data.get("supplier_id") and supplier_name_val:
        sup = (
            db.query(models.Supplier)
            .filter(
                models.Supplier.name.ilike(supplier_name_val.strip()),
                models.Supplier.is_deleted == False,
            )
            .first()
        )
        if sup:
            part_data["supplier_id"] = sup.id

    if isinstance(part_data.get("compatible_vehicles"), list):
        part_data["compatible_vehicles"] = ", ".join(part_data["compatible_vehicles"])
    if part_data.get("compatible_vehicles") and not part_data.get("model"):
        part_data["model"] = part_data["compatible_vehicles"]
    elif part_data.get("model") and not part_data.get("compatible_vehicles"):
        part_data["compatible_vehicles"] = part_data["model"]
    if part_data.get("model"):  # sütun 100 karakter; tam liste compatible_vehicles'ta (Text)
        part_data["model"] = part_data["model"][:100]

    new_part = models.SparePart(**part_data)
    db.add(new_part)
    selection = part_in.barcode_selection
    if selection is not None:
        db.flush()
        try:
            # Ürünle aynı transaction; öğrenme kaydı başarısız olursa yalnız o geri alınır, ürün kaydedilir.
            with db.begin_nested():
                record_barcode_decision(
                    db, new_part, selection.selected_rank, selection.candidate, selection.resolved_code,
                    current_user.id, selection.was_corrected,
                )
        except Exception as exc:
            logger.error("[BARCODE_OEM] Geri bildirim yazılamadı: %s", type(exc).__name__)
    db.commit()
    db.refresh(new_part)

    log_audit_trail(
        db,
        "CREATE",
        "spare_parts",
        current_user.id,
        new_part.id,
        f"Parca eklendi: {new_part.name}",
        get_client_ip(req),
    )
    return new_part


@parts_router.put("/spare-parts/{part_id}", response_model=SparePartResponse)
@parts_router.put("/spare-parts/{part_id}/", response_model=SparePartResponse)
@parts_router.put("/api/spare-parts/{part_id}", response_model=SparePartResponse)
@parts_router.put("/api/spare-parts/{part_id}/", response_model=SparePartResponse)
def update_spare_part(
    part_id: int,
    part_in: SparePartCreate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
    req: Request = None,
):
    db_part = (
        db.query(models.SparePart)
        .filter(
            models.SparePart.id == part_id,
            models.SparePart.is_deleted == False,
        )
        .with_for_update()
        .first()
    )

    if not db_part:
        raise HTTPException(
            status_code=404, detail="Guncellenecek parca bulunamadi."
        )

    dumped = part_in.model_dump(exclude_unset=True, exclude={"barcode_selection"})
    supplier_name_val = dumped.pop("supplier_name", None)
    if "supplier_id" not in dumped and supplier_name_val:
        sup = (
            db.query(models.Supplier)
            .filter(
                models.Supplier.name.ilike(supplier_name_val.strip()),
                models.Supplier.is_deleted == False,
            )
            .first()
        )
        if sup:
            dumped["supplier_id"] = sup.id

    if isinstance(dumped.get("compatible_vehicles"), list):
        dumped["compatible_vehicles"] = ", ".join(dumped["compatible_vehicles"])
    if "compatible_vehicles" in dumped and not dumped.get("model"):
        dumped["model"] = dumped["compatible_vehicles"]
    elif "model" in dumped and not dumped.get("compatible_vehicles"):
        dumped["compatible_vehicles"] = dumped["model"]
    if dumped.get("model"):
        dumped["model"] = dumped["model"][:100]

    for field, value in dumped.items():
        setattr(db_part, field, value)

    db_part.updated_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(db_part)

    log_audit_trail(
        db,
        "UPDATE",
        "spare_parts",
        current_user.id,
        db_part.id,
        f"Parca guncellendi (Atomic): {db_part.name}",
        get_client_ip(req),
    )
    return db_part


@parts_router.delete("/spare-parts/{part_id}")
@parts_router.delete("/spare-parts/{part_id}/")
@parts_router.delete("/api/spare-parts/{part_id}")
@parts_router.delete("/api/spare-parts/{part_id}/")
def delete_spare_part(
    part_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_admin),
    req: Request = None,
):
    """Soft Delete Güvencesi: Parça veritabanından kalıcı olarak silinmez, pasifleştirilir (Yalnızca Patron)."""
    db_part = (
        db.query(models.SparePart)
        .filter(
            models.SparePart.id == part_id,
            models.SparePart.is_deleted == False,
        )
        .first()
    )
    if not db_part:
        raise HTTPException(status_code=404, detail="Silinecek parca bulunamadi.")

    if db_part.barcode:
        db_part.barcode = f"DEL_{int(time.time())}_{db_part.barcode}"[:50]

    db_part.is_deleted = True
    db_part.deleted_at = datetime.now(timezone.utc)
    db.commit()

    log_audit_trail(
        db,
        "DELETE",
        "spare_parts",
        current_user.id,
        db_part.id,
        f"Parca soft-delete yapildi: {db_part.name}",
        get_client_ip(req),
    )
    return {
        "status": "success",
        "message": f"{db_part.name} basariyla silindi (arsivlendi).",
    }


@parts_router.get("/brands/summary")
@parts_router.get("/brands/summary/")
@parts_router.get("/api/brands/summary")
@parts_router.get("/api/brands/summary/")
def get_brands_summary(
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    results = (
        db.query(
            models.SparePart.brand,
            func.count(models.SparePart.id).label("total_items"),
            func.sum(models.SparePart.stock_quantity).label("total_stock"),
        )
        .filter(models.SparePart.is_deleted == False)
        .group_by(models.SparePart.brand)
        .all()
    )

    return [
        {
            "brand": r[0] if r[0] else "Belirtilmemiş",
            "total_items": r[1],
            "total_stock": r[2] or 0,
        }
        for r in results
    ]


@parts_router.post("/cleanup-duplicates")
@parts_router.post("/cleanup-duplicates/")
@parts_router.post("/api/cleanup-duplicates")
@parts_router.post("/api/cleanup-duplicates/")
def cleanup_duplicates(
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_admin),
    req: Request = None,
):
    """Mükerrer barkod/OEM kayıtlarını birleştirir ve fazlalıkları soft-delete yapar."""
    all_parts = (
        db.query(models.SparePart)
        .filter(models.SparePart.is_deleted == False)
        .order_by(models.SparePart.id)
        .all()
    )
    seen_identifiers = {}
    merged_count = 0
    deleted_ids = []

    for part in all_parts:
        identifier = part.barcode.strip() if part.barcode else None
        if not identifier and part.oem_code:
            identifier = part.oem_code.strip()

        if not identifier:
            continue

        if identifier in seen_identifiers:
            primary_part = seen_identifiers[identifier]
            primary_part.stock_quantity += part.stock_quantity
            if part.barcode:
                part.barcode = f"DEL_{int(time.time())}_{part.barcode}"[:50]
            part.is_deleted = True
            part.deleted_at = datetime.now(timezone.utc)
            deleted_ids.append(part.id)
            merged_count += 1
        else:
            seen_identifiers[identifier] = part

    db.commit()
    log_audit_trail(
        db,
        "DUPLICATE_CLEANUP",
        "spare_parts",
        current_user.id,
        None,
        f"{merged_count} mukerrer urun birlestirildi ve temizlendi.",
        get_client_ip(req),
    )

    return {
        "status": "success",
        "message": f"{merged_count} mükerrer ürün kaydı başarıyla temizlendi ve stokları birleştirildi.",
        "cleaned_records_count": merged_count,
        "cleaned_ids": deleted_ids[:50],
    }


@parts_router.post("/fix-unassigned-brands")
@parts_router.post("/fix-unassigned-brands/")
@parts_router.post("/api/fix-unassigned-brands")
@parts_router.post("/api/fix-unassigned-brands/")
def fix_unassigned_brands(
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_admin),
    req: Request = None,
):
    """Markası boş veya 'Belirtilmemiş' olan ürünlerin adını tarayarak otomotiv markalarını atar."""
    automotive_brands = [
        "Renault", "Fiat", "Ford", "Volkswagen", "BMW", "Mercedes", "Toyota", "Hyundai",
        "Peugeot", "Citroen", "Opel", "Audi", "Honda", "Nissan", "Skoda", "Seat", "Dacia",
        "Bosch", "Valeo", "Sachs", "Febi", "Delphi", "Mann", "Mahle", "Filtron", "Brembo",
        "LUK", "Monroe", "Gates", "Dayco", "NGK", "Denso", "Castrol", "Motul", "Liqui Moly",
    ]

    parts_to_fix = (
        db.query(models.SparePart)
        .filter(
            models.SparePart.is_deleted == False,
            or_(
                models.SparePart.brand == None,
                models.SparePart.brand == "",
                models.SparePart.brand == "Belirtilmemiş",
            ),
        )
        .all()
    )

    fixed_count = 0
    for part in parts_to_fix:
        part_name_upper = part.name.upper()
        for b in automotive_brands:
            if re.search(rf"\b{re.escape(b.upper())}\b", part_name_upper):
                part.brand = b
                part.updated_at = datetime.now(timezone.utc)
                fixed_count += 1
                break

    db.commit()
    log_audit_trail(
        db,
        "UPDATE",
        "spare_parts",
        current_user.id,
        None,
        f"{fixed_count} urunun kayip markasi otomatik onarildi.",
        get_client_ip(req),
    )

    return {
        "status": "success",
        "message": f"{fixed_count} ürünün markası ürün adından tespit edilerek güncellendi.",
        "fixed_count": fixed_count,
    }
