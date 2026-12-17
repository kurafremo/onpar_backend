"""
On-Par ERP - Toptancı Excel/CSV Fiyat Listesi İçe Aktarımı (Fiyat Ajanı Katman 3)

Tedarikçiden (Başbuğ, Martaş, Dinamik vb.) gelen .csv / .xlsx dosyası okunur, sütunlar (OEM/Üretici Kodu,
Marka, Liste/Alış Fiyatı) otomatik ya da elle eşlenir, stoktaki ürünlerle normalize OEM üzerinden eşleşir.
Önizleme veritabanına dokunmaz; uygulama (propose) Fiyat Onay Masası'na PENDING kayıt açar —
`buy_price` asla doğrudan değişmez (Zero-Touch).
"""

from __future__ import annotations

import csv
import io
import json
import re
import uuid
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Dict, List, Optional, Tuple

MAX_FILE_BYTES = 10 * 1024 * 1024
MAX_ROWS = 50_000
SUPPLIER_REF_MAX_AGE_DAYS = 45

_TR_FOLD = str.maketrans({"ş": "s", "ı": "i", "ğ": "g", "ü": "u", "ö": "o", "ç": "c", "İ": "i", "Ş": "s", "Ğ": "g", "Ü": "u", "Ö": "o", "Ç": "c"})

OEM_KEYS = ["oem", "orijinal", "orjinal", "oe no", "oe kod", "uretici kod", "uretici no", "parca no", "part no",
            "mpn", "referans", "ref no", "stok kod", "urun kod", "kod"]
PRICE_KEYS = ["alis", "net fiyat", "iskontolu", "bayi fiyat", "liste fiyat", "fiyat", "price", "tutar"]
BRAND_KEYS = ["marka", "brand", "uretici", "firma"]
DESC_KEYS = ["aciklama", "urun adi", "stok adi", "tanim", "description", "urun"]


class SupplierListError(ValueError):
    pass


def fold(text: Any) -> str:
    return re.sub(r"\s+", " ", str(text or "").translate(_TR_FOLD).lower().replace("i̇", "i")).strip()


def canonical(code: Any) -> str:
    return re.sub(r"[^A-Z0-9]", "", str(code or "").upper())


def parse_price_cell(val: Any) -> Optional[Decimal]:
    """'1.234,56 TL', '1234.56', 1234.5 → Decimal('1234.56'). Geçersizse None."""
    if val is None or val == "":
        return None
    if isinstance(val, (int, float, Decimal)):
        d = Decimal(str(val))
    else:
        t = re.sub(r"[^\d.,-]", "", str(val))
        if not t:
            return None
        if "." in t and "," in t:
            if t.rfind(",") > t.rfind("."):
                t = t.replace(".", "").replace(",", ".")
            else:
                t = t.replace(",", "")
        elif "," in t:
            t = t.replace(",", ".")
        elif re.fullmatch(r"\d{1,3}(\.\d{3})+", t):
            t = t.replace(".", "")
        try:
            d = Decimal(t)
        except InvalidOperation:
            return None
    if d <= 0 or d > Decimal("10000000"):
        return None
    return d.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def read_table(filename: str, content: bytes) -> List[List[Any]]:
    """CSV (; , TAB |) veya XLSX ilk sayfa → satır listesi."""
    if not content:
        raise SupplierListError("Dosya boş.")
    if len(content) > MAX_FILE_BYTES:
        raise SupplierListError("Dosya 10 MB sınırını aşıyor.")
    name = (filename or "").lower()
    if name.endswith((".xlsx", ".xlsm")) or content[:2] == b"PK":
        try:
            from openpyxl import load_workbook

            wb = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
            ws = wb.worksheets[0]
            rows = [list(r) for _, r in zip(range(MAX_ROWS + 20), ws.iter_rows(values_only=True))]
            wb.close()
            return rows
        except Exception as exc:
            raise SupplierListError(f"Excel dosyası okunamadı: {exc}") from exc
    if name.endswith(".xls"):
        raise SupplierListError("Eski .xls biçimi desteklenmiyor; dosyayı .xlsx veya .csv olarak kaydedin.")
    text = None
    for enc in ("utf-8-sig", "cp1254", "latin-1"):
        try:
            text = content.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        raise SupplierListError("CSV kodlaması çözülemedi.")
    sample = text[:4096]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=";,\t|")
        delim = dialect.delimiter
    except csv.Error:
        delim = ";" if sample.count(";") >= sample.count(",") else ","
    return [row for _, row in zip(range(MAX_ROWS + 20), csv.reader(io.StringIO(text), delimiter=delim))]


def _pick(headers: List[str], keys: List[str], exclude: set) -> Optional[int]:
    for k in keys:
        for i, h in enumerate(headers):
            if i not in exclude and h and k in h:
                return i
    return None


def detect_columns(header_row: List[Any]) -> Dict[str, Optional[int]]:
    h = [fold(x) for x in header_row]
    oem = _pick(h, OEM_KEYS, set())
    price = _pick(h, PRICE_KEYS, {oem})
    brand = _pick(h, BRAND_KEYS, {oem, price})
    desc = _pick(h, DESC_KEYS, {oem, price, brand})
    return {"oem": oem, "price": price, "brand": brand, "description": desc}


def _col_index(headers: List[Any], name_or_index: Optional[str]) -> Optional[int]:
    if name_or_index is None or str(name_or_index).strip() == "":
        return None
    s = str(name_or_index).strip()
    if s.isdigit():
        return int(s)
    target = fold(s)
    for i, h in enumerate(headers):
        if fold(h) == target:
            return i
    raise SupplierListError(f"'{s}' sütunu dosyada bulunamadı.")


def parse_supplier_rows(
    filename: str,
    content: bytes,
    oem_column: Optional[str] = None,
    price_column: Optional[str] = None,
    brand_column: Optional[str] = None,
    description_column: Optional[str] = None,
    discount_percent: Optional[float] = None,
) -> Dict[str, Any]:
    rows = read_table(filename, content)
    header_idx, mapping = None, None
    for i, row in enumerate(rows[:15]):
        if not row or sum(1 for c in row if str(c or "").strip()) < 2:
            continue
        m = detect_columns(row)
        if oem_column or price_column:
            header_idx, mapping = i, m
            break
        if m["oem"] is not None and m["price"] is not None:
            header_idx, mapping = i, m
            break
    if header_idx is None:
        raise SupplierListError("Başlık satırı bulunamadı: OEM/Üretici Kodu ve Fiyat sütunlarını seçin.")
    headers = [str(x or "").strip() for x in rows[header_idx]]
    for key, override in (("oem", oem_column), ("price", price_column), ("brand", brand_column), ("description", description_column)):
        idx = _col_index(headers, override)
        if idx is not None:
            mapping[key] = idx
    if mapping["oem"] is None or mapping["price"] is None:
        raise SupplierListError("OEM/Üretici Kodu ve Fiyat sütunları zorunludur.")
    price_header = fold(headers[mapping["price"]]) if mapping["price"] < len(headers) else ""
    price_type = "LIST" if "liste" in price_header else "BUY"
    disc = Decimal(str(discount_percent or 0))
    if disc < 0 or disc >= 100:
        raise SupplierListError("İskonto 0–99 arasında olmalı.")

    def cell(row, idx):
        return row[idx] if idx is not None and idx < len(row) else None

    items, skipped = [], 0
    for row in rows[header_idx + 1: header_idx + 1 + MAX_ROWS]:
        code = cell(row, mapping["oem"])
        can = canonical(code)
        price = parse_price_cell(cell(row, mapping["price"]))
        if len(can) < 3 or price is None:
            if any(str(c or "").strip() for c in row or []):
                skipped += 1
            continue
        buy = (price * (Decimal("100") - disc) / Decimal("100")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        items.append({
            "oem_code": str(code).strip()[:100],
            "oem_canonical": can[:100],
            "brand": (str(cell(row, mapping["brand"]) or "").strip()[:100] or None),
            "description": (str(cell(row, mapping["description"]) or "").strip()[:255] or None),
            "list_price": price,
            "buy_price": buy,
        })
    return {
        "headers": headers,
        "mapping": {k: (headers[v] if v is not None and v < len(headers) else None) for k, v in mapping.items()},
        "price_type": price_type,
        "discount_percent": float(disc),
        "items": items,
        "skipped_rows": skipped,
    }


def _brand_ok(supplier_brand: Optional[str], part_brand: Optional[str]) -> bool:
    a, b = fold(supplier_brand), fold(part_brand)
    if not a or not b or b in ("unknown", "-"):
        return True
    return a == b or a in b or b in a


def match_to_parts(db, items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    import models
    from models import to_decimal

    index: Dict[str, List[Any]] = {}
    for p in db.query(models.SparePart).filter(models.SparePart.is_deleted == False, models.SparePart.oem_code.isnot(None)).all():  # noqa: E712
        index.setdefault(canonical(p.oem_code), []).append(p)
    matches = []
    for it in items:
        for part in index.get(it["oem_canonical"], []):
            cur = to_decimal(part.buy_price)
            new = it["buy_price"]
            brand_ok = _brand_ok(it.get("brand"), part.brand)
            change = float(((new - cur) / cur * 100).quantize(Decimal("0.01"))) if cur > 0 else None
            if not brand_ok:
                action = "EQUIVALENT"
            elif abs(new - cur) < Decimal("0.01"):
                action = "SAME"
            else:
                action = "PROPOSE"
            matches.append({
                "part_id": part.id,
                "name": part.name,
                "part_brand": part.brand,
                "oem_code": part.oem_code,
                "supplier_brand": it.get("brand"),
                "current_buy_price": float(cur),
                "supplier_price": float(new),
                "list_price": float(it["list_price"]),
                "change_percent": change,
                "brand_match": brand_ok,
                "action": action,
            })
    return matches


def apply_supplier_list(db, user_id: Optional[int], parsed: Dict[str, Any], matches: List[Dict[str, Any]],
                        supplier_id: Optional[int], supplier_name: Optional[str]) -> Dict[str, Any]:
    """Satırları kaydeder, PROPOSE eşleşmeleri Fiyat Onay Masası'na PENDING olarak açar (tek transaction)."""
    import models
    from models import to_decimal

    batch = uuid.uuid4().hex[:16]
    now = datetime.now(timezone.utc)
    label = (supplier_name or "").strip() or "Toptancı"
    part_by_can = {}
    for m in matches:
        part_by_can.setdefault(canonical(m["oem_code"]), m["part_id"])
    for it in parsed["items"]:
        db.add(models.SupplierPriceListItem(
            supplier_id=supplier_id, supplier_name=label[:150], oem_code=it["oem_code"], oem_canonical=it["oem_canonical"],
            brand=it.get("brand"), description=it.get("description"), list_price=it["list_price"], buy_price=it["buy_price"],
            matched_part_id=part_by_can.get(it["oem_canonical"]), import_batch=batch, imported_by=user_id, imported_at=now,
        ))
    proposed = 0
    seen_parts = set()
    for m in matches:
        if m["action"] != "PROPOSE" or m["part_id"] in seen_parts:
            continue
        seen_parts.add(m["part_id"])
        part = db.query(models.SparePart).filter(models.SparePart.id == m["part_id"]).with_for_update().first()
        if not part:
            continue
        cur, new = to_decimal(part.buy_price), to_decimal(m["supplier_price"])
        change = ((new - cur) / cur * 100).quantize(Decimal("0.01")) if cur > 0 else Decimal("100.00")
        evidence = {
            "oem_code": part.oem_code, "price": float(new), "median_price": float(new), "min_price": float(new),
            "max_price": float(new), "source_count": 1, "tiers_used": ["SUPPLIER_LIST"],
            "price_sources": [{"source_name": label, "url": None, "price": float(new),
                               "title": f"{m.get('supplier_brand') or ''} {part.oem_code} (liste: {m['list_price']} TL)".strip(),
                               "tier": "SUPPLIER_LIST"}],
        }
        appr = (
            db.query(models.PendingPriceApproval)
            .filter(models.PendingPriceApproval.spare_part_id == part.id,
                    models.PendingPriceApproval.status.in_(["PENDING", "NOT_FOUND"]))
            .with_for_update()
            .first()
        )
        note = f"Toptancı listesi ({label}) alış referansı: {new} TL (iskonto %{parsed['discount_percent']:g})."
        if appr is None:
            appr = models.PendingPriceApproval(spare_part_id=part.id, part_name=part.name, price_type="buy", created_at=now)
            db.add(appr)
        appr.oem_code = part.oem_code
        appr.current_price = cur
        appr.market_price = new
        appr.change_percentage = change
        appr.source_site = f"Toptancı Listesi: {label}"[:200]
        appr.source_url = None
        appr.status = "PENDING"
        appr.note = note
        appr.raw_extracted_data = json.dumps(evidence, ensure_ascii=False)
        appr.created_at = now
        part.proposed_buy_price = new
        part.needs_manual_review = True
        proposed += 1
    db.add(models.AuditLog(
        user_id=user_id, action="SUPPLIER_PRICE_LIST_IMPORTED", entity_name="supplier_price_list_items", entity_id=None,
        details=f"{label}: {len(parsed['items'])} satır içe aktarıldı, {proposed} ürün onay masasına önerildi (batch {batch}).",
    ))
    db.commit()
    return {"import_batch": batch, "saved_rows": len(parsed["items"]), "proposed_count": proposed}


def latest_supplier_reference(db, part) -> Optional[Dict[str, Any]]:
    """Ürün için son 45 gündeki en güncel toptancı alış referansı (tarama raporunda 'Toptancı Listesi')."""
    import models
    from datetime import timedelta

    can = canonical(part.oem_code)
    q = db.query(models.SupplierPriceListItem)
    if can:
        q = q.filter((models.SupplierPriceListItem.matched_part_id == part.id) | (models.SupplierPriceListItem.oem_canonical == can))
    else:
        q = q.filter(models.SupplierPriceListItem.matched_part_id == part.id)
    since = datetime.now(timezone.utc) - timedelta(days=SUPPLIER_REF_MAX_AGE_DAYS)
    row = q.filter(models.SupplierPriceListItem.imported_at >= since).order_by(models.SupplierPriceListItem.imported_at.desc()).first()
    if row is None or not _brand_ok(row.brand, part.brand):
        return None
    return {
        "supplier_name": row.supplier_name,
        "buy_price": float(row.buy_price),
        "list_price": float(row.list_price) if row.list_price is not None else None,
        "brand": row.brand,
        "imported_at": row.imported_at.isoformat() if row.imported_at else None,
    }
