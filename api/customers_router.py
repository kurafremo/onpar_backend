"""
On-Par Enterprise ERP - Customer Cari / Receivables Ledger & Statement PDF Router
"""

from datetime import datetime, timezone
import os
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session

import models
from api.deps import (
    enforce_collection_discount,
    get_client_ip,
    get_current_user,
    get_or_create_kasa,
    log_audit_trail,
    record_cash_transaction,
    require_admin,
)
from database import get_db
from models import to_decimal
from schemas.onpar import BalanceAdjustRequest, CustomerCreate, CustomerResponse, TransactionCreate
from decimal import Decimal
import json
from services.pdf_generator import generate_onpar_sale_receipt_pdf

customers_router = APIRouter(tags=["OnPar Müşteri Carileri & Tahsilat"])


@customers_router.get("/api/customers", response_model=List[CustomerResponse])
@customers_router.get("/api/customers/", response_model=List[CustomerResponse])
@customers_router.get("/customers", response_model=List[CustomerResponse])
@customers_router.get("/customers/", response_model=List[CustomerResponse])
def get_all_customers(
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Tüm aktif müşterileri (ustaları/firmaları) ve güncel bakiyelerini getirir."""
    return (
        db.query(models.Customer)
        .filter(models.Customer.is_deleted == False)
        .all()
    )


@customers_router.post("/api/customers", response_model=CustomerResponse)
@customers_router.post("/api/customers/", response_model=CustomerResponse)
@customers_router.post("/customers", response_model=CustomerResponse)
@customers_router.post("/customers/", response_model=CustomerResponse)
def create_customer(
    customer_in: CustomerCreate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
    req: Request = None,
):
    """Yeni bir cari hesap (Usta/Firma) açar."""
    new_cust = models.Customer(**customer_in.model_dump())
    db.add(new_cust)
    db.commit()
    db.refresh(new_cust)

    log_audit_trail(
        db,
        "CREATE",
        "customers",
        current_user.id,
        new_cust.id,
        f"Yeni Cari: {new_cust.name}",
        get_client_ip(req),
    )
    return new_cust


@customers_router.post("/api/customers/{customer_id}/transaction")
@customers_router.post("/api/customers/{customer_id}/transaction/")
@customers_router.post("/customers/{customer_id}/transaction")
@customers_router.post("/customers/{customer_id}/transaction/")
def add_customer_transaction(
    customer_id: int,
    trans_in: TransactionCreate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
    req: Request = None,
):
    """
    Cari hesaba manuel hareket ekler (Atomik Kilitli & Çift Kasa Senkron).
    - TAHSILAT: Borcu azaltır, ilgili kasaya (ONPAR_KASA veya TOROS_KASA) nakit ekler.
    - BORCLANDIRMA: Borcu artırır.
    - IADE: Borcu azaltır (kasa girişi yapmaz).
    """
    cust = (
        db.query(models.Customer)
        .filter(
            models.Customer.id == customer_id, models.Customer.is_deleted == False
        )
        .with_for_update()
        .first()
    )
    if not cust:
        raise HTTPException(status_code=404, detail="Müşteri bulunamadı")

    if trans_in.amount <= 0:
        raise HTTPException(status_code=400, detail="Tutar sıfırdan büyük olmalıdır")

    tx_type = (trans_in.transaction_type or "TAHSILAT").strip().upper()
    if tx_type not in ("TAHSILAT", "BORCLANDIRMA", "IADE"):
        raise HTTPException(
            status_code=400,
            detail="Geçersiz hareket türü. TAHSILAT, BORCLANDIRMA veya IADE olmalıdır.",
        )

    target_ledger = (trans_in.ledger_type or "ONPAR").strip().upper()
    if target_ledger not in ("ONPAR", "TOROS"):
        target_ledger = "ONPAR"

    now = datetime.now(timezone.utc)
    amount_dec = to_decimal(trans_in.amount)
    # İskonto / Yuvarlama ile kapatma: yalnız TAHSILAT'ta; kasaya girmez, bakiyeden düşer
    discount_dec = (
        to_decimal(trans_in.discount_amount)
        if tx_type == "TAHSILAT" and trans_in.discount_amount
        else Decimal("0.00")
    )
    enforce_collection_discount(db, current_user, amount_dec, discount_dec)
    if discount_dec > Decimal("0.00"):
        db.add(
            models.CustomerTransaction(
                customer_id=cust.id,
                transaction_type="ISKONTO",
                ledger_type=target_ledger,
                amount=discount_dec,
                description=f"Tahsilat İskontosu / Yuvarlama ({trans_in.description or 'Cari kapatma'})",
            )
        )
    new_trans = models.CustomerTransaction(
        customer_id=cust.id,
        transaction_type=tx_type,
        ledger_type=target_ledger,
        amount=amount_dec,
        description=trans_in.description,
    )
    db.add(new_trans)

    if target_ledger == "TOROS":
        cur_bal = to_decimal(cust.toros_balance)
        if tx_type in ("TAHSILAT", "IADE"):
            cust.toros_balance = to_decimal(cur_bal - amount_dec - discount_dec)
        elif tx_type == "BORCLANDIRMA":
            cust.toros_balance = to_decimal(cur_bal + amount_dec)
        if tx_type == "TAHSILAT":
            reg_raw = (trans_in.target_register or "TOROS_KASA").strip().upper()
            target_reg = (
                "ONPAR_KASA"
                if reg_raw in ("ONPAR_KASA", "ONPAR")
                else "TOROS_KASA"
            )
            target_kasa = get_or_create_kasa(db, target_reg, for_update=True)
            target_kasa.balance = to_decimal(
                to_decimal(target_kasa.balance) + amount_dec
            )
            target_kasa.updated_at = now
            db.flush()
            record_cash_transaction(
                db,
                kasa=target_kasa,
                direction="IN",
                amount=amount_dec,
                transaction_type="CUSTOMER_COLLECTION",
                payment_method=trans_in.payment_method or "Nakit",
                reference_type="customer_tx",
                reference_id=new_trans.id,
                description=trans_in.description
                or f"Toros Cari Tahsilat: {cust.name}",
                user_id=current_user.id,
                created_at=now,
            )
            if target_reg == "ONPAR_KASA":
                db.add(
                    models.Intercompany_Transaction(
                        source_company="ONPAR",
                        target_company="TOROS",
                        transaction_type="REVERSE_TOROS_COLLECTION_VIRMAN",
                        customer_id=cust.id,
                        amount=amount_dec,
                        payment_method=trans_in.payment_method or "Nakit",
                        status="PENDING_SETTLEMENT",
                        description=f"Toros Cari Tahsilatı ({cust.name}) OnPar Kasasına Alındı -> Ters Virman",
                        created_by_user_id=current_user.id,
                        created_at=now,
                        updated_at=now,
                    )
                )
    else:
        cur_bal = to_decimal(cust.onpar_balance)
        if tx_type in ("TAHSILAT", "IADE"):
            cust.onpar_balance = to_decimal(cur_bal - amount_dec - discount_dec)
        elif tx_type == "BORCLANDIRMA":
            cust.onpar_balance = to_decimal(cur_bal + amount_dec)
        if tx_type == "TAHSILAT":
            reg_raw = (trans_in.target_register or "ONPAR_KASA").strip().upper()
            target_reg = (
                "TOROS_KASA"
                if reg_raw in ("TOROS_KASA", "TOROS")
                else "ONPAR_KASA"
            )
            target_kasa = get_or_create_kasa(db, target_reg, for_update=True)
            target_kasa.balance = to_decimal(
                to_decimal(target_kasa.balance) + amount_dec
            )
            target_kasa.updated_at = now
            db.flush()
            record_cash_transaction(
                db,
                kasa=target_kasa,
                direction="IN",
                amount=amount_dec,
                transaction_type="CUSTOMER_COLLECTION",
                payment_method=trans_in.payment_method or "Nakit",
                reference_type="customer_tx",
                reference_id=new_trans.id,
                description=trans_in.description
                or f"OnPar Cari Tahsilat: {cust.name}",
                user_id=current_user.id,
                created_at=now,
            )
            if target_reg == "TOROS_KASA":
                db.add(
                    models.Intercompany_Transaction(
                        source_company="TOROS",
                        target_company="ONPAR",
                        transaction_type="CROSS_COMPANY_COLLECTION_VIRMAN",
                        customer_id=cust.id,
                        amount=amount_dec,
                        payment_method=trans_in.payment_method or "Nakit",
                        status="PENDING_SETTLEMENT",
                        description=f"OnPar Cari Tahsilatı ({cust.name}) Toros Kasasına Alındı -> Virman",
                        created_by_user_id=current_user.id,
                        created_at=now,
                        updated_at=now,
                    )
                )

    db.commit()
    log_audit_trail(
        db,
        f"CUSTOMER_{tx_type}",
        "customers",
        current_user.id,
        cust.id,
        f"Cari #{cust.id} ({cust.name}) {target_ledger} {tx_type}: {amount_dec} TL"
        + (f" | İskonto/Yuvarlama: {discount_dec} TL" if discount_dec > Decimal("0.00") else ""),
        get_client_ip(req),
    )
    return {
        "status": "success",
        "message": f"{amount_dec} TL işlem kaydedildi"
        + (f" (+{discount_dec} TL iskonto/yuvarlama)" if discount_dec > Decimal("0.00") else ""),
        "discount_amount": float(discount_dec),
        "onpar_balance": float(to_decimal(cust.onpar_balance)),
        "toros_balance": float(to_decimal(cust.toros_balance)),
        "new_balance": float(to_decimal(cust.balance)),
    }


@customers_router.get("/api/customers/{customer_id}/history")
@customers_router.get("/api/customers/{customer_id}/history/")
@customers_router.get("/customers/{customer_id}/history")
@customers_router.get("/customers/{customer_id}/history/")
def get_customer_history(
    customer_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    cust = (
        db.query(models.Customer)
        .filter(
            models.Customer.id == customer_id, models.Customer.is_deleted == False
        )
        .first()
    )
    if not cust:
        raise HTTPException(status_code=404, detail="Müşteri bulunamadı")

    all_transactions = (
        db.query(models.CustomerTransaction)
        .filter(models.CustomerTransaction.customer_id == customer_id)
        .all()
    )

    sales = (
        db.query(models.SaleRecord)
        .filter(
            models.SaleRecord.customer_id == customer_id,
            models.SaleRecord.payment_method == "Açık Hesap",
            models.SaleRecord.is_deleted == False,
        )
        .all()
    )

    history = []
    for t in all_transactions:
        if (t.transaction_type or "").upper() == "BORCLANDIRMA":
            desc_text = t.description or ""
            if t.sale_id is not None or "Toplu Sepet Veresiye" in desc_text:
                continue
        history.append(
            {
                "type": "TRANSACTION",
                "transaction_type": t.transaction_type,
                "ledger_type": getattr(t, "ledger_type", "ONPAR") or "ONPAR",
                "amount": float(to_decimal(t.amount)),
                "description": t.description or "Belirtilmemiş",
                "date": t.created_at,
            }
        )

    for s in sales:
        history.append(
            {
                "type": "SALE",
                "sale_id": s.id,
                "part_name": s.part_name,
                "quantity": s.quantity,
                "unit_price": float(to_decimal(s.unit_price)),
                "amount": float(to_decimal(s.total_price)),
                "payment_method": s.payment_method,
                "date": s.sale_date,
            }
        )

    def _sort_key(item: dict) -> float:
        dt = item.get("date")
        if dt is None:
            return 0.0
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()

    history.sort(key=_sort_key, reverse=True)
    return {
        "customer_name": cust.name,
        "onpar_balance": float(to_decimal(cust.onpar_balance)),
        "toros_balance": float(to_decimal(cust.toros_balance)),
        "current_balance": float(to_decimal(cust.balance)),
        "history": history,
    }


@customers_router.get("/api/customers/{customer_id}/statement-pdf")
@customers_router.get("/customers/{customer_id}/statement-pdf")
@customers_router.get("/api/onpar/customers/{customer_id}/receipt-pdf")
def get_onpar_customer_statement_pdf(
    customer_id: int,
    response_format: Optional[str] = Query(
        None,
        description="'url' verilirse statik indirme URL'ini JSON döner, aksi halde doğrudan FileResponse PDF döner.",
    ),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    try:
        file_path, static_url, _ = generate_onpar_sale_receipt_pdf(
            db=db,
            customer_id=customer_id,
        )
    except ValueError as ve:
        raise HTTPException(status_code=404, detail=str(ve))
    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail=f"Müşteri satış ekstresi PDF oluşturulurken hata: {str(exc)}",
        )

    if response_format and response_format.lower() == "url":
        return {
            "status": "success",
            "customer_id": customer_id,
            "pdf_url": static_url,
        }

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


@customers_router.put("/api/customers/{customer_id}")
@customers_router.put("/api/customers/{customer_id}/")
@customers_router.put("/customers/{customer_id}")
@customers_router.put("/customers/{customer_id}/")
def update_customer(
    customer_id: int,
    customer_in: CustomerCreate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Müşteri (Cari) bilgilerini günceller."""
    cust = (
        db.query(models.Customer)
        .filter(
            models.Customer.id == customer_id, models.Customer.is_deleted == False
        )
        .first()
    )
    if not cust:
        raise HTTPException(status_code=404, detail="Müşteri bulunamadı")

    cust.name = customer_in.name
    cust.company_name = customer_in.company_name
    cust.phone = customer_in.phone
    cust.tax_number = customer_in.tax_number
    cust.tax_office = customer_in.tax_office
    cust.address = customer_in.address
    cust.notes = customer_in.notes

    db.commit()
    db.refresh(cust)
    return cust


@customers_router.delete("/api/customers/{customer_id}")
@customers_router.delete("/api/customers/{customer_id}/")
@customers_router.delete("/customers/{customer_id}")
@customers_router.delete("/customers/{customer_id}/")
def delete_customer(
    customer_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_admin),
    req: Request = None,
):
    cust = (
        db.query(models.Customer)
        .filter(
            models.Customer.id == customer_id, models.Customer.is_deleted == False
        )
        .first()
    )
    if not cust:
        raise HTTPException(status_code=404, detail="Müşteri bulunamadı")

    cust.is_deleted = True
    cust.deleted_at = datetime.now(timezone.utc)
    db.commit()
    log_audit_trail(
        db,
        "DELETE",
        "customers",
        current_user.id,
        cust.id,
        f"Müşteri/Cari silindi: {cust.name}",
        get_client_ip(req),
    )
    return {"status": "success", "message": "Müşteri silindi"}


@customers_router.post("/api/customers/{customer_id}/balance-adjust")
@customers_router.post("/api/customers/{customer_id}/balance-adjust/")
@customers_router.post("/customers/{customer_id}/balance-adjust")
def adjust_customer_balance(
    customer_id: int,
    adj_in: BalanceAdjustRequest,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_admin),
    req: Request = None,
):
    """Patron: Cari Bakiye Düzelt (Borç/Alacak Ayarla). Kasa etkilenmez; zorunlu not + Audit Log."""
    cust = (
        db.query(models.Customer)
        .filter(models.Customer.id == customer_id, models.Customer.is_deleted == False)
        .with_for_update()
        .first()
    )
    if not cust:
        raise HTTPException(status_code=404, detail="Müşteri bulunamadı")
    ledger = (adj_in.ledger_type or "ONPAR").strip().upper()
    if ledger not in ("ONPAR", "TOROS"):
        ledger = "ONPAR"
    attr = "toros_balance" if ledger == "TOROS" else "onpar_balance"
    old_bal = to_decimal(getattr(cust, attr))
    if adj_in.new_balance is not None:
        new_bal = to_decimal(adj_in.new_balance)
    elif adj_in.delta is not None:
        new_bal = to_decimal(old_bal + to_decimal(adj_in.delta))
    else:
        raise HTTPException(status_code=400, detail="new_balance veya delta alanlarından biri zorunludur.")
    diff = to_decimal(new_bal - old_bal)
    if diff != Decimal("0.00"):
        setattr(cust, attr, new_bal)
        db.add(
            models.CustomerTransaction(
                customer_id=cust.id,
                transaction_type="BAKIYE_DUZELTME",
                ledger_type=ledger,
                amount=abs(diff),
                description=(
                    f"Cari Bakiye Düzeltme ({'Borç +' if diff > 0 else 'Alacak -'}{abs(diff)} TL): "
                    f"{adj_in.note.strip()}"
                ),
            )
        )
        db.commit()
        log_audit_trail(
            db,
            "CUSTOMER_BALANCE_ADJUSTED",
            "customers",
            current_user.id,
            cust.id,
            {
                "customer": cust.name,
                "ledger": ledger,
                "old_balance": str(old_bal),
                "new_balance": str(new_bal),
                "diff": str(diff),
                "note": adj_in.note.strip(),
            },
            get_client_ip(req),
        )
    db.refresh(cust)
    return {
        "status": "success",
        "message": "Cari bakiye düzeltildi." if diff != Decimal("0.00") else "Bakiye değişmedi.",
        "ledger_type": ledger,
        "old_balance": float(old_bal),
        "new_balance": float(to_decimal(getattr(cust, attr))),
        "onpar_balance": float(to_decimal(cust.onpar_balance)),
        "toros_balance": float(to_decimal(cust.toros_balance)),
    }
