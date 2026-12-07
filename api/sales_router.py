"""
On-Par Enterprise ERP - Retail POS Sales, Bulk Basket Sales, Sale Ledger & Receipt PDF Router
"""

from datetime import datetime, timezone
from decimal import Decimal
import os
from typing import Dict, List, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, status
from fastapi.responses import FileResponse
from sqlalchemy import desc, func
from sqlalchemy.orm import Session

import models
from api.deps import (
    dispatch_push_alert,
    get_client_ip,
    get_current_user,
    display_vehicle_plate,
    get_or_create_kasa,
    is_toros_virman_sale,
    log_audit_trail,
    normalize_vehicle_plate,
    record_cash_transaction,
    require_admin,
    sanitize_like_term,
)
from database import get_db
from models import to_decimal
from schemas.onpar import PlateSuggestion, SaleBulkCreate, SaleCreate, SaleResponse
from services.pdf_generator import generate_onpar_sale_receipt_pdf

sales_router = APIRouter(tags=["OnPar POS Satış & Satış Defteri"])


@sales_router.post("/sales", response_model=SaleResponse, status_code=status.HTTP_201_CREATED)
@sales_router.post("/sales/", response_model=SaleResponse, status_code=status.HTTP_201_CREATED)
@sales_router.post("/api/sales", response_model=SaleResponse, status_code=status.HTTP_201_CREATED)
@sales_router.post("/api/sales/", response_model=SaleResponse, status_code=status.HTTP_201_CREATED)
def record_sale(
    sale_in: SaleCreate,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
    req: Request = None,
):
    pmethod = (sale_in.payment_method or "Nakit").strip()
    is_credit = pmethod.lower() in ("açık hesap", "acik hesap", "veresiye")
    if is_credit and not sale_in.customer_id:
        raise HTTPException(
            status_code=400,
            detail="Açık Hesap (veresiye) satışı için geçerli bir müşteri (customer_id) seçilmelidir.",
        )

    db_part = (
        db.query(models.SparePart)
        .filter(
            models.SparePart.id == sale_in.spare_part_id,
            models.SparePart.is_deleted == False,
        )
        .with_for_update()
        .first()
    )

    if not db_part:
        raise HTTPException(
            status_code=404, detail="Satisi yapilacak parca bulunamadi."
        )

    if db_part.stock_quantity < sale_in.quantity:
        raise HTTPException(
            status_code=400,
            detail=f"Yetersiz stok! Mevcut stok: {db_part.stock_quantity}, Talep edilen: {sale_in.quantity}",
        )

    now = datetime.now(timezone.utc)
    unit_price = to_decimal(db_part.sell_price)
    unit_buy_price = to_decimal(db_part.buy_price)
    total_price = to_decimal(unit_price * Decimal(str(sale_in.quantity)))

    db_part.stock_quantity -= sale_in.quantity
    db_part.updated_at = now

    sale_record = models.SaleRecord(
        spare_part_id=db_part.id,
        part_name=db_part.name,
        quantity=sale_in.quantity,
        unit_price=unit_price,
        unit_buy_price=unit_buy_price,
        total_price=total_price,
        user_id=current_user.id,
        customer_id=sale_in.customer_id,
        payment_method=pmethod,
        note=sale_in.note,
        vehicle_plate=normalize_vehicle_plate(sale_in.vehicle_plate),
        buyer_name=(sale_in.buyer_name or "").strip() or None,
    )
    db.add(sale_record)
    db.flush()

    if is_credit:
        cust = (
            db.query(models.Customer)
            .filter(
                models.Customer.id == sale_in.customer_id,
                models.Customer.is_deleted == False,
            )
            .with_for_update()
            .first()
        )
        if not cust:
            db.rollback()
            raise HTTPException(
                status_code=404,
                detail="Açık hesap satışı için seçilen müşteri bulunamadı.",
            )
        cust.onpar_balance = to_decimal(to_decimal(cust.onpar_balance) + total_price)
        db.add(
            models.CustomerTransaction(
                customer_id=cust.id,
                transaction_type="BORCLANDIRMA",
                ledger_type="ONPAR",
                amount=total_price,
                sale_id=sale_record.id,
                description=f"Veresiye Satış (Fiş #{sale_record.id}): {db_part.name} x{sale_in.quantity}",
            )
        )
    else:
        onpar_kasa = get_or_create_kasa(db, "ONPAR_KASA", for_update=True)
        onpar_kasa.balance = to_decimal(to_decimal(onpar_kasa.balance) + total_price)
        onpar_kasa.updated_at = now
        record_cash_transaction(
            db,
            kasa=onpar_kasa,
            direction="IN",
            amount=total_price,
            transaction_type="RETAIL_SALE",
            payment_method=pmethod,
            reference_type="sale",
            reference_id=sale_record.id,
            description=f"Yedek Parça Satışı (Fiş #{sale_record.id}): {db_part.name} x{sale_in.quantity}",
            user_id=current_user.id,
            created_at=now,
        )

    db.commit()
    db.refresh(sale_record)

    log_audit_trail(
        db,
        "SALE",
        "sales",
        current_user.id,
        sale_record.id,
        f"Satis yapildi: {db_part.name} x {sale_in.quantity} ({total_price} TL, {pmethod})",
        get_client_ip(req),
    )

    if db_part.stock_quantity <= 0:
        background_tasks.add_task(
            dispatch_push_alert, "⚠️ STOK TÜKENDİ!", f"'{db_part.name}' stokta bitti!"
        )
    elif db_part.stock_quantity <= db_part.min_stock_alert:
        background_tasks.add_task(
            dispatch_push_alert,
            "⚠️ Kritik Stok Uyarısı",
            f"'{db_part.name}' kritik seviyede: {db_part.stock_quantity}",
        )

    return sale_record


@sales_router.post("/sales/bulk", response_model=List[SaleResponse])
@sales_router.post("/sales/bulk/", response_model=List[SaleResponse])
@sales_router.post("/api/sales/bulk", response_model=List[SaleResponse])
@sales_router.post("/api/sales/bulk/", response_model=List[SaleResponse])
def record_bulk_sale(
    bulk_in: SaleBulkCreate,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
    req: Request = None,
):
    if not bulk_in.items:
        raise HTTPException(
            status_code=400, detail="Toplu satış için en az 1 kalem gönderilmelidir."
        )

    now = datetime.now(timezone.utc)
    created_sales = []
    total_bulk_amount = Decimal("0.00")
    cash_kasa_inflow = Decimal("0.00")
    credit_by_customer: Dict[int, Decimal] = {}
    credit_count_by_customer: Dict[int, int] = {}
    low_stock_alerts: List[tuple] = []

    sorted_items = sorted(bulk_in.items, key=lambda it: it.spare_part_id)

    for item in sorted_items:
        pmethod = (item.payment_method or "Nakit").strip()
        is_credit = pmethod.lower() in ("açık hesap", "acik hesap", "veresiye")
        cust_id = getattr(item, "customer_id", None)
        if is_credit and cust_id is None:
            db.rollback()
            raise HTTPException(
                status_code=400,
                detail="Açık Hesap (veresiye) satışı için müşteri (customer_id) seçilmelidir.",
            )

        db_part = (
            db.query(models.SparePart)
            .filter(
                models.SparePart.id == item.spare_part_id,
                models.SparePart.is_deleted == False,
            )
            .with_for_update()
            .first()
        )

        if not db_part:
            db.rollback()
            raise HTTPException(
                status_code=404,
                detail=f"ID {item.spare_part_id} olan parca bulunamadi.",
            )

        if db_part.stock_quantity < item.quantity:
            db.rollback()
            raise HTTPException(
                status_code=400,
                detail=f"'{db_part.name}' icin yetersiz stok! Mevcut: {db_part.stock_quantity}",
            )

        unit_price = to_decimal(db_part.sell_price)
        unit_buy_price = to_decimal(db_part.buy_price)
        total_price = to_decimal(unit_price * Decimal(str(item.quantity)))
        total_bulk_amount = to_decimal(total_bulk_amount + total_price)

        db_part.stock_quantity -= item.quantity
        db_part.updated_at = now

        sale_rec = models.SaleRecord(
            spare_part_id=db_part.id,
            part_name=db_part.name,
            quantity=item.quantity,
            unit_price=unit_price,
            unit_buy_price=unit_buy_price,
            total_price=total_price,
            user_id=current_user.id,
            payment_method=pmethod,
            note=item.note,
            customer_id=cust_id,
            vehicle_plate=normalize_vehicle_plate(item.vehicle_plate or bulk_in.vehicle_plate),
            buyer_name=(item.buyer_name or bulk_in.buyer_name or "").strip() or None,
        )
        db.add(sale_rec)
        created_sales.append(sale_rec)

        if is_credit and cust_id is not None:
            credit_by_customer[cust_id] = to_decimal(
                credit_by_customer.get(cust_id, Decimal("0.00")) + total_price
            )
            credit_count_by_customer[cust_id] = (
                credit_count_by_customer.get(cust_id, 0) + 1
            )
        else:
            cash_kasa_inflow = to_decimal(cash_kasa_inflow + total_price)

        if db_part.stock_quantity <= db_part.min_stock_alert:
            low_stock_alerts.append((db_part.name, db_part.stock_quantity))

    for cid in sorted(credit_by_customer.keys()):
        debt_delta = credit_by_customer[cid]
        if debt_delta <= Decimal("0.00"):
            continue
        cust = (
            db.query(models.Customer)
            .filter(models.Customer.id == cid, models.Customer.is_deleted == False)
            .with_for_update()
            .first()
        )
        if not cust:
            db.rollback()
            raise HTTPException(
                status_code=404,
                detail=f"Açık hesap satışı için belirtilen müşteri bulunamadı (ID: {cid}).",
            )
        cust.onpar_balance = to_decimal(to_decimal(cust.onpar_balance) + debt_delta)
        db.add(
            models.CustomerTransaction(
                customer_id=cust.id,
                transaction_type="BORCLANDIRMA",
                ledger_type="ONPAR",
                amount=debt_delta,
                description=f"Toplu Sepet Veresiye Satışı ({credit_count_by_customer[cid]} Kalem Ürün)",
            )
        )

    db.flush()

    if cash_kasa_inflow > Decimal("0.00"):
        onpar_kasa = get_or_create_kasa(db, "ONPAR_KASA", for_update=True)
        onpar_kasa.balance = to_decimal(
            to_decimal(onpar_kasa.balance) + cash_kasa_inflow
        )
        onpar_kasa.updated_at = now
        bulk_method = (
            created_sales[0].payment_method if created_sales else "Nakit"
        ) or "Nakit"
        record_cash_transaction(
            db,
            kasa=onpar_kasa,
            direction="IN",
            amount=cash_kasa_inflow,
            transaction_type="BULK_RETAIL_SALE",
            payment_method=bulk_method,
            reference_type="sale",
            reference_id=created_sales[0].id if created_sales else None,
            description=f"Toplu POS Satışı ({len(created_sales)} kalem)",
            user_id=current_user.id,
            created_at=now,
        )

    db.commit()
    for s in created_sales:
        db.refresh(s)

    for p_name, p_qty in low_stock_alerts:
        background_tasks.add_task(
            dispatch_push_alert,
            "⚠️ Kritik Stok",
            f"'{p_name}' kritik seviyede: {p_qty}",
        )

    log_audit_trail(
        db,
        "SALE",
        "sales",
        current_user.id,
        None,
        f"Toplu satis yapildi: {len(created_sales)} kalem, Toplam: {total_bulk_amount} TL",
        get_client_ip(req),
    )
    return created_sales


@sales_router.get("/sales/history", response_model=List[SaleResponse])
@sales_router.get("/sales/history/", response_model=List[SaleResponse])
@sales_router.get("/api/sales/history", response_model=List[SaleResponse])
@sales_router.get("/api/sales/history/", response_model=List[SaleResponse])
def get_sale_history(
    limit: int = Query(100, ge=1, le=500),
    plate: Optional[str] = Query(
        None,
        max_length=20,
        description="Araç plakasına göre filtre (boşluk/büyük-küçük harf duyarsız, kısmi eşleşme). Örn: 34ABC",
    ),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    q = db.query(models.SaleRecord).filter(models.SaleRecord.is_deleted == False)
    norm_plate = normalize_vehicle_plate(plate)
    if norm_plate:
        safe = sanitize_like_term(norm_plate)
        if safe:
            q = q.filter(models.SaleRecord.vehicle_plate.ilike(f"%{safe}%"))
    return q.order_by(desc(models.SaleRecord.sale_date)).limit(limit).all()


@sales_router.get("/sales/plate-suggestions", response_model=List[PlateSuggestion])
@sales_router.get("/sales/plate-suggestions/", response_model=List[PlateSuggestion])
@sales_router.get("/api/sales/plate-suggestions", response_model=List[PlateSuggestion])
@sales_router.get("/api/sales/plate-suggestions/", response_model=List[PlateSuggestion])
def get_plate_suggestions(
    q: Optional[str] = Query(None, max_length=20, description="Plaka başlangıcı/parçası (Örn: 34 AB)"),
    limit: int = Query(10, ge=1, le=50),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """
    POS plaka otomatik tamamlama: geçmiş OnPar satış plakaları + Toros kayıtlı araçlar.
    Her öneride plakanın Toros'ta açık (CLOSED/CANCELLED olmayan) iş emri olup olmadığı döner.
    """
    norm_q = sanitize_like_term(normalize_vehicle_plate(q) or "") or ""
    pattern = f"%{norm_q}%" if norm_q else "%"

    merged: Dict[str, PlateSuggestion] = {}

    sale_rows = (
        db.query(
            models.SaleRecord.vehicle_plate,
            func.count(models.SaleRecord.id),
            func.max(models.SaleRecord.sale_date),
            func.max(models.SaleRecord.buyer_name),
        )
        .filter(
            models.SaleRecord.is_deleted == False,
            models.SaleRecord.vehicle_plate.isnot(None),
            models.SaleRecord.vehicle_plate.ilike(pattern),
        )
        .group_by(models.SaleRecord.vehicle_plate)
        .order_by(desc(func.max(models.SaleRecord.sale_date)))
        .limit(limit)
        .all()
    )
    for plate_val, cnt, last_at, buyer in sale_rows:
        key = normalize_vehicle_plate(plate_val)
        if not key:
            continue
        merged[key] = PlateSuggestion(
            plate=key,
            display_plate=display_vehicle_plate(key),
            source="ONPAR_SALE",
            customer_name=buyer,
            last_sale_at=last_at,
            sale_count=int(cnt or 0),
        )

    vehicles = (
        db.query(models.TorosVehicle)
        .filter(models.TorosVehicle.plate.ilike(pattern))
        .order_by(models.TorosVehicle.updated_at.desc())
        .limit(limit)
        .all()
    )
    for v in vehicles:
        key = normalize_vehicle_plate(v.plate)
        if not key:
            continue
        info = f"{v.brand or ''} {v.model or ''}".strip() or None
        owner = v.toros_customer.full_name if v.toros_customer else None
        existing = merged.get(key)
        if existing:
            existing.vehicle_info = existing.vehicle_info or info
            existing.customer_name = existing.customer_name or owner
        else:
            merged[key] = PlateSuggestion(
                plate=key,
                display_plate=display_vehicle_plate(key),
                source="TOROS_VEHICLE",
                vehicle_info=info,
                customer_name=owner,
            )

    if merged:
        open_orders = (
            db.query(models.WorkOrder)
            .filter(
                models.WorkOrder.status.notin_(("CLOSED", "CANCELLED")),
                models.WorkOrder.vehicle_plate.in_(list(merged.keys())),
            )
            .order_by(models.WorkOrder.created_at.desc())
            .all()
        )
        for wo in open_orders:
            sug = merged.get(normalize_vehicle_plate(wo.vehicle_plate) or "")
            if sug and not sug.has_active_work_order:
                sug.has_active_work_order = True
                sug.active_work_order_id = wo.id
                sug.active_work_order_number = wo.order_number

    ordered = sorted(
        merged.values(),
        key=lambda s: (not s.has_active_work_order, not norm_q or not s.plate.startswith(norm_q), s.plate),
    )
    return ordered[:limit]


@sales_router.get("/api/sales/{sale_id}/receipt-pdf")
@sales_router.get("/sales/{sale_id}/receipt-pdf")
@sales_router.get("/api/onpar/sales/{sale_id}/pdf")
def get_onpar_sale_receipt_pdf(
    sale_id: int,
    sale_ids: Optional[str] = Query(
        None,
        description="Toplu satış sepeti için virgülle ayrılmış sale_id listesi (Örn: 12,13,14)",
    ),
    response_format: Optional[str] = Query(
        None,
        description="'url' verilirse statik indirme URL'ini JSON döner, aksi halde doğrudan FileResponse PDF döner.",
    ),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    parsed_ids: Optional[List[int]] = None
    if sale_ids:
        try:
            parsed_ids = [
                int(x.strip()) for x in sale_ids.split(",") if x.strip().isdigit()
            ]
        except Exception:
            parsed_ids = None

    try:
        file_path, static_url, _ = generate_onpar_sale_receipt_pdf(
            db=db,
            sale_id=sale_id if not parsed_ids else None,
            sale_ids=parsed_ids,
        )
    except ValueError as ve:
        raise HTTPException(status_code=404, detail=str(ve))
    except Exception as exc:
        raise HTTPException(
            status_code=500, detail=f"Satış fişi PDF oluşturulurken hata: {str(exc)}"
        )

    if response_format and response_format.lower() == "url":
        return {"status": "success", "sale_id": sale_id, "pdf_url": static_url}

    filename = os.path.basename(file_path)
    return FileResponse(
        path=file_path,
        media_type="application/pdf",
        filename=filename,
        headers={
            "Content-Disposition": f"inline; filename={filename}",
            "X-PDF-Download-URL": static_url,
            "Cache-Control": "no-cache, no-store, must-revalidate",
        },
    )


@sales_router.put("/sales/{sale_id}", response_model=SaleResponse)
@sales_router.put("/sales/{sale_id}/", response_model=SaleResponse)
@sales_router.put("/api/sales/{sale_id}", response_model=SaleResponse)
@sales_router.put("/api/sales/{sale_id}/", response_model=SaleResponse)
def update_sale(
    sale_id: int,
    sale_in: SaleCreate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_admin),
    req: Request = None,
):
    sale = (
        db.query(models.SaleRecord)
        .filter(
            models.SaleRecord.id == sale_id,
            models.SaleRecord.is_deleted == False,
        )
        .with_for_update()
        .first()
    )
    if not sale:
        raise HTTPException(status_code=404, detail="Guncellenecek satis bulunamadi.")
    if is_toros_virman_sale(sale):
        raise HTTPException(
            status_code=400,
            detail="Toros Tamirhane virman satışı doğrudan düzenlenemez; stok ve kasa bütünlüğü iş emri üzerinden korunmaktadır.",
        )

    now = datetime.now(timezone.utc)
    old_total = to_decimal(sale.total_price)
    old_method = (sale.payment_method or "Nakit").strip()
    old_is_credit = old_method.lower() in ("açık hesap", "acik hesap", "veresiye")

    new_method = (sale_in.payment_method or old_method).strip()
    new_is_credit = new_method.lower() in ("açık hesap", "acik hesap", "veresiye")
    effective_customer_id = (
        sale_in.customer_id if sale_in.customer_id is not None else sale.customer_id
    )

    if new_is_credit and not effective_customer_id:
        raise HTTPException(
            status_code=400, detail="Açık Hesap satışı için müşteri seçilmelidir."
        )

    if sale.quantity != sale_in.quantity:
        qty_diff = sale_in.quantity - sale.quantity
        part = (
            db.query(models.SparePart)
            .filter(models.SparePart.id == sale.spare_part_id)
            .with_for_update()
            .first()
        )
        if part:
            if qty_diff > 0 and part.stock_quantity < qty_diff:
                raise HTTPException(
                    status_code=400,
                    detail=f"Yetersiz stok! Eklemek istediğiniz miktar için stokta yeterli ürün yok. Kalan stok: {part.stock_quantity}",
                )
            part.stock_quantity -= qty_diff
            part.updated_at = now
        sale.quantity = sale_in.quantity
        sale.total_price = to_decimal(
            to_decimal(sale.unit_price) * Decimal(str(sale.quantity))
        )

    new_total = to_decimal(sale.total_price)

    if old_is_credit and sale.customer_id:
        old_cust = (
            db.query(models.Customer)
            .filter(models.Customer.id == sale.customer_id)
            .with_for_update()
            .first()
        )
        if old_cust:
            old_cust.onpar_balance = to_decimal(
                to_decimal(old_cust.onpar_balance) - old_total
            )
    elif not old_is_credit:
        onpar_kasa = get_or_create_kasa(db, "ONPAR_KASA", for_update=True)
        onpar_kasa.balance = to_decimal(to_decimal(onpar_kasa.balance) - old_total)
        onpar_kasa.updated_at = now

    if new_is_credit and effective_customer_id:
        new_cust = (
            db.query(models.Customer)
            .filter(
                models.Customer.id == effective_customer_id,
                models.Customer.is_deleted == False,
            )
            .with_for_update()
            .first()
        )
        if not new_cust:
            db.rollback()
            raise HTTPException(status_code=404, detail="Müşteri bulunamadı.")
        new_cust.onpar_balance = to_decimal(
            to_decimal(new_cust.onpar_balance) + new_total
        )
    else:
        onpar_kasa = get_or_create_kasa(db, "ONPAR_KASA", for_update=True)
        onpar_kasa.balance = to_decimal(to_decimal(onpar_kasa.balance) + new_total)
        onpar_kasa.updated_at = now

    sale.customer_id = effective_customer_id
    sale.payment_method = new_method
    sale.note = sale_in.note
    if sale_in.vehicle_plate is not None:
        sale.vehicle_plate = normalize_vehicle_plate(sale_in.vehicle_plate)

    db.commit()
    db.refresh(sale)
    log_audit_trail(
        db,
        "UPDATE",
        "sales",
        current_user.id,
        sale.id,
        f"Satış #{sale.id} güncellendi: {old_total} TL ({old_method}) -> {new_total} TL ({new_method})",
        get_client_ip(req),
    )
    return sale


@sales_router.delete("/sales/{sale_id}")
@sales_router.delete("/sales/{sale_id}/")
@sales_router.delete("/api/sales/{sale_id}")
@sales_router.delete("/api/sales/{sale_id}/")
def delete_sale(
    sale_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_admin),
    req: Request = None,
):
    sale = (
        db.query(models.SaleRecord)
        .filter(
            models.SaleRecord.id == sale_id,
            models.SaleRecord.is_deleted == False,
        )
        .with_for_update()
        .first()
    )
    if not sale:
        raise HTTPException(
            status_code=404, detail="Silinecek aktif satis bulunamadi."
        )
    if is_toros_virman_sale(sale):
        raise HTTPException(
            status_code=400,
            detail="Toros Tamirhane virman satışı doğrudan silinemez; stok ve kasa bütünlüğü iş emri üzerinden korunmaktadır.",
        )

    now = datetime.now(timezone.utc)
    sale_total = to_decimal(sale.total_price)
    is_credit = (sale.payment_method or "").strip().lower() in (
        "açık hesap",
        "acik hesap",
        "veresiye",
    )

    if sale.spare_part_id:
        part = (
            db.query(models.SparePart)
            .filter(models.SparePart.id == sale.spare_part_id)
            .with_for_update()
            .first()
        )
        if part:
            part.stock_quantity += sale.quantity
            part.updated_at = now

    if is_credit and sale.customer_id:
        cust = (
            db.query(models.Customer)
            .filter(models.Customer.id == sale.customer_id)
            .with_for_update()
            .first()
        )
        if cust:
            cust.onpar_balance = to_decimal(
                to_decimal(cust.onpar_balance) - sale_total
            )
            db.add(
                models.CustomerTransaction(
                    customer_id=cust.id,
                    transaction_type="IADE",
                    ledger_type="ONPAR",
                    amount=sale_total,
                    sale_id=sale.id,
                    description=f"Satış İptali / İade (Fiş #{sale.id}): {sale.part_name} x{sale.quantity}",
                )
            )
    else:
        onpar_kasa = get_or_create_kasa(db, "ONPAR_KASA", for_update=True)
        onpar_kasa.balance = to_decimal(to_decimal(onpar_kasa.balance) - sale_total)
        onpar_kasa.updated_at = now
        record_cash_transaction(
            db,
            kasa=onpar_kasa,
            direction="OUT",
            amount=sale_total,
            transaction_type="SALE_CANCEL_REFUND",
            payment_method=sale.payment_method or "Nakit",
            reference_type="sale",
            reference_id=sale.id,
            description=f"Satış İptali Kasa İadesi (Fiş #{sale.id}): {sale.part_name} x{sale.quantity}",
            user_id=current_user.id,
            created_at=now,
        )

    sale.is_deleted = True
    sale.deleted_at = now
    db.commit()
    log_audit_trail(
        db,
        "DELETE",
        "sales",
        current_user.id,
        sale.id,
        f"Satış #{sale.id} iptal edildi ({sale.part_name} x{sale.quantity}, {sale_total} TL); stok ve cari/kasa iade edildi.",
        get_client_ip(req),
    )
    return {
        "status": "success",
        "message": "Satis fişi iptal edildi, stok ve bakiye/kasa iade edildi.",
    }
