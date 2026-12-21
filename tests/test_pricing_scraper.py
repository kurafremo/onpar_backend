"""Fiyat ajanı ayrıştırma/devre kesici testleri (ağ yok; site/grounding/arama enjekte edilir)."""

import json
import os
import unittest

os.environ.setdefault("WEB_EVIDENCE_OFFLINE", "1")
os.environ.setdefault("WEB_EVIDENCE_NO_DELAY", "1")

from services import market_price_agent as mpa  # noqa: E402
from services.web_evidence import CircuitBreaker, extract_jsonld_products  # noqa: E402
from services.pricing_engine import build_market_data_from_consensus  # noqa: E402
from schemas.pricing import PendingApprovalResponse  # noqa: E402

OEM = "7701208265"

CARD_HTML = """
<div class="showcase"><div class="showcase-title"><a href="/urun/balata-1" title="Renault 7701208265 Ön Fren Balatası">Renault 7701208265 Ön Fren Balatası</a></div>
<div class="showcase-price"><div class="showcase-price-new"> 1.250,00 TL </div></div></div>
<div class="showcase"><div class="showcase-title"><a href="/urun/peugeot-x" title="Peugeot 308 Sis Farı Sağ">Peugeot 308 Sis Farı Sağ</a></div>
<div class="showcase-price"><div class="showcase-price-new"> 4.700,90 TL </div></div></div>
"""

JSONLD_HTML = """<script type="application/ld+json">{"@context":"https://schema.org","@type":"Product",
"name":"Fren Balatası 7701208265 Renault","url":"https://b.com/p/1","offers":{"@type":"Offer","price":"1310.50","priceCurrency":"TRY"}}</script>"""


def fake_fetch_factory(pages):
    def _fetch(url):
        for key, html in pages.items():
            if key in url:
                return 200, html
        return 404, ""
    return _fetch


def no_grounding(api_key, prompt, tag):
    return None, [], None


def no_search(q):
    return []


class TestParsing(unittest.TestCase):
    def test_parse_turkish_price(self):
        self.assertEqual(mpa.parse_price("4.700,90 TL"), 4700.90)
        self.assertEqual(mpa.parse_price("₺ 1.250"), 1250.0)
        self.assertEqual(mpa.parse_price("899,99 TL"), 899.99)
        self.assertIsNone(mpa.parse_price("stokta yok"))

    def test_card_parser(self):
        offers = mpa.extract_html_offers(CARD_HTML, "https://www.otoyedekmarket.com/ara?q=x")
        prices = sorted(o["price"] for o in offers)
        self.assertEqual(prices, [1250.0, 4700.9])
        self.assertTrue(all(o["url"].startswith("https://www.otoyedekmarket.com/urun/") for o in offers))

    def test_jsonld_parser(self):
        offers = extract_jsonld_products(JSONLD_HTML, "https://b.com/")
        self.assertEqual(len(offers), 1)
        self.assertAlmostEqual(offers[0]["price"], 1310.5)

    def test_title_match(self):
        self.assertTrue(mpa.title_matches("Renault 7701-208-265 balata", OEM, "Renault", "Fren Balatası"))
        self.assertTrue(mpa.title_matches("BOSCH ön fren balatası Clio", None, "Bosch", "Fren Balatası"))
        self.assertFalse(mpa.title_matches("Peugeot 308 Sis Farı Sağ", OEM, "Renault", "Fren Balatası"))

    def test_outlier_filter(self):
        kept = mpa.filter_outliers([1200, 1250, 1300, 1280, 12, 25000])
        self.assertNotIn(12, kept)
        self.assertNotIn(25000, kept)
        self.assertIn(1250, kept)


class TestCircuitBreaker(unittest.TestCase):
    def test_opens_after_threshold(self):
        cb = CircuitBreaker(threshold=2, cooldown_sec=60)
        self.assertTrue(cb.allow("x"))
        cb.failure("x")
        self.assertTrue(cb.allow("x"))
        cb.failure("x")
        self.assertFalse(cb.allow("x"))
        cb2 = CircuitBreaker(threshold=2, cooldown_sec=60)
        cb2.failure("y")
        cb2.success("y")
        cb2.failure("y")
        self.assertTrue(cb2.allow("y"))


# Katman/Query Ladder davranışı: tests/test_price_agent_v2.py


class TestConsensusToApproval(unittest.TestCase):
    def test_consensus_market_data_and_response_evidence(self):
        consensus = {
            "min": 1250.0, "median": 1280.0, "max": 1310.5, "source_count": 2,
            "tiers_used": ["SITES"],
            "sources": [
                {"source_name": "a.com", "url": "https://a.com/1", "price": 1250.0, "title": "t"},
                {"source_name": "b.com", "url": "https://b.com/1", "price": 1310.5, "title": "t"},
            ],
        }
        md = build_market_data_from_consensus(consensus, OEM, "Balata", "Renault")
        self.assertEqual(md.price, 1280.0)
        self.assertEqual(md.source_count, 2)
        self.assertIn("2 kaynak", md.source_site)

        class Row:
            id = 1
            spare_part_id = 2
            oem_code = OEM
            part_name = "Balata"
            current_price = 1000.0
            market_price = 1280.0
            price_type = "BUY"
            change_percentage = 28.0
            source_site = md.source_site
            source_url = md.source_url
            status = "PENDING"
            note = None
            created_at = __import__("datetime").datetime(2026, 1, 1)
            reviewed_at = None
            reviewed_by = None
            raw_extracted_data = json.dumps(md.model_dump(), ensure_ascii=False)

        resp = PendingApprovalResponse.model_validate(Row())
        self.assertEqual(resp.min_price, 1250.0)
        self.assertEqual(resp.max_price, 1310.5)
        self.assertEqual(len(resp.price_sources), 2)


if __name__ == "__main__":
    unittest.main()
