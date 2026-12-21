"""Halüsinasyonsuz OEM / Barkod çözümleyici testleri (ağ yok; kaynaklar enjekte edilir)."""

import os
import unittest

os.environ.setdefault("WEB_EVIDENCE_OFFLINE", "1")
os.environ.setdefault("WEB_EVIDENCE_NO_DELAY", "1")

from services import part_resolver as pr  # noqa: E402

EAN = "4047024462540"  # geçerli EAN-13 (Bosch)


def _no_grounding(api_key, prompt, tag):
    return None, [], None


def _no_search(q):
    return []


class TestCodeClassification(unittest.TestCase):
    def test_gtin_check_digit(self):
        self.assertTrue(pr.gtin_check_digit_valid(EAN))
        self.assertFalse(pr.gtin_check_digit_valid("4047024462543"))
        self.assertTrue(pr.gtin_check_digit_valid("96385074"))  # EAN-8

    def test_classify_ean_vs_oem(self):
        self.assertEqual(pr.classify_code(EAN)["kind"], "EAN")
        self.assertEqual(pr.classify_code("7701208265")["kind"], "OEM")
        self.assertEqual(pr.classify_code("0 986 452 041")["kind"], "OEM")
        self.assertEqual(pr.classify_code("")["kind"], "UNKNOWN")

    def test_sanitize_never_returns_barcode(self):
        self.assertIsNone(pr.sanitize_oem(EAN, EAN))
        self.assertIsNone(pr.sanitize_oem("4006633123457", None))  # EAN-13 biçimi OEM olamaz
        self.assertEqual(pr.sanitize_oem("7701208265", EAN), "7701208265")


class TestResolverValidation(unittest.TestCase):
    def test_no_evidence_returns_null_with_warning(self):
        res = pr.resolve_part(None, EAN, api_key="", grounding_fn=_no_grounding,
                              search_fn=_no_search, optional_search_fn=_no_search)
        self.assertEqual(res["code_type"], "EAN")
        self.assertEqual(res["barcode"], EAN)
        self.assertIsNone(res["oem_code"])
        self.assertIsNone(res["name"])
        self.assertFalse(res["verified"])
        self.assertEqual(res["verification_status"], "NOT_FOUND")
        self.assertTrue(res["warning"])

    def test_ungrounded_llm_answer_is_rejected(self):
        def fake_llm(api_key, prompt, tag):
            return {"name": "Uydurma Parça", "brand": "X", "oem_codes": [EAN], "confidence": 0.99}, [], "m"
        res = pr.resolve_part(None, EAN, api_key="k", grounding_fn=fake_llm,
                              search_fn=_no_search, optional_search_fn=_no_search)
        self.assertFalse(res["verified"])
        self.assertIsNone(res["name"])
        self.assertIsNone(res["oem_code"])
        self.assertLess(res["confidence"], pr.MIN_CONFIDENCE)

    def test_grounded_result_verified_and_barcode_filtered(self):
        def fake_grounding(api_key, prompt, tag):
            return ({
                "name": "Fren Balatası Ön",
                "brand": "BOSCH",
                "manufacturer_code": "0 986 494 621",
                "oem_codes": [EAN, "7701208265", "410608481R"],
                "compatible_vehicles": ["Renault Clio 4", "Dacia Duster"],
                "confidence": 0.9,
            }, [{"url": "https://ornek-parca.com/urun/1", "title": "ornek-parca.com"}], "gemini")

        def fake_search(q):
            return [{"url": "https://site2.com/p", "title": f"Bosch {EAN} 0986494621", "snippet": "OEM 7701208265, 41 06 084 81R",
                     "engine": "ddgs"}]

        res = pr.resolve_part(None, EAN, api_key="k", grounding_fn=fake_grounding,
                              search_fn=fake_search, optional_search_fn=_no_search)
        self.assertTrue(res["verified"])
        self.assertEqual(res["verification_status"], "VERIFIED")
        self.assertEqual(res["oem_code"], "7701208265")
        self.assertNotIn(EAN, [res["oem_code"], res["manufacturer_code"], *res["oem_alternatives"]])
        self.assertIn("410608481R", res["oem_alternatives"])
        self.assertEqual(res["manufacturer_code"], "0 986 494 621")
        self.assertIn("Clio", res["compatible_vehicles"])
        self.assertTrue(res["sources"])
        self.assertGreaterEqual(res["confidence"], pr.VERIFIED_CONFIDENCE)

    def test_unknown_code(self):
        res = pr.resolve_part(None, "??", grounding_fn=_no_grounding, search_fn=_no_search)
        self.assertEqual(res["code_type"], "UNKNOWN")
        self.assertTrue(res["warning"])


if __name__ == "__main__":
    unittest.main()
