"""
On-Par Enterprise ERP - Toros Dinamik Fatura ve İş Emri PDF Oluşturma Servisi
ReportLab tabanlı, kurumsal tasarımlı, Türkçe karakter destekli PDF motoru.
"""

import io
from datetime import datetime, timezone
from reportlab.lib.pagesizes import A4
from reportlab.lib import colors
from reportlab.lib.units import mm
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.platypus import (
    SimpleDocTemplate,
    Paragraph,
    Spacer,
    Table,
    TableStyle,
    KeepTogether,
    HRFlowable
)
import models
from services.pdf_fonts import (
    FONT_BOLD,
    FONT_ITALIC,
    FONT_REGULAR,
    register_unicode_fonts,
)
from services.pdf_generator import format_decimal_currency as _tl


def generate_work_order_invoice_pdf(work_order: models.WorkOrder) -> io.BytesIO:
    """
    Kapanan veya tamamlanan bir Toros iş emri için kurumsal, çift logolu/başlıklı,
    araç, müşteri, parça ve işçilik detaylarını dökümleyen A4 PDF üretir.
    Dönüş: io.BytesIO byte stream.
    """
    # Türkçe glifli Unicode TTF (Helvetica'ya asla düşmez)
    register_unicode_fonts()
    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        leftMargin=15 * mm,
        rightMargin=15 * mm,
        topMargin=15 * mm,
        bottomMargin=15 * mm
    )

    styles = getSampleStyleSheet()

    # Özel Kurumsal Tipografi Stilleri
    navy_color = colors.HexColor("#0F172A")    # Corporate Navy
    orange_color = colors.HexColor("#EA580C")  # Energetic Orange
    slate_dark = colors.HexColor("#1E293B")
    slate_light = colors.HexColor("#F8FAFC")
    border_color = colors.HexColor("#CBD5E1")

    title_style = ParagraphStyle(
        'DocTitle',
        parent=styles['Normal'],
        fontName=FONT_BOLD,
        fontSize=18,
        leading=22,
        textColor=navy_color
    )

    subtitle_style = ParagraphStyle(
        'DocSubtitle',
        parent=styles['Normal'],
        fontName=FONT_REGULAR,
        fontSize=9,
        leading=12,
        textColor=orange_color
    )

    header_right_style = ParagraphStyle(
        'HeaderRight',
        parent=styles['Normal'],
        fontName=FONT_BOLD,
        fontSize=11,
        leading=14,
        alignment=2,  # Sağa yaslı
        textColor=navy_color
    )

    header_right_sub = ParagraphStyle(
        'HeaderRightSub',
        parent=styles['Normal'],
        fontName=FONT_REGULAR,
        fontSize=9,
        leading=12,
        alignment=2,
        textColor=colors.HexColor("#475569")
    )

    section_heading = ParagraphStyle(
        'SectionHeading',
        parent=styles['Normal'],
        fontName=FONT_BOLD,
        fontSize=11,
        leading=14,
        textColor=navy_color
    )

    cell_style = ParagraphStyle(
        'Cell',
        parent=styles['Normal'],
        fontName=FONT_REGULAR,
        fontSize=8.5,
        leading=11,
        textColor=slate_dark
    )

    cell_bold = ParagraphStyle(
        'CellBold',
        parent=styles['Normal'],
        fontName=FONT_BOLD,
        fontSize=8.5,
        leading=11,
        textColor=navy_color
    )

    table_header_style = ParagraphStyle(
        'TableHeader',
        parent=styles['Normal'],
        fontName=FONT_BOLD,
        fontSize=9,
        leading=12,
        textColor=colors.white
    )

    story = []

    # ---------------------------------------------------------
    # 1. BAŞLIK VE KURUMSAL BİLGİ
    # ---------------------------------------------------------
    header_data = [
        [
            Paragraph("<b>ON-PAR & TOROS OTO SERVİS</b>", title_style),
            Paragraph(f"<b>İŞ EMRİ VE SERVİS FATURASI</b>", header_right_style)
        ],
        [
            Paragraph("Yedek Parça B2B & Yetkili Özel Servis ERP Sistemi", subtitle_style),
            Paragraph(f"İş Emri No: <b>{work_order.order_number}</b>", header_right_sub)
        ]
    ]

    header_table = Table(header_data, colWidths=[100 * mm, 80 * mm])
    header_table.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 2),
        ('TOPPADDING', (0, 0), (-1, -1), 0),
    ]))
    story.append(header_table)
    story.append(Spacer(1, 4 * mm))
    story.append(HRFlowable(width="100%", thickness=1.5, color=orange_color, spaceBefore=0, spaceAfter=4 * mm))

    # ---------------------------------------------------------
    # 2. MÜŞTERİ VE ARAÇ BİLGİLERİ (YAN YANA KUTULAR)
    # ---------------------------------------------------------
    customer = work_order.customer
    vehicle = work_order.vehicle
    mechanic = work_order.assigned_mechanic

    cust_name = customer.name if customer else "Belirtilmemiş"
    cust_phone = customer.phone or "-" if customer else "-"
    cust_tax = f"{customer.tax_office or ''} / {customer.tax_number or ''}" if (customer and (customer.tax_office or customer.tax_number)) else "-"

    veh_plate = work_order.vehicle_plate or (vehicle.plate_number if vehicle else "Plakasız")
    veh_model = f"{vehicle.brand} {vehicle.model} ({vehicle.model_year or '-'})" if vehicle else "-"
    veh_vin = vehicle.vin_number or "-" if vehicle else "-"
    veh_km = f"{work_order.mileage_in or vehicle.mileage or 0:,} KM" if vehicle else "-"

    now_str = (work_order.closed_at or datetime.now(timezone.utc)).strftime("%d.%m.%Y %H:%M")

    cust_block = [
        Paragraph("<b>MÜŞTERİ BİLGİLERİ</b>", section_heading),
        Paragraph(f"<b>Müşteri:</b> {cust_name}", cell_style),
        Paragraph(f"<b>Telefon:</b> {cust_phone}", cell_style),
        Paragraph(f"<b>Vergi D./No:</b> {cust_tax}", cell_style),
    ]

    veh_block = [
        Paragraph("<b>ARAÇ VE SERVİS BİLGİLERİ</b>", section_heading),
        Paragraph(f"<b>Plaka:</b> <font color='#EA580C'><b>{veh_plate}</b></font>", cell_bold),
        Paragraph(f"<b>Araç:</b> {veh_model}", cell_style),
        Paragraph(f"<b>Şasi / KM:</b> {veh_vin} | {veh_km}", cell_style),
        Paragraph(f"<b>Servis Tarihi:</b> {now_str}", cell_style),
        Paragraph(f"<b>Sorumlu Usta:</b> {mechanic.username if mechanic else 'Genel Servis'}", cell_style),
    ]

    info_data = [[cust_block, veh_block]]
    info_table = Table(info_data, colWidths=[90 * mm, 90 * mm])
    info_table.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('BACKGROUND', (0, 0), (-1, -1), slate_light),
        ('BOX', (0, 0), (-1, -1), 0.5, border_color),
        ('LEFTPADDING', (0, 0), (-1, -1), 8),
        ('RIGHTPADDING', (0, 0), (-1, -1), 8),
        ('TOPPADDING', (0, 0), (-1, -1), 6),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 6),
    ]))
    story.append(info_table)
    story.append(Spacer(1, 4 * mm))

    # Müşteri Şikayeti / Usta Teşhisi varsa göster
    complaint_text = work_order.complaints or work_order.complaint
    if complaint_text or work_order.diagnosis:
        notes_rows = []
        if complaint_text:
            notes_rows.append([Paragraph("<b>Müşteri Şikayeti / Talep:</b>", cell_bold), Paragraph(complaint_text, cell_style)])
        if work_order.diagnosis:
            notes_rows.append([Paragraph("<b>Usta Teşhisi / Yapılan İşlem:</b>", cell_bold), Paragraph(work_order.diagnosis, cell_style)])
        notes_table = Table(notes_rows, colWidths=[55 * mm, 125 * mm])
        notes_table.setStyle(TableStyle([
            ('VALIGN', (0, 0), (-1, -1), 'TOP'),
            ('BACKGROUND', (0, 0), (-1, -1), colors.HexColor("#FEF3C7")), # Hafif sarı
            ('BOX', (0, 0), (-1, -1), 0.5, colors.HexColor("#F59E0B")),
            ('TOPPADDING', (0, 0), (-1, -1), 4),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
        ]))
        story.append(notes_table)
        story.append(Spacer(1, 4 * mm))

    # ---------------------------------------------------------
    # 3. HARCAMA KALEMLERİ TABLOSU (PARÇA & İŞÇİLİK)
    # ---------------------------------------------------------
    items_header = [
        Paragraph("No", table_header_style),
        Paragraph("Tür", table_header_style),
        Paragraph("Açıklama / Parça Adı", table_header_style),
        Paragraph("Miktar", table_header_style),
        Paragraph("Birim Fiyat", table_header_style),
        Paragraph("Tutar", table_header_style),
    ]

    items_data = [items_header]

    for idx, item in enumerate(work_order.items, 1):
        type_badge = "PARÇA" if item.item_type == "PART" else "İŞÇİLİK"
        desc = item.description
        if item.spare_part and item.spare_part.oem_code:
            desc = f"{desc} (OEM: {item.spare_part.oem_code})"

        items_data.append([
            Paragraph(str(idx), cell_style),
            Paragraph(f"<b>{type_badge}</b>", cell_bold if item.item_type == "PART" else cell_style),
            Paragraph(desc, cell_style),
            Paragraph(f"{item.quantity:.1f}", cell_style),
            Paragraph(_tl(item.unit_price), cell_style),
            Paragraph(_tl(item.total_price), cell_bold),
        ])

    if len(work_order.items) == 0:
        items_data.append([
            Paragraph("-", cell_style),
            Paragraph("-", cell_style),
            Paragraph("İş emrine henüz harcama kalemi girilmemiş.", cell_style),
            Paragraph("-", cell_style),
            Paragraph("-", cell_style),
            Paragraph(_tl(0), cell_style),
        ])

    items_table = Table(
        items_data,
        colWidths=[10 * mm, 22 * mm, 80 * mm, 18 * mm, 25 * mm, 25 * mm]
    )

    items_table_style = [
        ('BACKGROUND', (0, 0), (-1, 0), navy_color),
        ('ALIGN', (0, 0), (-1, -1), 'LEFT'),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('TOPPADDING', (0, 0), (-1, -1), 4),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
        ('GRID', (0, 0), (-1, -1), 0.5, border_color),
    ]

    # Satır arkaplan alternatifi
    for r in range(1, len(items_data)):
        if r % 2 == 0:
            items_table_style.append(('BACKGROUND', (0, r), (-1, r), slate_light))

    items_table.setStyle(TableStyle(items_table_style))
    story.append(items_table)
    story.append(Spacer(1, 4 * mm))

    # ---------------------------------------------------------
    # 4. TOPLAM HESAPLAMA TABLOSU
    # ---------------------------------------------------------
    parts_tot = float(work_order.total_parts_amount or 0.0)
    labor_tot = float(work_order.total_labor_amount or 0.0)
    discount = float(work_order.discount_amount or 0.0)
    subtotal = (parts_tot + labor_tot) - discount
    raw_grand = float(work_order.grand_total or work_order.total_cost or 0.0)
    grand_total = raw_grand if raw_grand > 0 else max(0.0, subtotal)

    totals_data = [
        [Paragraph("Yedek Parça Toplamı:", cell_style), Paragraph(_tl(parts_tot), cell_bold)],
        [Paragraph("İşçilik Toplamı:", cell_style), Paragraph(_tl(labor_tot), cell_bold)],
    ]

    if discount > 0:
        totals_data.append([
            Paragraph("Uygulanan İskonto:", cell_style),
            Paragraph("-" + _tl(discount), cell_bold)
        ])

    totals_data.append([
        Paragraph("<b>GENEL TOPLAM:</b>", ParagraphStyle('GT', parent=styles['Normal'], fontName=FONT_BOLD, fontSize=12, textColor=orange_color)),
        Paragraph(f"<b>{_tl(grand_total)}</b>", ParagraphStyle('GTV', parent=styles['Normal'], fontName=FONT_BOLD, fontSize=13, textColor=navy_color))
    ])

    totals_table = Table(totals_data, colWidths=[40 * mm, 35 * mm])
    totals_table.setStyle(TableStyle([
        ('ALIGN', (0, 0), (-1, -1), 'RIGHT'),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('TOPPADDING', (0, 0), (-1, -1), 3),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
        ('LINEBELOW', (0, -2), (-1, -2), 1, orange_color),
    ]))

    # Sağ alt köşeye yaslamak için çift sütunlu düzenleyici
    layout_data = [
        [
            Paragraph(
                "<i>* Parça değişimleri On-Par stok takip sistemi güvencesiyle yapılmıştır.<br/>"
                "* Bu belge yetkili servis iş emri dökümü olup resmi tahsilat yerine geçer.</i>",
                ParagraphStyle('Note', parent=styles['Normal'], fontName=FONT_ITALIC, fontSize=7.5, textColor=colors.HexColor("#64748B"))
            ),
            totals_table
        ]
    ]
    layout_table = Table(layout_data, colWidths=[105 * mm, 75 * mm])
    layout_table.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('TOPPADDING', (0, 0), (-1, -1), 0),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 0),
    ]))
    story.append(KeepTogether([layout_table]))
    story.append(Spacer(1, 8 * mm))

    # ---------------------------------------------------------
    # 5. İMZA ALANLARI
    # ---------------------------------------------------------
    sign_data = [
        [
            Paragraph("<b>TESLİM EDEN (SERVİS YETKİLİSİ)</b>", cell_bold),
            Paragraph("<b>TESLİM ALAN (MÜŞTERİ)</b>", cell_bold)
        ],
        [
            Paragraph("<br/><br/>İmza: _______________________", cell_style),
            Paragraph("<br/><br/>İmza: _______________________", cell_style)
        ]
    ]
    sign_table = Table(sign_data, colWidths=[90 * mm, 90 * mm])
    sign_table.setStyle(TableStyle([
        ('ALIGN', (0, 0), (-1, -1), 'CENTER'),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
    ]))
    story.append(KeepTogether([sign_table]))

    doc.build(story)
    buffer.seek(0)
    return buffer
