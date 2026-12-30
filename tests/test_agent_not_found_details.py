"""
Faz 7.8 - Türkçe 'İ' yüzünden bozulan arama sorguları, "Bulunamadı" ürün teşhisi ve JSON rapor dışa aktarımı.

Çalıştırma: python -m unittest tests.test_agent_not_found_details -v
"""

import asyncio
import json
import unicodedata
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import patch

from tests import test_agent_control_center as base  # SQLite adresini import anında sabitler

import models
from api.pricing_router import pricing_router  # noqa: F401  (uçların main içinde kayıtlı olduğu modül)
from services import market_price_agent as mpa
from services.pricing_engine import PricingAgentEngine

EXPORT = base.BASE + "/diagnostics/export"
APPROVALS = "/api/pricing/pending-approvals?status_filter=OPEN"

# Sahte, yalnız biçimce gerçeğe benzeyen değerler (parçalı yazılır ki depo taramalarına takılmasın)
FAKE_SECRETS = {
    "gemini": "AIza" + "SyFAKE0123456789abcdefghijklmnopqrs",
    "bot": "123456789:" + "AAFakeTokenFakeTokenFakeTokenFake12",
    "bearer": "eyJhbGciOiJIUzI1NiJ9." + "eyJzdWIiOiJ4In0.c2FodGVpbXph",
    "password": "CokGizliSifre1",
    "db": "GizliDbSifresi",
}
LEAKY_TEXT = (
    f"key={FAKE_SECRETS['gemini']} bot{FAKE_SECRETS['bot']} Authorization: Bearer {FAKE_SECRETS['bearer']} "
    f"password={FAKE_SECRETS['password']} postgresql://u:{FAKE_SECRETS['db']}@db/x"
)

PART_TYPES = [
    ("FİLTRON MAZOT FİLTRESİ", "FİLTRON", "mazot filtresi"),
    ("TRİGER SETİ", None, "triger"),
    ("KALORİFER RADYATORU", None, "kalorifer radyatoru"),
    ("DEBRİYAJ SETİ", None, "debriyaj"),
    ("SABİT VOLAN", None, "sabit volan"),
    ("AMORTİSOR SUSPANSIYON TAKOZU", None, "amortisor suspansiyon"),
    ("ROTİL ÖN ALT", None, "rotil"),
    ("VİRAJ DEMİR LASTİGİ ARKA", None, "viraj demir"),
    ("KLİMA RADYATOR PETEGİ", None, "klima radyator"),
    ("HAVA FİLTRESİ", None, "hava filtresi"),
    ("YAĞ FİLTRESİ", None, "yağ filtresi"),
    ("YAG FİLTRESİ", None, "yag filtresi"),
]


def spellings(text):
    """Aynı ad: birleşik (NFC), ayrışık (NFD: I + U+0307) ve önceden .lower() edilmiş (i + U+0307)."""
    return [text, unicodedata.normalize("NFD", text), text.lower()]


class TestTurkishPartType(unittest.TestCase):
    def test_part_type_is_not_split_after_dotted_i(self):
        for name, brand, expected in PART_TYPES:
            for i, spelling in enumerate(spellings(name)):
                with self.subTest(name=name, spelling=i):
                    self.assertEqual(mpa.base_part_type(spelling, brand), expected)

    def test_step3_and_name_queries_keep_whole_words(self):
        for name, brand, expected in PART_TYPES:
            for i, spelling in enumerate(spellings(name)):
                with self.subTest(name=name, spelling=i):
                    steps = mpa.build_query_ladder(
                        "364067", None, "TRW", mpa.base_part_type(spelling, brand), part_name=spelling)
                    by_step = {s["step"]: s["query"] for s in steps}
                    self.assertEqual(by_step[3], f"364067 {expected}")
                    self.assertNotIn("\u0307", by_step[5])

    def test_part_family_is_recognised_in_every_spelling(self):
        for name, family in (("YAĞ FİLTRESİ", "yağ filtresi"), ("ROTİL ÖN ALT", "rotil"), ("MAZOT FİLTRESİ", "yakıt filtresi")):
            for spelling in spellings(name):
                self.assertEqual(mpa.part_families(spelling), {family})

    def test_uppercase_stopword_with_dotless_i_is_dropped(self):
        self.assertEqual(mpa.base_part_type("TRİGER TAKIMI"), "triger")

    def test_brand_with_dotted_i_matches_listing(self):
        ctx = {"part_name": "MAZOT FİLTRESİ", "brand": "FİLTRON", "oem_code": "PP9681"}
        for title in ("Filtron PP968/1 Mazot Filtresi", "FİLTRON PP968/1 Mazot Filtresi", "FILTRON PP968/1"):
            with self.subTest(title=title):
                self.assertEqual(mpa.heuristic_label(ctx, {"title": title})[0], mpa.EXACT_MATCH)
        self.assertEqual(mpa.heuristic_label(ctx, {"title": "Mann PP968/1"})[0], mpa.EQUIVALENT_OEM)
        self.assertTrue(mpa.title_matches("Filtron mazot filtresi", None, "FİLTRON", "MAZOT FİLTRESİ"))


RESEARCH = {
    "count": 0, "match_type": "NOT_FOUND", "reason_code": "JUDGE_REJECTED_ALL", "reason": "2 ilan bulundu ama Hakem eledi",
    "sources": [], "judge_mode": "LLM", "llm_unavailable": False,
    "judge_summary": {"EXACT_MATCH": 0, "EQUIVALENT_OEM": 0, "BUNDLE_OR_SET": 1, "MISMATCH": 1},
    "ladder": [
        {"step": 0, "label": "EAN Barkod", "query": "8695123456789", "grounded": True, "candidates": 0},
        {"step": 3, "label": "Normalize OEM + Parça Tipi", "query": "364067 rotil", "grounded": True, "candidates": 2,
         "noise_filtered": 1, "internal": "GIZLI"},
    ],
    "domain_outcomes": {"a.com": "LISTED", "b.com": "BLOCKED"},
    "anchor_rejected": [{"source_name": "a.com", "price": 9999.0, "url": "https://a.com/p?token=GIZLI", "reason": "99x"}],
    "rejected_samples": [{"title": f"Alt Rotil 0532 123 45 67 {LEAKY_TEXT}", "price": 100.0, "label": "MISMATCH",
                          "reason": LEAKY_TEXT, "source_name": "b.com"}],
}


class TestNotFoundDetail(base.DbTestCase):
    def assertNoSecrets(self, text):
        for name, value in FAKE_SECRETS.items():
            self.assertNotIn(value, text, name)
        for marker in ("GIZLI", "0532", "Traceback", "Bearer eyJ"):
            self.assertNotIn(marker, text)

    def scan(self, research=RESEARCH, **part):
        part.setdefault("oem_code", "364067")
        row = self.part("ROTİL ÖN ALT", brand="TRW", **part)
        with patch("services.market_price_agent.research_prices", return_value=research):
            asyncio.run(PricingAgentEngine().run_full_scan_cycle(db=self.db, limit=5, dry_run=False))
        self.login(self.admin)
        return row

    def legacy(self, raw, status="NOT_FOUND", **kw):
        part = self.part("Eski", oem_code="E1")
        return self.add(models.PendingPriceApproval(
            spare_part_id=part.id, part_name="Eski", current_price=Decimal("1"), market_price=Decimal("0"),
            change_percentage=Decimal("0"), status=status, match_type="NOT_FOUND", raw_extracted_data=raw, **kw))

    def test_scan_detail_is_stored_and_returned(self):
        self.scan()
        res = self.client.get(APPROVALS)
        detail = res.json()[0]["scan_detail"]
        self.assertEqual(detail["reason_code"], "JUDGE_REJECTED_ALL")
        self.assertEqual(detail["reason"], RESEARCH["reason"])
        self.assertEqual(detail["judge_mode"], "LLM")
        self.assertEqual(detail["judge_summary"]["MISMATCH"], 1)
        self.assertEqual([(s["step"], s["query"], s["candidates"]) for s in detail["ladder"]],
                         [(0, "8695123456789", 0), (3, "364067 rotil", 2)])
        self.assertEqual(detail["domain_outcomes"], {"a.com": "LISTED", "b.com": "BLOCKED"})
        self.assertEqual(detail["anchor_rejected"][0]["price"], 9999.0)
        self.assertTrue(detail["rejected_samples"][0]["title"].startswith("Alt Rotil"))
        self.assertNoSecrets(res.text)

    def test_legacy_or_broken_record_has_no_detail(self):
        for raw in (None, "{bozuk", "[]", json.dumps({"note": "eski"}), json.dumps({"diagnostics": {"ladder": "x"}})):
            self.legacy(raw)
        self.login(self.admin)
        rows = self.client.get(APPROVALS).json()
        self.assertEqual([r["scan_detail"] for r in rows], [None] * 5)

    def test_priced_suggestion_has_no_scan_detail(self):
        self.legacy(json.dumps({"diagnostics": {"judge_mode": "LLM"}}), status="PENDING")
        self.login(self.admin)
        self.assertIsNone(self.client.get(APPROVALS).json()[0]["scan_detail"])

    def test_export_contains_everything_without_secrets(self):
        self.scan()
        self.part("Boş OEM", oem_code=" ")
        res = self.client.get(EXPORT + "?days=30")
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertEqual(body["days"], 30)
        self.assertEqual(body["reason_codes"], {"JUDGE_REJECTED_ALL": 1})
        self.assertEqual((body["not_found"]["total"], len(body["not_found"]["items"])), (1, 1))
        item = body["not_found"]["items"][0]
        self.assertEqual((item["part_name"], item["brand"], item["oem_code"]), ("ROTİL ÖN ALT", "TRW", "364067"))
        self.assertEqual(item["detail"]["ladder"][1]["query"], "364067 rotil")
        self.assertEqual(item["detail"]["domain_outcomes"]["b.com"], "BLOCKED")
        self.assertEqual(item["detail"]["rejected_samples"][0]["label"], "MISMATCH")
        domains = {d["domain"]: d for d in body["domain_reliability"]["items"]}
        self.assertEqual(sorted(domains), ["a.com", "b.com"])
        self.assertEqual((body["domain_reliability"]["total"], domains["b.com"]["bot_block_count"]), (2, 1))
        self.assertEqual(body["oem_warnings"]["counts"]["EMPTY_OEM"], 1)
        self.assertNoSecrets(res.text)

    def test_export_hides_stack_trace_and_environment_secrets(self):
        self.legacy(json.dumps({"reason_code": "ERROR", "reason": 'Traceback (most recent call last): File "x.py" ' + LEAKY_TEXT,
                                "note": "ortamdaki-anahtar-degeri",
                                "diagnostics": {"ladder": [{"step": 1, "label": "x ortamdaki-anahtar-degeri", "query": LEAKY_TEXT, "candidates": 0}],
                                                "domain_outcomes": {"a.com?token=GIZLI": "EMPTY", "https://u:GIZLI@c.com/x": "EMPTY"}}}))
        self.login(self.admin)
        with patch.dict("os.environ", {"GEMINI_API_KEY": "ortamdaki-anahtar-degeri"}):
            for url in (EXPORT, APPROVALS, base.BASE + "/diagnostics"):
                res = self.client.get(url)
                self.assertEqual(res.status_code, 200)
                self.assertNoSecrets(res.text)
                self.assertNotIn("ortamdaki-anahtar-degeri", res.text)

    def test_export_keeps_only_latest_record_of_a_product_in_period(self):
        now = datetime.now(timezone.utc)
        old = self.legacy(None, created_at=now - timedelta(days=20))
        self.login(self.admin)
        self.assertEqual(self.client.get(EXPORT).json()["not_found"]["total"], 0)  # varsayılan 7 gün
        items = self.client.get(EXPORT + "?days=30").json()["not_found"]["items"]
        self.assertEqual((items[0]["part_id"], items[0]["detail"]), (old.spare_part_id, None))
        self.add(models.PendingPriceApproval(
            spare_part_id=old.spare_part_id, part_name="Eski", current_price=Decimal("1"), market_price=Decimal("5"),
            change_percentage=Decimal("0"), status="PENDING", match_type="EXACT", created_at=now))
        self.assertEqual(self.client.get(EXPORT + "?days=30").json()["not_found"]["total"], 0)

    def test_export_is_admin_only_and_published_on_all_paths(self):
        self.login(self.staff)
        self.assertEqual(self.client.get(EXPORT).status_code, 403)
        self.login(self.admin)
        for path in (EXPORT, EXPORT + "/", EXPORT.removeprefix("/api"), EXPORT.removeprefix("/api") + "/"):
            self.assertEqual(self.client.get(path).status_code, 200, path)
        self.assertEqual(self.client.get(EXPORT + "?days=91").status_code, 422)


if __name__ == "__main__":
    unittest.main()
