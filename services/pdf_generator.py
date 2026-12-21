"""
On-Par Enterprise ERP & Toros Tamirhane - Kurumsal PDF Raporlama ve Fatura Motoru (Faz 4)
Clean Architecture & SOLID uyumlu, Decimal (Numeric(10, 2)) finansal hassasiyetli PDF Üretim Servisi.

ONPAR YEDEK PARÇA SATIŞ FİŞİ / CARİ EKSTRE (Sales Receipt & Customer Statement PDF Dökümü)
Toros servis formu (müşteri / patron nüshası): services/pdf_service.py

PDF diske YAZILMAZ; bayt olarak döner. Saatler Europe/Istanbul.
"""

import io
from datetime import datetime, timedelta, timezone, tzinfo
from decimal import Decimal
from typing import List, Optional, Tuple
from xml.sax.saxutils import escape as _xml_escape
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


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


def _load_istanbul_tz() -> tzinfo:
    try:
        return ZoneInfo("Europe/Istanbul")
    except ZoneInfoNotFoundError:  # tzdata kurulu değil; Türkiye 2016'dan beri sabit UTC+3
        return timezone(timedelta(hours=3))


ISTANBUL_TZ = _load_istanbul_tz()


def format_istanbul(value: Optional[datetime]) -> str:
    """Saat dilimsiz değerler UTC sayılır (SQLite saat dilimini saklamaz)."""
    if value is None:
        return ""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(ISTANBUL_TZ).strftime("%d.%m.%Y %H:%M")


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
        "contact": ParagraphStyle(
            "ERPContact",
            parent=styles["Normal"],
            fontName=font_reg,
            fontSize=8,
            leading=10,
            textColor=colors.HexColor("#475569"),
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

    now_str = format_istanbul(datetime.now(timezone.utc))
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
        sale_dt = format_istanbul(s.sale_date or datetime.now(timezone.utc))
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
) -> Tuple[str, bytes]:
    """
    OnPar Yedek Parça Satış Fişi veya Müşteri Açık Hesap Satış Ekstresi PDF'ini üretir ve
    (dosya adı, PDF) döner. Yetki kontrolü çağıran uca aittir.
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
    return filename, pdf_buffer.getvalue()
