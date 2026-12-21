"""
On-Par ERP - Alış Faturası: eşleştirme, onay kapısı ve geri alma (Faz 2)

Kurallar:
  - Onaya kadar stok, maliyet, cari ve supplier_product_aliases DEĞİŞMEZ.
  - Onay ve geri alma tek transaction'dır; fonksiyonlar commit ETMEZ (çağıran router commit/rollback yapar).
  - Satış fiyatı hiçbir yolda değişmez; alışı değişen ürün sale_price_update_queue'ya PENDING düşer.
  - Kilit sırası her zaman: fatura -> tedarikçi -> ürünler (id sırasıyla).
"""

from __future__ import annotations

import re
import time
from datetime import date, datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from difflib import SequenceMatcher
from typing import Any, Dict, List, Optional

from sqlalchemy import and_, func, or_
from sqlalchemy.orm import Session

import models
from models import to_decimal
from services import agent_learning as al
from services.invoice_parser import (
    PACK_UNITS, ParsedInvoice, format_discounts, line_total_matches, net_unit_price, normalize_invoice_no,
    normalize_unit, parse_discounts, stock_unit_costs, warning,
)
from services.price_history import record_price_change
from services.supplier_price_list import canonical, fold

ACTIVE = ("DRAFT", "APPROVED")
COST_VAT_SETTING = "invoice_cost_includes_vat"
LOW_CONFIDENCE = 80
NAME_AUTO_SCORE = 0.72
NAME_CANDIDATE_SCORE = 0.40
ZERO = Decimal("0")


class InvoiceError(Exception):
    """İş kuralı reddi; router HTTP yanıtına çevirir."""

    def __init__(self, status_code: int, message: str, **extra: Any):
        super().__init__(message)
        self.status_code = status_code
        self.detail = {"message": message, **extra}


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------------------
# Mükerrer kontrolü
# ---------------------------------------------------------------------------
def find_duplicate(
    db: Session, *, ettn: Optional[str], invoice_no: Optional[str], invoice_date: Optional[date],
    supplier_id: Optional[int], tax_number: Optional[str] = None, sha256: Optional[str] = None,
    exclude_id: Optional[int] = None,
) -> Optional[models.PurchaseInvoice]:
    """ETTN, aynı dosya veya tedarikçi + fatura no + tarih. Reddedilen/geri alınan faturalar sayılmaz."""
    inv = models.PurchaseInvoice
    rules = []
    if ettn:
        rules.append(inv.ettn == ettn)
    if sha256:
        rules.append(inv.file_sha256 == sha256)
    if invoice_no and invoice_date:
        same_supplier = []
        if supplier_id is not None:
            same_supplier.append(inv.supplier_id == supplier_id)
        if tax_number:
            same_supplier.append(inv.supplier_tax_number == tax_number)
        if same_supplier:
            rules.append(and_(inv.invoice_no == invoice_no, inv.invoice_date == invoice_date, or_(*same_supplier)))
    if not rules:
        return None
    query = db.query(inv).filter(inv.status.in_(ACTIVE), or_(*rules))
    if exclude_id is not None:
        query = query.filter(inv.id != exclude_id)
    return query.order_by(inv.id).first()


def raise_if_duplicate(db: Session, **criteria: Any) -> None:
    dup = find_duplicate(db, **criteria)
    if dup is not None:
        state = "onaylanmış" if dup.status == "APPROVED" else "onay bekliyor"
        raise InvoiceError(
            409, f"Mükerrer fatura: {dup.invoice_no or 'bu dosya'} zaten yüklenmiş ({state}).",
            code="DUPLICATE_INVOICE", existing_id=dup.id, existing_status=dup.status,
        )


# ---------------------------------------------------------------------------
# Eşleştirme: alias -> barkod -> OEM -> ad benzerliği
# ---------------------------------------------------------------------------
def resolve_supplier(db: Session, parsed: ParsedInvoice) -> Optional[int]:
    """VKN, yoksa birebir (katlanmış) ünvan."""
    rows = db.query(models.Supplier.id, models.Supplier.name, models.Supplier.tax_number).filter(
        models.Supplier.is_deleted == False  # noqa: E712
    ).all()
    if parsed.supplier_tax_number:
        for sid, _name, tax in rows:
            if re.sub(r"\D", "", tax or "") == parsed.supplier_tax_number:
                return sid
    wanted = fold(parsed.supplier_name)
    return next((sid for sid, name, _tax in rows if wanted and fold(name) == wanted), None)


def alias_key(supplier_code: Optional[str], raw_name: str) -> str:
    code = canonical(supplier_code)
    return f"C:{code}" if code else f"N:{fold(raw_name)[:300]}"


def _tokens(text: Any) -> set:
    return {t for t in re.split(r"[^a-z0-9]+", fold(text)) if len(t) > 1}


class PartMatcher:
    """Bir fatura için tek sefer yüklenen ürün dizini."""

    def __init__(self, db: Session, supplier_id: Optional[int]):
        part = models.SparePart
        self.parts: Dict[int, Any] = {}
        self.by_barcode: Dict[str, int] = {}
        self.by_oem: Dict[str, List[int]] = {}
        self.tokens: Dict[int, set] = {}
        self.by_token: Dict[str, List[int]] = {}
        rows = db.query(part.id, part.name, part.brand, part.oem_code, part.barcode).filter(
            part.is_deleted == False  # noqa: E712
        ).all()
        for row in rows:
            self.parts[row.id] = row
            if row.barcode:
                self.by_barcode[row.barcode.strip()] = row.id
            for code in {canonical(c) for c in [row.oem_code or "", *re.split(r"[,;|\n]| / ", row.oem_code or "")]}:
                if len(code) >= 4:
                    self.by_oem.setdefault(code, []).append(row.id)
            self.tokens[row.id] = _tokens(f"{row.name} {row.brand or ''}")
            for token in self.tokens[row.id]:
                self.by_token.setdefault(token, []).append(row.id)
        self.aliases = {}
        if supplier_id is not None:
            self.aliases = {
                a.alias_key: a for a in db.query(models.SupplierProductAlias).filter(
                    models.SupplierProductAlias.supplier_id == supplier_id
                )
            }

    def _candidate(self, part_id: int, score: float) -> Dict[str, Any]:
        p = self.parts[part_id]
        return {"part_id": p.id, "name": p.name, "brand": p.brand, "oem_code": p.oem_code, "score": round(score, 2)}

    def _brand_fits(self, part_id: int, brand: Optional[str], name: str) -> Optional[bool]:
        """True/False: marka belli; None: bilinmiyor."""
        own = fold(self.parts[part_id].brand)
        if not own or own in ("unknown", "-"):
            return None
        if brand:
            other = fold(brand)
            return own in other or other in own
        return True if own in fold(name) else None

    def _by_name(self, name: str) -> List[Dict[str, Any]]:
        wanted = _tokens(name)
        if not wanted:
            return []
        overlap: Dict[int, int] = {}
        for token in wanted:
            for pid in self.by_token.get(token, ()):
                overlap[pid] = overlap.get(pid, 0) + 1
        dice = {pid: 2 * n / (len(wanted) + len(self.tokens[pid])) for pid, n in overlap.items()}
        best = sorted(dice, key=lambda pid: (-dice[pid], pid))[:15]
        text = fold(name)
        scored = [(0.6 * dice[p] + 0.4 * SequenceMatcher(None, text, fold(self.parts[p].name)).ratio(), p) for p in best]
        return [self._candidate(p, s) for s, p in sorted(scored, key=lambda r: (-r[0], r[1])) if s >= NAME_CANDIDATE_SCORE][:5]

    def match(self, item: models.PurchaseInvoiceItem) -> None:
        """action / spare_part_id / match_method / candidates alanlarını doldurur."""
        item.action = item.spare_part_id = item.match_method = None
        item.candidates = []

        alias = self.aliases.get(alias_key(item.supplier_code, item.raw_name))
        if alias is not None and alias.spare_part_id in self.parts:
            self._link(item, alias.spare_part_id, "ALIAS")
            # Öğrenilen koli çarpanı yalnız aynı birimde ve okuma bir çarpan bulamadıysa kullanılır.
            if item.pack_multiplier == 1 and alias.pack_multiplier > 1 and alias.unit == item.unit:
                item.pack_multiplier = alias.pack_multiplier
            return
        if item.barcode and item.barcode.strip() in self.by_barcode:
            self._link(item, self.by_barcode[item.barcode.strip()], "BARCODE")
            return
        codes = [canonical(item.oem_code), canonical(item.supplier_code)]
        codes += [canonical(t) for t in re.split(r"[\s,;()]+", item.raw_name) if len(canonical(t)) >= 6 and re.search(r"\d", t)]
        for code in codes:
            hits = self.by_oem.get(code, []) if code else []
            if not hits:
                continue
            fits = {pid: self._brand_fits(pid, item.brand, item.raw_name) for pid in hits}
            sure = [pid for pid, ok in fits.items() if ok]
            usable = sure or [pid for pid, ok in fits.items() if ok is None]
            if len(usable) == 1:
                self._link(item, usable[0], "OEM")
            else:  # aynı OEM'in farklı markaları: kullanıcı seçer
                item.candidates = [self._candidate(pid, 1.0) for pid in (usable or hits)][:5]
            return
        item.candidates = self._by_name(item.raw_name)
        if item.candidates and item.candidates[0]["score"] >= NAME_AUTO_SCORE:
            runner_up = item.candidates[1]["score"] if len(item.candidates) > 1 else 0
            if item.candidates[0]["score"] - runner_up >= 0.05:
                self._link(item, item.candidates[0]["part_id"], "NAME")

    @staticmethod
    def _link(item: models.PurchaseInvoiceItem, part_id: int, method: str) -> None:
        item.action, item.spare_part_id, item.match_method = "LINK", part_id, method


# ---------------------------------------------------------------------------
# Taslak oluşturma / düzenleme
# ---------------------------------------------------------------------------
def _num(value: Any) -> Optional[str]:
    """JSON'da kıyaslanabilir tek sayı biçimi ("20.00" ve "20" aynı)."""
    return None if value is None else f"{Decimal(value).normalize():f}"


def _read_fields(item: models.PurchaseInvoiceItem) -> Dict[str, Any]:
    return {
        "raw_name": item.raw_name,
        "unit": item.unit,
        "quantity": _num(item.quantity),
        "pack_multiplier": item.pack_multiplier,
        "unit_price": _num(item.unit_price),
        "discount_rates": item.discount_rates,
        "vat_rate": _num(item.vat_rate),
        "part_id": item.spare_part_id,
    }


def recompute(item: models.PurchaseInvoiceItem) -> None:
    """Sütun hassasiyetine yuvarlar (DB'den dönen değer okumayla kıyaslanabilsin) ve birim maliyeti hesaplar."""
    item.quantity = Decimal(item.quantity).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
    item.unit_price = Decimal(item.unit_price).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
    item.vat_rate = to_decimal(item.vat_rate)
    item.line_total = to_decimal(item.line_total) if item.line_total is not None else None
    item.net_unit_cost, item.gross_unit_cost = stock_unit_costs(
        item.unit_price, item.discount_rates, item.vat_rate, item.pack_multiplier
    )


def create_draft(
    db: Session, parsed: ParsedInvoice, *, supplier_id: Optional[int], user_id: int, file_name: str,
    file_path: str, sha256: str,
) -> models.PurchaseInvoice:
    supplier_id = supplier_id if supplier_id is not None else resolve_supplier(db, parsed)
    raise_if_duplicate(
        db, ettn=parsed.ettn, invoice_no=parsed.invoice_no, invoice_date=parsed.invoice_date,
        supplier_id=supplier_id, tax_number=parsed.supplier_tax_number, sha256=sha256,
    )
    inv = models.PurchaseInvoice(
        status="DRAFT", source_type=parsed.source_type, parser=parsed.parser, supplier_id=supplier_id,
        supplier_name=parsed.supplier_name, supplier_tax_number=parsed.supplier_tax_number, ettn=parsed.ettn,
        invoice_no=parsed.invoice_no, invoice_date=parsed.invoice_date, due_date=parsed.due_date,
        currency=parsed.currency, subtotal=parsed.subtotal, vat_total=parsed.vat_total,
        payable_total=parsed.payable_total, confidence=parsed.confidence, parse_warnings=parsed.warnings,
        file_name=file_name[:255], file_path=file_path, file_sha256=sha256, created_by=user_id, created_at=_now(),
    )
    matcher = PartMatcher(db, supplier_id)
    for no, line in enumerate(parsed.lines, start=1):
        notes = list(line.warnings)
        if line.confidence is not None and line.confidence < LOW_CONFIDENCE:
            notes.append(warning("LOW_CONFIDENCE", f"Düşük okuma güveni (%{line.confidence}); faturayla karşılaştırın."))
        item = models.PurchaseInvoiceItem(
            line_no=no, supplier_code=line.supplier_code, raw_name=line.raw_name, brand=line.brand,
            barcode=line.barcode, oem_code=line.oem_code, quantity=line.quantity, unit=line.unit,
            pack_multiplier=line.pack_multiplier, unit_price=line.unit_price, discount_rates=line.discount_rates,
            vat_rate=line.vat_rate, line_total=line.line_total, warnings=notes, created_part=False,
        )
        matcher.match(item)
        recompute(item)
        item.ai_output = _read_fields(item)
        inv.items.append(item)
    db.add(inv)
    db.flush()
    return inv


def load_locked(db: Session, invoice_id: int, expected_status: str) -> models.PurchaseInvoice:
    inv = (
        db.query(models.PurchaseInvoice).filter(models.PurchaseInvoice.id == invoice_id)
        .populate_existing().with_for_update().first()
    )
    if inv is None:
        raise InvoiceError(404, "Fatura bulunamadı.")
    if inv.status != expected_status:
        names = {"DRAFT": "onay bekliyor", "APPROVED": "onaylanmış", "REJECTED": "reddedilmiş", "REVERTED": "geri alınmış"}
        raise InvoiceError(409, f"İşlem yapılamaz: fatura {names.get(inv.status, inv.status)}.")
    return inv


def _locked_supplier(db: Session, supplier_id: int) -> models.Supplier:
    sup = db.query(models.Supplier).filter(
        models.Supplier.id == supplier_id, models.Supplier.is_deleted == False  # noqa: E712
    ).populate_existing().with_for_update().first()
    if sup is None:
        raise InvoiceError(404, "Tedarikçi bulunamadı.")
    return sup


def _create_supplier(db: Session, inv: models.PurchaseInvoice) -> int:
    name = (inv.supplier_name or "").strip()[:150]
    if not name:
        raise InvoiceError(422, "Faturada tedarikçi ünvanı yok; tedarikçiyi listeden seçin.")
    if db.query(models.Supplier.id).filter(func.lower(models.Supplier.name) == name.lower()).first():
        raise InvoiceError(409, f"'{name}' adlı tedarikçi zaten kayıtlı (arşivde olabilir); listeden seçin.")
    sup = models.Supplier(name=name, tax_number=inv.supplier_tax_number, balance=Decimal("0.00"))
    db.add(sup)
    db.flush()
    return sup.id


_TEXT_FIELDS = ("supplier_code", "brand", "barcode", "oem_code", "new_part_name", "new_part_category")


def update_draft(db: Session, invoice_id: int, body: Any) -> models.PurchaseInvoice:
    """body: schemas.purchase_invoices.InvoiceUpdate. Yalnız gönderilen alanlar değişir."""
    inv = load_locked(db, invoice_id, "DRAFT")
    sent = body.model_fields_set
    supplier_id = inv.supplier_id
    if body.create_supplier and inv.supplier_id is None and body.supplier_id is None:
        supplier_id = _create_supplier(db, inv)
    elif body.supplier_id is not None:
        supplier_id = _locked_supplier(db, body.supplier_id).id
    if "invoice_no" in sent:
        inv.invoice_no = normalize_invoice_no(body.invoice_no)
    for name in ("invoice_date", "due_date", "subtotal", "payable_total"):
        if name in sent:
            setattr(inv, name, getattr(body, name))
    if supplier_id != inv.supplier_id:
        inv.supplier_id = supplier_id
        matcher = PartMatcher(db, supplier_id)  # yeni tedarikçinin öğrenilmiş kodları
        for item in inv.items:
            if item.action in (None, "LINK") and item.match_method != "MANUAL":
                before = _read_fields(item)
                matcher.match(item)
                # Sistemin önerisi değişti; kullanıcı düzeltmesi sayılmamalı.
                ai = dict(item.ai_output or {})
                if ai and ai.get("pack_multiplier") == before["pack_multiplier"]:
                    ai["pack_multiplier"] = item.pack_multiplier
                if ai:
                    ai["part_id"] = item.spare_part_id
                    item.ai_output = ai
                recompute(item)

    by_id = {i.id: i for i in inv.items}
    for patch in body.items:
        fields = patch.model_fields_set
        item = by_id.get(patch.id) if patch.id is not None else None
        if patch.id is not None and item is None:
            raise InvoiceError(404, f"Fatura satırı bulunamadı (#{patch.id}).")
        if item is None:
            if not (patch.raw_name or "").strip():
                raise InvoiceError(422, "Eklenen satır için ürün adı zorunlu.")
            item = models.PurchaseInvoiceItem(
                line_no=max((i.line_no for i in inv.items), default=0) + 1, raw_name=patch.raw_name.strip(),
                quantity=ZERO, unit_price=ZERO, vat_rate=Decimal("20"), pack_multiplier=1, warnings=[],
                candidates=[], created_part=False,
            )
            inv.items.append(item)
        for name in _TEXT_FIELDS:
            if name in fields:
                setattr(item, name, (getattr(patch, name) or "").strip() or None)
        if "unit" in fields:
            item.unit = normalize_unit(patch.unit)
        for name in ("quantity", "pack_multiplier", "unit_price", "vat_rate"):
            if getattr(patch, name) is not None:
                setattr(item, name, getattr(patch, name))
        if "line_total" in fields:
            item.line_total = patch.line_total
        if "discount_rates" in fields:
            try:
                item.discount_rates = format_discounts(parse_discounts(patch.discount_rates))
            except ValueError as exc:
                raise InvoiceError(422, f"Satır {item.line_no}: {exc}") from exc
        if patch.action == "LINK":
            part_id = patch.spare_part_id if patch.spare_part_id is not None else item.spare_part_id
            if part_id is None:
                raise InvoiceError(422, f"Satır {item.line_no}: bağlanacak ürünü seçin.")
            if part_id != item.spare_part_id or item.action != "LINK":
                exists = db.query(models.SparePart.id).filter(
                    models.SparePart.id == part_id, models.SparePart.is_deleted == False  # noqa: E712
                ).first()
                if exists is None:
                    raise InvoiceError(404, f"Satır {item.line_no}: seçilen ürün bulunamadı.")
                item.match_method = "MANUAL"
            item.action, item.spare_part_id = "LINK", part_id
        elif patch.action in ("NEW", "SKIP"):
            item.action, item.spare_part_id, item.match_method = patch.action, None, None
        recompute(item)

    raise_if_duplicate(
        db, ettn=inv.ettn, invoice_no=inv.invoice_no, invoice_date=inv.invoice_date, supplier_id=inv.supplier_id,
        tax_number=inv.supplier_tax_number, exclude_id=inv.id,
    )
    db.flush()
    return inv


# ---------------------------------------------------------------------------
# Doğrulama
# ---------------------------------------------------------------------------
def item_warnings(item: models.PurchaseInvoiceItem) -> List[Dict[str, str]]:
    """Onaylanabilir ama kullanıcının görmesi gereken durumlar."""
    if item.action == "SKIP":
        return []
    out = list(item.warnings or [])
    net = net_unit_price(item.unit_price, item.discount_rates)
    if item.line_total is None:
        out.append(warning("NO_LINE_TOTAL", "Satır toplamı okunamadı; tutar doğrulanamadı."))
    elif not line_total_matches(item.quantity, net, item.line_total):
        out.append(warning(
            "LINE_MISMATCH",
            f"Tutarsız: {_num(item.quantity)} × {net:.2f} = {item.quantity * net:.2f}, faturada {item.line_total:.2f}.",
        ))
    if item.unit in PACK_UNITS and item.pack_multiplier == 1:
        out.append(warning("PACK_CHECK", f"Birim {item.unit}: içindeki adet sayısını (koli çarpanı) kontrol edin."))
    if item.match_method == "NAME":
        out.append(warning("NAME_MATCH", "Yalnız ad benzerliğiyle eşleşti; doğru ürün olduğunu kontrol edin."))
    if net == 0 and item.unit_price > 0:
        out.append(warning("FREE_ITEM", "Bedelsiz satır: stok artar, son alış fiyatı değişmez."))
    return out


def item_problems(item: models.PurchaseInvoiceItem) -> List[str]:
    """Onayı engelleyen eksikler."""
    if item.action == "SKIP":
        return []
    out = []
    if item.action is None:
        out.append("Ürün eşleşmedi: mevcut ürüne bağlayın, yeni ürün oluşturun veya satırı atlayın.")
    stock = item.quantity * item.pack_multiplier
    if stock <= 0:
        out.append("Miktar sıfır veya okunamadı.")
    elif stock != stock.to_integral_value():
        out.append(f"Stok adedi tam sayı olmalı (şu an {_num(stock)}); miktarı veya çarpanı düzeltin.")
    elif stock > 1_000_000:
        out.append("Stok adedi çok yüksek; miktarı ve çarpanı kontrol edin.")
    if item.unit_price <= 0:
        out.append("Birim fiyat sıfır veya okunamadı.")
    return out


def invoice_warnings(inv: models.PurchaseInvoice) -> List[Dict[str, str]]:
    out = list(inv.parse_warnings or [])
    if inv.confidence is not None and inv.confidence < LOW_CONFIDENCE:
        out.append(warning("LOW_CONFIDENCE", f"Faturanın okuma güveni düşük (%{inv.confidence}); tüm alanları kontrol edin."))
    totals = [i.line_total for i in inv.items if i.line_total is not None]
    if inv.subtotal is None:
        out.append(warning("NO_SUBTOTAL", "Fatura alt toplamı okunamadı; satır toplamları doğrulanamadı."))
    elif totals:
        diff = abs(sum(totals, ZERO) - inv.subtotal)
        if diff > max(Decimal("0.05"), Decimal("0.01") * len(totals)):
            out.append(warning(
                "SUBTOTAL_MISMATCH",
                f"Satır toplamları ({sum(totals, ZERO):.2f}) fatura alt toplamıyla ({inv.subtotal:.2f}) uyuşmuyor; eksik satır olabilir.",
            ))
    return out


def invoice_problems(inv: models.PurchaseInvoice) -> List[str]:
    out = []
    if inv.supplier_id is None:
        out.append("Tedarikçi seçilmedi.")
    if not inv.invoice_no or inv.invoice_date is None:
        out.append("Fatura no ve tarihi zorunlu (mükerrer kontrolü için).")
    if inv.currency != "TRY":
        out.append(f"Döviz faturası ({inv.currency}) desteklenmiyor; alış TL tutulur.")
    if not any(i.action != "SKIP" for i in inv.items):
        out.append("Stoğa işlenecek satır yok.")
    return out


# ---------------------------------------------------------------------------
# Onay
# ---------------------------------------------------------------------------
def default_cost_includes_vat(db: Session) -> bool:
    row = db.query(models.AppSetting).filter(models.AppSetting.key == COST_VAT_SETTING).first()
    return row is None or row.value != "0"


def _save_cost_basis(db: Session, value: bool, user_id: int) -> None:
    row = db.query(models.AppSetting).filter(models.AppSetting.key == COST_VAT_SETTING).first()
    if row is None:
        row = models.AppSetting(key=COST_VAT_SETTING)
        db.add(row)
    row.value, row.updated_by = ("1" if value else "0"), user_id


def _locked_parts(db: Session, ids: set) -> Dict[int, models.SparePart]:
    if not ids:
        return {}
    rows = (
        db.query(models.SparePart).filter(models.SparePart.id.in_(ids)).order_by(models.SparePart.id)
        .populate_existing().with_for_update().all()
    )
    return {p.id: p for p in rows}


def _new_part(db: Session, inv: models.PurchaseInvoice, item: models.PurchaseInvoiceItem) -> models.SparePart:
    now = _now()
    part = models.SparePart(
        name=(item.new_part_name or item.raw_name)[:200], brand=item.brand, category=item.new_part_category,
        barcode=item.barcode or None, oem_code=item.oem_code, stock_quantity=0, buy_price=Decimal("0.00"),
        sell_price=Decimal("0.00"), supplier_id=inv.supplier_id, created_at=now, updated_at=now,
    )
    db.add(part)
    db.flush()
    return part


def _learn_alias(db: Session, inv: models.PurchaseInvoice, item: models.PurchaseInvoiceItem) -> None:
    key = alias_key(item.supplier_code, item.raw_name)
    row = db.query(models.SupplierProductAlias).filter(
        models.SupplierProductAlias.supplier_id == inv.supplier_id, models.SupplierProductAlias.alias_key == key
    ).first()
    if row is None:
        row = models.SupplierProductAlias(supplier_id=inv.supplier_id, alias_key=key, confirm_count=1)
        db.add(row)
    elif row.spare_part_id != item.spare_part_id:
        row.confirm_count = 1
    elif row.last_invoice_id != inv.id:
        row.confirm_count += 1
    row.supplier_code, row.raw_name, row.spare_part_id = item.supplier_code, item.raw_name, item.spare_part_id
    row.unit, row.pack_multiplier, row.last_invoice_id, row.updated_at = item.unit, item.pack_multiplier, inv.id, _now()
    db.flush()


def _barcode_problems(db: Session, items: List[models.PurchaseInvoiceItem]) -> List[Dict[str, Any]]:
    codes = {i.barcode for i in items if i.action == "NEW" and i.barcode}
    if not codes:
        return []
    taken = dict(db.query(models.SparePart.barcode, models.SparePart.name).filter(models.SparePart.barcode.in_(codes)).all())
    return [
        {"line_no": i.line_no, "reason": f"Satır {i.line_no}: {i.barcode} barkodu '{taken[i.barcode]}' ürününde kayıtlı; mevcut ürüne bağlayın."}
        for i in items if i.action == "NEW" and i.barcode in taken
    ]


def approve(db: Session, invoice_id: int, body: Any, user_id: int) -> Dict[str, Any]:
    """body: InvoiceApprove. Stok + maliyet + kuyruk + alias + (isteğe bağlı) cari borç; tek transaction."""
    inv = load_locked(db, invoice_id, "DRAFT")
    problems = [{"line_no": None, "reason": p} for p in invoice_problems(inv)]
    problems += [
        {"line_no": i.line_no, "reason": f"Satır {i.line_no}: {p}"} for i in inv.items for p in item_problems(i)
    ]
    if problems:
        raise InvoiceError(422, "Fatura onaylanamadı; eksikler var.", problems=problems)
    supplier = _locked_supplier(db, inv.supplier_id)
    raise_if_duplicate(
        db, ettn=inv.ettn, invoice_no=inv.invoice_no, invoice_date=inv.invoice_date, supplier_id=inv.supplier_id,
        tax_number=inv.supplier_tax_number, exclude_id=inv.id,
    )
    items = [i for i in inv.items if i.action != "SKIP"]
    warned = len(invoice_warnings(inv)) + sum(len(item_warnings(i)) for i in items)
    if warned and not body.confirm_warnings:
        raise InvoiceError(
            422, f"Faturada {warned} uyarı var; kontrol edip uyarıları onaylayın.", code="CONFIRM_WARNINGS", problems=[]
        )
    parts = _locked_parts(db, {i.spare_part_id for i in items if i.action == "LINK"})
    problems = [
        {"line_no": i.line_no, "reason": f"Satır {i.line_no}: bağlanan ürün silinmiş; yeniden eşleştirin."}
        for i in items
        if i.action == "LINK" and (i.spare_part_id not in parts or parts[i.spare_part_id].is_deleted)
    ] + _barcode_problems(db, items)
    if problems:
        raise InvoiceError(422, "Fatura onaylanamadı; eksikler var.", problems=problems)

    now = _now()
    with_vat = body.cost_includes_vat if body.cost_includes_vat is not None else default_cost_includes_vat(db)
    if body.cost_includes_vat is not None:
        _save_cost_basis(db, with_vat, user_id)
    history = {"source": "INVOICE", "user_id": user_id, "batch_id": f"INV-{inv.id}", "note": f"Fatura {inv.invoice_no}"}
    queue: Dict[int, models.SalePriceUpdateQueue] = {}
    opened: Dict[str, models.SparePart] = {}  # aynı faturada tekrar eden yeni ürün tek kart açar
    decisions = []
    for item in inv.items:
        if item.action == "SKIP":
            decisions.append(al.InvoiceLineDecision(str(inv.id), item.ai_output, {**_read_fields(item), "action": "SKIP"}, True))
            continue
        if item.action == "NEW":
            keys = [alias_key(item.supplier_code, item.raw_name)] + ([f"B:{item.barcode}"] if item.barcode else [])
            part = next((opened[k] for k in keys if k in opened), None)
            if part is None:
                part = _new_part(db, inv, item)
                item.created_part = True
            for k in keys:
                opened[k] = part
        else:
            part = parts[item.spare_part_id]

        added = int(item.quantity * item.pack_multiplier)
        cost = to_decimal(item.gross_unit_cost if with_vat else item.net_unit_cost)
        stock = max(0, part.stock_quantity or 0)
        old_buy = to_decimal(part.buy_price)
        old_avg = part.avg_purchase_cost if part.avg_purchase_cost is not None else (old_buy if old_buy > 0 else None)
        new_avg = cost if stock == 0 or old_avg is None else to_decimal(
            (stock * Decimal(old_avg) + added * cost) / (stock + added)
        )
        item.prev_buy_price, item.prev_last_purchase_price = old_buy, part.last_purchase_price
        item.prev_avg_purchase_cost, item.new_avg_purchase_cost = part.avg_purchase_cost, new_avg
        item.stock_added, item.applied_cost = added, cost

        part.stock_quantity = (part.stock_quantity or 0) + added
        record_price_change(db, part, "avg_purchase_cost", new_avg, **history)
        if cost > 0:
            record_price_change(db, part, "last_purchase_price", cost, **history)
            record_price_change(db, part, "buy_price", cost, **history)
        if part.supplier_id is None:
            part.supplier_id = inv.supplier_id
        part.updated_at = now

        if item.created_part or (cost > 0 and cost != old_buy) or part.id in queue:
            row = queue.get(part.id)
            if row is None:
                row = queue[part.id] = models.SalePriceUpdateQueue(
                    spare_part_id=part.id, source="INVOICE", invoice_id=inv.id, old_buy_price=old_buy,
                    reason="NEW_PRODUCT" if item.created_part else "COST_CHANGE", status="PENDING",
                    current_sell_price=to_decimal(part.sell_price), created_at=now,
                )
                db.add(row)
            row.new_buy_price, row.avg_purchase_cost = to_decimal(part.buy_price), new_avg

        final = {**_read_fields(item), "action": item.action}
        item.spare_part_id = part.id
        decisions.append(al.InvoiceLineDecision(str(inv.id), item.ai_output, final))
        _learn_alias(db, inv, item)

    debt = None
    if body.due_date is not None:
        inv.due_date = body.due_date
    if body.register_debt:
        debt = to_decimal(
            inv.payable_total if inv.payable_total is not None
            else sum((i.gross_unit_cost * i.stock_added for i in items), ZERO)
        )
        if debt <= 0:
            raise InvoiceError(422, "Ödenecek tutar sıfır; cari borç işlenemez.")
        tx = models.SupplierTransaction(
            supplier_id=supplier.id, transaction_type="MAL_ALIMI", amount=debt, payment_method="Açık Hesap",
            document_no=inv.invoice_no, due_date=inv.due_date, user_id=user_id, created_at=now,
            description=f"Fatura {inv.invoice_no} ({len(items)} kalem)",
        )
        db.add(tx)
        db.flush()
        supplier.balance = to_decimal(to_decimal(supplier.balance) + debt)
        supplier.updated_at = now
        inv.supplier_transaction_id, inv.debt_amount = tx.id, debt

    al.record_invoice_decisions(db, inv.supplier_id, decisions, user_id)
    inv.status, inv.approved_by, inv.approved_at, inv.cost_includes_vat = "APPROVED", user_id, now, with_vat
    total_added = sum(i.stock_added for i in items)
    _audit(db, user_id, "INVOICE_APPROVED", inv, f"{len(items)} kalem, {total_added} adet stok girişi, cari borç: {debt or 0} TL")
    db.flush()
    return {
        "message": f"Fatura işlendi: {total_added} adet stok girişi. "
                   f"{len(queue)} ürün satış fiyatı güncelleme kuyruğuna eklendi (satış fiyatları değişmedi).",
        "stock_added": total_added,
        "queued_count": len(queue),
        "debt_amount": float(debt) if debt is not None else None,
    }


def reject(db: Session, invoice_id: int, note: Optional[str], user_id: int) -> None:
    inv = load_locked(db, invoice_id, "DRAFT")
    al.record_invoice_decisions(db, inv.supplier_id, [
        al.InvoiceLineDecision(str(inv.id), i.ai_output, {**_read_fields(i), "action": "REJECT"}, True) for i in inv.items
    ], user_id)
    inv.status, inv.closed_by, inv.closed_at, inv.close_note = "REJECTED", user_id, _now(), note
    _audit(db, user_id, "INVOICE_REJECTED", inv, note or "Taslak reddedildi")
    db.flush()


# ---------------------------------------------------------------------------
# Geri alma
# ---------------------------------------------------------------------------
def _next_purchase(db: Session, inv: models.PurchaseInvoice, part_id: int) -> Optional[models.PurchaseInvoiceItem]:
    """Bu faturadan sonra onaylanmış (geri alınmamış) ilk alış satırı."""
    item, other = models.PurchaseInvoiceItem, models.PurchaseInvoice
    return (
        db.query(item).join(other, other.id == item.invoice_id)
        .filter(item.spare_part_id == part_id, other.status == "APPROVED", other.id != inv.id,
                other.approved_at > inv.approved_at, item.applied_cost > 0)
        .order_by(other.approved_at, item.line_no).first()
    )


def _restore_costs(
    db: Session, inv: models.PurchaseInvoice, item: models.PurchaseInvoiceItem, part: models.SparePart, history: Dict[str, Any]
) -> None:
    later = _next_purchase(db, inv, part.id)
    stock, added = part.stock_quantity or 0, item.stock_added
    current = part.avg_purchase_cost
    if later is None and current == item.new_avg_purchase_cost:
        avg = item.prev_avg_purchase_cost
    else:
        remaining = stock - added
        value = (stock * Decimal(current or 0) - added * item.applied_cost) / remaining if remaining > 0 else ZERO
        avg = value if value > 0 else (current if later is not None else item.prev_avg_purchase_cost)
    record_price_change(db, part, "avg_purchase_cost", avg, **history)
    if item.applied_cost <= 0:
        return
    if later is not None:  # son alış daha yeni bir faturadan; yalnız zincirdeki "önceki" değer düzeltilir
        later.prev_last_purchase_price = item.prev_last_purchase_price
        later.prev_buy_price = item.prev_buy_price
        return
    if part.last_purchase_price == item.applied_cost:
        record_price_change(db, part, "last_purchase_price", item.prev_last_purchase_price, **history)
    if part.buy_price == item.applied_cost:  # kullanıcı sonradan elle değiştirdiyse dokunma
        record_price_change(db, part, "buy_price", item.prev_buy_price, **history)


def _archive_if_unused(db: Session, inv: models.PurchaseInvoice, part: models.SparePart) -> bool:
    """Bu faturanın açtığı ürün kartı başka yerde kullanılmadıysa arşivlenir."""
    used = (
        part.stock_quantity != 0
        or db.query(models.SaleRecord.id).filter(models.SaleRecord.spare_part_id == part.id).first()
        or db.query(models.WorkOrderItem.id).filter(
            or_(models.WorkOrderItem.spare_part_id == part.id, models.WorkOrderItem.product_id == part.id)).first()
        or db.query(models.PurchaseInvoiceItem.id).join(models.PurchaseInvoice).filter(
            models.PurchaseInvoiceItem.spare_part_id == part.id, models.PurchaseInvoice.id != inv.id,
            models.PurchaseInvoice.status.in_(ACTIVE)).first()
    )
    if used:
        return False
    if part.barcode:
        part.barcode = f"DEL_{int(time.time())}_{part.barcode}"[:50]
    part.is_deleted, part.deleted_at = True, _now()
    return True


def revert(db: Session, invoice_id: int, note: Optional[str], force: bool, user_id: int) -> Dict[str, Any]:
    inv = load_locked(db, invoice_id, "APPROVED")
    supplier = None
    if inv.supplier_id is not None:
        supplier = db.query(models.Supplier).filter(models.Supplier.id == inv.supplier_id).populate_existing().with_for_update().first()
    items = [i for i in inv.items if i.stock_added]
    parts = _locked_parts(db, {i.spare_part_id for i in items if i.spare_part_id is not None})
    need: Dict[int, int] = {}
    for i in items:
        if i.spare_part_id in parts:
            need[i.spare_part_id] = need.get(i.spare_part_id, 0) + i.stock_added
    conflicts = [
        {"part_id": pid, "reason": f"{parts[pid].name}: stokta {parts[pid].stock_quantity}, geri alınacak {qty}"}
        for pid, qty in need.items() if (parts[pid].stock_quantity or 0) < qty
    ]
    if conflicts and not force:
        raise InvoiceError(
            409, "Bu faturadaki ürünlerin bir kısmı satılmış/kullanılmış; geri alma stoğu eksiye düşürür.",
            code="NEGATIVE_STOCK", conflicts=conflicts,
        )

    now = _now()
    history = {"source": "REVERT", "user_id": user_id, "batch_id": f"INV-{inv.id}-REVERT", "note": f"Fatura geri alma {inv.invoice_no}"}
    for item in sorted(items, key=lambda i: i.line_no, reverse=True):
        part = parts.get(item.spare_part_id)
        if part is None:
            continue
        _restore_costs(db, inv, item, part, history)
        part.stock_quantity = (part.stock_quantity or 0) - item.stock_added
        part.updated_at = now
    db.flush()
    archived = sum(_archive_if_unused(db, inv, parts[i.spare_part_id]) for i in items if i.created_part and i.spare_part_id in parts)

    db.query(models.PriceHistory).filter(
        models.PriceHistory.batch_id == f"INV-{inv.id}", models.PriceHistory.reverted_at.is_(None)
    ).update({"reverted_at": now, "reverted_by": user_id}, synchronize_session=False)
    queue = models.SalePriceUpdateQueue
    cancelled = db.query(queue).filter(queue.invoice_id == inv.id, queue.status == "PENDING").update(
        {"status": "CANCELLED", "reviewed_at": now, "reviewed_by": user_id}, synchronize_session=False
    )
    applied = db.query(queue).filter(queue.invoice_id == inv.id, queue.status == "APPLIED").count()
    for alias in db.query(models.SupplierProductAlias).filter(models.SupplierProductAlias.last_invoice_id == inv.id).all():
        if alias.confirm_count <= 1:
            db.delete(alias)  # yalnız bu faturadan öğrenilmişti
        else:
            alias.confirm_count -= 1

    debt = to_decimal(inv.debt_amount)
    if debt > 0 and supplier is not None:
        db.add(models.SupplierTransaction(
            supplier_id=supplier.id, transaction_type="IADE", amount=debt, payment_method="Açık Hesap",
            document_no=inv.invoice_no, description=f"Fatura geri alma: {inv.invoice_no}", user_id=user_id, created_at=now,
        ))
        supplier.balance = to_decimal(to_decimal(supplier.balance) - debt)
        supplier.updated_at = now
    inv.status, inv.closed_by, inv.closed_at, inv.close_note = "REVERTED", user_id, now, note
    _audit(db, user_id, "INVOICE_REVERTED", inv, f"{sum(need.values())} adet stok geri alındı, cari düzeltme: {debt} TL. {note or ''}")
    db.flush()
    message = f"Fatura geri alındı: {sum(need.values())} adet stoktan düşüldü, {cancelled} kuyruk kaydı iptal edildi."
    if applied:
        message += f" {applied} ürünün satış fiyatı daha önce güncellenmişti; elle kontrol edin."
    return {
        "message": message,
        "cancelled_queue_count": cancelled,
        "applied_queue_count": applied,
        "archived_part_count": archived,
    }


def _audit(db: Session, user_id: int, action: str, inv: models.PurchaseInvoice, details: str) -> None:
    db.add(models.AuditLog(
        user_id=user_id, action=action, entity_name="purchase_invoices", entity_id=inv.id,
        details=f"Fatura {inv.invoice_no or '-'}: {details}",
    ))


# ---------------------------------------------------------------------------
# Yanıt
# ---------------------------------------------------------------------------
def _f(value: Any) -> Optional[float]:
    return None if value is None else float(value)


def invoice_summary(inv: models.PurchaseInvoice) -> Dict[str, Any]:
    return {
        "id": inv.id,
        "status": inv.status,
        "source_type": inv.source_type,
        "parser": inv.parser,
        "supplier_id": inv.supplier_id,
        "supplier_name": inv.supplier.name if inv.supplier else inv.supplier_name,
        "parsed_supplier_name": inv.supplier_name,
        "supplier_tax_number": inv.supplier_tax_number,
        "ettn": inv.ettn,
        "invoice_no": inv.invoice_no,
        "invoice_date": inv.invoice_date,
        "due_date": inv.due_date,
        "currency": inv.currency,
        "subtotal": _f(inv.subtotal),
        "vat_total": _f(inv.vat_total),
        "payable_total": _f(inv.payable_total),
        "debt_amount": _f(inv.debt_amount),
        "confidence": inv.confidence,
        "file_name": inv.file_name,
        "created_at": inv.created_at,
        "approved_at": inv.approved_at,
        "closed_at": inv.closed_at,
        "close_note": inv.close_note,
    }


def invoice_detail(db: Session, inv: models.PurchaseInvoice) -> Dict[str, Any]:
    draft = inv.status == "DRAFT"
    items = []
    for i in inv.items:
        p = i.spare_part
        items.append({
            "id": i.id,
            "line_no": i.line_no,
            "supplier_code": i.supplier_code,
            "raw_name": i.raw_name,
            "brand": i.brand,
            "barcode": i.barcode,
            "oem_code": i.oem_code,
            "quantity": _f(i.quantity),
            "unit": i.unit,
            "pack_multiplier": i.pack_multiplier,
            "unit_price": _f(i.unit_price),
            "discount_rates": i.discount_rates,
            "vat_rate": _f(i.vat_rate),
            "net_unit_cost": _f(i.net_unit_cost),
            "gross_unit_cost": _f(i.gross_unit_cost),
            "line_total": _f(i.line_total),
            "action": i.action,
            "match_method": i.match_method,
            "spare_part_id": i.spare_part_id,
            "part_name": p.name if p else None,
            "part_brand": p.brand if p else None,
            "part_stock": p.stock_quantity if p else None,
            "part_buy_price": _f(p.buy_price) if p else None,
            "candidates": i.candidates or [],
            "new_part_name": i.new_part_name,
            "new_part_category": i.new_part_category,
            "stock_added": i.stock_added,
            "warnings": item_warnings(i),
            "problems": item_problems(i) if draft else [],
        })
    return {
        **invoice_summary(inv),
        "cost_includes_vat": inv.cost_includes_vat if inv.cost_includes_vat is not None else default_cost_includes_vat(db),
        "warnings": invoice_warnings(inv),
        "problems": invoice_problems(inv) if draft else [],
        "items": items,
    }
