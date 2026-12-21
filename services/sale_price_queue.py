"""
On-Par ERP - Satış Fiyatı Güncelleme Merkezi (Faz 3)

Kurallar:
  - Satış fiyatı yalnız kullanıcının onayladığı değerle değişir; 0 TL ve altı hiçbir yolda yazılmaz.
  - KDV: maliyetin esası, o alışın geldiği faturadan okunur. Öneri, marj ve zarar kontrolü maliyet satış fiyatının
    KDV esasına çevrildikten SONRA yapılır. Esası karışmış ortalama maliyet kullanılmaz (son alışa düşülür).
  - Bir ürünün birden çok PENDING kaydı olabilir (her fatura bir kayıt). En yenisi gösterilir; karar hepsini kapatır.
  - Marj = (satış - maliyet) / maliyet.
  - Fonksiyonlar commit ETMEZ; çağıranın transaction'ına katılır. Kilit sırası: önce parça, sonra kuyruk.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal
from typing import Any, Dict, Iterable, List, Optional, Tuple

from sqlalchemy import func
from sqlalchemy.orm import Session, joinedload
from sqlalchemy.orm.attributes import set_committed_value

import models
from models import to_decimal
from services import agent_learning as al
from services.invoice_import import default_cost_includes_vat
from services.price_history import record_price_change

ZERO = Decimal("0")
DEFAULT_VAT_RATE = Decimal("20")
DEFAULT_MARGIN_PERCENT = Decimal("30")
DEFAULT_MARGIN_SETTING = "default_sale_margin_percent"
# Kasada ve fişte KDV ayrıca eklenmez: satış fiyatı müşterinin ödediği, KDV dahil tutardır.
SALE_VAT_SETTING = "sale_price_includes_vat"
MAX_PRICE = Decimal("99999999.99")  # Numeric(10, 2)

Queue = models.SalePriceUpdateQueue


class QueueError(Exception):
    """İş kuralı reddi; router HTTP yanıtına çevirir."""

    def __init__(self, status_code: int, message: str, **extra: Any):
        super().__init__(message)
        self.status_code = status_code
        self.detail = {"message": message, **extra}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _setting(db: Session, key: str) -> Optional[str]:
    return db.query(models.AppSetting.value).filter(models.AppSetting.key == key).scalar()


def sale_price_includes_vat(db: Session) -> bool:
    return _setting(db, SALE_VAT_SETTING) != "0"


def default_margin(db: Session) -> Decimal:
    value = to_decimal(_setting(db, DEFAULT_MARGIN_SETTING))
    return value if value > 0 else DEFAULT_MARGIN_PERCENT


# ---------------------------------------------------------------------------
# Hesap
# ---------------------------------------------------------------------------
def round_price(price: Decimal, step: Optional[int], cost: Optional[Decimal]) -> Decimal:
    """En yakın kuruşa / 5 TL / 10 TL katına yuvarlar; yuvarlama fiyatı 0'a veya maliyetin altına indirmez."""
    if not step:
        return to_decimal(price)
    unit = Decimal(step)
    rounded = (price / unit).quantize(Decimal("1"), rounding=ROUND_HALF_UP) * unit
    if rounded <= 0 or (cost is not None and rounded < cost <= price):
        rounded = (price / unit).quantize(Decimal("1"), rounding=ROUND_CEILING) * unit
    return to_decimal(rounded)


def margin_percent(price: Optional[Decimal], cost: Optional[Decimal]) -> Optional[Decimal]:
    if not price or not cost or price <= 0 or cost <= 0:
        return None
    return to_decimal((price - cost) * 100 / cost)


@dataclass(frozen=True)
class Cost:
    """Kayıtlı maliyet ve KDV esası."""
    amount: Decimal
    includes_vat: bool
    vat_rate: Decimal

    def on_basis(self, includes_vat: bool) -> Optional[Decimal]:
        """Yuvarlanmamış maliyet; bilinmiyorsa (0) None."""
        if self.amount <= 0:
            return None
        if self.includes_vat == includes_vat:
            return self.amount
        factor = 1 + self.vat_rate / 100
        return self.amount * factor if includes_vat else self.amount / factor


@dataclass(frozen=True)
class _Purchase:
    invoice_id: int
    cost: Cost
    new_avg: Optional[Decimal]


def _purchases(db: Session, part_ids: Iterable[int], fallback_vat: bool) -> Dict[int, List[_Purchase]]:
    """Parçaların geri alınmamış bedelli alışları, eskiden yeniye."""
    item, inv = models.PurchaseInvoiceItem, models.PurchaseInvoice
    rows = (
        db.query(item.spare_part_id, inv.id, item.applied_cost, inv.cost_includes_vat, item.vat_rate, item.new_avg_purchase_cost)
        .join(inv, inv.id == item.invoice_id)
        .filter(item.spare_part_id.in_(set(part_ids)), inv.status == "APPROVED", item.applied_cost > 0)
        .order_by(inv.approved_at, inv.id, item.line_no).all()
    )
    out: Dict[int, List[_Purchase]] = {}
    for part_id, invoice_id, cost, with_vat, rate, avg in rows:
        basis = Cost(to_decimal(cost), fallback_vat if with_vat is None else with_vat, to_decimal(rate))
        out.setdefault(part_id, []).append(_Purchase(invoice_id, basis, None if avg is None else to_decimal(avg)))
    return out


def _average_is_mixed(purchases: List[_Purchase]) -> bool:
    """Ortalamaya giren alışlar farklı KDV esasındaysa True. Stok sıfırken yapılan alış ortalamayı baştan başlatır."""
    start = max((i for i, p in enumerate(purchases) if p.new_avg == p.cost.amount), default=0)
    return len({p.cost.includes_vat for p in purchases[start:]}) > 1


@dataclass
class Pricing:
    """Bir kuyruk satırının satış fiyatı KDV esasına çevrilmiş maliyetleri ve önerisi."""
    row: models.SalePriceUpdateQueue
    part: models.SparePart
    recorded: Cost                      # veritabanındaki son alış
    old_cost: Optional[Decimal]         # mevcut satış fiyatının dayandığı alış
    old_buy_price: Optional[Decimal]    # aynısı, kayıtlı haliyle
    new_cost: Optional[Decimal]
    avg_cost: Optional[Decimal]
    unit_cost: Optional[Decimal]        # seçilen baz maliyet
    base_cost: str
    category_margin: Optional[Decimal]
    category_samples: int
    warnings: List[str] = field(default_factory=list)
    suggestion: Optional[Decimal] = None
    suggestion_mode: Optional[str] = None

    @property
    def sell_price(self) -> Decimal:
        return to_decimal(self.part.sell_price)

    @property
    def is_zero_price(self) -> bool:
        return self.sell_price <= 0

    def below_cost(self, price: Decimal) -> bool:
        return self.unit_cost is not None and price < to_decimal(self.unit_cost)

    @property
    def is_loss_risk(self) -> bool:
        return not self.is_zero_price and self.below_cost(self.sell_price)


def _history_of(row: models.SalePriceUpdateQueue, purchases: List[_Purchase], fallback: Cost) -> Tuple[Cost, Cost]:
    """Kuyruk satırının (eski alış, yeni alış) değerleri, kendi KDV esaslarıyla."""
    index = next((i for i, p in enumerate(purchases) if p.invoice_id == row.invoice_id), None)
    basis = purchases[index].cost if index is not None else fallback
    old_amount, new_amount = to_decimal(row.old_buy_price), to_decimal(row.new_buy_price)
    # Eski alış önceki bir faturadan geldiyse onun esası geçerlidir; fatura öncesi kayıtların esası bilinmez,
    # bu faturayla aynı kabul edilir.
    earlier = purchases[:index] if index is not None else purchases
    previous = next((p.cost for p in reversed(earlier) if p.cost.amount == old_amount), basis)
    return (Cost(old_amount, previous.includes_vat, previous.vat_rate), Cost(new_amount, basis.includes_vat, basis.vat_rate))


def evaluate(db: Session, groups: List[List[models.SalePriceUpdateQueue]], base_cost: str = "LAST") -> List[Pricing]:
    """Her grup bir ürünün PENDING satırlarıdır (eskiden yeniye); sonuç en yeni satır içindir."""
    if not groups:
        return []
    sale_vat, fallback_vat = sale_price_includes_vat(db), default_cost_includes_vat(db)
    purchases = _purchases(db, [g[-1].spare_part_id for g in groups], fallback_vat)
    categories = al.category_margins(db, [g[-1].spare_part.category for g in groups])
    out = []
    for group in groups:
        row, part = group[-1], group[-1].spare_part
        bought = purchases.get(part.id, [])
        basis = bought[-1].cost if bought else Cost(ZERO, fallback_vat, DEFAULT_VAT_RATE)
        last = to_decimal(part.last_purchase_price)
        recorded = Cost(last if last > 0 else to_decimal(part.buy_price), basis.includes_vat, basis.vat_rate)
        new_cost = recorded.on_basis(sale_vat)
        warnings = []

        avg_cost = Cost(to_decimal(part.avg_purchase_cost), basis.includes_vat, basis.vat_rate).on_basis(sale_vat)
        if avg_cost is not None and _average_is_mixed(bought):
            avg_cost = None
            warnings.append("Ortalama maliyette KDV dahil ve hariç alışlar karışmış; son alış kullanılır.")
        used = "AVG" if base_cost == "AVG" and avg_cost is not None else "LAST"

        # Mevcut satış fiyatı hangi alışa göre konmuştu? Fiyat hâlâ kuyruğa girdiği andaki gibiyse ilk bekleyen
        # kaydın eski alışı; sonradan elle değiştirildiyse yeni alış (marj ikinci kez eklenmez).
        anchor = next((r for r in group if to_decimal(r.current_sell_price) == to_decimal(part.sell_price)), None)
        if anchor is not None:
            old = _history_of(anchor, bought, recorded)[0]
            old_cost, old_buy = old.on_basis(sale_vat), old.amount
        else:
            old_cost, old_buy = new_cost, recorded.amount
            warnings.append("Satış fiyatı kuyruğa girdikten sonra değiştirilmiş; marj yeni alışa göre hesaplandı.")
        if new_cost is None:
            warnings.append("Alış maliyeti bilinmiyor; öneri ve marj hesaplanamaz.")
        median, samples = categories.get(part.category, (None, 0))
        out.append(Pricing(
            row=row, part=part, recorded=recorded, old_cost=old_cost, old_buy_price=old_buy, new_cost=new_cost,
            avg_cost=avg_cost, unit_cost=avg_cost if used == "AVG" else new_cost, base_cost=used,
            category_margin=median, category_samples=samples, warnings=warnings,
        ))
    return out


def suggest(
    p: Pricing, general_margin: Decimal, mode: str = "KEEP_MARGIN", percent: Optional[Decimal] = None,
    round_to: Optional[int] = None,
) -> None:
    """p.suggestion / p.suggestion_mode değerlerini doldurur.

    Öncelik: istenen mod; yoksa ürünün kendi marjı; o da yoksa (0 TL ürün) kategori medyanı; o da yoksa genel varsayılan.
    """
    p.suggestion = p.suggestion_mode = None
    if p.unit_cost is None:
        return
    learned = p.category_margin if p.category_margin is not None and p.category_margin > 0 else None
    keeps = p.old_cost is not None and not p.is_zero_price
    if keeps and p.sell_price < p.old_cost:
        keeps = False  # zararına satılan fiyatın marjı korunmaz
        if mode != "FIXED":
            p.warnings.append("Mevcut fiyat eski alışın da altında; mevcut marj korunmadı.")
    if mode == "FIXED":
        used, factor = "FIXED", 1 + percent / 100
    elif learned is not None and (mode == "CATEGORY" or not keeps):
        used, factor = "CATEGORY", 1 + learned / 100
    elif keeps:
        used, factor = "KEEP_MARGIN", p.sell_price / p.old_cost
    else:
        used, factor = "DEFAULT", 1 + general_margin / 100
    price = round_price(p.unit_cost * factor, round_to, to_decimal(p.unit_cost))
    if ZERO < price <= MAX_PRICE:
        p.suggestion, p.suggestion_mode = price, used


# ---------------------------------------------------------------------------
# Liste
# ---------------------------------------------------------------------------
def _pending_query(db: Session, *entities):
    return (
        db.query(*(entities or (Queue,))).select_from(Queue)
        .join(models.SparePart, models.SparePart.id == Queue.spare_part_id)
        .filter(Queue.status == "PENDING", models.SparePart.is_deleted.isnot(True))
    )


def _grouped(rows: Iterable[models.SalePriceUpdateQueue]) -> List[List[models.SalePriceUpdateQueue]]:
    groups: Dict[int, List[models.SalePriceUpdateQueue]] = {}
    for row in sorted(rows, key=lambda r: r.id):
        groups.setdefault(row.spare_part_id, []).append(row)
    return list(groups.values())


def pending_count(db: Session) -> int:
    return _pending_query(db, func.count(func.distinct(Queue.spare_part_id))).scalar() or 0


def _f(value: Optional[Decimal]) -> Optional[float]:
    return None if value is None else float(to_decimal(value))


def _invoices(db: Session, rows: Iterable[models.SalePriceUpdateQueue]) -> Dict[int, models.PurchaseInvoice]:
    ids = {r.invoice_id for r in rows if r.invoice_id}
    if not ids:
        return {}
    return {i.id: i for i in db.query(models.PurchaseInvoice).filter(models.PurchaseInvoice.id.in_(ids)).all()}


def _common(row: models.SalePriceUpdateQueue, invoices: Dict[int, models.PurchaseInvoice]) -> Dict[str, Any]:
    part, inv = row.spare_part, invoices.get(row.invoice_id)
    return {
        "id": row.id, "status": row.status, "source": row.source, "reason": row.reason,
        "spare_part_id": part.id, "name": part.name, "brand": part.brand, "oem_code": part.oem_code,
        "barcode": part.barcode, "category": part.category, "stock_quantity": part.stock_quantity,
        "invoice_id": row.invoice_id, "invoice_no": inv.invoice_no if inv else None,
        "supplier_name": inv.supplier_name if inv else None,
        "created_at": row.created_at, "reviewed_at": row.reviewed_at,
        "applied_sell_price": _f(row.applied_sell_price),
    }


def _change(old: Optional[Decimal], new: Optional[Decimal]) -> Optional[float]:
    return _f((new - old) * 100 / old) if old and new else None


def pricing_json(p: Pricing, invoices: Dict[int, models.PurchaseInvoice]) -> Dict[str, Any]:
    return {
        **_common(p.row, invoices),
        "old_cost": _f(p.old_cost), "new_cost": _f(p.new_cost), "avg_cost": _f(p.avg_cost),
        "unit_cost": _f(p.unit_cost), "base_cost_used": p.base_cost,
        "cost_change_percent": _change(p.old_cost, p.new_cost),
        # Kayıttaki ham maliyet ve esası; yukarıdaki tutarlar satış fiyatının KDV esasına çevrilmiştir.
        "recorded_cost": _f(p.recorded.amount), "cost_includes_vat": p.recorded.includes_vat,
        "vat_rate": _f(p.recorded.vat_rate),
        "current_sell_price": _f(p.sell_price),
        "current_margin_percent": _f(margin_percent(p.sell_price, p.old_cost)),
        "margin_after_cost_percent": _f(margin_percent(p.sell_price, p.unit_cost)),
        "suggested_sale_price": _f(p.suggestion), "suggestion_mode": p.suggestion_mode,
        "category_margin_percent": _f(p.category_margin), "category_sample_count": p.category_samples,
        "is_zero_price": p.is_zero_price, "is_loss_risk": p.is_loss_risk, "warnings": p.warnings,
    }


def _closed_json(
    row: models.SalePriceUpdateQueue, purchases: List[_Purchase], invoices: Dict[int, models.PurchaseInvoice],
    sale_vat: bool, fallback: Cost,
) -> Dict[str, Any]:
    """Kapanmış kayıt: karar anındaki değerler (parçanın bugünkü fiyatı değil)."""
    old, new = _history_of(row, purchases, fallback)
    old_cost, new_cost = old.on_basis(sale_vat), new.on_basis(sale_vat)
    sell = to_decimal(row.current_sell_price)
    return {
        **_common(row, invoices),
        "old_cost": _f(old_cost), "new_cost": _f(new_cost), "unit_cost": _f(new_cost), "base_cost_used": "LAST",
        "cost_change_percent": _change(old_cost, new_cost),
        "recorded_cost": _f(new.amount), "cost_includes_vat": new.includes_vat, "vat_rate": _f(new.vat_rate),
        "current_sell_price": _f(sell), "current_margin_percent": _f(margin_percent(sell, old_cost)),
        "margin_after_cost_percent": _f(margin_percent(sell, new_cost)),
        "suggested_sale_price": _f(row.suggested_sell_price), "is_zero_price": sell <= 0, "is_loss_risk": False,
        "warnings": [],
    }


def list_queue(
    db: Session, *, status: str = "PENDING", filter_: Optional[str] = None, invoice_id: Optional[int] = None,
    base_cost: str = "LAST", limit: int = 500, offset: int = 0,
) -> Dict[str, Any]:
    sale_vat, margin = sale_price_includes_vat(db), default_margin(db)
    pending = evaluate(db, _grouped(_pending_query(db).options(joinedload(Queue.spare_part)).all()), base_cost)
    counts = {
        "pending": len(pending),
        "zero_price": sum(p.is_zero_price for p in pending),
        "loss_risk": sum(p.is_loss_risk for p in pending),
    }
    pending_invoices = _invoices(db, [p.row for p in pending])
    if status == "PENDING":
        shown = [
            p for p in pending
            if (filter_ != "ZERO_PRICE" or p.is_zero_price) and (filter_ != "LOSS_RISK" or p.is_loss_risk)
            and (invoice_id is None or p.row.invoice_id == invoice_id)
        ]
        shown.sort(key=lambda p: p.row.id, reverse=True)
        total, shown = len(shown), shown[offset:offset + limit]
        for p in shown:
            suggest(p, margin)
        items = [pricing_json(p, pending_invoices) for p in shown]
    else:
        query = db.query(Queue).filter(Queue.status == status)
        if filter_ == "ZERO_PRICE":
            query = query.filter(func.coalesce(Queue.current_sell_price, 0) <= 0)
        if invoice_id is not None:
            query = query.filter(Queue.invoice_id == invoice_id)
        total = query.count()
        rows = (
            query.options(joinedload(Queue.spare_part))
            .order_by(Queue.reviewed_at.desc(), Queue.id.desc()).offset(offset).limit(limit).all()
        )
        fallback_vat = default_cost_includes_vat(db)
        purchases = _purchases(db, [r.spare_part_id for r in rows], fallback_vat)
        invoices, fallback = _invoices(db, rows), Cost(ZERO, fallback_vat, DEFAULT_VAT_RATE)
        items = [_closed_json(r, purchases.get(r.spare_part_id, []), invoices, sale_vat, fallback) for r in rows]
    return {
        "items": items, "total": total, "counts": counts, "sale_price_includes_vat": sale_vat,
        "default_margin_percent": _f(margin), "min_category_samples": al.MIN_CATEGORY_SAMPLES,
        "invoices": [
            {"id": i.id, "invoice_no": i.invoice_no, "supplier_name": i.supplier_name}
            for i in sorted(pending_invoices.values(), key=lambda i: i.id, reverse=True)
        ],
    }


def suggest_for(
    db: Session, ids: List[int], base_cost: str, mode: str, percent: Optional[Decimal], round_to: Optional[int]
) -> List[Dict[str, Any]]:
    """Seçilen bekleyen satırlar için öneriyi yeniden hesaplar; hiçbir şey yazmaz."""
    wanted = set(ids)
    part_ids = {p for (p,) in _pending_query(db, Queue.spare_part_id).filter(Queue.id.in_(wanted))}
    rows = _pending_query(db).filter(Queue.spare_part_id.in_(part_ids)).options(joinedload(Queue.spare_part)).all()
    priced = evaluate(db, [g for g in _grouped(rows) if g[-1].id in wanted], base_cost)
    margin = default_margin(db)
    for p in priced:
        suggest(p, margin, mode, percent, round_to)
    invoices = _invoices(db, [p.row for p in priced])
    return [pricing_json(p, invoices) for p in priced]


# ---------------------------------------------------------------------------
# Yazma
# ---------------------------------------------------------------------------
def _audit(db: Session, user_id: int, action: str, entity_id: Optional[int], details: str) -> None:
    db.add(models.AuditLog(
        user_id=user_id, action=action, entity_name="sale_price_update_queue", entity_id=entity_id, details=details,
    ))


def _lock_parts(db: Session, part_ids: Iterable[int]) -> Dict[int, models.SparePart]:
    rows = (
        db.query(models.SparePart).filter(models.SparePart.id.in_(set(part_ids))).order_by(models.SparePart.id)
        .populate_existing().with_for_update().all()
    )
    return {p.id: p for p in rows}


def _lock_pending(db: Session, ids: Iterable[int]) -> Dict[int, List[models.SalePriceUpdateQueue]]:
    """Verilen satırların parçalarını ve o parçaların bütün PENDING satırlarını kilitler: {parça: satırlar}."""
    part_ids = {p for (p,) in db.query(Queue.spare_part_id).filter(Queue.id.in_(set(ids)))}
    if not part_ids:
        return {}
    parts = _lock_parts(db, part_ids)
    rows = (
        db.query(Queue).filter(Queue.spare_part_id.in_(parts), Queue.status == "PENDING").order_by(Queue.id)
        .populate_existing().with_for_update().all()
    )
    for row in rows:
        set_committed_value(row, "spare_part", parts[row.spare_part_id])  # ikinci (kilitsiz) sorgu atılmasın
    return {g[0].spare_part_id: g for g in _grouped(rows)}


def add_manual(db: Session, part_id: int, user_id: int) -> Tuple[models.SalePriceUpdateQueue, bool]:
    """(kuyruk satırı, zaten bekliyordu mu)"""
    part = _lock_parts(db, [part_id]).get(part_id)
    if part is None or part.is_deleted:
        raise QueueError(404, "Ürün bulunamadı.")
    existing = (
        db.query(Queue).filter(Queue.spare_part_id == part_id, Queue.status == "PENDING").order_by(Queue.id.desc()).first()
    )
    if existing is not None:
        return existing, True
    last = to_decimal(part.last_purchase_price)
    cost = last if last > 0 else to_decimal(part.buy_price)
    row = Queue(
        spare_part_id=part_id, source="MANUAL", reason="MANUAL", old_buy_price=cost, new_buy_price=cost,
        avg_purchase_cost=part.avg_purchase_cost, current_sell_price=to_decimal(part.sell_price), status="PENDING",
        created_at=_now(),
    )
    db.add(row)
    db.flush()
    _audit(db, user_id, "SALE_PRICE_QUEUED", row.id, f"{part.name} elle kuyruğa eklendi")
    return row, False


def apply(
    db: Session, items: List[Any], *, base_cost: str, allow_below_cost: bool, note: Optional[str], user_id: int
) -> Dict[str, Any]:
    """Satış fiyatlarını yazar (hepsi ya da hiçbiri). items: schemas.sale_price_queue.ApplyItem"""
    groups = _lock_pending(db, [i.id for i in items])
    priced = {p.row.id: p for p in evaluate(db, list(groups.values()), base_cost)}
    waiting = {r.id for g in groups.values() for r in g}
    problems, below = [], []
    seen = set()
    for item in items:
        price, p = to_decimal(item.new_sale_price), priced.get(item.id)
        reason = None
        if item.id in seen:
            reason = "Aynı satır iki kez gönderilmiş."
        elif p is None and item.id in waiting:
            reason = "Bu ürün için daha yeni bir alış kaydı var; listeyi yenileyin."
        elif p is None:
            reason = "Kayıt bulunamadı veya zaten işlenmiş; listeyi yenileyin."
        elif p.part.is_deleted:
            reason = f"{p.part.name}: ürün silinmiş."
        elif price <= 0:
            reason = f"{p.part.name}: satış fiyatı 0 TL'den büyük olmalı."
        elif p.below_cost(price) and not allow_below_cost:
            below.append({
                "id": item.id, "reason": f"{p.part.name}: {price} TL, maliyetin ({to_decimal(p.unit_cost)} TL) altında."
            })
        seen.add(item.id)
        if reason:
            problems.append({"id": item.id, "reason": reason})
    if problems:
        raise QueueError(422, "Satış fiyatları uygulanmadı; sorunlu satırlar var.", problems=problems + below)
    if below:
        raise QueueError(
            422, f"{len(below)} ürünün fiyatı maliyetin altında; zararına satışı açıkça onaylayın.",
            code="CONFIRM_BELOW_COST", problems=below,
        )

    now, margin = _now(), default_margin(db)
    batch_id = f"SQ-{now.strftime('%Y%m%d%H%M%S%f')}-{user_id}"
    decisions, changes = [], []
    for item in items:
        p, price = priced[item.id], to_decimal(item.new_sale_price)
        suggested, mode = item.suggested_sale_price, item.suggestion_mode
        if suggested is None:
            suggest(p, margin)
            suggested, mode = p.suggestion, p.suggestion_mode
        old_price = p.sell_price
        history = record_price_change(
            db, p.part, "sell_price", price, source=al.SALE_PRICE_SOURCE, user_id=user_id, batch_id=batch_id, note=note,
        )
        if history is not None:
            db.flush()  # history.id geri bildirim günlüğünde saklanır
            p.part.updated_at = now
            changes.append(f"#{p.part.id} {old_price}->{price}")
        for row in groups[p.part.id]:
            row.status, row.reviewed_at, row.reviewed_by = "APPLIED", now, user_id
            row.applied_sell_price = price
        p.row.suggested_sell_price = None if suggested is None else to_decimal(suggested)
        decisions.append(al.SalePriceDecision(
            part=p.part, old_buy_price=p.old_buy_price, new_buy_price=p.recorded.amount, suggested_price=suggested,
            suggestion_mode=mode, base_cost=p.base_cost, unit_cost=p.unit_cost, sale_price=price,
            margin_percent=margin_percent(price, p.unit_cost), history_id=history.id if history is not None else None,
        ))
    al.record_sale_price_decisions(db, decisions, user_id)
    _audit(db, user_id, "SALE_PRICE_APPLIED", None, f"{batch_id}: " + (", ".join(changes) or "fiyat değişmedi"))
    db.flush()
    return {"applied": len(items), "changed": len(changes), "batch_id": batch_id,
            "message": f"{len(items)} ürünün satış fiyatı onaylandı."}


def dismiss(db: Session, ids: List[int], user_id: int) -> Dict[str, Any]:
    """Mevcut satış fiyatını korur; ürünün seçilen ve daha eski bekleyen kayıtlarını kapatır."""
    wanted = set(ids)
    groups = [g for g in _lock_pending(db, wanted).values() if any(r.id in wanted for r in g)]
    if not groups:
        raise QueueError(409, "Seçilen kayıtlar zaten işlenmiş; listeyi yenileyin.")
    now, margin, decisions = _now(), default_margin(db), []
    for p in evaluate(db, groups):
        suggest(p, margin)
        decisions.append(al.SalePriceDecision(
            part=p.part, old_buy_price=p.old_buy_price, new_buy_price=p.recorded.amount, suggested_price=p.suggestion,
            suggestion_mode=p.suggestion_mode, base_cost=p.base_cost, unit_cost=p.unit_cost,
        ))
    for group in groups:
        last = max(r.id for r in group if r.id in wanted)
        for row in group:
            if row.id <= last:
                row.status, row.reviewed_at, row.reviewed_by = "DISMISSED", now, user_id
    al.record_sale_price_decisions(db, decisions, user_id)
    _audit(db, user_id, "SALE_PRICE_DISMISSED", None, f"ids={sorted(wanted)}")
    db.flush()
    return {"dismissed": len(groups), "message": f"{len(groups)} ürün kuyruktan çıkarıldı; satış fiyatı değişmedi."}
