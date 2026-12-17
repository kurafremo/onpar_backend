"""
On-Par Enterprise ERP - Suppliers (Tedarikçi Carileri) & Goods Stock-In Router
"""

from datetime import datetime, timezone
from decimal import Decimal
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import or_
from sqlalchemy.orm import Session

import models
from api.deps import (
    get_client_ip,
    get_current_user,
    get_or_create_kasa,
    log_audit_trail,
    record_cash_transaction,
    require_admin,
    is_manager_or_owner,
    sanitize_search_query,
)
from database import get_db
from models import to_decimal
from schemas.onpar import (
    SparePartResponse,
    SupplierCreate,
    SupplierResponse,
    SupplierStockInRequest,
    SupplierTransactionCreate,
)

suppliers_router = APIRouter(tags=["OnPar Tedarikçi Carileri & Mal Kabul"])


@suppliers_router.get("/suppliers", response_model=List[SupplierResponse])
@suppliers_router.get("/suppliers/", response_model=List[SupplierResponse])
@suppliers_router.get("/api/suppliers", response_model=List[SupplierResponse])
@suppliers_router.get("/api/suppliers/", response_model=List[SupplierResponse])
def list_suppliers(
    search: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Aktif tüm tedarikçileri ve cari borç bakiyelerini listeler."""
    q = db.query(models.Supplier).filter(models.Supplier.is_deleted == False)
    search_clean = sanitize_search_query(search)
    if search_clean:
        q = q.filter(
            or_(
                models.Supplier.name.ilike(f"%{search_clean}%"),
                models.Supplier.phone.ilike(f"%{search_clean}%"),
                models.Supplier.contact_person.ilike(f"%{search_clean}%"),
                models.Supplier.tax_number.ilike(f"%{search_clean}%"),
                models.Supplier.iban.ilike(f"%{search_clean}%"),
            )
        )
    return q.order_by(models.Supplier.name).all()


@suppliers_router.get("/suppliers/{supplier_id}", response_model=SupplierResponse)
@suppliers_router.get("/suppliers/{supplier_id}/", response_model=SupplierResponse)
@suppliers_router.get("/api/suppliers/{supplier_id}", response_model=SupplierResponse)
@suppliers_router.get("/api/suppliers/{supplier_id}/", response_model=SupplierResponse)
def get_supplier_detail(
    supplier_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Tedarikçi detayını ve güncel cari bakiyesini döner."""
    sup = (
        db.query(models.Supplier)
        .filter(
            models.Supplier.id == supplier_id,
            models.Supplier.is_deleted == False,
        )
        .first()
    )
    if not sup:
        raise HTTPException(status_code=404, detail="Tedarikçi bulunamadı.")
    return sup


@suppliers_router.post(
    "/suppliers", response_model=SupplierResponse, status_code=status.HTTP_201_CREATED
)
@suppliers_router.post(
    "/suppliers/", response_model=SupplierResponse, status_code=status.HTTP_201_CREATED
)
@suppliers_router.post(
    "/api/suppliers",
    response_model=SupplierResponse,
    status_code=status.HTTP_201_CREATED,
)
@suppliers_router.post(
    "/api/suppliers/",
    response_model=SupplierResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_supplier(
    sup_in: SupplierCreate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
    req: Request = None,
):
    """Yeni bir tedarikçi (toptancı/satıcı) cari kartı açar."""
    initial_balance = sup_in.balance or 0.0
    if initial_balance != 0 and not is_manager_or_owner(current_user):
        raise HTTPException(
            status_code=403,
            detail="Açılış devir bakiyesini yalnızca Patron girebilir. Tedarikçiyi 0 bakiye ile kaydedin.",
        )
    dumped = sup_in.model_dump()
    if "notes" in dumped and dumped["notes"] and not dumped.get("note"):
        dumped["note"] = dumped["notes"]

    new_sup = models.Supplier(**dumped)
    new_sup.is_deleted = False
    db.add(new_sup)
    db.commit()
    db.refresh(new_sup)

    if initial_balance != 0:
        devir_trans = models.SupplierTransaction(
            supplier_id=new_sup.id,
            transaction_type="DEVIR",
            amount=abs(initial_balance),
            payment_method="Devir",
            description="Açılış Devir Bakiyesi",
            user_id=current_user.id,
        )
        db.add(devir_trans)
        db.commit()

    log_audit_trail(
        db,
        "CREATE",
        "suppliers",
        current_user.id,
        new_sup.id,
        f"Tedarikçi cari açıldı: {new_sup.name}",
        get_client_ip(req),
    )
    return new_sup


@suppliers_router.put("/suppliers/{supplier_id}", response_model=SupplierResponse)
@suppliers_router.put("/suppliers/{supplier_id}/", response_model=SupplierResponse)
@suppliers_router.put("/api/suppliers/{supplier_id}", response_model=SupplierResponse)
@suppliers_router.put("/api/suppliers/{supplier_id}/", response_model=SupplierResponse)
def update_supplier(
    supplier_id: int,
    sup_in: SupplierCreate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
    req: Request = None,
):
    """Tedarikçi bilgilerini günceller. Bakiye doğrudan değiştirilemez."""
    db_sup = (
        db.query(models.Supplier)
        .filter(
            models.Supplier.id == supplier_id,
            models.Supplier.is_deleted == False,
        )
        .first()
    )
    if not db_sup:
        raise HTTPException(
            status_code=404, detail="Güncellenecek tedarikçi bulunamadı."
        )

    dumped = sup_in.model_dump(exclude_unset=True)
    dumped.pop("balance", None)
    for field, value in dumped.items():
        if field == "notes" and value and not getattr(db_sup, "note", None):
            setattr(db_sup, "note", value)
        setattr(db_sup, field, value)

    db_sup.updated_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(db_sup)
    log_audit_trail(
        db,
        "UPDATE",
        "suppliers",
        current_user.id,
        db_sup.id,
        f"Tedarikçi güncellendi: {db_sup.name}",
        get_client_ip(req),
    )
    return db_sup


@suppliers_router.delete("/suppliers/{supplier_id}")
@suppliers_router.delete("/suppliers/{supplier_id}/")
@suppliers_router.delete("/api/suppliers/{supplier_id}")
@suppliers_router.delete("/api/suppliers/{supplier_id}/")
def delete_supplier(
    supplier_id: int,
    request: Request,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_admin),
):
    """Kurumsal Soft-Delete Koruması: Tedarikçiyi pasifleştirir (Yalnızca Patron)."""
    db_sup = (
        db.query(models.Supplier)
        .filter(
            models.Supplier.id == supplier_id,
            models.Supplier.is_deleted == False,
        )
        .first()
    )
    if not db_sup:
        raise HTTPException(
            status_code=404, detail="Silinecek tedarikçi bulunamadı."
        )

    supplier_name = db_sup.name
    db_sup.is_deleted = True
    db_sup.deleted_at = datetime.now(timezone.utc)
    db.commit()

    log_audit_trail(
        db,
        "DELETE",
        "suppliers",
        current_user.id,
        supplier_id,
        f"Tedarikçi soft-deleted: {supplier_name}",
        get_client_ip(request),
    )

    return {
        "status": "success",
        "message": f"{supplier_name} başarıyla arşivlendi/silindi.",
    }


@suppliers_router.post("/suppliers/{supplier_id}/transaction")
@suppliers_router.post("/suppliers/{supplier_id}/transaction/")
@suppliers_router.post("/api/suppliers/{supplier_id}/transaction")
@suppliers_router.post("/api/suppliers/{supplier_id}/transaction/")
def add_supplier_transaction(
    supplier_id: int,
    trans_in: SupplierTransactionCreate,
    request: Request,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    sup = (
        db.query(models.Supplier)
        .filter(
            models.Supplier.id == supplier_id,
            models.Supplier.is_deleted == False,
        )
        .with_for_update()
        .first()
    )
    if not sup:
        raise HTTPException(status_code=404, detail="Tedarikçi bulunamadı.")

    if trans_in.amount <= 0:
        raise HTTPException(status_code=400, detail="Tutar sıfırdan büyük olmalıdır.")

    ttype = trans_in.transaction_type.upper()
    if ttype not in ["ODEME", "MAL_ALIMI", "IADE", "DEVIR"]:
        raise HTTPException(
            status_code=400,
            detail="Geçersiz hareket türü. (ODEME, MAL_ALIMI, IADE, DEVIR)",
        )

    now = datetime.now(timezone.utc)
    amount_dec = to_decimal(trans_in.amount)
    new_trans = models.SupplierTransaction(
        supplier_id=sup.id,
        transaction_type=ttype,
        amount=amount_dec,
        payment_method=trans_in.payment_method or "Nakit",
        document_no=trans_in.document_no,
        description=trans_in.description,
        user_id=current_user.id,
    )
    db.add(new_trans)

    cur_bal = to_decimal(sup.balance)

    if ttype == "ODEME":
        sup.balance = to_decimal(cur_bal - amount_dec)
        onpar_kasa = get_or_create_kasa(db, "ONPAR_KASA", for_update=True)
        onpar_kasa.balance = to_decimal(
            to_decimal(onpar_kasa.balance) - amount_dec
        )
        onpar_kasa.updated_at = now
        db.flush()
        record_cash_transaction(
            db,
            kasa=onpar_kasa,
            direction="OUT",
            amount=amount_dec,
            transaction_type="SUPPLIER_PAYMENT",
            payment_method=trans_in.payment_method or "Nakit",
            reference_type="supplier_tx",
            reference_id=new_trans.id,
            description=trans_in.description
            or f"Tedarikçi Ödemesi: {sup.name}",
            user_id=current_user.id,
            created_at=now,
        )
    elif ttype == "MAL_ALIMI":
        sup.balance = to_decimal(cur_bal + amount_dec)
    elif ttype == "IADE":
        sup.balance = to_decimal(cur_bal - amount_dec)
    elif ttype == "DEVIR":
        if not is_manager_or_owner(current_user):
            db.rollback()
            raise HTTPException(
                status_code=403,
                detail="Devir bakiyesi güncellemesi yalnızca Patron yetkisindedir.",
            )
        sup.balance = amount_dec

    sup.updated_at = now
    db.commit()
    db.refresh(sup)

    log_audit_trail(
        db,
        "TRANSACTION",
        "suppliers",
        current_user.id,
        sup.id,
        f"{ttype} - {amount_dec} TL ({trans_in.payment_method})",
        get_client_ip(request),
    )

    return {
        "status": "success",
        "message": f"{amount_dec} TL tutarındaki {ttype} hareketi kaydedildi.",
        "new_balance": float(to_decimal(sup.balance)),
    }


@suppliers_router.get("/suppliers/{supplier_id}/history")
@suppliers_router.get("/suppliers/{supplier_id}/history/")
@suppliers_router.get("/api/suppliers/{supplier_id}/history")
@suppliers_router.get("/api/suppliers/{supplier_id}/history/")
def get_supplier_history(
    supplier_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    sup = (
        db.query(models.Supplier)
        .filter(models.Supplier.id == supplier_id)
        .first()
    )
    if not sup:
        raise HTTPException(status_code=404, detail="Tedarikçi bulunamadı.")

    transactions = (
        db.query(models.SupplierTransaction)
        .filter(models.SupplierTransaction.supplier_id == supplier_id)
        .order_by(models.SupplierTransaction.created_at.desc())
        .all()
    )

    history = [
        {
            "id": t.id,
            "type": "TRANSACTION",
            "transaction_type": t.transaction_type,
            "amount": t.amount,
            "payment_method": t.payment_method,
            "document_no": t.document_no,
            "description": t.description or "Belirtilmemiş",
            "date": t.created_at,
        }
        for t in transactions
    ]

    return {
        "supplier_id": sup.id,
        "supplier_name": sup.name,
        "current_balance": sup.balance or 0.0,
        "iban": sup.iban,
        "bank_name": sup.bank_name,
        "phone": sup.phone,
        "history": history,
    }


@suppliers_router.get(
    "/suppliers/{supplier_id}/parts", response_model=List[SparePartResponse]
)
@suppliers_router.get(
    "/suppliers/{supplier_id}/parts/", response_model=List[SparePartResponse]
)
@suppliers_router.get(
    "/api/suppliers/{supplier_id}/parts", response_model=List[SparePartResponse]
)
@suppliers_router.get(
    "/api/suppliers/{supplier_id}/parts/", response_model=List[SparePartResponse]
)
def get_supplier_parts(
    supplier_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    sup = (
        db.query(models.Supplier)
        .filter(models.Supplier.id == supplier_id)
        .first()
    )
    if not sup:
        raise HTTPException(status_code=404, detail="Tedarikçi bulunamadı.")

    parts = (
        db.query(models.SparePart)
        .filter(
            models.SparePart.supplier_id == supplier_id,
            models.SparePart.is_deleted == False,
        )
        .order_by(models.SparePart.name)
        .all()
    )
    return parts


@suppliers_router.post("/suppliers/{supplier_id}/stock-in")
@suppliers_router.post("/suppliers/{supplier_id}/stock-in/")
@suppliers_router.post("/api/suppliers/{supplier_id}/stock-in")
@suppliers_router.post("/api/suppliers/{supplier_id}/stock-in/")
def supplier_stock_in(
    supplier_id: int,
    stock_in: SupplierStockInRequest,
    request: Request,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    sup = (
        db.query(models.Supplier)
        .filter(
            models.Supplier.id == supplier_id,
            models.Supplier.is_deleted == False,
        )
        .first()
    )
    if not sup:
        raise HTTPException(status_code=404, detail="Tedarikçi bulunamadı.")

    if not stock_in.items:
        raise HTTPException(
            status_code=400, detail="En az 1 adet parça kalemi girilmelidir."
        )

    total_amount = Decimal("0.00")
    processed_items = []
    now = datetime.now(timezone.utc)

    for item in stock_in.items:
        part = None
        if item.part_id:
            part = (
                db.query(models.SparePart)
                .filter(
                    models.SparePart.id == item.part_id,
                    models.SparePart.is_deleted == False,
                )
                .first()
            )
        elif item.barcode:
            part = (
                db.query(models.SparePart)
                .filter(
                    models.SparePart.barcode == item.barcode,
                    models.SparePart.is_deleted == False,
                )
                .first()
            )
        elif item.oem_code:
            part = (
                db.query(models.SparePart)
                .filter(
                    models.SparePart.oem_code == item.oem_code,
                    models.SparePart.is_deleted == False,
                )
                .first()
            )

        buy_price_dec = to_decimal(item.buy_price)
        item_total = to_decimal(Decimal(str(item.quantity)) * buy_price_dec)
        total_amount = to_decimal(total_amount + item_total)

        if part:
            part.stock_quantity += item.quantity
            part.buy_price = buy_price_dec
            if item.sell_price and item.sell_price > 0:
                part.sell_price = to_decimal(item.sell_price)
            part.supplier_id = sup.id
            part.updated_at = now
            processed_items.append(
                f"{part.name} (+{item.quantity} adet, {buy_price_dec} TL)"
            )
        else:
            new_part = models.SparePart(
                name=item.name
                or f"Parça - {item.oem_code or item.barcode or 'İsimsiz'}",
                barcode=item.barcode,
                oem_code=item.oem_code,
                brand=item.brand,
                stock_quantity=item.quantity,
                buy_price=buy_price_dec,
                sell_price=to_decimal(item.sell_price)
                if item.sell_price
                else to_decimal(buy_price_dec * Decimal("1.35")),
                supplier_id=sup.id,
                created_at=now,
                updated_at=now,
            )
            db.add(new_part)
            processed_items.append(
                f"{new_part.name} [Yeni] (+{item.quantity} adet)"
            )

    pmethod = stock_in.payment_method or "Açık Hesap"
    desc_text = stock_in.description or (
        f"Mal Girişi ({len(stock_in.items)} kalem): "
        + ", ".join(processed_items[:3])
    )

    trans = models.SupplierTransaction(
        supplier_id=sup.id,
        transaction_type="MAL_ALIMI",
        amount=total_amount,
        payment_method=pmethod,
        document_no=stock_in.document_no,
        description=desc_text,
        user_id=current_user.id,
    )
    db.add(trans)

    if pmethod == "Açık Hesap":
        sup.balance = to_decimal(to_decimal(sup.balance) + total_amount)
    else:
        onpar_kasa = get_or_create_kasa(db, "ONPAR_KASA", for_update=True)
        onpar_kasa.balance = to_decimal(
            to_decimal(onpar_kasa.balance) - total_amount
        )
        onpar_kasa.updated_at = now
        db.flush()
        record_cash_transaction(
            db,
            kasa=onpar_kasa,
            direction="OUT",
            amount=total_amount,
            transaction_type="SUPPLIER_STOCK_IN_PAYMENT",
            payment_method=pmethod,
            reference_type="supplier_tx",
            reference_id=trans.id,
            description=desc_text,
            user_id=current_user.id,
            created_at=now,
        )

    sup.updated_at = now
    db.commit()
    db.refresh(sup)

    try:
        ip = get_client_ip(request)
        log_audit_trail(
            db,
            "STOCK_IN",
            "suppliers",
            current_user.id,
            sup.id,
            f"Mal Girişi: {len(stock_in.items)} kalem, Toplam: {total_amount} TL",
            ip,
        )
    except Exception:
        pass

    return {
        "status": "success",
        "message": f"{len(stock_in.items)} kalem parça stoğa alındı. Toplam Tutar: {total_amount:.2f} TL",
        "total_amount": float(total_amount),
        "supplier_balance": float(to_decimal(sup.balance)),
    }
