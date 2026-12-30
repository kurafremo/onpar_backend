"""
On-Par Enterprise ERP - Retail POS Sales, Bulk Basket Sales, Sale Ledger & Receipt PDF Router
"""

import re
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Dict, List, Optional, Tuple
from urllib.parse import urlencode

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, Response, status
from sqlalchemy import String, cast, desc, false, func, or_
from sqlalchemy.orm import Session, joinedload

import models
from api.deps import (
    dispatch_push_alert,
    get_client_ip,
    get_current_user,
    display_vehicle_plate,
    get_or_create_kasa,
    is_manager_or_owner,
    is_toros_virman_sale,
    inline_pdf_response,
    log_audit_trail,
    normalize_vehicle_plate,
    record_cash_transaction,
    require_admin,
    enforce_discount_policy,
    sanitize_like_term,
)
from database import get_db
from models import to_decimal
from schemas.onpar import (
    PlateSuggestion,
    SaleAdjustRequest,
    SaleBulkCreate,
    SaleCreate,
    SaleHistoryPage,
    SaleHistorySummary,
    SaleResponse,
    SaleUpdate,
)
from services.erp_finance import allocate_proportionally, compute_discount, compute_line_total, split_payment
from services.pdf_generator import ISTANBUL_TZ, generate_onpar_sale_receipt_pdf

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
    list_unit, unit_price, _gross, line_disc, total_price = _price_sale_line(sale_in, db_part)
    unit_buy_price = to_decimal(db_part.buy_price)
    if unit_price != list_unit or line_disc != Decimal("0.00"):
        enforce_discount_policy(
            db, current_user,
            gross=to_decimal(list_unit * Decimal(str(sale_in.quantity))),
            net=total_price,
            cost=to_decimal(unit_buy_price * Decimal(str(sale_in.quantity))),
            allow_below_cost=bool(sale_in.allow_below_cost),
        )

    db_part.stock_quantity -= sale_in.quantity
    db_part.updated_at = now

    sale_record = models.SaleRecord(
        spare_part_id=db_part.id,
        part_name=db_part.name,
        quantity=sale_in.quantity,
        unit_price=unit_price,
        unit_buy_price=unit_buy_price,
        total_price=total_price,
        list_unit_price=list_unit,
        discount_amount=line_disc if line_disc != Decimal("0.00") else None,
        credit_amount=total_price if is_credit else Decimal("0.00"),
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


def _is_credit_method(method: Optional[str]) -> bool:
    return (method or "").strip().lower() in ("açık hesap", "acik hesap", "veresiye")


def _sale_credit_portion(sale: models.SaleRecord) -> Decimal:
    """Satışın cariye (Açık Hesap) yazılmış kısmı; eski kayıtlarda ödeme yönteminden türetilir."""
    if getattr(sale, "credit_amount", None) is not None:
        return to_decimal(sale.credit_amount)
    return to_decimal(sale.total_price) if _is_credit_method(sale.payment_method) else Decimal("0.00")


def _price_sale_line(item, db_part: models.SparePart):
    """Satırın (liste birim, uygulanan birim, brüt, satır iskontosu, net) değerlerini döner."""
    list_unit = to_decimal(db_part.sell_price)
    unit = to_decimal(item.unit_price) if item.unit_price is not None else list_unit
    try:
        gross, disc, net = compute_line_total(
            unit, item.quantity, item.line_discount_mode, item.line_discount_value
        )
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=f"'{db_part.name}': {ve}")
    return list_unit, unit, gross, disc, net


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
    """Toplu POS sepeti satışı.

    Esnek fiyatlandırma: satır bazlı özel fiyat / satır indirimi (% veya ₺) ve 3 modlu genel indirim
    (PERCENT, AMOUNT, FINAL_TOTAL = anlaşılan son tutar). Karma ödeme (`payments`) ve kısmi tahsilat:
    ödenmeyen kalan seçili müşterinin OnPar carisine (Açık Hesap) yazılır. Katalog fiyatı değişmez.
    """
    if not bulk_in.items:
        raise HTTPException(
            status_code=400, detail="Toplu satış için en az 1 kalem gönderilmelidir."
        )

    now = datetime.now(timezone.utc)
    sorted_items = sorted(bulk_in.items, key=lambda it: it.spare_part_id)
    new_payment_mode = bulk_in.payments is not None
    lines = []  # (item, db_part, list_unit, unit, line_gross, line_disc, line_net)
    any_price_change = False

    for item in sorted_items:
        pmethod = (item.payment_method or "Nakit").strip()
        cust_id = getattr(item, "customer_id", None) or bulk_in.customer_id
        if not new_payment_mode and _is_credit_method(pmethod) and cust_id is None:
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
        list_unit, unit, gross, disc, net = _price_sale_line(item, db_part)
        if unit != list_unit or disc != Decimal("0.00"):
            any_price_change = True
        lines.append((item, db_part, list_unit, unit, gross, disc, net))

    subtotal = sum((ln[6] for ln in lines), Decimal("0.00"))
    cart_discount = Decimal("0.00")
    if bulk_in.discount_mode and bulk_in.discount_value is not None:
        try:
            cart_discount = compute_discount(subtotal, bulk_in.discount_mode, bulk_in.discount_value)
        except ValueError as ve:
            db.rollback()
            raise HTTPException(status_code=400, detail=str(ve))
        if cart_discount != Decimal("0.00"):
            any_price_change = True
    cart_allocs = allocate_proportionally([ln[6] for ln in lines], cart_discount)
    net_totals = [to_decimal(ln[6] - a) for ln, a in zip(lines, cart_allocs)]
    basket_total = sum(net_totals, Decimal("0.00"))

    if any_price_change:
        list_gross = sum(
            (to_decimal(ln[2] * Decimal(str(ln[0].quantity))) for ln in lines), Decimal("0.00")
        )
        basket_cost = sum(
            (to_decimal(to_decimal(ln[1].buy_price) * Decimal(str(ln[0].quantity))) for ln in lines),
            Decimal("0.00"),
        )
        allow_loss = bool(bulk_in.allow_below_cost) or any(bool(ln[0].allow_below_cost) for ln in lines)
        try:
            enforce_discount_policy(
                db, current_user, gross=list_gross, net=basket_total, cost=basket_cost,
                allow_below_cost=allow_loss,
            )
        except HTTPException:
            db.rollback()
            raise

    # Ödeme planı
    payment_splits: List[tuple] = []
    remainder = Decimal("0.00")
    credit_allocs: List[Decimal] = [Decimal("0.00")] * len(lines)
    basket_customer_id = bulk_in.customer_id or next(
        (getattr(ln[0], "customer_id", None) for ln in lines if getattr(ln[0], "customer_id", None)), None
    )
    if new_payment_mode:
        try:
            payment_splits, remainder = split_payment(
                basket_total, [(p.payment_method, p.amount) for p in (bulk_in.payments or [])]
            )
        except ValueError as ve:
            db.rollback()
            raise HTTPException(status_code=400, detail=str(ve))
        if remainder > Decimal("0.00") and basket_customer_id is None:
            db.rollback()
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Kısmi tahsilat: kalan {remainder} TL cariye yazılacak; lütfen bir müşteri (cari) seçin."
                ),
            )
        credit_allocs = allocate_proportionally(net_totals, remainder)
        distinct_methods = list(dict.fromkeys(m for m, _ in payment_splits))
        if remainder >= basket_total and basket_total > Decimal("0.00"):
            record_method = "Açık Hesap"
        elif remainder == Decimal("0.00") and len(distinct_methods) == 1:
            record_method = distinct_methods[0]
        elif remainder == Decimal("0.00") and not distinct_methods:
            record_method = "Nakit"
        else:
            record_method = "Karma"

    created_sales = []
    cash_kasa_inflow = Decimal("0.00")
    credit_by_customer: Dict[int, Decimal] = {}
    credit_count_by_customer: Dict[int, int] = {}
    low_stock_alerts: List[tuple] = []

    for idx, (item, db_part, list_unit, unit, gross, line_disc, _line_net) in enumerate(lines):
        total_price = net_totals[idx]
        line_total_discount = to_decimal(line_disc + cart_allocs[idx])
        if new_payment_mode:
            pmethod = record_method
            cust_id = basket_customer_id
            credit_part = credit_allocs[idx]
        else:
            pmethod = (item.payment_method or "Nakit").strip()
            cust_id = getattr(item, "customer_id", None) or (
                bulk_in.customer_id if _is_credit_method(pmethod) else None
            )
            credit_part = total_price if _is_credit_method(pmethod) else Decimal("0.00")

        db_part.stock_quantity -= item.quantity
        db_part.updated_at = now
        sale_rec = models.SaleRecord(
            spare_part_id=db_part.id,
            part_name=db_part.name,
            quantity=item.quantity,
            unit_price=unit,
            unit_buy_price=to_decimal(db_part.buy_price),
            total_price=total_price,
            list_unit_price=list_unit,
            discount_amount=line_total_discount if line_total_discount != Decimal("0.00") else None,
            credit_amount=credit_part,
            user_id=current_user.id,
            payment_method=pmethod,
            note=item.note,
            customer_id=cust_id,
            vehicle_plate=normalize_vehicle_plate(item.vehicle_plate or bulk_in.vehicle_plate),
            buyer_name=(item.buyer_name or bulk_in.buyer_name or "").strip() or None,
        )
        db.add(sale_rec)
        created_sales.append(sale_rec)

        if credit_part > Decimal("0.00") and cust_id is not None:
            credit_by_customer[cust_id] = to_decimal(
                credit_by_customer.get(cust_id, Decimal("0.00")) + credit_part
            )
            credit_count_by_customer[cust_id] = credit_count_by_customer.get(cust_id, 0) + 1
        if not new_payment_mode:
            cash_kasa_inflow = to_decimal(cash_kasa_inflow + (total_price - credit_part))

        if db_part.stock_quantity <= db_part.min_stock_alert:
            low_stock_alerts.append((db_part.name, db_part.stock_quantity))

    db.flush()
    receipt_ref = ", ".join(f"#{s.id}" for s in created_sales[:6])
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
        partial = new_payment_mode and record_method == "Karma"
        db.add(
            models.CustomerTransaction(
                customer_id=cust.id,
                transaction_type="BORCLANDIRMA",
                ledger_type="ONPAR",
                amount=debt_delta,
                description=(
                    f"Kısmi Tahsilat Kalanı Cariye Yazıldı (Fiş {receipt_ref}, Toplam {basket_total} TL)"
                    if partial
                    else f"Toplu Sepet Veresiye Satışı ({credit_count_by_customer[cid]} Kalem Ürün)"
                ),
            )
        )

    if new_payment_mode:
        for m, a in payment_splits:
            onpar_kasa = get_or_create_kasa(db, "ONPAR_KASA", for_update=True)
            onpar_kasa.balance = to_decimal(to_decimal(onpar_kasa.balance) + a)
            onpar_kasa.updated_at = now
            record_cash_transaction(
                db,
                kasa=onpar_kasa,
                direction="IN",
                amount=a,
                transaction_type="BULK_RETAIL_SALE",
                payment_method=m,
                reference_type="sale",
                reference_id=created_sales[0].id if created_sales else None,
                description=f"Toplu POS Satışı ({len(created_sales)} kalem, Fiş {receipt_ref}) - {m}",
                user_id=current_user.id,
                created_at=now,
            )
    elif cash_kasa_inflow > Decimal("0.00"):
        onpar_kasa = get_or_create_kasa(db, "ONPAR_KASA", for_update=True)
        onpar_kasa.balance = to_decimal(
            to_decimal(onpar_kasa.balance) + cash_kasa_inflow
        )
        onpar_kasa.updated_at = now
        bulk_method = next(
            (s.payment_method for s in created_sales if not _is_credit_method(s.payment_method)),
            "Nakit",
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
        f"Toplu satis yapildi: {len(created_sales)} kalem, Ara Toplam: {subtotal} TL, "
        f"Genel İskonto: {cart_discount} TL, Toplam: {basket_total} TL"
        + (
            f" | Ödeme: {', '.join(f'{m} {a}' for m, a in payment_splits)}; Cariye: {remainder} TL"
            if new_payment_mode
            else ""
        ),
        get_client_ip(req),
    )
    return created_sales


# Aynı ödeme yönteminin sahadaki farklı yazımları (tek seçim hepsini getirir)
_PAYMENT_METHOD_ALIASES: Tuple[Tuple[str, ...], ...] = (
    ("Havale/EFT", "Havale", "EFT", "Havale / EFT"),
    ("Açık Hesap", "Acik Hesap", "Veresiye"),
)


def _istanbul_day_start_utc(day: date) -> datetime:
    """Verilen günün TSİ 00:00 anının UTC karşılığı (10 Aralık 00:00 TSİ = 9 Aralık 21:00 UTC)."""
    return datetime.combine(day, time.min, tzinfo=ISTANBUL_TZ).astimezone(timezone.utc)


def _sale_history_query(db: Session, start_date: Optional[date], end_date: Optional[date]):
    """Silinmemiş satışlar; iki tarih de TSİ takvim günüdür ve aralığa dahildir."""
    if start_date and end_date and start_date > end_date:
        raise HTTPException(status_code=400, detail="Başlangıç tarihi bitiş tarihinden sonra olamaz.")
    q = db.query(models.SaleRecord).filter(models.SaleRecord.is_deleted == False)
    try:
        if start_date:
            q = q.filter(models.SaleRecord.sale_date >= _istanbul_day_start_utc(start_date))
        if end_date:
            q = q.filter(models.SaleRecord.sale_date < _istanbul_day_start_utc(end_date + timedelta(days=1)))
    except OverflowError:
        raise HTTPException(status_code=400, detail="Geçersiz tarih aralığı.")
    return q


def _sale_response(sale: models.SaleRecord, user: models.User) -> SaleResponse:
    item = SaleResponse.model_validate(sale)
    if not is_manager_or_owner(user):  # alış maliyeti yalnız Patron/Yönetici'ye gider
        item.unit_buy_price = None
    return item


def _sale_page(q, offset: int, limit: int, user: models.User) -> List[SaleResponse]:
    """Yeniden eskiye bir sayfa. Sepet kalemleri aynı anı taşıdığından sıra id ile sabitlenir."""
    rows = (
        q.options(joinedload(models.SaleRecord.work_order))
        .order_by(desc(models.SaleRecord.sale_date), desc(models.SaleRecord.id))
        .offset(offset)
        .limit(limit)
        .all()
    )
    return [_sale_response(r, user) for r in rows]


def _sale_search_filter(term: str):
    """Müşteri/alıcı adı, parça adı/kodu veya satış no (12, #12, FIS-00012)."""
    safe = sanitize_like_term(term)
    if not safe:
        return None
    pattern = f"%{safe}%"
    conditions = [
        models.SaleRecord.buyer_name.ilike(pattern),
        models.SaleRecord.part_name.ilike(pattern),
        models.SaleRecord.customer.has(
            or_(models.Customer.name.ilike(pattern), models.Customer.company_name.ilike(pattern))
        ),
        models.SaleRecord.spare_part.has(
            or_(models.SparePart.oem_code.ilike(pattern), models.SparePart.barcode.ilike(pattern))
        ),
    ]
    sale_id_text = cast(models.SaleRecord.id, String)
    receipt = re.fullmatch(r"(?:#|FIS-)0*([0-9]+)", safe, re.IGNORECASE)
    if receipt:
        conditions.append(sale_id_text == receipt.group(1))
    elif re.fullmatch(r"[0-9]+", safe):
        conditions.append(sale_id_text.ilike(pattern))
    return or_(*conditions)


def _payment_method_filter(method: str):
    if method.upper() == "TOROS_VIRMAN":
        return or_(
            models.SaleRecord.sale_type == "TOROS_VIRMAN",
            models.SaleRecord.payment_method == "TOROS_VIRMAN",
        )
    names = next((group for group in _PAYMENT_METHOD_ALIASES if method in group), (method,))
    return models.SaleRecord.payment_method.in_(names) & (models.SaleRecord.sale_type != "TOROS_VIRMAN")


@sales_router.get("/sales/history", response_model=List[SaleResponse])
@sales_router.get("/sales/history/", response_model=List[SaleResponse])
@sales_router.get("/api/sales/history", response_model=List[SaleResponse])
@sales_router.get("/api/sales/history/", response_model=List[SaleResponse])
def get_sale_history(
    response: Response,
    limit: int = Query(100, ge=1, le=500),
    plate: Optional[str] = Query(
        None,
        max_length=20,
        description="Araç plakasına göre filtre (boşluk/büyük-küçük harf duyarsız, kısmi eşleşme). Örn: 34ABC",
    ),
    start_date: Optional[date] = Query(None, description="TSİ başlangıç günü (dahil)"),
    end_date: Optional[date] = Query(None, description="TSİ bitiş günü (dahil)"),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Düz liste (eski istemciler). Filtreye uyan toplam kayıt sayısı `X-Total-Count` başlığındadır."""
    q = _sale_history_query(db, start_date, end_date)
    norm_plate = normalize_vehicle_plate(plate)
    if norm_plate:
        safe = sanitize_like_term(norm_plate)
        if safe:
            q = q.filter(models.SaleRecord.vehicle_plate.ilike(f"%{safe}%"))
    response.headers["X-Total-Count"] = str(q.count())
    return _sale_page(q, offset, limit, current_user)


@sales_router.get("/sales/history/paged", response_model=SaleHistoryPage)
@sales_router.get("/sales/history/paged/", response_model=SaleHistoryPage)
@sales_router.get("/api/sales/history/paged", response_model=SaleHistoryPage)
@sales_router.get("/api/sales/history/paged/", response_model=SaleHistoryPage)
def get_sale_history_paged(
    start_date: Optional[date] = Query(None, description="TSİ başlangıç günü (dahil)"),
    end_date: Optional[date] = Query(None, description="TSİ bitiş günü (dahil)"),
    plate: Optional[str] = Query(None, max_length=20, description="Plaka (kısmi, biçimden bağımsız)"),
    search: Optional[str] = Query(None, max_length=100, description="Müşteri, parça adı/kodu veya satış no"),
    payment_method: Optional[str] = Query(None, max_length=50, description="Örn: Nakit, Kredi Kartı, TOROS_VIRMAN"),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Satış defteri sayfası. Özet, sayfaya değil filtreye uyan BÜTÜN kayıtlara aittir."""
    q = _sale_history_query(db, start_date, end_date)
    # Dolu ama işe yarar karakter içermeyen filtre "filtre yok" sayılmaz; yoksa özet tüm defteri gösterirdi.
    if plate and plate.strip():
        safe_plate = sanitize_like_term(normalize_vehicle_plate(plate))
        q = q.filter(models.SaleRecord.vehicle_plate.ilike(f"%{safe_plate}%") if safe_plate else false())
    if search and search.strip():
        condition = _sale_search_filter(search.strip())
        q = q.filter(condition if condition is not None else false())
    if payment_method and payment_method.strip():
        q = q.filter(_payment_method_filter(payment_method.strip()))

    total, amount, discount = q.with_entities(
        func.count(models.SaleRecord.id),
        func.sum(models.SaleRecord.total_price),
        func.sum(models.SaleRecord.discount_amount),
    ).one()
    items = _sale_page(q, offset, limit, current_user)
    return SaleHistoryPage(
        items=items,
        total=total,
        limit=limit,
        offset=offset,
        has_more=offset + len(items) < total if items else False,
        summary=SaleHistorySummary(
            sale_count=total,
            total_amount=float(to_decimal(amount)),
            total_discount=float(to_decimal(discount)),
        ),
    )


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
        description="'url' verilirse bu ucun yetki isteyen adresini JSON döner, aksi halde PDF döner.",
    ),
    show_discount: Optional[bool] = Query(
        None, description="Belgede İskonto Satırını Göster (boş = ayar varsayılanı)"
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
        filename, pdf = generate_onpar_sale_receipt_pdf(
            db=db,
            sale_id=sale_id if not parsed_ids else None,
            sale_ids=parsed_ids,
            show_discount=show_discount,
        )
    except ValueError as ve:
        raise HTTPException(status_code=404, detail=str(ve))

    if response_format and response_format.lower() == "url":
        params = {}
        if parsed_ids:
            params["sale_ids"] = ",".join(map(str, parsed_ids))
        if show_discount is not None:
            params["show_discount"] = str(show_discount).lower()
        url = f"/api/sales/{sale_id}/receipt-pdf" + (f"?{urlencode(params)}" if params else "")
        return {"status": "success", "sale_id": sale_id, "pdf_url": url}

    return inline_pdf_response(filename, pdf)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _sale_for_change(db: Session, sale_id: int, user: models.User, not_found: str) -> models.SaleRecord:
    """Düzenlenecek/silinecek satışı kilitler; personel yalnız TSİ bugününün satışına dokunabilir."""
    manager = is_manager_or_owner(user)
    if not manager and (user.role or "").strip().lower() in ("mechanic", "usta"):
        raise HTTPException(status_code=403, detail="Satış kaydını düzenleme veya silme yetkiniz yok.")
    sale = (
        db.query(models.SaleRecord)
        .filter(models.SaleRecord.id == sale_id, models.SaleRecord.is_deleted == False)
        .with_for_update()
        .first()
    )
    if not sale:
        raise HTTPException(status_code=404, detail=not_found)
    if not manager:
        sold_at = sale.sale_date
        if sold_at is not None and sold_at.tzinfo is None:
            sold_at = sold_at.replace(tzinfo=timezone.utc)
        if sold_at is None or sold_at.astimezone(ISTANBUL_TZ).date() != _utc_now().astimezone(ISTANBUL_TZ).date():
            raise HTTPException(
                status_code=403,
                detail="Personel yalnız bugünün satışlarını düzenleyebilir veya silebilir. Yöneticinize başvurun.",
            )
    return sale


def _change_reason(reason: Optional[str], user: models.User) -> str:
    text = (reason or "").strip()
    if len(text) >= 3:
        return text
    if is_manager_or_owner(user):
        return text or "Belirtilmedi (eski istemci)"
    raise HTTPException(status_code=400, detail="Değişiklik/silme nedeni zorunludur (en az 3 karakter).")


def _audit_sale_change(
    db: Session, action: str, sale: models.SaleRecord, user: models.User, summary: str, reason: str,
    req: Optional[Request], now: datetime,
) -> None:
    """Denetim kaydı satışla aynı transaction'dadır: kayıt yazılamazsa değişiklik de olmaz."""
    db.add(
        models.AuditLog(
            user_id=user.id,
            action=action,
            entity_name="sales",
            entity_id=sale.id,
            details=f"{summary} | Neden: {reason} | Kullanıcı: {user.username} ({user.role})",
            ip_address=get_client_ip(req),
            created_at=now,
        )
    )


def _move_customer_balance(
    db: Session, customer: models.Customer, delta: Decimal, sale: models.SaleRecord, description: str
) -> None:
    if delta == Decimal("0.00"):
        return
    customer.onpar_balance = to_decimal(to_decimal(customer.onpar_balance) + delta)
    db.add(
        models.CustomerTransaction(
            customer_id=customer.id,
            transaction_type="BORCLANDIRMA" if delta > 0 else "IADE",
            ledger_type="ONPAR",
            amount=abs(delta),
            sale_id=sale.id,
            description=description,
        )
    )


@sales_router.put("/sales/{sale_id}", response_model=SaleResponse)
@sales_router.put("/sales/{sale_id}/", response_model=SaleResponse)
@sales_router.put("/api/sales/{sale_id}", response_model=SaleResponse)
@sales_router.put("/api/sales/{sale_id}/", response_model=SaleResponse)
def update_sale(
    sale_id: int,
    sale_in: SaleUpdate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
    req: Request = None,
):
    """Satışı düzenler; stok, kasa/cari farkı ve denetim kaydı tek transaction'da yazılır."""
    sale = _sale_for_change(db, sale_id, current_user, "Guncellenecek satis bulunamadi.")
    if is_toros_virman_sale(sale):
        raise HTTPException(
            status_code=400,
            detail="Toros Tamirhane virman satışı doğrudan düzenlenemez; stok ve kasa bütünlüğü iş emri üzerinden korunmaktadır.",
        )
    old_method = (sale.payment_method or "Nakit").strip()
    if old_method.lower().startswith("karma"):
        raise HTTPException(
            status_code=400,
            detail="Karma/kısmi ödemeli satış bu ekrandan düzenlenemez; 'Tutar Düzelt' veya iptal kullanın.",
        )
    reason = _change_reason(sale_in.reason, current_user)
    new_method = (sale_in.payment_method or old_method).strip()
    if new_method.lower().startswith("karma") or new_method.upper() == "TOROS_VIRMAN":
        raise HTTPException(status_code=400, detail="Satış bu ödeme yöntemine çevrilemez.")
    new_is_credit = _is_credit_method(new_method)
    old_customer_id = sale.customer_id
    new_customer_id = sale_in.customer_id if sale_in.customer_id is not None else old_customer_id
    if new_is_credit and not new_customer_id:
        raise HTTPException(status_code=400, detail="Açık Hesap satışı için müşteri seçilmelidir.")

    now = _utc_now()
    old_qty, new_qty = sale.quantity, sale_in.quantity
    old_unit = to_decimal(sale.unit_price)
    new_unit = to_decimal(sale_in.unit_price) if sale_in.unit_price is not None else old_unit
    old_total = new_total = to_decimal(sale.total_price)
    if (new_qty, new_unit) != (old_qty, old_unit):
        new_total = to_decimal(
            max(Decimal("0.00"), new_unit * Decimal(new_qty) - to_decimal(sale.discount_amount))
        )
        if new_total * old_qty < old_total * new_qty:  # adet başına net tutar düştü
            enforce_discount_policy(
                db, current_user,
                gross=to_decimal(to_decimal(sale.list_unit_price or old_unit) * Decimal(new_qty)),
                net=new_total,
                cost=to_decimal(to_decimal(sale.unit_buy_price) * Decimal(new_qty)),
                allow_below_cost=bool(sale_in.allow_below_cost),
            )

    old_portion = _sale_credit_portion(sale)
    old_credit = old_portion if old_customer_id else Decimal("0.00")
    old_cash = max(Decimal("0.00"), to_decimal(old_total - old_portion))
    new_credit = new_total if new_is_credit else Decimal("0.00")
    new_cash = to_decimal(new_total - new_credit)

    # Önce bütün satırlar kilitlenip doğrulanır (parça → cari → kasa), sonra yazılır.
    part = None
    if new_qty != old_qty and sale.spare_part_id:
        part = (
            db.query(models.SparePart)
            .filter(models.SparePart.id == sale.spare_part_id)
            .with_for_update()
            .first()
        )
        if part and part.stock_quantity < new_qty - old_qty:
            raise HTTPException(
                status_code=400,
                detail=f"Yetersiz stok! Eklemek istediğiniz miktar için stokta yeterli ürün yok. Kalan stok: {part.stock_quantity}",
            )
    customer_ids = set()
    if old_credit > 0:
        customer_ids.add(old_customer_id)
    if new_is_credit:
        customer_ids.add(new_customer_id)
    customers = {
        c.id: c
        for c in db.query(models.Customer)
        .filter(models.Customer.id.in_(customer_ids))
        .order_by(models.Customer.id)
        .with_for_update()
        .all()
    } if customer_ids else {}
    if new_is_credit and (new_customer_id not in customers or customers[new_customer_id].is_deleted):
        raise HTTPException(status_code=404, detail="Müşteri bulunamadı.")

    if part:
        part.stock_quantity -= new_qty - old_qty
        part.updated_at = now

    text = f"Satış Düzenleme (Fiş #{sale.id}): {sale.part_name} x{new_qty}"
    if new_is_credit and old_customer_id == new_customer_id:
        _move_customer_balance(db, customers[new_customer_id], to_decimal(new_credit - old_credit), sale, text)
    else:
        if old_credit > 0 and old_customer_id in customers:
            _move_customer_balance(db, customers[old_customer_id], -old_credit, sale, text)
        if new_is_credit:
            _move_customer_balance(db, customers[new_customer_id], new_credit, sale, text)

    if old_method == new_method:
        cash_moves = [(to_decimal(new_cash - old_cash), new_method)]
    else:
        cash_moves = [(-old_cash, old_method), (new_cash, new_method)]
    for amount, method in cash_moves:
        if amount == Decimal("0.00"):
            continue
        onpar_kasa = get_or_create_kasa(db, "ONPAR_KASA", for_update=True)
        onpar_kasa.balance = to_decimal(to_decimal(onpar_kasa.balance) + amount)
        onpar_kasa.updated_at = now
        record_cash_transaction(
            db,
            kasa=onpar_kasa,
            direction="IN" if amount > 0 else "OUT",
            amount=abs(amount),
            transaction_type="SALE_EDIT",
            payment_method=method,
            reference_type="sale",
            reference_id=sale.id,
            description=text,
            user_id=current_user.id,
            created_at=now,
        )
        db.flush()  # sonraki kilitli okuma güncel bakiyeyi görsün

    old_values = (sale.vehicle_plate, sale.buyer_name, sale.note)
    sale.quantity = new_qty
    sale.unit_price = new_unit
    sale.total_price = new_total
    sale.customer_id = new_customer_id
    sale.payment_method = new_method
    sale.credit_amount = new_credit
    sale.note = sale_in.note
    if sale_in.vehicle_plate is not None:
        sale.vehicle_plate = normalize_vehicle_plate(sale_in.vehicle_plate)
    if sale_in.buyer_name is not None:
        sale.buyer_name = sale_in.buyer_name.strip() or None

    changes = [
        f"{label}: {old if old not in (None, '') else '-'} → {new if new not in (None, '') else '-'}"
        for label, old, new in (
            ("Adet", old_qty, new_qty),
            ("Birim fiyat", old_unit, new_unit),
            ("Tutar", old_total, new_total),
            ("Ödeme", old_method, new_method),
            ("Cari no", old_customer_id, new_customer_id),
            ("Plaka", old_values[0], sale.vehicle_plate),
            ("Müşteri", old_values[1], sale.buyer_name),
            ("Not", old_values[2], sale.note),
        )
        if (old or None) != (new or None)
    ]
    _audit_sale_change(
        db, "UPDATE", sale, current_user,
        f"Satış #{sale.id} düzenlendi ({sale.part_name}) | {' | '.join(changes) or 'Değer değişmedi'}",
        reason, req, now,
    )
    db.commit()
    db.refresh(sale)
    return _sale_response(sale, current_user)


@sales_router.delete("/sales/{sale_id}")
@sales_router.delete("/sales/{sale_id}/")
@sales_router.delete("/api/sales/{sale_id}")
@sales_router.delete("/api/sales/{sale_id}/")
def delete_sale(
    sale_id: int,
    reason: Optional[str] = Query(None, max_length=500, description="Silme nedeni (personelde zorunlu)"),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
    req: Request = None,
):
    """Satışı iptal eder (soft-delete); stok, kasa/cari iadesi ve denetim kaydı tek transaction'da yazılır."""
    sale = _sale_for_change(db, sale_id, current_user, "Silinecek aktif satis bulunamadi.")
    if is_toros_virman_sale(sale):
        raise HTTPException(
            status_code=400,
            detail="Toros Tamirhane virman satışı doğrudan silinemez; stok ve kasa bütünlüğü iş emri üzerinden korunmaktadır.",
        )

    change_reason = _change_reason(reason, current_user)
    now = _utc_now()
    sale_total = to_decimal(sale.total_price)
    credit_part = _sale_credit_portion(sale)
    cash_part = max(Decimal("0.00"), to_decimal(sale_total - credit_part))
    is_credit = credit_part > Decimal("0.00")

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
                to_decimal(cust.onpar_balance) - credit_part
            )
            db.add(
                models.CustomerTransaction(
                    customer_id=cust.id,
                    transaction_type="IADE",
                    ledger_type="ONPAR",
                    amount=credit_part,
                    sale_id=sale.id,
                    description=f"Satış İptali / İade (Fiş #{sale.id}): {sale.part_name} x{sale.quantity}",
                )
            )
    elif is_credit:
        cash_part = sale_total
    if cash_part > Decimal("0.00"):
        onpar_kasa = get_or_create_kasa(db, "ONPAR_KASA", for_update=True)
        onpar_kasa.balance = to_decimal(to_decimal(onpar_kasa.balance) - cash_part)
        onpar_kasa.updated_at = now
        record_cash_transaction(
            db,
            kasa=onpar_kasa,
            direction="OUT",
            amount=cash_part,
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
    _audit_sale_change(
        db, "DELETE", sale, current_user,
        f"Satış #{sale.id} iptal edildi ({sale.part_name}) | Adet: {sale.quantity} → 0 | "
        f"Tutar: {sale_total} → 0.00 | Ödeme: {sale.payment_method}",
        change_reason, req, now,
    )
    db.commit()
    return {
        "status": "success",
        "message": "Satis fişi iptal edildi, stok ve bakiye/kasa iade edildi.",
    }


@sales_router.post("/sales/{sale_id}/adjust", response_model=SaleResponse)
@sales_router.post("/sales/{sale_id}/adjust/", response_model=SaleResponse)
@sales_router.post("/api/sales/{sale_id}/adjust", response_model=SaleResponse)
@sales_router.post("/api/sales/{sale_id}/adjust/", response_model=SaleResponse)
def adjust_sale_total(
    sale_id: int,
    adj_in: SaleAdjustRequest,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_admin),
    req: Request = None,
):
    """Patron: Tamamlanmış satışın tutarını sonradan düzeltir (iskonto/yuvarlama).

    Fark önce cari (Açık Hesap) kısmından, kalan kasadan düşülür/eklenir; Audit Log'a eski/yeni
    tutar ve açıklama yazılır. Stok değişmez.
    """
    sale = (
        db.query(models.SaleRecord)
        .filter(models.SaleRecord.id == sale_id, models.SaleRecord.is_deleted == False)
        .with_for_update()
        .first()
    )
    if not sale:
        raise HTTPException(status_code=404, detail="Düzeltilecek satış bulunamadı.")
    if is_toros_virman_sale(sale):
        raise HTTPException(
            status_code=400,
            detail="Toros virman satışının tutarı iş emri üzerinden düzeltilir.",
        )
    now = datetime.now(timezone.utc)
    old_total = to_decimal(sale.total_price)
    new_total = to_decimal(adj_in.new_total)
    diff = to_decimal(new_total - old_total)
    if diff == Decimal("0.00"):
        return sale
    credit = _sale_credit_portion(sale)
    credit_delta = Decimal("0.00")
    cash_delta = Decimal("0.00")
    if diff < Decimal("0.00"):
        reduce = -diff
        from_credit = min(credit, reduce) if sale.customer_id else Decimal("0.00")
        credit_delta = -from_credit
        cash_delta = -to_decimal(reduce - from_credit)
    else:
        if credit > Decimal("0.00") and sale.customer_id:
            credit_delta = diff
        else:
            cash_delta = diff

    if credit_delta != Decimal("0.00"):
        cust = (
            db.query(models.Customer)
            .filter(models.Customer.id == sale.customer_id)
            .with_for_update()
            .first()
        )
        if cust:
            cust.onpar_balance = to_decimal(to_decimal(cust.onpar_balance) + credit_delta)
            db.add(
                models.CustomerTransaction(
                    customer_id=cust.id,
                    transaction_type="IADE" if credit_delta < 0 else "BORCLANDIRMA",
                    ledger_type="ONPAR",
                    amount=abs(credit_delta),
                    description=(
                        f"Satış Tutar Düzeltme (Fiş #{sale.id}): {old_total} -> {new_total} TL | "
                        f"{adj_in.note.strip()}"
                    ),
                )
            )
        sale.credit_amount = to_decimal(credit + credit_delta)
    if cash_delta != Decimal("0.00"):
        onpar_kasa = get_or_create_kasa(db, "ONPAR_KASA", for_update=True)
        onpar_kasa.balance = to_decimal(to_decimal(onpar_kasa.balance) + cash_delta)
        onpar_kasa.updated_at = now
        record_cash_transaction(
            db,
            kasa=onpar_kasa,
            direction="IN" if cash_delta > 0 else "OUT",
            amount=abs(cash_delta),
            transaction_type="SALE_PRICE_ADJUST",
            payment_method=sale.payment_method or "Nakit",
            reference_type="sale",
            reference_id=sale.id,
            description=f"Satış Tutar Düzeltme (Fiş #{sale.id}): {old_total} -> {new_total} TL",
            user_id=current_user.id,
            created_at=now,
        )
        if sale.credit_amount is None:
            sale.credit_amount = credit
    sale.total_price = new_total
    sale.discount_amount = to_decimal(to_decimal(sale.discount_amount) - diff)
    if sale.list_unit_price is None:
        sale.list_unit_price = to_decimal(sale.unit_price)
    db.commit()
    db.refresh(sale)
    log_audit_trail(
        db,
        "SALE_TOTAL_ADJUSTED",
        "sales",
        current_user.id,
        sale.id,
        {
            "sale_id": sale.id,
            "old_total": str(old_total),
            "new_total": str(new_total),
            "credit_delta": str(credit_delta),
            "cash_delta": str(cash_delta),
            "note": adj_in.note.strip(),
        },
        get_client_ip(req),
    )
    return sale
