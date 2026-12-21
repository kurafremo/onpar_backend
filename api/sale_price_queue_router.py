"""
On-Par Enterprise ERP - Satış Fiyatı Güncelleme Merkezi Router (Faz 3)

Alışı değişen veya yeni eklenen ürünlerin satış fiyatı incelemesi. Tüm uçlar Patron/Yönetici yetkilidir (maliyet içerir).
"""

from typing import Any, Callable, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

import models
from api.deps import require_admin
from database import get_db
from schemas.sale_price_queue import (
    ApplyItem, ApplyRequest, BaseCost, DismissRequest, QueueAdd, SingleApplyRequest, SuggestRequest,
)
from services import sale_price_queue as queue
from services.sale_price_queue import QueueError

sale_price_queue_router = APIRouter(tags=["OnPar Satış Fiyatı Güncelleme"])


def _route(method: str, path: str) -> Callable:
    """Proje deseni: her uç /api'li, /api'siz ve sondaki '/' ile yayınlanır."""
    def decorate(func: Callable) -> Callable:
        for prefix in ("/api", ""):
            for slash in ("", "/"):
                sale_price_queue_router.add_api_route(f"{prefix}/sale-price-queue{path}{slash}", func, methods=[method])
        return func
    return decorate


def _commit(db: Session, action: Callable[[], Any]) -> Any:
    """İşlemi tek transaction olarak yürütür; iş kuralı reddinde her şey geri alınır."""
    try:
        result = action()
        db.commit()
        return result
    except QueueError as exc:
        db.rollback()
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)
    except Exception:
        db.rollback()
        raise


@_route("GET", "")
def list_sale_price_queue(
    status: Literal["PENDING", "APPLIED", "DISMISSED", "CANCELLED"] = "PENDING",
    filter: Optional[Literal["ZERO_PRICE", "LOSS_RISK"]] = None,
    invoice_id: Optional[int] = None,
    base_cost: BaseCost = "LAST",
    limit: int = Query(500, ge=1, le=1000),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_admin),
):
    """Kuyruk. Tutarlar satış fiyatının KDV esasındadır (sale_price_includes_vat)."""
    return queue.list_queue(
        db, status=status, filter_=filter, invoice_id=invoice_id, base_cost=base_cost, limit=limit, offset=offset
    )


@_route("GET", "/count")
def count_sale_price_queue(db: Session = Depends(get_db), current_user: models.User = Depends(require_admin)):
    """Menü rozeti: satış fiyatı bekleyen ürün sayısı."""
    return {"pending": queue.pending_count(db)}


@_route("POST", "")
def add_to_sale_price_queue(
    body: QueueAdd, db: Session = Depends(get_db), current_user: models.User = Depends(require_admin)
):
    """Ürünü elle kuyruğa ekler; zaten bekliyorsa ikinci kayıt açmaz."""
    user_id = current_user.id
    row, already = _commit(db, lambda: queue.add_manual(db, body.spare_part_id, user_id))
    return {"status": "success", "id": row.id, "already_queued": already,
            "message": "Ürün zaten kuyrukta." if already else "Ürün kuyruğa eklendi."}


@_route("POST", "/suggest")
def suggest_sale_prices(
    body: SuggestRequest, db: Session = Depends(get_db), current_user: models.User = Depends(require_admin)
):
    """Seçilen satırların önerisini verilen maliyet / marj / yuvarlama ile hesaplar. Kaydetmez."""
    return {"items": queue.suggest_for(db, body.ids, body.base_cost, body.mode, body.percent, body.round_to)}


@_route("POST", "/apply")
def apply_sale_prices(
    body: ApplyRequest, db: Session = Depends(get_db), current_user: models.User = Depends(require_admin)
):
    """Seçilen satış fiyatlarını tek transaction ile uygular (hepsi ya da hiçbiri)."""
    user_id = current_user.id
    result = _commit(db, lambda: queue.apply(
        db, body.items, base_cost=body.base_cost, allow_below_cost=body.allow_below_cost, note=body.note, user_id=user_id,
    ))
    return {"status": "success", **result}


@_route("POST", "/dismiss")
def dismiss_sale_prices(
    body: DismissRequest, db: Session = Depends(get_db), current_user: models.User = Depends(require_admin)
):
    """Mevcut satış fiyatını koru / kuyruktan çıkar."""
    user_id = current_user.id
    return {"status": "success", **_commit(db, lambda: queue.dismiss(db, body.ids, user_id))}


@_route("POST", "/{queue_id}/apply")
def apply_sale_price(
    queue_id: int, body: SingleApplyRequest, db: Session = Depends(get_db),
    current_user: models.User = Depends(require_admin),
):
    item = ApplyItem(id=queue_id, new_sale_price=body.new_sale_price, suggested_sale_price=body.suggested_sale_price,
                     suggestion_mode=body.suggestion_mode)
    request = ApplyRequest(items=[item], base_cost=body.base_cost, allow_below_cost=body.allow_below_cost, note=body.note)
    return apply_sale_prices(request, db, current_user)


@_route("POST", "/{queue_id}/dismiss")
def dismiss_sale_price(
    queue_id: int, db: Session = Depends(get_db), current_user: models.User = Depends(require_admin)
):
    return dismiss_sale_prices(DismissRequest(ids=[queue_id]), db, current_user)
