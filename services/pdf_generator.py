"""
On-Par Enterprise ERP & Toros Tamirhane - Kurumsal PDF Raporlama ve Fatura Motoru (Faz 4)
Clean Architecture & SOLID uyumlu, Decimal (Numeric(10, 2)) finansal hassasiyetli PDF Üretim Servisi.

Görev 1: TOROS TAMİRHANE SERVİS FORMU (Work Order PDF Dökümü)
Görev 2: ONPAR YEDEK PARÇA SATIŞ FİŞİ / CARİ EKSTRE (Sales Receipt & Customer Statement PDF Dökümü)
"""

import io
import os
from datetime import datetime, timezone
from decimal import Decimal
from typing import List, Optional, Tuple
from xml.sax.saxutils import escape as _xml_escape


def _esc(val: object) -> str:
    """ReportLab Paragraph XML enjeksiyonu ve '&' / '<' kaynaklı 500 çökmelerini engeller."""
    if val is None:
        return ""
    return _xml_escape(str(val))

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import (
    HRFlowable,
    KeepTogether,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)
from sqlalchemy.orm import Session

import models
from models import to_decimal
from services.pdf_fonts import register_unicode_fonts

# Statik PDF kayıt dizini
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATIC_PDF_DIR = os.path.join(BASE_DIR, "static", "pdfs")
os.makedirs(STATIC_PDF_DIR, exist_ok=True)


def _register_turkish_fonts() -> Tuple[str, str, str]:
    """
    Türkçe karakterlerin (Ş, İ, Ğ, Ü, Ö, Ç, ₺) PDF üzerinde bozulmadan basılması için
    gömülü Unicode TTF ailesini (assets/fonts/Roboto-*.ttf -> DejaVuSans -> Arial) kaydeder.
    Helvetica'ya ASLA geri düşmez (Linux Docker'da siyah kare ■ basıyordu).
    """
    fonts = register_unicode_fonts()
    return fonts.regular, fonts.bold, fonts.italic


def format_decimal_currency(val: Optional[Decimal | float | int]) -> str:
    """Decimal değeri Türkçe para formatında biçimlendirir (Örn: 1.500,50 ₺)."""
    dec_val = to_decimal(val)
    en = f"{dec_val:,.2f}"  # 1,500.50
    tr = en.translate(str.maketrans({",": ".", ".": ","}))
    return f"{tr} ₺"


def _build_corporate_styles():
    """Kurumsal renk paleti ve tipografi stillerini oluşturur."""
    font_reg, font_bold, font_ital = _register_turkish_fonts()
    styles = getSampleStyleSheet()

    navy_color = colors.HexColor("#0F172A")    # Kurumsal Lacivert
    orange_color = colors.HexColor("#EA580C")  # Enerjik Turuncu
    slate_dark = colors.HexColor("#1E293B")
    slate_light = colors.HexColor("#F8FAFC")
    border_color = colors.HexColor("#CBD5E1")

    return {
        "font_reg": font_reg,
        "font_bold": font_bold,
        "font_ital": font_ital,
        "navy": navy_color,
        "orange": orange_color,
        "slate_dark": slate_dark,
        "slate_light": slate_light,
        "border": border_color,
        "title": ParagraphStyle(
            "ERPTitle",
            parent=styles["Normal"],
            fontName=font_bold,
            fontSize=16,
            leading=20,
            textColor=navy_color,
        ),
        "subtitle": ParagraphStyle(
            "ERPSubtitle",
            parent=styles["Normal"],
            fontName=font_reg,
            fontSize=9,
            leading=12,
            textColor=orange_color,
        ),
        "header_right": ParagraphStyle(
            "ERPHeaderRight",
            parent=styles["Normal"],
            fontName=font_bold,
            fontSize=10.5,
            leading=14,
            alignment=2,
            textColor=navy_color,
        ),
        "header_right_sub": ParagraphStyle(
            "ERPHeaderRightSub",
            parent=styles["Normal"],
            fontName=font_reg,
            fontSize=8.5,
            leading=12,
            alignment=2,
            textColor=colors.HexColor("#475569"),
        ),
        "section": ParagraphStyle(
            "ERPSection",
            parent=styles["Normal"],
            fontName=font_bold,
            fontSize=10,
            leading=13,
            textColor=navy_color,
        ),
        "cell": ParagraphStyle(
            "ERPCell",
            parent=styles["Normal"],
            fontName=font_reg,
            fontSize=8.5,
            leading=11,
            textColor=slate_dark,
        ),
        "cell_bold": ParagraphStyle(
            "ERPCellBold",
            parent=styles["Normal"],
            fontName=font_bold,
            fontSize=8.5,
            leading=11,
            textColor=navy_color,
        ),
        "table_header": ParagraphStyle(
            "ERPTableHeader",
            parent=styles["Normal"],
            fontName=font_bold,
            fontSize=8.5,
            leading=11,
            textColor=colors.white,
        ),
        "note": ParagraphStyle(
            "ERPNote",
            parent=styles["Normal"],
            fontName=font_ital,
            fontSize=7.5,
            leading=10,
            textColor=colors.HexColor("#64748B"),
        ),
    }


# ==============================================================================
# GÖREV 1: TOROS İŞ EMRİ (WORK ORDER) PDF DÖKÜMÜ
# Başlık: 'TOROS TAMİRHANE SERVİS FORMU'
# ==============================================================================

def build_toros_work_order_pdf_bytes(work_order: models.WorkOrder, show_discount: bool = True) -> io.BytesIO:
    """
    Bir WorkOrder nesnesini alır; araç, müşteri, şikayetler, PART ve LABOR kalemlerini,
    alt toplamları ve genel toplamı (Numeric(10, 2) hassasiyetiyle) içeren
    'TOROS TAMİRHANE SERVİS FORMU' PDF byte akışını üretir.
    """
    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        leftMargin=15 * mm,
        rightMargin=15 * mm,
        topMargin=15 * mm,
        bottomMargin=15 * mm,
    )

    st = _build_corporate_styles()
    story = []

    # 1. ÜST BAŞLIK: TOROS TAMİRHANE SERVİS FORMU
    now_str = (work_order.closed_at or work_order.created_at or datetime.now(timezone.utc)).strftime("%d.%m.%Y %H:%M")
    header_data = [
        [
            Paragraph("<b>TOROS TAMİRHANE SERVİS FORMU</b>", st["title"]),
            Paragraph(f"<b>İş Emri No: {work_order.order_number}</b>", st["header_right"]),
        ],
        [
            Paragraph("On-Par & Toros Oto Servis Kurumsal ERP Sistemi", st["subtitle"]),
            Paragraph(f"Tarih: {now_str} | Durum: {work_order.status}", st["header_right_sub"]),
        ],
    ]
    header_table = Table(header_data, colWidths=[110 * mm, 70 * mm])
    header_table.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
                ("TOPPADDING", (0, 0), (-1, -1), 0),
            ]
        )
    )
    story.append(header_table)
    story.append(Spacer(1, 3 * mm))
    story.append(HRFlowable(width="100%", thickness=1.5, color=st["orange"], spaceBefore=0, spaceAfter=4 * mm))

    # 2. MÜŞTERİ VE ARAÇ BİLGİLERİ (Faz 5.5: Bağımsız TorosCustomer & TorosVehicle & Misafir Desteği)
    service_customer = getattr(work_order, "toros_customer", None) or getattr(work_order, "service_customer", None)
    customer = work_order.customer
    vehicle = work_order.vehicle
    mechanic = work_order.assigned_mechanic

    if service_customer:
        cust_name = service_customer.full_name
        cust_company = service_customer.company_name or ("Şirket / Kurumsal" if service_customer.customer_type == "COMPANY" else "Bireysel")
        cust_phone = service_customer.phone or "-"
        cust_tax = (
            f"{service_customer.tax_office or '-'} / {service_customer.tax_number or '-'}"
            if (service_customer.tax_office or service_customer.tax_number)
            else "-"
        )
    elif customer:
        cust_name = customer.name
        cust_company = customer.company_name or "-"
        cust_phone = customer.phone or "-"
        cust_tax = (
            f"{customer.tax_office or '-'} / {customer.tax_number or '-'}"
            if (customer.tax_office or customer.tax_number)
            else "-"
        )
    else:
        guest_n = (getattr(work_order, "guest_customer_name", None) or "").strip()
        cust_name = guest_n or "Misafir Müşteri"
        cust_company = "Bireysel / Hızlı Kabul"
        cust_phone = getattr(work_order, "guest_customer_phone", None) or "-"
        cust_tax = "-"

    service_type_labels = {
        "PERIYODIK_BAKIM": "Periyodik Bakım",
        "ARIZA_ONARIM": "Arıza / Onarım",
        "EKSPERTIZ": "Ekspertiz / Kontrol",
        "KAPORTA_BOYA": "Kaporta & Boya",
        "LASTIK_ROT": "Lastik / Rot-Balans",
        "DIGER": "Diğer Servis",
    }
    fuel_level_labels = {
        "EMPTY": "Boş",
        "QUARTER": "1/4 (Çeyrek)",
        "HALF": "1/2 (Yarım)",
        "THREE_QUARTER": "3/4",
        "FULL": "Dolu",
    }

    srv_type_raw = getattr(work_order, "service_type", None) or "ARIZA_ONARIM"
    srv_type_str = service_type_labels.get(srv_type_raw, srv_type_raw)
    priority_raw = getattr(work_order, "priority", "NORMAL") or "NORMAL"
    priority_str = "ACİL" if priority_raw == "URGENT" else "Normal"
    fuel_lvl_raw = getattr(work_order, "fuel_level", None)
    fuel_lvl_str = fuel_level_labels.get(fuel_lvl_raw, fuel_lvl_raw) if fuel_lvl_raw else "-"
    delivered_by = getattr(work_order, "delivered_by_name", None) or getattr(work_order, "delivered_by", None)

    veh_plate = work_order.vehicle_plate or (getattr(vehicle, "plate", None) or getattr(vehicle, "plate_number", "PLAKASIZ") if vehicle else "PLAKASIZ")
    veh_year = getattr(vehicle, "year", None) or getattr(vehicle, "model_year", None) if vehicle else None
    veh_model = f"{vehicle.brand} {vehicle.model} ({veh_year or '-'})" if vehicle else "-"
    veh_vin = (getattr(vehicle, "vin", None) or getattr(vehicle, "vin_number", None) or "-") if vehicle else "-"
    veh_fuel = getattr(vehicle, "fuel_type", None) or "-" if vehicle else "-"
    veh_color = getattr(vehicle, "color", None) or "-" if vehicle else "-"
    veh_last_km = getattr(vehicle, "last_km", None) or getattr(vehicle, "mileage", 0) if vehicle else 0
    veh_km = f"{work_order.mileage_in or veh_last_km:,} KM"

    cust_block = [
        Paragraph("<b>SERVİS MÜŞTERİSİ BİLGİLERİ</b>", st["section"]),
        Paragraph(f"<b>Ad Soyad / Ünvan:</b> {_esc(cust_name)}", st["cell"]),
        Paragraph(f"<b>Firma / Tür:</b> {_esc(cust_company)}", st["cell"]),
        Paragraph(f"<b>Telefon:</b> {_esc(cust_phone)}", st["cell"]),
        Paragraph(f"<b>Vergi D. / No:</b> {_esc(cust_tax)}", st["cell"]),
    ]
    if delivered_by:
        deliv_phone = getattr(work_order, "delivered_by_phone", None)
        deliv_str = f"{delivered_by} ({deliv_phone})" if deliv_phone else delivered_by
        cust_block.append(Paragraph(f"<b>Teslim Eden:</b> {_esc(deliv_str)}", st["cell"]))

    veh_block = [
        Paragraph("<b>ARAÇ VE KABUL BİLGİLERİ</b>", st["section"]),
        Paragraph(f"<b>Araç Plakası:</b> {_esc(veh_plate)} ({_esc(priority_str)})", st["cell_bold"]),
        Paragraph(f"<b>Marka / Model:</b> {_esc(veh_model)}", st["cell"]),
        Paragraph(f"<b>Yakıt / Renk:</b> {_esc(veh_fuel)} | {_esc(veh_color)} | Depo: {_esc(fuel_lvl_str)}", st["cell"]),
        Paragraph(f"<b>Şasi No / KM:</b> {_esc(veh_vin)} | {_esc(veh_km)}", st["cell"]),
        Paragraph(f"<b>İşlem / Usta:</b> {_esc(srv_type_str)} | {_esc(mechanic.username if mechanic else 'Genel Servis')}", st["cell"]),
    ]

    info_table = Table([[cust_block, veh_block]], colWidths=[90 * mm, 90 * mm])
    info_table.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("BACKGROUND", (0, 0), (-1, -1), st["slate_light"]),
                ("BOX", (0, 0), (-1, -1), 0.5, st["border"]),
                ("LEFTPADDING", (0, 0), (-1, -1), 8),
                ("RIGHTPADDING", (0, 0), (-1, -1), 8),
                ("TOPPADDING", (0, 0), (-1, -1), 6),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
            ]
        )
    )
    story.append(info_table)
    story.append(Spacer(1, 4 * mm))

    # 3. MÜŞTERİ ŞİKAYETLERİ, KABUL NOTU VE USTA TEŞHİSİ
    complaints_text = work_order.complaints or work_order.complaint
    intake_notes_text = getattr(work_order, "intake_notes", None)
    if complaints_text or work_order.diagnosis or intake_notes_text:
        notes_rows = []
        if complaints_text:
            notes_rows.append(
                [
                    Paragraph("<b>Müşteri Şikayetleri:</b>", st["cell_bold"]),
                    Paragraph(_esc(complaints_text), st["cell"]),
                ]
            )
        if intake_notes_text:
            notes_rows.append(
                [
                    Paragraph("<b>Kabul / Emanet Notu:</b>", st["cell_bold"]),
                    Paragraph(_esc(intake_notes_text), st["cell"]),
                ]
            )
        if work_order.diagnosis:
            notes_rows.append(
                [
                    Paragraph("<b>Ekspertiz / Usta Teşhisi:</b>", st["cell_bold"]),
                    Paragraph(_esc(work_order.diagnosis), st["cell"]),
                ]
            )
        notes_table = Table(notes_rows, colWidths=[50 * mm, 130 * mm])
        notes_table.setStyle(
            TableStyle(
                [
                    ("VALIGN", (0, 0), (-1, -1), "TOP"),
                    ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#FEF3C7")),
                    ("BOX", (0, 0), (-1, -1), 0.5, colors.HexColor("#F59E0B")),
                    ("LEFTPADDING", (0, 0), (-1, -1), 6),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 6),
                    ("TOPPADDING", (0, 0), (-1, -1), 4),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
                ]
            )
        )
        story.append(notes_table)
        story.append(Spacer(1, 4 * mm))

    # 4. YEDEK PARÇA (PART) VE İŞÇİLİK (LABOR) KALEMLERİ TABLOSU
    items_header = [
        Paragraph("#", st["table_header"]),
        Paragraph("Kalem Türü", st["table_header"]),
        Paragraph("Açıklama / Yedek Parça & İşçilik Detayı", st["table_header"]),
        Paragraph("Miktar", st["table_header"]),
        Paragraph("Birim Fiyat", st["table_header"]),
        Paragraph("Toplam Tutar", st["table_header"]),
    ]
    items_data = [items_header]

    calc_parts_sub = Decimal("0.00")
    calc_labor_sub = Decimal("0.00")

    for idx, item in enumerate(work_order.items, 1):
        is_part = item.item_type == "PART"
        type_label = "YEDEK PARÇA" if is_part else "İŞÇİLİK"
        desc = item.description
        if item.spare_part and item.spare_part.oem_code:
            desc = f"{desc} [OEM: {item.spare_part.oem_code}]"

        qty_dec = to_decimal(item.quantity, "1.00")
        u_price_dec = to_decimal(item.unit_price, "0.00")
        t_price_dec = to_decimal(item.total_price, "0.00")

        if is_part:
            calc_parts_sub = to_decimal(calc_parts_sub + t_price_dec)
        else:
            calc_labor_sub = to_decimal(calc_labor_sub + t_price_dec)

        items_data.append(
            [
                Paragraph(str(idx), st["cell"]),
                Paragraph(f"<b>{type_label}</b>", st["cell_bold"] if is_part else st["cell"]),
                Paragraph(_esc(desc), st["cell"]),
                Paragraph(f"{qty_dec:.2f}", st["cell"]),
                Paragraph(format_decimal_currency(u_price_dec), st["cell"]),
                Paragraph(format_decimal_currency(t_price_dec), st["cell_bold"]),
            ]
        )

    if not work_order.items:
        items_data.append(
            [
                Paragraph("-", st["cell"]),
                Paragraph("-", st["cell"]),
                Paragraph("Henüz yedek parça veya işçilik kalemi eklenmemiştir.", st["cell"]),
                Paragraph("0.00", st["cell"]),
                Paragraph(format_decimal_currency(0), st["cell"]),
                Paragraph(format_decimal_currency(0), st["cell"]),
            ]
        )

    items_table = Table(
        items_data,
        colWidths=[10 * mm, 26 * mm, 76 * mm, 18 * mm, 25 * mm, 25 * mm],
    )
    items_style = [
        ("BACKGROUND", (0, 0), (-1, 0), st["navy"]),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ("GRID", (0, 0), (-1, -1), 0.5, st["border"]),
    ]
    for r in range(1, len(items_data)):
        if r % 2 == 0:
            items_style.append(("BACKGROUND", (0, r), (-1, r), st["slate_light"]))
    items_table.setStyle(TableStyle(items_style))
    story.append(items_table)
    story.append(Spacer(1, 4 * mm))

    # 5. ALT TOPLAMLAR VE GENEL TOPLAM (NUMERIC(10, 2) HASSASİYETİYLE)
    parts_tot = to_decimal(work_order.total_parts_amount) if to_decimal(work_order.total_parts_amount) > Decimal("0.00") else calc_parts_sub
    labor_tot = to_decimal(work_order.total_labor_amount) if to_decimal(work_order.total_labor_amount) > Decimal("0.00") else calc_labor_sub
    discount_dec = to_decimal(work_order.discount_amount)
    computed_total = to_decimal(max(Decimal("0.00"), (parts_tot + labor_tot) - discount_dec))
    stored_total = to_decimal(work_order.total_cost or work_order.grand_total)
    final_total = stored_total if stored_total > Decimal("0.00") else computed_total

    paid_dec = to_decimal(getattr(work_order, "paid_amount", None) or Decimal("0.00"))
    rem_dec = max(Decimal("0.00"), to_decimal(final_total - paid_dec))
    pay_status_raw = (getattr(work_order, "payment_status", None) or "UNPAID").upper()
    last_method = getattr(work_order, "last_payment_method", None)
    last_reg = getattr(work_order, "last_payment_register", None)

    reg_labels = {
        "TOROS_KASA": "Toros Kasası",
        "ONPAR_KASA": "OnPar Kasası",
        "CARI_ACIK_HESAP": "Toros Cari Hesap",
    }
    pstatus_labels = {
        "PAID": "ÖDENDİ",
        "PARTIAL": "KISMİ TAHSİLAT",
        "ON_ACCOUNT": "AÇIK HESAP (CARİ)",
        "UNPAID": "ÖDENMEDİ",
    }
    pstatus_text = pstatus_labels.get(pay_status_raw, pay_status_raw)
    if last_method or last_reg:
        detail_parts = [x for x in [last_method, reg_labels.get(last_reg or "", last_reg)] if x]
        if detail_parts:
            pstatus_text = f"{pstatus_text} ({' / '.join(detail_parts)})"

    totals_rows = []
    if show_discount or discount_dec == Decimal("0.00"):
        totals_rows.append(
            [Paragraph("Yedek Parça Ara Toplamı:", st["cell"]), Paragraph(format_decimal_currency(parts_tot), st["cell_bold"])]
        )
        totals_rows.append(
            [Paragraph("İşçilik Ara Toplamı:", st["cell"]), Paragraph(format_decimal_currency(labor_tot), st["cell_bold"])]
        )
    if show_discount and discount_dec > Decimal("0.00"):
        totals_rows.append(
            [
                Paragraph("İskonto Tutarı:", st["cell"]),
                Paragraph(f"-{format_decimal_currency(discount_dec)}", st["cell_bold"]),
            ]
        )
    elif show_discount and discount_dec < Decimal("0.00"):
        totals_rows.append(
            [
                Paragraph("Ek Ücret / Yuvarlama:", st["cell"]),
                Paragraph(f"+{format_decimal_currency(-discount_dec)}", st["cell_bold"]),
            ]
        )
    if paid_dec > Decimal("0.00") or pay_status_raw in ("PAID", "PARTIAL", "ON_ACCOUNT"):
        totals_rows.append(
            [
                Paragraph("Tahsil Edilen:", st["cell"]),
                Paragraph(format_decimal_currency(paid_dec), st["cell_bold"]),
            ]
        )
        totals_rows.append(
            [
                Paragraph("Kalan Bakiye:", st["cell"]),
                Paragraph(format_decimal_currency(rem_dec), st["cell_bold"]),
            ]
        )
    totals_rows.append(
        [
            Paragraph(
                "<b>GENEL TOPLAM:</b>",
                ParagraphStyle("GTLabel", fontName=st["font_bold"], fontSize=11, textColor=st["orange"]),
            ),
            Paragraph(
                f"<b>{format_decimal_currency(final_total)}</b>",
                ParagraphStyle("GTVal", fontName=st["font_bold"], fontSize=12, textColor=st["navy"]),
            ),
        ]
    )

    totals_table = Table(totals_rows, colWidths=[45 * mm, 35 * mm])
    totals_table.setStyle(
        TableStyle(
            [
                ("ALIGN", (0, 0), (-1, -1), "RIGHT"),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("TOPPADDING", (0, 0), (-1, -1), 3),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
                ("LINEABOVE", (0, -1), (-1, -1), 1, st["orange"]),
            ]
        )
    )

    footer_layout = Table(
        [
            [
                Paragraph(
                    f"<b>Ödeme / Kasa Bilgisi:</b> {_esc(pstatus_text)}<br/>"
                    "* İşbu servis formunda yer alan yedek parçalar On-Par stoklarından İç Talep ile temin edilmiştir.<br/>"
                    "* Tüm finansal tutarlar kurumsal ERP Decimal(10,2) hassasiyetiyle hesaplanmıştır.",
                    st["note"],
                ),
                totals_table,
            ]
        ],
        colWidths=[100 * mm, 80 * mm],
    )
    footer_layout.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP")]))
    story.append(KeepTogether([footer_layout]))
    story.append(Spacer(1, 8 * mm))

    # 6. İMZA ALANLARI
    sign_table = Table(
        [
            [
                Paragraph("<b>SERVİS YETKİLİSİ (TESLİM EDEN)</b>", st["cell_bold"]),
                Paragraph("<b>ARAÇ SAHİBİ / MÜŞTERİ (TESLİM ALAN)</b>", st["cell_bold"]),
            ],
            [
                Paragraph("<br/><br/>İmza / Kaşe: _______________________", st["cell"]),
                Paragraph("<br/><br/>İmza: _______________________", st["cell"]),
            ],
        ],
        colWidths=[90 * mm, 90 * mm],
    )
    sign_table.setStyle(TableStyle([("ALIGN", (0, 0), (-1, -1), "CENTER")]))
    story.append(KeepTogether([sign_table]))

    doc.build(story)
    buffer.seek(0)
    return buffer


def generate_toros_work_order_pdf(
    db: Session, work_order_id: int, show_discount: Optional[bool] = None
) -> Tuple[str, str, io.BytesIO]:
    """
    Verilen work_order_id için 'TOROS TAMİRHANE SERVİS FORMU' PDF'ini oluşturur,
    sunucudaki statik klasöre kaydeder ve (dosya_yolu, statik_url, byte_buffer) döner.
    """
    work_order = db.query(models.WorkOrder).filter(models.WorkOrder.id == work_order_id).first()
    if not work_order:
        raise ValueError(f"İş emri bulunamadı (work_order_id={work_order_id}).")

    if show_discount is None:
        show_discount = _default_show_discount(db)
    pdf_buffer = build_toros_work_order_pdf_bytes(work_order, show_discount=show_discount)
    safe_order_no = "".join(c if c.isalnum() or c in ("-", "_") else "_" for c in (work_order.order_number or f"WO_{work_order.id}"))
    filename = f"TOROS_SERVIS_FORMU_{safe_order_no}.pdf"
    file_path = os.path.join(STATIC_PDF_DIR, filename)
    static_url = f"/static/pdfs/{filename}"

    with open(file_path, "wb") as f:
        f.write(pdf_buffer.getvalue())

    work_order.invoice_pdf_path = static_url
    db.commit()

    pdf_buffer.seek(0)
    return file_path, static_url, pdf_buffer


# ==============================================================================
# GÖREV 2: ONPAR YEDEK PARÇA SATIŞ FİŞİ / EKSTRE PDF DÖKÜMÜ
# Başlık: 'ONPAR YEDEK PARÇA SATIŞ FİŞİ'
# ==============================================================================

def _default_show_discount(db: Session) -> bool:
    try:
        row = db.query(models.AppSetting).filter(models.AppSetting.key == "show_discount_on_documents").first()
        return not (row is not None and (row.value or "").strip() in ("0", "false", "False"))
    except Exception:
        return True


def build_onpar_sales_receipt_pdf_bytes(
    sales: List[models.SaleRecord],
    customer: Optional[models.Customer] = None,
    receipt_title_no: Optional[str] = None,
    show_discount: bool = True,
) -> io.BytesIO:
    """
    Belirli bir satış sepetini (sale_id / sale_ids) veya bir müşterinin açık hesap
    (veresiye) satışlarını 'ONPAR YEDEK PARÇA SATIŞ FİŞİ' başlığıyla Decimal(10, 2)
    hassasiyetli kurumsal PDF tablosu olarak üretir.
    """
    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        leftMargin=15 * mm,
        rightMargin=15 * mm,
        topMargin=15 * mm,
        bottomMargin=15 * mm,
    )

    st = _build_corporate_styles()
    story = []

    now_str = datetime.now(timezone.utc).strftime("%d.%m.%Y %H:%M")
    if not receipt_title_no:
        if sales and len(sales) == 1:
            receipt_title_no = f"FIS-{sales[0].id:05d}"
        elif customer:
            receipt_title_no = f"CARI-EKSTRE-{customer.id:04d}"
        else:
            receipt_title_no = f"SEPET-{int(datetime.now().timestamp())}"

    # 1. ÜST BAŞLIK: ONPAR YEDEK PARÇA SATIŞ FİŞİ
    header_data = [
        [
            Paragraph("<b>ONPAR YEDEK PARÇA SATIŞ FİŞİ</b>", st["title"]),
            Paragraph(f"<b>Belge No: {receipt_title_no}</b>", st["header_right"]),
        ],
        [
            Paragraph("On-Par Otomotiv Yedek Parça B2B & Perakende POS Sistemi", st["subtitle"]),
            Paragraph(f"Düzenlenme Tarihi: {now_str}", st["header_right_sub"]),
        ],
    ]
    header_table = Table(header_data, colWidths=[115 * mm, 65 * mm])
    header_table.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
                ("TOPPADDING", (0, 0), (-1, -1), 0),
            ]
        )
    )
    story.append(header_table)
    story.append(Spacer(1, 3 * mm))
    story.append(HRFlowable(width="100%", thickness=1.5, color=st["orange"], spaceBefore=0, spaceAfter=4 * mm))

    # 2. MÜŞTERİ (CARİ) VE FİŞ ÖZET BİLGİLERİ
    if not customer and sales and sales[0].customer:
        customer = sales[0].customer

    first_sale = sales[0] if sales else None
    is_virman_receipt = bool(
        first_sale
        and (
            (getattr(first_sale, "sale_type", None) or "").upper() == "TOROS_VIRMAN"
            or (first_sale.payment_method or "").upper() == "TOROS_VIRMAN"
        )
    )

    if customer:
        cust_name = customer.name
        cust_company = customer.company_name or "-"
        cust_phone = customer.phone or "-"
    elif first_sale and getattr(first_sale, "buyer_name", None):
        cust_name = first_sale.buyer_name
        cust_company = "Toros Tamirhane İç Parça Virmanı" if is_virman_receipt else "-"
        cust_phone = "-"
    else:
        cust_name = "Toros Oto Servis (İç Virman)" if is_virman_receipt else "Perakende Müşteri"
        cust_company = "Şirketler Arası Parça Mahsubu" if is_virman_receipt else "-"
        cust_phone = "-"

    payment_method = (
        "Toros Virman (İç Parça Mahsubu)"
        if is_virman_receipt
        else (first_sale.payment_method if first_sale else "Açık Hesap")
    )

    left_info = [
        Paragraph("<b>MÜŞTERİ / CARİ BİLGİLERİ</b>", st["section"]),
        Paragraph(f"<b>Müşteri / Usta:</b> {_esc(cust_name)}", st["cell"]),
        Paragraph(f"<b>Firma Ünvanı:</b> {_esc(cust_company)}", st["cell"]),
        Paragraph(f"<b>Telefon:</b> {_esc(cust_phone)}", st["cell"]),
    ]

    right_info = [
        Paragraph("<b>SATIŞ VE BAKİYE ÖZETİ</b>", st["section"]),
        Paragraph(f"<b>Ödeme / Kayıt Türü:</b> {_esc(payment_method)}", st["cell"]),
        Paragraph(f"<b>Kalem Sayısı:</b> {len(sales)} Adet Kalem", st["cell"]),
    ]
    if is_virman_receipt and first_sale is not None:
        wo_no = getattr(first_sale, "work_order_number", None) or (
            f"#{first_sale.work_order_id}" if getattr(first_sale, "work_order_id", None) else "-"
        )
        v_plate = getattr(first_sale, "vehicle_plate", None) or "-"
        right_info.append(
            Paragraph(
                f"<b>İş Emri / Plaka:</b> {_esc(wo_no)} | {_esc(v_plate)}",
                st["cell_bold"],
            )
        )
    elif first_sale is not None:
        retail_plate = next(
            (getattr(s, "vehicle_plate", None) for s in sales if getattr(s, "vehicle_plate", None)),
            None,
        )
        if retail_plate:
            right_info.append(
                Paragraph(
                    f"<b>Araç Plakası:</b> {_esc(retail_plate)}",
                    st["cell_bold"],
                )
            )
    if customer is not None:
        right_info.append(
            Paragraph(
                f"<b>Güncel On-Par Cari Borcu:</b> {format_decimal_currency(customer.onpar_balance)}",
                st["cell_bold"],
            )
        )
        right_info.append(
            Paragraph(
                f"<b>Güncel Toros Tamirhane Borcu:</b> {format_decimal_currency(customer.toros_balance)}",
                st["cell"],
            )
        )

    info_table = Table([[left_info, right_info]], colWidths=[90 * mm, 90 * mm])
    info_table.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("BACKGROUND", (0, 0), (-1, -1), st["slate_light"]),
                ("BOX", (0, 0), (-1, -1), 0.5, st["border"]),
                ("LEFTPADDING", (0, 0), (-1, -1), 8),
                ("RIGHTPADDING", (0, 0), (-1, -1), 8),
                ("TOPPADDING", (0, 0), (-1, -1), 6),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
            ]
        )
    )
    story.append(info_table)
    story.append(Spacer(1, 4 * mm))

    # 3. SATILAN YEDEK PARÇALAR TABLOSU
    table_header = [
        Paragraph("#", st["table_header"]),
        Paragraph("Tarih", st["table_header"]),
        Paragraph("Yedek Parça Adı / OEM", st["table_header"]),
        Paragraph("Adet", st["table_header"]),
        Paragraph("Birim Fiyat", st["table_header"]),
        Paragraph("Toplam Tutar", st["table_header"]),
    ]
    rows = [table_header]
    grand_total_dec = Decimal("0.00")
    gross_total_dec = Decimal("0.00")
    discount_total_dec = Decimal("0.00")
    credit_total_dec = Decimal("0.00")

    for idx, s in enumerate(sales, 1):
        sale_dt = (s.sale_date or datetime.now(timezone.utc)).strftime("%d.%m.%Y %H:%M")
        part_label = s.part_name
        if s.spare_part and s.spare_part.oem_code:
            part_label = f"{part_label} (OEM: {s.spare_part.oem_code})"

        u_price = to_decimal(s.unit_price)
        t_price = to_decimal(s.total_price)
        if t_price <= Decimal("0.00") and u_price > Decimal("0.00"):
            t_price = to_decimal(u_price * Decimal(str(s.quantity)))

        grand_total_dec = to_decimal(grand_total_dec + t_price)
        line_disc = to_decimal(getattr(s, "discount_amount", None))
        discount_total_dec = to_decimal(discount_total_dec + line_disc)
        gross_total_dec = to_decimal(gross_total_dec + t_price + line_disc)
        if getattr(s, "credit_amount", None) is not None:
            credit_total_dec = to_decimal(credit_total_dec + to_decimal(s.credit_amount))
        if not show_discount and s.quantity:
            # İskonto gizli: anlaşılan net birim fiyat basılır
            u_price = to_decimal(t_price / Decimal(str(s.quantity)))

        rows.append(
            [
                Paragraph(str(idx), st["cell"]),
                Paragraph(sale_dt, st["cell"]),
                Paragraph(_esc(part_label), st["cell"]),
                Paragraph(str(s.quantity), st["cell"]),
                Paragraph(format_decimal_currency(u_price), st["cell"]),
                Paragraph(format_decimal_currency(t_price), st["cell_bold"]),
            ]
        )

    if not sales:
        rows.append(
            [
                Paragraph("-", st["cell"]),
                Paragraph("-", st["cell"]),
                Paragraph("Kayıtlı satış kalemi bulunamadı.", st["cell"]),
                Paragraph("0", st["cell"]),
                Paragraph(format_decimal_currency(0), st["cell"]),
                Paragraph(format_decimal_currency(0), st["cell"]),
            ]
        )

    sales_table = Table(
        rows,
        colWidths=[10 * mm, 28 * mm, 76 * mm, 16 * mm, 25 * mm, 25 * mm],
    )
    t_style = [
        ("BACKGROUND", (0, 0), (-1, 0), st["navy"]),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ("GRID", (0, 0), (-1, -1), 0.5, st["border"]),
    ]
    for r in range(1, len(rows)):
        if r % 2 == 0:
            t_style.append(("BACKGROUND", (0, r), (-1, r), st["slate_light"]))
    sales_table.setStyle(TableStyle(t_style))
    story.append(sales_table)
    story.append(Spacer(1, 4 * mm))

    # 4. GENEL TOPLAM TABLOSU (DECIMAL HASSASİYETİYLE)
    totals_rows = []
    if show_discount and discount_total_dec != Decimal("0.00"):
        totals_rows.append(
            [
                Paragraph("Ara Toplam:", st["cell"]),
                Paragraph(format_decimal_currency(gross_total_dec), st["cell_bold"]),
            ]
        )
        totals_rows.append(
            [
                Paragraph("İskonto:" if discount_total_dec > 0 else "Ek Ücret / Yuvarlama:", st["cell"]),
                Paragraph(
                    ("-" if discount_total_dec > 0 else "+") + format_decimal_currency(abs(discount_total_dec)),
                    st["cell_bold"],
                ),
            ]
        )
    else:
        totals_rows.append(
            [
                Paragraph("Kalemler Ara Toplamı:", st["cell"]),
                Paragraph(format_decimal_currency(grand_total_dec), st["cell_bold"]),
            ]
        )
    if Decimal("0.00") < credit_total_dec < grand_total_dec:
        totals_rows.append(
            [
                Paragraph("Peşin Alınan:", st["cell"]),
                Paragraph(format_decimal_currency(grand_total_dec - credit_total_dec), st["cell_bold"]),
            ]
        )
        totals_rows.append(
            [
                Paragraph("Cariye Yazılan:", st["cell"]),
                Paragraph(format_decimal_currency(credit_total_dec), st["cell_bold"]),
            ]
        )
    totals_rows.append(
        [
            Paragraph(
                "<b>GENEL TOPLAM:</b>",
                ParagraphStyle("OnParGT", fontName=st["font_bold"], fontSize=11, textColor=st["orange"]),
            ),
            Paragraph(
                f"<b>{format_decimal_currency(grand_total_dec)}</b>",
                ParagraphStyle("OnParGTV", fontName=st["font_bold"], fontSize=12, textColor=st["navy"]),
            ),
        ]
    )
    totals_table = Table(totals_rows, colWidths=[45 * mm, 35 * mm])
    totals_table.setStyle(
        TableStyle(
            [
                ("ALIGN", (0, 0), (-1, -1), "RIGHT"),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("TOPPADDING", (0, 0), (-1, -1), 3),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
                ("LINEABOVE", (0, -1), (-1, -1), 1, st["orange"]),
            ]
        )
    )

    footer_layout = Table(
        [
            [
                Paragraph(
                    "* İşbu belge On-Par Otomotiv ERP & POS sistemi tarafından Decimal(10,2) hassasiyetle üretilmiştir.<br/>"
                    "* Satılan yedek parçaların iade ve değişim işlemlerinde bu fiş ibraz edilmelidir.",
                    st["note"],
                ),
                totals_table,
            ]
        ],
        colWidths=[100 * mm, 80 * mm],
    )
    footer_layout.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP")]))
    story.append(KeepTogether([footer_layout]))

    doc.build(story)
    buffer.seek(0)
    return buffer


def generate_onpar_sale_receipt_pdf(
    db: Session,
    sale_id: Optional[int] = None,
    sale_ids: Optional[List[int]] = None,
    customer_id: Optional[int] = None,
    show_discount: Optional[bool] = None,
) -> Tuple[str, str, io.BytesIO]:
    """
    OnPar Yedek Parça Satış Fişi veya Müşteri Açık Hesap Satış Ekstresi PDF'ini üretir,
    statik klasöre kaydeder ve (dosya_yolu, statik_url, byte_buffer) döner.
    """
    customer = None
    sales: List[models.SaleRecord] = []

    if sale_ids:
        sales = (
            db.query(models.SaleRecord)
            .filter(models.SaleRecord.id.in_(sale_ids), models.SaleRecord.is_deleted == False)
            .order_by(models.SaleRecord.id.asc())
            .all()
        )
        if not sales:
            raise ValueError("Belirtilen satış kayıtları bulunamadı.")
        if sales[0].customer_id:
            customer = db.query(models.Customer).filter(models.Customer.id == sales[0].customer_id).first()
        filename = f"ONPAR_SATIS_FISI_SEPET_{sales[0].id}.pdf"
        receipt_no = f"FIS-{sales[0].id:05d}"

    elif sale_id is not None:
        sale = (
            db.query(models.SaleRecord)
            .filter(models.SaleRecord.id == sale_id, models.SaleRecord.is_deleted == False)
            .first()
        )
        if not sale:
            raise ValueError(f"Satış kaydı bulunamadı (sale_id={sale_id}).")
        sales = [sale]
        if sale.customer_id:
            customer = db.query(models.Customer).filter(models.Customer.id == sale.customer_id).first()
        filename = f"ONPAR_SATIS_FISI_{sale.id}.pdf"
        receipt_no = f"FIS-{sale.id:05d}"

    elif customer_id is not None:
        customer = (
            db.query(models.Customer)
            .filter(models.Customer.id == customer_id, models.Customer.is_deleted == False)
            .first()
        )
        if not customer:
            raise ValueError(f"Müşteri bulunamadı (customer_id={customer_id}).")
        sales = (
            db.query(models.SaleRecord)
            .filter(
                models.SaleRecord.customer_id == customer_id,
                models.SaleRecord.payment_method == "Açık Hesap",
                models.SaleRecord.is_deleted == False,
            )
            .order_by(models.SaleRecord.sale_date.desc())
            .all()
        )
        filename = f"ONPAR_CARI_EKSTRE_{customer.id}.pdf"
        receipt_no = f"EKSTRE-{customer.id:04d}"
    else:
        raise ValueError("PDF oluşturmak için sale_id, sale_ids veya customer_id belirtilmelidir.")

    if show_discount is None:
        show_discount = _default_show_discount(db)
    pdf_buffer = build_onpar_sales_receipt_pdf_bytes(
        sales=sales,
        customer=customer,
        receipt_title_no=receipt_no,
        show_discount=show_discount,
    )
    file_path = os.path.join(STATIC_PDF_DIR, filename)
    static_url = f"/static/pdfs/{filename}"

    with open(file_path, "wb") as f:
        f.write(pdf_buffer.getvalue())

    pdf_buffer.seek(0)
    return file_path, static_url, pdf_buffer
