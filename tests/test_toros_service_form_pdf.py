"""
Faz 5 - Toros servis formu: fiyatsız müşteri nüshası ve yalnız yöneticiye açık patron nüshası.

PDF'ler gerçekten üretilir ve metinleri pypdf ile okunur; yapı değil, kâğıda basılan içerik doğrulanır.
Çalıştırma: python -m unittest tests.test_toros_service_form_pdf -v
"""

import io
import os
import re
import sys
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from pypdf import PdfReader
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

# Test, .env içindeki gerçek veritabanı adresine asla bağlanmasın (main import'u tablo oluşturur)
os.environ.setdefault("SQLALCHEMY_DATABASE_URL", "sqlite://")

import models
from api.deps import get_current_user
from api.toros_router import toros_router
from database import Base, get_db
from schemas.toros import WorkOrderStatus
from services import pdf_generator, pdf_service

# Müşteri nüshasında HİÇBİR koşulda geçmemesi gerekenler
FORBIDDEN_FOR_CUSTOMER = (
    "₺", "TL", "Birim Fiyat", "Toplam Tutar", "Ara Toplam", "GENEL TOPLAM", "KDV", "İskonto",
    "Ödeme / Kasa", "ODENMEDI", "Ödenmedi", "ÖDENMEDİ", "CREATED", "Decimal(10,2)", "On-Par", "OnPar",
    "İç Talep", "ERP", "parca", "TOROS_VIRMAN", "veresiye",
)


def _text(pdf: bytes) -> str:
    raw = "\n".join(page.extract_text() for page in PdfReader(io.BytesIO(pdf)).pages)
    return re.sub(r"\s+", " ", raw)


def _static_files() -> set:
    """Diskteki servis formları (satış fişi testleri paralel koşarsa karışmasın diye yalnız TOROS_*)."""
    found = set()
    for root, _dirs, files in os.walk(os.path.join(BACKEND_DIR, "static")):
        found.update(os.path.join(root, f) for f in files if f.startswith("TOROS_"))
    return found


class TorosServiceFormTestCase(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
        )
        self.addCleanup(self.engine.dispose)
        Base.metadata.create_all(bind=self.engine)
        self.Session = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)
        self.db = self.Session()
        self.addCleanup(self.db.close)

        self.admin = models.User(username="patron_ali", hashed_password="x", role="admin", is_active=True)
        self.mechanic = models.User(username="usta_veli", hashed_password="x", role="mechanic", is_active=True)
        self.part = models.SparePart(
            name="Yağ Filtresi", brand="Bosch", oem_code="OEM-YF-01", stock_quantity=10,
            buy_price=Decimal("150.00"), sell_price=Decimal("300.00"),
        )
        self.owner_customer = models.TorosCustomer(full_name="İsmail Çağlar", phone="05551112233")
        self.db.add_all([self.admin, self.mechanic, self.part, self.owner_customer])
        self.db.commit()
        self.vehicle = models.TorosVehicle(
            plate="34ABC123", brand="Dodge", model="Challenger", toros_customer_id=self.owner_customer.id
        )
        self.db.add(self.vehicle)
        self.db.commit()

        self.wo = models.WorkOrder(
            order_number="TOROS-2026-0088",
            vehicle_id=self.vehicle.id,
            vehicle_plate="34ABC123",
            toros_customer_id=self.owner_customer.id,
            assigned_mechanic_id=self.mechanic.id,
            status="CREATED",
            complaint="Fren sesi var",
            diagnosis="Ön balata bitmiş",
            intake_notes="Ruhsat, yedek anahtar",
            next_service_km=95000,
            total_parts_amount=Decimal("600.00"),
            total_labor_amount=Decimal("900.00"),
            discount_amount=Decimal("100.00"),
            grand_total=Decimal("1400.00"),
            created_at=datetime(2026, 12, 19, 9, 35, tzinfo=timezone.utc),
        )
        self.db.add(self.wo)
        self.db.commit()
        self._add_item("PART", "Bosch Yağ Filtresi", "2", "300", "150", self.part.id)
        self._add_item("LABOR", "Periyodik Bakım İşçiliği", "1", "900", "0")

        app = FastAPI()
        app.include_router(toros_router)
        app.dependency_overrides[get_db] = lambda: self.db
        self.app = app
        self.client = TestClient(app)

    def _add_item(self, kind, desc, qty, price, cost, part_id=None):
        item = models.WorkOrderItem(
            work_order_id=self.wo.id, item_type=kind, spare_part_id=part_id, description=desc,
            quantity=Decimal(qty), unit_price=Decimal(price), unit_cost=Decimal(cost),
            total_price=Decimal(qty) * Decimal(price), stock_deducted=part_id is not None,
        )
        self.db.add(item)
        self.db.commit()
        self.db.refresh(self.wo)
        return item

    def _login(self, user):
        self.app.dependency_overrides[get_current_user] = lambda: user

    def _get(self, **params):
        return self.client.get(f"/api/toros/work-orders/{self.wo.id}/pdf", params=params)

    def _customer_text(self) -> str:
        self._login(self.mechanic)
        res = self._get(variant="customer")
        self.assertEqual(res.status_code, 200, res.text[:200])
        return _text(res.content)

    def _owner_text(self) -> str:
        self._login(self.admin)
        res = self._get(variant="owner")
        self.assertEqual(res.status_code, 200, res.text[:200])
        return _text(res.content)

    def assertNoForbidden(self, text):
        for word in FORBIDDEN_FOR_CUSTOMER:
            self.assertNotIn(word, text)


class TestCustomerCopy(TorosServiceFormTestCase):
    def test_contains_work_done_and_no_money_or_internal_words(self):
        text = self._customer_text()
        self.assertNoForbidden(text)
        for expected in (
            "Toros Otomotiv • Araç Servis ve Bakım Bilgilendirme Formu", "TOROS-2026-0088", "34 ABC 123",
            "İsmail Çağlar", "Dodge Challenger", "Ruhsat, yedek anahtar", "Bosch Yağ Filtresi",
            "Periyodik Bakım İşçiliği", "2 Adet", "95.000 KM", "Kayıt Açıldı", "19.12.2026 12:35",
            "İşlem / Parça Türü", "Açıklama / Detay", "Miktar", "Durum / Garanti Notu",
            "TESLİM EDEN", "TESLİM ALAN",
        ):
            self.assertIn(expected, text)
        for amount in ("300", "600", "900", "1.400", "150"):
            self.assertNotIn(amount, text)

    def test_closed_and_paid_order_still_has_no_money(self):
        self.wo.status = "CLOSED"
        self.wo.closed_at = datetime(2026, 12, 20, 22, 10, tzinfo=timezone.utc)
        self.wo.payment_status = "ON_ACCOUNT"
        self.wo.paid_amount = Decimal("400.00")
        self.wo.last_payment_method = "Açık Hesap"
        self.db.commit()
        text = self._customer_text()
        self.assertNoForbidden(text)
        self.assertNotIn("Açık Hesap", text)
        self.assertIn("Teslim Edildi", text)
        self.assertIn("21.12.2026 01:10", text)  # gece yarısını geçen dönüşüm

    def test_amounts_and_internal_words_typed_by_staff_are_removed(self):
        self.wo.diagnosis = "Balata değişti 1.500,50 TL, On-Par'dan iç talep; kalan ₺250 veresiye"
        self.wo.intake_notes = "Stepne, KDV dahil 300₺ konuşuldu"
        self.db.commit()
        self._add_item("PART", "Yedek parca balata (On-Par) 750 tl", "1", "750", "500")
        text = self._customer_text()
        self.assertNoForbidden(text)
        for leaked in ("1.500", "250", "300", "750", "iç talep"):
            self.assertNotIn(leaked, text)
        self.assertIn("Balata değişti", text)
        self.assertIn("Yedek parça balata", text)
        self.assertIn("Stepne", text)

    def test_order_without_items(self):
        for item in list(self.wo.items):
            self.db.delete(item)
        self.db.commit()
        self.db.refresh(self.wo)
        text = self._customer_text()
        self.assertIn("Henüz yedek parça veya işçilik kalemi eklenmemiştir.", text)
        self.assertNotIn("0.00", text)
        self.assertNoForbidden(text)

    def test_empty_fields_do_not_leave_raw_placeholders(self):
        text = self._customer_text()
        for raw in ("(Normal)", "(-)", "- |", "| -", "0 KM |", "None"):
            self.assertNotIn(raw, text)
        self.assertIn("KM: -", text)

    def test_vehicle_values_stored_as_dash_are_hidden(self):
        self.vehicle.model = "Challenger (-)"
        self.vehicle.fuel_type = "-"
        self.vehicle.color = "Siyah"
        self.db.commit()
        text = self._customer_text()
        self.assertNotIn("(-)", text)
        self.assertNotIn("Yakıt:", text)
        self.assertIn("Renk: Siyah", text)

    def test_dto_has_no_financial_fields(self):
        form = pdf_service.build_customer_form(self.wo)
        dumped = form.model_dump_json()
        for amount in ("300", "600", "900", "1400", "150"):
            self.assertNotIn(amount, dumped)
        money = re.compile(r"price|cost|amount|total|discount|paid|payment|credit|profit|margin|kasa", re.I)
        fields = set(type(form).model_fields) | set(type(form.items[0]).model_fields)
        self.assertEqual([f for f in fields if money.search(f)], [])

    def test_customer_is_the_default_variant_on_every_route(self):
        self._login(self.mechanic)
        for prefix in ("/api/toros", "/toros"):
            for suffix in ("pdf", "invoice-pdf"):
                res = self.client.get(f"{prefix}/work-orders/{self.wo.id}/{suffix}")
                self.assertEqual(res.status_code, 200)
                self.assertNoForbidden(_text(res.content))


class TestOwnerCopy(TorosServiceFormTestCase):
    def test_non_admin_gets_403(self):
        self._login(self.mechanic)
        for params in ({"variant": "owner"}, {"variant": "owner", "response_format": "url"}):
            res = self._get(**params)
            self.assertEqual(res.status_code, 403)
            self.assertNotIn(b"%PDF", res.content)

    def test_missing_token_gets_401(self):
        for variant in ("customer", "owner"):
            self.assertEqual(self._get(variant=variant).status_code, 401)

    def test_unpaid_order_shows_costs_profit_and_turkish_labels(self):
        self.db.add(models.AuditLog(
            user_id=self.admin.id, action="WORK_ORDER_CREATED", entity_name="work_orders", entity_id=self.wo.id))
        self.db.add(models.AuditLog(
            user_id=self.mechanic.id, action="WORK_ORDER_UPDATED", entity_name="work_orders", entity_id=self.wo.id))
        self.db.commit()
        text = self._owner_text()
        for expected in (
            "İÇ KULLANIM — MÜŞTERİYE VERMEYİN", "Kayıt Açıldı", "19.12.2026 12:35", "Ödenmedi",
            "150,00 ₺",     # birim alış
            "600,00 ₺",     # parça satışı
            "900,00 ₺",     # işçilik
            "-100,00 ₺",    # iskonto
            "1.400,00 ₺",   # genel toplam
            "300,00 ₺",     # parça maliyeti
            "1.100,00 ₺",   # brüt kâr = 1400 - 300
            "%78,6",        # 1100 / 1400
            "Kaydı Açan: patron_ali", "Son Düzenleyen: usta_veli",
        ):
            self.assertIn(expected, text)
        for raw in ("Decimal(10,2)", "CREATED", "UNPAID", "ODENMEDI", "ÖDENMEDİ", "ERP", "parca", "(Normal)", "(-)"):
            self.assertNotIn(raw, text)

    def test_split_register_credit_and_virman_summary(self):
        self.wo.payment_status = "ON_ACCOUNT"
        self.wo.paid_amount = Decimal("650.00")
        self.wo.toros_kasa_paid_amount = Decimal("210.00")
        self.wo.onpar_kasa_paid_amount = Decimal("440.00")
        self.db.add(models.SaleRecord(
            part_name="Filtre", quantity=2, unit_price=Decimal("300"), total_price=Decimal("600"),
            sale_type="TOROS_VIRMAN", payment_method="TOROS_VIRMAN", work_order_id=self.wo.id))
        self.db.add(models.SaleRecord(
            part_name="Silinmiş", quantity=1, unit_price=Decimal("77"), total_price=Decimal("77"),
            sale_type="TOROS_VIRMAN", work_order_id=self.wo.id, is_deleted=True))
        self.db.add(models.Intercompany_Transaction(
            work_order_id=self.wo.id, amount=Decimal("160.00"), status="PENDING_SETTLEMENT"))
        self.db.commit()
        text = self._owner_text()
        for expected in (
            "Açık Hesap", "Toros Kasası: 210,00 ₺", "OnPar Kasası: 440,00 ₺", "Veresiye (Cari): 750,00 ₺",
            "TOROS_VIRMAN: 1 kayıt, 600,00 ₺", "160,00 ₺ (Mahsup Bekliyor)",
        ):
            self.assertIn(expected, text)
        self.assertNotIn("677,00", text)
        self.assertNotIn("PENDING_SETTLEMENT", text)

    def test_part_without_known_cost_is_flagged(self):
        self._add_item("PART", "Dışarıdan alınan hortum", "1", "200", "0")
        self.assertIn("1 parçanın alış maliyeti kayıtlı değil", self._owner_text())

    def test_owner_copy_ignores_hidden_discount_setting(self):
        """Eski istemcinin gönderdiği show_discount=false patron nüshasında iskontoyu gizlemez."""
        self._login(self.admin)
        res = self._get(variant="owner", show_discount="false")
        self.assertIn("-100,00 ₺", _text(res.content))


class TestDelivery(TorosServiceFormTestCase):
    def test_file_names_and_no_file_left_on_disk(self):
        before = _static_files()
        self._login(self.admin)
        for variant, name in (
            ("customer", "TOROS_MUSTERI_2026-0088.pdf"), ("owner", "TOROS_PATRON_2026-0088.pdf"),
        ):
            res = self._get(variant=variant)
            self.assertEqual(res.headers["content-type"], "application/pdf")
            self.assertIn(f'filename="{name}"', res.headers["content-disposition"])
            self.assertIn("no-store", res.headers["cache-control"])
            self.assertTrue(res.content.startswith(b"%PDF"))
        self.assertEqual(_static_files(), before)
        self.db.refresh(self.wo)
        self.assertIsNone(self.wo.invoice_pdf_path)

    def test_url_format_points_to_the_protected_endpoint(self):
        self._login(self.mechanic)
        url = self._get(response_format="url").json()["pdf_url"]
        self.assertNotIn("static", url)
        self.assertEqual(self.client.get(url).status_code, 200)

    def test_file_name_never_repeats_toros_and_form_keeps_full_number(self):
        name = pdf_service.service_form_filename
        self.assertEqual(name("customer", "TOROS_2026-0088"), "TOROS_MUSTERI_2026-0088.pdf")
        self.assertEqual(name("owner", "WO-15"), "TOROS_PATRON_WO-15.pdf")
        self.assertEqual(name("customer", "TOROS-"), "TOROS_MUSTERI_TOROS-.pdf")
        self.assertIn("İş Emri No: TOROS-2026-0088", self._customer_text())
        self.assertIn("İş Emri No: TOROS-2026-0088", self._owner_text())

    def test_contact_details_on_both_copies_and_blank_fields_hidden(self):
        address = "Kocasinan Sanayi Sitesi, B1 Blok No: 10, Kocasinan Merkez, Bahçelievler/İstanbul"
        contact = {"TOROS_BUSINESS_ADDRESS": address, "TOROS_BUSINESS_PHONE": "(0212) 653 26 60"}
        with patch.multiple(pdf_service.settings, **contact, TOROS_BUSINESS_WHATSAPP=""):
            for text in (self._customer_text(), self._owner_text()):
                self.assertIn(f"{address} | Tel: (0212) 653 26 60", text)
                self.assertNotIn("WhatsApp", text)
                self.assertNotIn("26 60 |", text)
            self.assertNoForbidden(self._customer_text())
        with patch.multiple(pdf_service.settings, **contact, TOROS_BUSINESS_WHATSAPP="0532 000 00 00"):
            for text in (self._customer_text(), self._owner_text()):
                self.assertIn("| WhatsApp: 0532 000 00 00", text)
        blank = dict.fromkeys([*contact, "TOROS_BUSINESS_WHATSAPP"], "")
        with patch.multiple(pdf_service.settings, **blank):
            self.assertNotIn("Tel:", self._customer_text())

    def test_unknown_variant_and_missing_or_archived_order(self):
        self._login(self.admin)
        self.assertEqual(self._get(variant="patron").status_code, 422)
        self.assertEqual(self.client.get("/api/toros/work-orders/9999/pdf").status_code, 404)
        self.wo.is_deleted = True
        self.db.commit()
        self.assertEqual(self._get().status_code, 404)


class TestFormatting(unittest.TestCase):
    def test_every_status_has_a_turkish_label(self):
        labels = [pdf_service.status_label(s.value) for s in WorkOrderStatus]
        self.assertEqual(
            labels, ["Kayıt Açıldı", "Teşhis", "İşlemde", "Hazır", "Teslim Edildi", "İptal"]
        )
        self.assertEqual(pdf_service.status_label("BILINMEYEN_KOD"), "Belirtilmedi")

    def test_istanbul_time_from_utc_and_naive_values(self):
        aware = datetime(2026, 7, 1, 9, 35, tzinfo=timezone.utc)
        self.assertEqual(pdf_service.format_istanbul(aware), "01.07.2026 12:35")
        self.assertEqual(pdf_service.format_istanbul(aware.replace(tzinfo=None)), "01.07.2026 12:35")

    def test_istanbul_time_without_tzdata(self):
        with patch.object(pdf_generator, "ZoneInfo", side_effect=pdf_generator.ZoneInfoNotFoundError("yok")):
            tz = pdf_generator._load_istanbul_tz()
        self.assertEqual(datetime(2026, 12, 19, 9, 35, tzinfo=timezone.utc).astimezone(tz).hour, 12)

    def test_quantity_is_readable(self):
        fmt = pdf_service.format_quantity
        self.assertEqual(fmt(Decimal("1.00"), "PART", "Balata"), "1 Adet")
        self.assertEqual(fmt(Decimal("10.00"), "PART", "Bujı"), "10 Adet")
        self.assertEqual(fmt(Decimal("1.50"), "PART", "Motor Yağı 5W30"), "1,5 Litre")
        self.assertEqual(fmt(Decimal("1.50"), "PART", "Hortum"), "1,5 Adet")
        self.assertEqual(fmt(Decimal("1.25"), "LABOR", "Ön düzen"), "1,25 Saat")


if __name__ == "__main__":
    unittest.main()
