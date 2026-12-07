"""
On-Par Enterprise ERP - Dual Cash Register (ONPAR_KASA & TOROS_KASA) Router
"""

from decimal import Decimal
from typing import Dict, Optional

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

import models
from api.deps import get_or_create_kasa, require_admin
from database import get_db
from models import to_decimal

cash_router = APIRouter(tags=["Çift Kasa Yönetimi (OnPar & Toros)"])


@cash_router.get("/api/cash/registers")
@cash_router.get("/cash/registers")
def get_cash_registers_summary(
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_admin),
):
    """ONPAR_KASA ve TOROS_KASA güncel bakiyelerini kuruş hassasiyetinde döner (Yalnızca Patron)."""
    onpar_kasa = get_or_create_kasa(
        db, "ONPAR_KASA", for_update=False, create_if_missing=True
    )
    toros_kasa = get_or_create_kasa(
        db, "TOROS_KASA", for_update=False, create_if_missing=True
    )
    db.commit()

    onpar_bal = to_decimal(onpar_kasa.balance if onpar_kasa else Decimal("0.00"))
    toros_bal = to_decimal(toros_kasa.balance if toros_kasa else Decimal("0.00"))
    total_bal = to_decimal(onpar_bal + toros_bal)

    return {
        "onpar_kasa_balance": float(onpar_bal),
        "toros_kasa_balance": float(toros_bal),
        "total_cash_balance": float(total_bal),
        "currency": "TRY",
    }


@cash_router.get("/api/cash/transactions")
@cash_router.get("/cash/transactions")
def list_cash_register_transactions(
    register_name: Optional[str] = Query(
        None, description="ONPAR_KASA veya TOROS_KASA filtresi"
    ),
    limit: int = Query(100, ge=1, le=500),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_admin),
):
    """Şirket kasalarının giriş/çıkış hareket dökümünü listeler (Yalnızca Patron)."""
    q = db.query(models.CashTransaction)
    if register_name and register_name.strip():
        q = q.filter(models.CashTransaction.register_name == register_name.strip().upper())

    txs = q.order_by(models.CashTransaction.created_at.desc()).limit(limit).all()

    user_ids = {t.user_id for t in txs if t.user_id is not None}
    users_map: Dict[int, str] = {}
    if user_ids:
        for usr in db.query(models.User).filter(models.User.id.in_(user_ids)).all():
            users_map[usr.id] = usr.username

    return [
        {
            "id": t.id,
            "register_name": t.register_name,
            "direction": t.direction,
            "amount": float(to_decimal(t.amount)),
            "balance_after": float(to_decimal(t.balance_after)),
            "transaction_type": t.transaction_type,
            "payment_method": t.payment_method,
            "reference_type": t.reference_type,
            "reference_id": t.reference_id,
            "description": t.description,
            "username": users_map.get(t.user_id, "Sistem") if t.user_id else "Sistem",
            "created_at": t.created_at,
        }
        for t in txs
    ]
