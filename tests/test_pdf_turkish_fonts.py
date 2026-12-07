"""
PDF Türkçe Karakter (İ, ı, Ş, ş, Ğ, ğ, ₺) ve Gömülü Unicode TTF Testleri

Canlı Linux Docker'da `TOROS_SERVIS_FORMU_*.pdf` içinde Türkçe harfler siyah kare (■) çıkıyordu:
ReportLab sistemde TTF bulamayınca Helvetica'ya (Type1, Türkçe glifsiz) düşüyordu.
Bu testler tüm backend PDF'lerinin (Toros Servis Formu, OnPar Satış Fişi, Cari Ekstre,
İş Emri Faturası) Türkçe test metniyle üretildiğini ve PDF'e TrueType font gömüldüğünü,
hiçbir yerde Helvetica kullanılmadığını doğrular.

Çalıştırma: python -m unittest tests.test_pdf_turkish_fonts -v
"""

import os
import re
import sys
import unittest
import zlib
from decimal import Decimal

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

import models
from database import Base
from services import pdf_fonts
from services.pdf_generator import (
    build_onpar_sales_receipt_pdf_bytes,
    build_toros_work_order_pdf_bytes,
    format_decimal_currency,
)
from services.pdf_service import generate_work_order_invoice_pdf

TR_TEXT = "ŞĞÜİÖÇ şğüiöç ₺"


def _pdf_font_report(pdf_bytes: bytes) -> dict:
    """PDF içindeki font sözlüklerini (sıkıştırılmamış nesne başlıkları) çözümler."""
    base_fonts = set(re.findall(rb"/BaseFont\s*/([A-Za-z0-9+\-_]+)", pdf_bytes))
    return {
        "base_fonts": {b.decode("ascii", "ignore") for b in base_fonts},
        "has_truetype_file": b"/FontFile2" in pdf_bytes,
        "has_type0": b"/Subtype /TrueType" in pdf_bytes or b"/Subtype /Type0" in pdf_bytes,
    }


class TestPdfTurkishFonts(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fonts = pdf_fonts.register_unicode_fonts()

    def setUp(self):
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Session = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)
        Base.metadata.create_all(bind=self.engine)
        self.db = Session()

        self.user = models.User(
            username="pdf_test_usta", hashed_password="x", role="admin", is_active=True
        )
        self.part = models.SparePart(
            name=f"Şanzıman Yağı {TR_TEXT}",
            brand="Liqui Moly",
            barcode="8680000000999",
            oem_code="ĞÜŞ-İÖÇ-001",
            stock_quantity=10,
            buy_price=Decimal("100.00"),
            sell_price=Decimal("1500.50"),
            min_stock_alert=1,
        )
        self.customer = models.Customer(
            name=f"Işıl Güneş Oto {TR_TEXT}",
            phone="05550000000",
        )
        self.toros_customer = models.TorosCustomer(full_name=f"İsmail Çağlar {TR_TEXT}")
        self.db.add_all([self.user, self.part, self.customer, self.toros_customer])
        self.db.commit()

        self.vehicle = models.TorosVehicle(
            plate="34ABC123",
            brand="Renault",
            model="Master III",
            toros_customer_id=self.toros_customer.id,
        )
        self.db.add(self.vehicle)
        self.db.commit()

        self.work_order = models.WorkOrder(
            order_number="TOROS-2026-0005",
            vehicle_id=self.vehicle.id,
            vehicle_plate="34ABC123",
            toros_customer_id=self.toros_customer.id,
            assigned_mechanic_id=self.user.id,
            complaint=f"Motor ısınıyor, şanzıman ses yapıyor. {TR_TEXT}",
            diagnosis=f"Termostat değişimi gerekli — İşçilik {TR_TEXT}",
            intake_notes=f"Ruhsat, yedek anahtar. {TR_TEXT}",
            total_parts_amount=Decimal("1500.50"),
            total_labor_amount=Decimal("750.00"),
            grand_total=Decimal("2250.50"),
        )
        self.db.add(self.work_order)
        self.db.commit()
        self.db.add_all(
            [
                models.WorkOrderItem(
                    work_order_id=self.work_order.id,
                    item_type="PART",
                    spare_part_id=self.part.id,
                    description=f"Şanzıman Yağı {TR_TEXT}",
                    quantity=Decimal("1"),
                    unit_price=Decimal("1500.50"),
                    total_price=Decimal("1500.50"),
                ),
                models.WorkOrderItem(
                    work_order_id=self.work_order.id,
                    item_type="LABOR",
                    description=f"İşçilik — Ön düzen {TR_TEXT}",
                    quantity=Decimal("1"),
                    unit_price=Decimal("750.00"),
                    total_price=Decimal("750.00"),
                ),
            ]
        )
        self.sale = models.SaleRecord(
            spare_part_id=self.part.id,
            user_id=self.user.id,
            part_name=f"Şanzıman Yağı {TR_TEXT}",
            quantity=2,
            unit_price=Decimal("1500.50"),
            total_price=Decimal("3001.00"),
            buyer_name=f"Ğürsel Öztürk {TR_TEXT}",
            customer_id=self.customer.id,
            payment_method="Açık Hesap",
            vehicle_plate="34ABC123",
        )
        self.db.add(self.sale)
        self.db.commit()
        self.db.refresh(self.work_order)

    def tearDown(self):
        self.db.close()
        Base.metadata.drop_all(bind=self.engine)
        self.engine.dispose()

    # ------------------------------------------------------------------ font kaydı
    def test_unicode_font_registered_from_embedded_assets(self):
        self.assertEqual(self.fonts.regular, pdf_fonts.FONT_REGULAR)
        self.assertNotIn("Helvetica", self.fonts.regular)
        self.assertNotIn("Helvetica", self.fonts.bold)
        # Depoya gömülü TTF dosyaları mevcut ve birincil kaynak olmalı
        for fname in (
            "Roboto-Regular.ttf",
            "Roboto-Bold.ttf",
            "Roboto-Italic.ttf",
            "Roboto-BoldItalic.ttf",
        ):
            self.assertTrue(
                os.path.exists(os.path.join(pdf_fonts.ASSET_FONT_DIR, fname)), fname
            )
        self.assertIn("assets/fonts", self.fonts.source)

    def test_registered_font_has_all_turkish_glyphs(self):
        from reportlab.pdfbase import pdfmetrics

        for name in (self.fonts.regular, self.fonts.bold, self.fonts.italic):
            face = pdfmetrics.getFont(name).face
            for ch in TR_TEXT.replace(" ", ""):
                self.assertIn(ord(ch), face.charToGlyph, f"{name} içinde '{ch}' glifi yok")

    def test_currency_format_is_turkish_lira(self):
        self.assertEqual(format_decimal_currency(Decimal("1500.5")), "1.500,50 ₺")
        self.assertEqual(format_decimal_currency(0), "0,00 ₺")

    # ------------------------------------------------------------------ PDF'ler
    def _assert_pdf_uses_embedded_ttf(self, pdf_bytes: bytes, label: str):
        self.assertTrue(pdf_bytes.startswith(b"%PDF"), f"{label}: geçerli PDF değil")
        report = _pdf_font_report(pdf_bytes)
        self.assertTrue(report["has_truetype_file"], f"{label}: TTF gömülmemiş")
        helvetica = [f for f in report["base_fonts"] if "Helvetica" in f]
        self.assertEqual(helvetica, [], f"{label}: Helvetica kullanılmış -> {helvetica}")

    def test_toros_service_form_pdf_embeds_unicode_ttf(self):
        pdf = build_toros_work_order_pdf_bytes(self.work_order).getvalue()
        self._assert_pdf_uses_embedded_ttf(pdf, "Toros Servis Formu")

    def test_onpar_sales_receipt_pdf_embeds_unicode_ttf(self):
        pdf = build_onpar_sales_receipt_pdf_bytes([self.sale]).getvalue()
        self._assert_pdf_uses_embedded_ttf(pdf, "OnPar Satış Fişi")

    def test_customer_statement_pdf_embeds_unicode_ttf(self):
        pdf = build_onpar_sales_receipt_pdf_bytes(
            [self.sale], customer=self.customer, receipt_title_no="EKSTRE-1"
        ).getvalue()
        self._assert_pdf_uses_embedded_ttf(pdf, "Cari Ekstre")

    def test_legacy_work_order_invoice_pdf_embeds_unicode_ttf(self):
        pdf = generate_work_order_invoice_pdf(self.work_order).getvalue()
        self._assert_pdf_uses_embedded_ttf(pdf, "İş Emri Faturası (pdf_service)")

    def test_turkish_text_survives_in_pdf_text_layer(self):
        """Gömülü fontun ToUnicode haritası Türkçe harfleri içermeli (kopyala-yapıştır/arama)."""
        pdf = build_toros_work_order_pdf_bytes(self.work_order).getvalue()
        cmap_text = b""
        for match in re.finditer(rb"stream\r?\n", pdf):
            raw = pdf[match.end():]
            try:
                # decompressobj: akış sonundaki "endstream" vb. artık baytları tolere eder
                data = zlib.decompressobj().decompress(raw)
            except Exception:
                continue
            if b"beginbfchar" in data or b"beginbfrange" in data:
                cmap_text += data
        self.assertTrue(cmap_text, "ToUnicode CMap bulunamadı")
        for ch in "İıŞşĞğ₺":
            code = f"<{ord(ch):04X}>".encode("ascii")
            self.assertIn(code.upper(), cmap_text.upper(), f"'{ch}' ToUnicode haritasında yok")


if __name__ == "__main__":
    unittest.main()
