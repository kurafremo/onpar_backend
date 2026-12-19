"""
On-Par Enterprise ERP - Fiyat Araştırma Köprüsü
pricing_engine ile yasal uyumlu fiyat ajanı (market_price_agent) arasındaki ince katman.
Bu modül siteye doğrudan istek atmaz; tüm ağ erişimi web_evidence.compliant_fetch üzerinden geçer.
"""

import asyncio
import logging
from typing import Any, Dict, List, Optional

from config.settings import settings

logger = logging.getLogger("onpar_scraper")


class AutomotiveMarketScraper:
    """Parça için piyasa fiyatı araştırır ve sonucu pricing_engine'in beklediği kayıt biçimine çevirir."""

    async def scrape_oem(
        self,
        oem_code: Optional[str] = None,
        brand: Optional[str] = None,
        part_name: Optional[str] = None,
        save_traces: Optional[bool] = None,
        buy_price: Optional[float] = None,
        barcode: Optional[str] = None,
        category: Optional[str] = None,
        vehicle: Optional[str] = None,
        domain_health: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> List[Dict[str, Any]]:
        """
        Yasal uyumlu fiyat ajanı (market_price_agent) ile araştırır. Sonuç bulunursa
        `consensus` alanlı tek bir kayıt döner (pricing_engine LLM'e gerek duymadan kullanır).
        """
        cleaned_oem = (oem_code or "").strip()
        if cleaned_oem.upper() == "UNKNOWN":
            cleaned_oem = ""
        results: List[Dict[str, Any]] = []
        if getattr(settings, "PRICE_AGENT_MULTI_TIER", True):
            try:
                from services.market_price_agent import research_prices
                research = await asyncio.to_thread(
                    lambda: research_prices(
                        cleaned_oem, brand, part_name, settings.GEMINI_API_KEY,
                        barcode=barcode, category=category, vehicle=vehicle, buy_price=buy_price,
                        domain_health=domain_health,
                    )
                )
            except Exception as exc:
                logger.warning(f"Çok katmanlı fiyat ajanı hata verdi: {exc}")
                research = {"status": "ERROR", "reason_code": "ERROR", "reason": f"Ajan hatası: {str(exc)[:160]}", "count": 0, "sources": [], "warnings": [str(exc)]}
            first_url = (research.get("sources") or [{}])[0].get("url") if research.get("sources") else None
            results.append({
                "source_site": "MultiTierAgent",
                "source_url": first_url,
                "status_code": 200 if research.get("count") else 0,
                "raw_content": "",
                "anti_bot_detected": False,
                "engine_used": "market_price_agent",
                "error": None if research.get("count") else (research.get("reason") or "; ".join(research.get("warnings") or []) or "Geçerli fiyat bulunamadı"),
                "extracted_prices": [s.get("price") for s in research.get("sources") or []],
                "median_price": research.get("median"),
                "shopping_items": [],
                "brand": (brand or "").strip(),
                "oem_code": cleaned_oem,
                "consensus": research if research.get("count") else None,
                "research": research,
            })
            return results
        logger.warning("PRICE_AGENT_MULTI_TIER kapalı; yasal uyumlu fiyat ajanı dışında kaynak kullanılmaz.")
        return results


# Global singleton scraper instance
scraper = AutomotiveMarketScraper()
