"""
Toros Tamirhane servis formu PDF'leri.

- Müşteri nüshası : fiyatsız. Yalnız `TorosCustomerForm` şemasından basılır; şemada tutar alanı yoktur.
- Patron nüshası  : maliyet, kâr, kasa ve veresiye dahil. Uç nokta `require_admin` ile korunur.

PDF diske YAZILMAZ; bayt olarak döner.
"""

import io
import re
from decimal import ROUND_HALF_UP, Decimal
from typing import Callable, List, Optional, Tuple

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import HRFlowable, KeepTogether, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
from sqlalchemy.orm import Session

import models
from api.deps import display_vehicle_plate
from config.settings import settings
from models import to_decimal
from schemas.toros import (
    TorosCustomerForm,
    TorosCustomerFormItem,
    TorosFormBase,
    TorosOwnerForm,
    TorosOwnerFormItem,
)
from services.pdf_generator import _build_corporate_styles, _esc, format_decimal_currency, format_istanbul

VARIANT_CUSTOMER = "customer"
VARIANT_OWNER = "owner"
_FILE_PREFIX = {VARIANT_CUSTOMER: "TOROS_MUSTERI", VARIANT_OWNER: "TOROS_PATRON"}

FORM_SUBTITLE = "Toros Otomotiv • Araç Servis ve Bakım Bilgilendirme Formu"
OWNER_WARNING = "İÇ KULLANIM — MÜŞTERİYE VERMEYİN"
NO_ITEMS_TEXT = "Henüz yedek parça veya işçilik kalemi eklenmemiştir."
ZERO = Decimal("0.00")

STATUS_LABELS = {
    "CREATED": "Kayıt Açıldı",
    "DIAGNOSTICS": "Teşhis",
    "IN_PROGRESS": "İşlemde",
    "AWAITING_PAYMENT": "Hazır",
    "CLOSED": "Teslim Edildi",
    "CANCELLED": "İptal",
}
# Müşteri nüshasında kalem satırının durumu iş emrinin durumundan gelir (kalem bazında durum tutulmuyor).
ITEM_NOTES = {
    "CREATED": "Planlandı",
    "DIAGNOSTICS": "Planlandı",
    "IN_PROGRESS": "İşlemde",
    "AWAITING_PAYMENT": "Tamamlandı",
    "CLOSED": "Tamamlandı",
    "CANCELLED": "İptal",
}
PAYMENT_LABELS = {
    "UNPAID": "Ödenmedi",
    "PARTIAL": "Kısmi Tahsilat",
    "PAID": "Ödendi",
    "ON_ACCOUNT": "Açık Hesap (Cari)",
}
SERVICE_TYPE_LABELS = {
    "PERIYODIK_BAKIM": "Periyodik Bakım",
    "ARIZA_ONARIM": "Arıza / Onarım",
    "EKSPERTIZ": "Ekspertiz / Kontrol",
    "KAPORTA_BOYA": "Kaporta & Boya",
    "LASTIK_ROT": "Lastik / Rot-Balans",
    "DIGER": "Diğer Servis",
}
FUEL_LEVEL_LABELS = {
    "EMPTY": "Boş",
    "QUARTER": "1/4 (Çeyrek)",
    "HALF": "1/2 (Yarım)",
    "THREE_QUARTER": "3/4",
    "FULL": "Dolu",
}
VIRMAN_STATUS_LABELS = {"PENDING_SETTLEMENT": "Mahsup Bekliyor", "SETTLED": "Mahsuplaşıldı"}
COMPANY_LABELS = {"TOROS": "Toros", "ONPAR": "OnPar"}


class WorkOrderNotFound(Exception):
    pass


# ------------------------------------------------------------------ biçimlendirme

def status_label(status: Optional[str]) -> str:
    return STATUS_LABELS.get((status or "").upper(), "Belirtilmedi")


_LIQUID = re.compile(r"yağ|antifriz|hidrolik|adblue|litre|\blt\b|sıvı", re.I)


def format_quantity(quantity: object, item_type: str, description: str) -> str:
    """Kalemde birim alanı yok: küsuratlı işçilik saat, küsuratlı sıvı litre, kalanı adet yazılır."""
    qty = to_decimal(quantity, "1.00")
    unit = "Adet"
    if qty != qty.to_integral_value():
        if item_type != "PART":
            unit = "Saat"
        elif _LIQUID.search(description or ""):
            unit = "Litre"
    number = f"{qty:.2f}".rstrip("0").rstrip(".").replace(".", ",")
    return f"{number} {unit}"


def _km(value: Optional[int]) -> str:
    return f"{value:,} KM".replace(",", ".") if value else ""


def _clean(value: object) -> str:
    """'-' ve '(-)' gibi yer tutucuları boş değere çevirir, 'parca' yazımını düzeltir."""
    text = re.sub(r"\(\s*-?\s*\)", "", str(value or ""))
    text = re.sub(r"[ \t]+", " ", text).strip()
    if not text.strip("-–—| "):
        return ""
    return text.replace("parca", "parça").replace("Parca", "Parça").replace("PARCA", "PARÇA")


# Personelin serbest metne yazdığı tutarlar ve iç ifadeler müşteri nüshasına geçmez.
_MONEY = re.compile(
    r"[-+]?₺\s*\d[\d.,]*"
    r"|(?<!\w)[-+]?\d[\d.,]*\s*(?:₺|(?:TL|TRY|lira)\w*)(?:['’]\w+)?"
    r"|₺|\bTL\b",
    re.I,
)
_INTERNAL = re.compile(
    r"\bon[\s-]?par\b(?:['’]\w+)?|\bTOROS_VIRMAN\b|\bv[iİ]rman\w*|\b[iİ]ç talep\w*|\bveres[iİ]ye\w*"
    r"|\baçık hesa[pb]\w*|\bKDV\w*(?:\s+(?:dahil|hariç))?|\b[iİ]skonto\w*|\bERP\b"
    r"|\b(?:birim fiyat|toplam tutar|ara toplam|genel toplam)\w*",
    re.I,
)


def _customer_text(value: object) -> str:
    text = _INTERNAL.sub(" ", _MONEY.sub(" ", _clean(value)))
    text = re.sub(r"[ \t]+([,.;:)])", r"\1", text)
    text = re.sub(r"([,;:])(?:\s*[,;:])+", r"\1", text)
    return _clean(text).strip(" ,;:-")


# ------------------------------------------------------------------ ORM -> form verisi

def _common_fields(wo: models.WorkOrder, text: Callable[[object], str]) -> dict:
    customer = wo.toros_customer or wo.customer
    if wo.toros_customer is not None:
        name = customer.full_name
        kind = customer.company_name or ("Şirket / Kurumsal" if customer.customer_type == "COMPANY" else "Bireysel")
    elif customer is not None:
        name, kind = customer.name, customer.company_name
    else:
        name, kind = (wo.guest_customer_name or "").strip() or "Misafir Müşteri", "Bireysel / Hızlı Kabul"

    phone = customer.phone if customer is not None else wo.guest_customer_phone
    tax = [_clean(customer.tax_office), _clean(customer.tax_number)] if customer is not None else []
    delivered = _clean(wo.delivered_by_name)
    if delivered and _clean(wo.delivered_by_phone):
        delivered = f"{delivered} ({_clean(wo.delivered_by_phone)})"

    vehicle = wo.vehicle
    vehicle_name = ""
    if vehicle is not None:
        vehicle_name = " ".join(filter(None, (_clean(vehicle.brand), _clean(vehicle.model))))
        if vehicle.year:
            vehicle_name = f"{vehicle_name} ({vehicle.year})"
    plate = wo.vehicle_plate or (vehicle.plate if vehicle is not None else None)

    return dict(
        order_number=wo.order_number or str(wo.id),
        status=status_label(wo.status),
        opened_at=format_istanbul(wo.created_at),
        closed_at=format_istanbul(wo.closed_at) if wo.status == "CLOSED" else "",
        customer_name=name,
        customer_type=_clean(kind),
        phone=_clean(phone),
        tax_info=" / ".join(filter(None, tax)),
        delivered_by=delivered,
        plate=display_vehicle_plate(plate) or "PLAKASIZ",
        is_urgent=wo.priority == "URGENT",
        vehicle=vehicle_name,
        vin=_clean(vehicle.vin) if vehicle is not None else "",
        km=_km(wo.mileage_in or (vehicle.last_km if vehicle is not None else None)) or "-",
        fuel_type=_clean(vehicle.fuel_type) if vehicle is not None else "",
        color=_clean(vehicle.color) if vehicle is not None else "",
        fuel_level=FUEL_LEVEL_LABELS.get(wo.fuel_level or "", _clean(wo.fuel_level)),
        service_type=SERVICE_TYPE_LABELS.get(wo.service_type or "", ""),
        mechanic=wo.assigned_mechanic.username if wo.assigned_mechanic else "Genel Servis",
        next_service_km=_km(wo.next_service_km),
        complaints=text(wo.complaints or wo.complaint),
        intake_notes=text(wo.intake_notes),
        diagnosis=text(wo.diagnosis),
    )


def _item_kind(item: models.WorkOrderItem) -> str:
    return "Yedek Parça" if item.item_type == "PART" else "İşçilik"


def _item_description(item: models.WorkOrderItem, text: Callable[[object], str]) -> str:
    desc = text(item.description) or _item_kind(item)
    oem = _clean(item.spare_part.oem_code) if item.spare_part else ""
    return f"{desc} [OEM: {oem}]" if oem else desc


def build_customer_form(wo: models.WorkOrder) -> TorosCustomerForm:
    return TorosCustomerForm(
        **_common_fields(wo, _customer_text),
        items=[
            TorosCustomerFormItem(
                kind=_item_kind(item),
                description=_item_description(item, _customer_text),
                quantity=format_quantity(item.quantity, item.item_type, item.description),
                note=ITEM_NOTES.get(wo.status or "", "-"),
            )
            for item in wo.items
        ],
    )


def _owner_item(item: models.WorkOrderItem) -> TorosOwnerFormItem:
    is_part = item.item_type == "PART"
    unit_cost = None
    if is_part:
        unit_cost = item.unit_cost
        if unit_cost is None and item.spare_part is not None:
            unit_cost = item.spare_part.buy_price
        unit_cost = to_decimal(unit_cost)
        if unit_cost <= ZERO:
            unit_cost = None
    qty = to_decimal(item.quantity, "1.00")
    return TorosOwnerFormItem(
        is_part=is_part,
        kind=_item_kind(item),
        description=_item_description(item, _clean),
        quantity=format_quantity(qty, item.item_type, item.description),
        unit_cost=unit_cost,
        unit_price=to_decimal(item.unit_price),
        total_price=to_decimal(item.total_price),
        total_cost=to_decimal(unit_cost * qty) if unit_cost is not None else None,
    )


def _virman_lines(db: Session, wo: models.WorkOrder) -> List[str]:
    lines = []
    sales = (
        db.query(models.SaleRecord)
        .filter(
            models.SaleRecord.work_order_id == wo.id,
            models.SaleRecord.sale_type == "TOROS_VIRMAN",
            models.SaleRecord.is_deleted == False,
        )
        .all()
    )
    if sales:
        total = sum((to_decimal(s.total_price) for s in sales), ZERO)
        lines.append(f"TOROS_VIRMAN: {len(sales)} kayıt, {format_decimal_currency(total)}")
    transfers = (
        db.query(models.Intercompany_Transaction)
        .filter(
            models.Intercompany_Transaction.work_order_id == wo.id,
            models.Intercompany_Transaction.status != "CANCELLED",
        )
        .order_by(models.Intercompany_Transaction.id)
        .all()
    )
    for tx in transfers:
        source = COMPANY_LABELS.get(tx.source_company, tx.source_company)
        target = COMPANY_LABELS.get(tx.target_company, tx.target_company)
        state = VIRMAN_STATUS_LABELS.get(tx.status, "Belirtilmedi")
        lines.append(f"Kasa virmanı ({source} - {target}): {format_decimal_currency(tx.amount)} ({state})")
    return lines


def _audit_users(db: Session, wo: models.WorkOrder) -> Tuple[str, str]:
    """(kaydı açan, son düzenleyen). İş emrinde bu alanlar yok; denetim günlüğünden okunur."""
    logs = (
        db.query(models.AuditLog)
        .filter(models.AuditLog.entity_name == "work_orders", models.AuditLog.entity_id == wo.id)
        .order_by(models.AuditLog.id)
        .all()
    )

    def name(log: Optional[models.AuditLog]) -> str:
        return log.user.username if log is not None and log.user is not None else ""

    created = next((log for log in logs if log.action == "WORK_ORDER_CREATED"), None)
    edits = [log for log in logs if log.action != "WORK_ORDER_CREATED"]
    return name(created), name(edits[-1] if edits else None)


def build_owner_form(db: Session, wo: models.WorkOrder) -> TorosOwnerForm:
    items = [_owner_item(item) for item in wo.items]
    parts_total = to_decimal(wo.total_parts_amount)
    if parts_total <= ZERO:
        parts_total = sum((i.total_price for i in items if i.is_part), ZERO)
    labor_total = to_decimal(wo.total_labor_amount)
    if labor_total <= ZERO:
        labor_total = sum((i.total_price for i in items if not i.is_part), ZERO)
    discount = to_decimal(wo.discount_amount)
    grand = to_decimal(wo.total_cost or wo.grand_total)
    if grand <= ZERO:
        grand = max(ZERO, to_decimal(parts_total + labor_total - discount))

    cost = sum((i.total_cost for i in items if i.total_cost is not None), ZERO)
    profit = to_decimal(grand - cost)
    margin = (profit * 100 / grand).quantize(Decimal("0.1"), ROUND_HALF_UP) if grand > ZERO else None
    paid = to_decimal(wo.paid_amount)
    remaining = max(ZERO, to_decimal(grand - paid))
    created_by, updated_by = _audit_users(db, wo)

    return TorosOwnerForm(
        **_common_fields(wo, _clean),
        items=items,
        parts_total=parts_total,
        labor_total=labor_total,
        discount_amount=discount,
        grand_total=grand,
        parts_cost=cost,
        missing_cost_count=sum(1 for i in items if i.is_part and i.unit_cost is None),
        gross_profit=profit,
        margin_percent=margin,
        payment_status=PAYMENT_LABELS.get((wo.payment_status or "UNPAID").upper(), "Belirtilmedi"),
        payment_method=_clean(wo.last_payment_method),
        paid_amount=paid,
        toros_kasa_paid_amount=to_decimal(wo.toros_kasa_paid_amount),
        onpar_kasa_paid_amount=to_decimal(wo.onpar_kasa_paid_amount),
        remaining_amount=remaining,
        credit_amount=remaining if wo.payment_status == "ON_ACCOUNT" else ZERO,
        virman_lines=_virman_lines(db, wo),
        uses_onpar_stock=any(i.stock_deducted for i in wo.items),
        created_by=created_by,
        updated_by=updated_by,
        closed_by=wo.closed_by.username if wo.closed_by else "",
    )


# ------------------------------------------------------------------ çizim

def _labelled(label: str, value: str, style) -> List[Paragraph]:
    return [Paragraph(f"<b>{label}:</b> {_esc(value)}", style)] if value else []


def _box(rows, widths, background, border) -> Table:
    table = Table(rows, colWidths=widths)
    table.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("BACKGROUND", (0, 0), (-1, -1), background),
        ("BOX", (0, 0), (-1, -1), 0.5, border),
        ("LEFTPADDING", (0, 0), (-1, -1), 8),
        ("RIGHTPADDING", (0, 0), (-1, -1), 8),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
    ]))
    return table


def _contact_line() -> str:
    """Adres ve telefonlar; boş olanlar etiketi ve ayracıyla birlikte atlanır."""
    whatsapp = settings.TOROS_BUSINESS_WHATSAPP.strip()
    phone = settings.TOROS_BUSINESS_PHONE.strip()
    return " | ".join(filter(None, (
        settings.TOROS_BUSINESS_ADDRESS.strip(),
        f"Tel: {phone}" if phone else "",
        f"WhatsApp: {whatsapp}" if whatsapp else "",
    )))


def _header(form: TorosFormBase, st: dict) -> list:
    dates = f"Kabul: {form.opened_at or '-'}"
    if form.closed_at:
        dates += f"<br/>Teslim: {form.closed_at}"
    table = Table(
        [
            [
                Paragraph("<b>TOROS TAMİRHANE SERVİS FORMU</b>", st["title"]),
                Paragraph(f"<b>İş Emri No: {_esc(form.order_number)}</b>", st["header_right"]),
            ],
            [
                Paragraph(FORM_SUBTITLE, st["subtitle"]),
                Paragraph(f"{dates}<br/>Durum: {form.status}", st["header_right_sub"]),
            ],
        ],
        colWidths=[110 * mm, 70 * mm],
    )
    table.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
        ("TOPPADDING", (0, 0), (-1, -1), 0),
    ]))
    contact = _contact_line()
    return [
        table,
        *([Paragraph(_esc(contact), st["contact"])] if contact else []),
        Spacer(1, 2 * mm),
        HRFlowable(width="100%", thickness=1.5, color=st["orange"], spaceBefore=0, spaceAfter=4 * mm),
    ]


def _info(form: TorosFormBase, st: dict) -> list:
    cell = st["cell"]
    customer = [
        Paragraph("<b>SERVİS MÜŞTERİSİ BİLGİLERİ</b>", st["section"]),
        *_labelled("Ad Soyad / Ünvan", form.customer_name, cell),
        *_labelled("Firma / Tür", form.customer_type, cell),
        *_labelled("Telefon", form.phone, cell),
        *_labelled("Vergi D. / No", form.tax_info, cell),
        *_labelled("Aracı Getiren", form.delivered_by, cell),
    ]
    traits = " | ".join(
        f"<b>{label}:</b> {_esc(value)}"
        for label, value in (("Yakıt", form.fuel_type), ("Renk", form.color), ("Depo", form.fuel_level))
        if value
    )
    vehicle = [
        Paragraph("<b>ARAÇ VE KABUL BİLGİLERİ</b>", st["section"]),
        *_labelled("Araç Plakası", form.plate + (" (ACİL)" if form.is_urgent else ""), st["cell_bold"]),
        *_labelled("Marka / Model", form.vehicle, cell),
        *([Paragraph(traits, cell)] if traits else []),
        *_labelled("Şasi No", form.vin, cell),
        *_labelled("KM", form.km, cell),
        *_labelled("İşlem / Usta", " | ".join(filter(None, (form.service_type, form.mechanic))), cell),
        *_labelled("Sonraki Bakım KM", form.next_service_km, st["cell_bold"]),
    ]
    story = [_box([[customer, vehicle]], [90 * mm, 90 * mm], st["slate_light"], st["border"]), Spacer(1, 4 * mm)]

    notes = [
        [Paragraph(f"<b>{label}:</b>", st["cell_bold"]), Paragraph(_esc(value), cell)]
        for label, value in (
            ("Müşteri Şikayetleri", form.complaints),
            ("Teslim Alınan Emanetler / Kabul Notu", form.intake_notes),
            ("Teşhis / Yapılan İşlem", form.diagnosis),
        )
        if value
    ]
    if notes:
        story += [
            _box(notes, [50 * mm, 130 * mm], colors.HexColor("#FEF3C7"), colors.HexColor("#F59E0B")),
            Spacer(1, 4 * mm),
        ]
    return story


def _items_table(headers: List[str], rows: List[list], widths: List[float], st: dict) -> list:
    table = Table(
        [[Paragraph(h, st["table_header"]) for h in headers], *rows],
        colWidths=[w * mm for w in widths],
        repeatRows=1,
    )
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), st["navy"]),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, st["slate_light"]]),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 4),
        ("RIGHTPADDING", (0, 0), (-1, -1), 4),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ("GRID", (0, 0), (-1, -1), 0.5, st["border"]),
    ]))
    return [table, Spacer(1, 4 * mm)]


def _build(story: list, title: str, on_page=None) -> bytes:
    buffer = io.BytesIO()
    margin = 15 * mm
    doc = SimpleDocTemplate(
        buffer, pagesize=A4, title=title, author="Toros Otomotiv",
        leftMargin=margin, rightMargin=margin, topMargin=margin, bottomMargin=margin,
    )
    hooks = {"onFirstPage": on_page, "onLaterPages": on_page} if on_page else {}
    doc.build(story, **hooks)
    return buffer.getvalue()


def render_customer_pdf(form: TorosCustomerForm) -> bytes:
    st = _build_corporate_styles()
    cell = st["cell"]
    rows = [
        [
            Paragraph(str(no), cell),
            Paragraph(item.kind, st["cell_bold"]),
            Paragraph(_esc(item.description), cell),
            Paragraph(item.quantity, cell),
            Paragraph(item.note, cell),
        ]
        for no, item in enumerate(form.items, 1)
    ] or [["", "", Paragraph(NO_ITEMS_TEXT, cell), "", ""]]
    story = _header(form, st) + _info(form, st)
    story += _items_table(
        ["#", "İşlem / Parça Türü", "Açıklama / Detay", "Miktar", "Durum / Garanti Notu"],
        rows, [10, 32, 80, 22, 36], st,
    )
    if form.items:
        story.append(Paragraph("Garanti başvurularında bu formu ibraz ediniz; lütfen saklayınız.", st["note"]))
    signatures = Table(
        [
            [
                Paragraph("<b>TESLİM EDEN (SERVİS YETKİLİSİ)</b>", st["cell_bold"]),
                Paragraph("<b>TESLİM ALAN (ARAÇ SAHİBİ / MÜŞTERİ)</b>", st["cell_bold"]),
            ],
            [
                Paragraph("<br/><br/>İmza / Kaşe: _______________________", cell),
                Paragraph("<br/><br/>İmza: _______________________", cell),
            ],
        ],
        colWidths=[90 * mm, 90 * mm],
    )
    story += [Spacer(1, 4 * mm), KeepTogether([signatures])]
    return _build(story, f"Toros Servis Formu {form.order_number}")


def _money_rows(rows: List[Tuple[str, str]], st: dict) -> Table:
    right = ParagraphStyle("MoneyRight", parent=st["cell_bold"], alignment=2)
    table = Table(
        [[Paragraph(label, st["cell"]), Paragraph(value, right)] for label, value in rows],
        colWidths=[46 * mm, 32 * mm],
    )
    table.setStyle(TableStyle([
        ("TOPPADDING", (0, 0), (-1, -1), 2),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
        ("LINEBELOW", (0, 0), (-1, -1), 0.25, st["border"]),
    ]))
    return table


def render_owner_pdf(form: TorosOwnerForm) -> bytes:
    st = _build_corporate_styles()
    cell = st["cell"]
    money = format_decimal_currency
    red = colors.HexColor("#B91C1C")
    banner_style = ParagraphStyle(
        "OwnerBanner", fontName=st["font_bold"], fontSize=12, leading=15, alignment=1, textColor=colors.white
    )
    banner = _box([[Paragraph(OWNER_WARNING, banner_style)]], [180 * mm], red, red)

    rows = [
        [
            Paragraph(str(no), cell),
            Paragraph(item.kind, st["cell_bold"]),
            Paragraph(_esc(item.description), cell),
            Paragraph(item.quantity, cell),
            Paragraph(money(item.unit_cost) if item.unit_cost is not None else "-", cell),
            Paragraph(money(item.unit_price), cell),
            Paragraph(money(item.total_price), st["cell_bold"]),
        ]
        for no, item in enumerate(form.items, 1)
    ] or [["", "", Paragraph(NO_ITEMS_TEXT, cell), "", "", "", ""]]

    totals = [("Yedek Parça Satışı", money(form.parts_total)), ("İşçilik Bedeli", money(form.labor_total))]
    if form.discount_amount < ZERO:
        totals.append(("Ek Ücret / Yuvarlama", f"+{money(-form.discount_amount)}"))
    else:
        sign = "-" if form.discount_amount > ZERO else ""
        totals.append(("İskonto", f"{sign}{money(form.discount_amount)}"))
    totals += [
        ("<b>GENEL TOPLAM</b>", money(form.grand_total)),
        ("Parça Alış Maliyeti", money(form.parts_cost)),
        ("<b>Brüt Kâr</b>", money(form.gross_profit)),
    ]
    if form.margin_percent is not None:
        totals.append(("Kâr / Genel Toplam", f"%{form.margin_percent}".replace(".", ",")))

    payment = form.payment_status
    if form.payment_method and form.payment_method not in payment:
        payment = f"{payment} ({form.payment_method})"
    details = [
        Paragraph("<b>ÖDEME VE KASA</b>", st["section"]),
        *_labelled("Ödeme Durumu", payment, cell),
        *_labelled("Tahsil Edilen", money(form.paid_amount), cell),
        *_labelled("Toros Kasası", money(form.toros_kasa_paid_amount), cell),
        *_labelled("OnPar Kasası", money(form.onpar_kasa_paid_amount), cell),
        *_labelled("Kalan", money(form.remaining_amount), cell),
        *_labelled("Veresiye (Cari)", money(form.credit_amount), cell),
        *[Paragraph(_esc(line), cell) for line in form.virman_lines or ["TOROS_VIRMAN: kayıt yok"]],
        Spacer(1, 2 * mm),
        Paragraph("<b>İŞLEM KULLANICILARI</b>", st["section"]),
        *_labelled("Kaydı Açan", form.created_by or "-", cell),
        *_labelled("Son Düzenleyen", form.updated_by or "-", cell),
        *_labelled("Kapatan", form.closed_by, cell),
    ]
    summary = Table([[details, _money_rows(totals, st)]], colWidths=[98 * mm, 82 * mm])
    summary.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP")]))

    notes = ["İşçiliğin maliyeti tutulmadığından işçilik bedelinin tamamı brüt kâra dahildir."]
    if form.missing_cost_count:
        notes.insert(
            0, f"{form.missing_cost_count} parçanın alış maliyeti kayıtlı değil; gerçek kâr görünenden düşük olabilir."
        )
    if form.uses_onpar_stock:
        notes.append("Yedek parçalar On-Par stoklarından İç Talep ile düşülmüştür.")

    def footer(canvas, _doc):
        canvas.saveState()
        canvas.setFont(st["font_bold"], 8)
        canvas.setFillColor(red)
        canvas.drawCentredString(A4[0] / 2, 8 * mm, OWNER_WARNING)
        canvas.restoreState()

    story = [banner, Spacer(1, 4 * mm)] + _header(form, st) + _info(form, st)
    story += _items_table(
        ["#", "Tür", "Açıklama", "Miktar", "Birim Alış", "Birim Satış", "Satış Tutarı"],
        rows, [8, 24, 60, 18, 22, 23, 25], st,
    )
    story.append(KeepTogether([summary, Spacer(1, 3 * mm), *[Paragraph(f"* {n}", st["note"]) for n in notes]]))
    return _build(story, f"Toros Patron Nüshası {form.order_number}", footer)


# ------------------------------------------------------------------ uç nokta girişi

def service_form_filename(variant: str, order_number: str) -> str:
    """TOROS-2026-0088 -> TOROS_MUSTERI_2026-0088.pdf (dosya adında ikinci TOROS tekrarlanmaz)."""
    safe_no = re.sub(r"[^A-Za-z0-9_-]", "_", order_number)
    short_no = re.sub(r"^TOROS[-_]+", "", safe_no, flags=re.I) or safe_no
    return f"{_FILE_PREFIX[variant]}_{short_no}.pdf"


def generate_toros_work_order_pdf(
    db: Session, work_order_id: int, variant: str = VARIANT_CUSTOMER
) -> Tuple[str, bytes]:
    """(dosya adı, PDF) döner. Yetki kontrolü çağıran uca aittir."""
    wo = db.query(models.WorkOrder).filter(models.WorkOrder.id == work_order_id).first()
    if not wo:
        raise WorkOrderNotFound(f"İş emri bulunamadı (work_order_id={work_order_id}).")
    if variant == VARIANT_OWNER:
        pdf = render_owner_pdf(build_owner_form(db, wo))
    else:
        pdf = render_customer_pdf(build_customer_form(wo))
    return service_form_filename(variant, wo.order_number or str(wo.id)), pdf
