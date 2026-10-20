"""
On-Par Enterprise ERP - Autonomous AI Web Scraper Engine
Playwright tabanlı ve HTTP Fallback destekli dayanıklı kazıma servisi.
"""

import asyncio
import logging
import re
from typing import List, Dict, Any, Optional
from bs4 import BeautifulSoup
import httpx
from config.settings import settings

logger = logging.getLogger("onpar_scraper")


def clean_html_for_llm(raw_html: str, max_chars: int = 15000) -> str:
    """
    Karmaşık HTML dökümünü temizler; script, style, svg gibi gereksiz
    etiketleri ayıklar ve LLM'in en yüksek doğrulukla okuyabileceği
    özlü metin ve yapısal içeriğe dönüştürür.
    """
    if not raw_html:
        return ""
    try:
        soup = BeautifulSoup(raw_html, "html.parser")
        
        # Gereksiz etiketleri uçur
        for tag in soup(["script", "style", "noscript", "svg", "header", "footer", "nav"]):
            tag.decompose()

        # Sayfa başlığını ve ana gövdeyi al
        text = soup.get_text(separator="\n", strip=True)
        # Çoklu boşlukları ve ardışık satır sonlarını temizle
        cleaned_text = re.sub(r"\n{3,}", "\n\n", text)
        
        # LLM token limitini korumak için sınırla
        if len(cleaned_text) > max_chars:
            cleaned_text = cleaned_text[:max_chars] + "\n...[İçerik Kısaltıldı]..."
            
        return cleaned_text
    except Exception as e:
        logger.warning(f"HTML temizleme hatası: {e}")
        return raw_html[:max_chars]


class AutomotiveMarketScraper:
    """
    Otomotiv OEM parçaları için çoklu kaynak arama ve kazıma motoru.
    Öncelikli olarak Playwright (Headless Chromium) kullanır.
    Sistemde browser binary bulunamazsa veya hata oluşursa kesintisiz
    olarak httpx + BeautifulSoup fallback motoruna geçer.
    """

    def __init__(self):
        self.timeout = settings.SCRAPER_TIMEOUT_SECONDS * 1000  # ms cinsinden
        self.user_agent = settings.SCRAPER_USER_AGENT

    async def _scrape_with_playwright(self, url: str) -> Optional[str]:
        """Playwright ile JavaScript destekli sayfa içeriğini çeker."""
        try:
            from playwright.async_api import async_playwright
            async with async_playwright() as p:
                browser = await p.chromium.launch(
                    headless=settings.SCRAPER_HEADLESS,
                    args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"]
                )
                context = await browser.new_context(
                    user_agent=self.user_agent,
                    viewport={"width": 1280, "height": 800}
                )
                
                # Resim ve font isteklerini engelleyerek %400 hız kazandır
                page = await context.new_page()
                await page.route(
                    "**/*.{png,jpg,jpeg,gif,webp,svg,woff,woff2,ttf,eot}",
                    lambda route: route.abort()
                )

                await page.goto(url, timeout=self.timeout, wait_until="domcontentloaded")
                # Dinamik içeriğin oturması için kısa bekleme
                await page.wait_for_timeout(1000)
                content = await page.content()
                await browser.close()
                return content
        except Exception as e:
            logger.warning(f"Playwright ile kazıma denemesi başarısız ({url}): {e}. Fallback deneniyor...")
            return None

    async def _scrape_with_httpx(self, url: str) -> Optional[str]:
        """Playwright çalışmadığında veya hata verdiğinde devreye giren hızlı HTTP fallback."""
        try:
            headers = {
                "User-Agent": self.user_agent,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "tr-TR,tr;q=0.9,en-US;q=0.8,en;q=0.7",
            }
            async with httpx.AsyncClient(headers=headers, timeout=settings.SCRAPER_TIMEOUT_SECONDS, follow_redirects=True) as client:
                response = await client.get(url)
                if response.status_code == 200:
                    return response.text
                else:
                    logger.warning(f"HTTP GET {url} başarısız durum kodu: {response.status_code}")
                    return None
        except Exception as e:
            logger.error(f"HTTP Fallback kazıma hatası ({url}): {e}")
            return None

    async def scrape_oem(self, oem_code: str, part_name: Optional[str] = None) -> List[Dict[str, Any]]:
        """
        Belirtilen OEM parça numarası için hedef kaynakları tarar.
        Dönüş formatı:
        [
            {
                "source_site": "OtoParcaPazari",
                "source_url": "https://...",
                "raw_content": "Temizlenmiş metin ve fiyat bilgileri..."
            }
        ]
        """
        if not oem_code or not oem_code.strip():
            logger.warning("Geçersiz OEM kodu ile kazıma çağrıldı.")
            return []

        cleaned_oem = oem_code.strip()
        results: List[Dict[str, Any]] = []

        for target in settings.DEFAULT_SEARCH_TEMPLATES:
            target_name = target.get("name", "B2B_Kaynak")
            search_url = target.get("search_url", "").format(oem_code=cleaned_oem)
            if not search_url:
                continue

            logger.info(f"[{target_name}] OEM: {cleaned_oem} taranıyor -> {search_url}")
            
            raw_html = None
            # 1. Playwright dene
            try:
                raw_html = await self._scrape_with_playwright(search_url)
            except Exception as pw_err:
                logger.warning(f"Playwright import/çalışma hatası: {pw_err}")
                raw_html = None

            # 2. Gerekirse Fallback'e geç
            if not raw_html:
                raw_html = await self._scrape_with_httpx(search_url)

            if raw_html:
                cleaned_text = clean_html_for_llm(raw_html)
                results.append({
                    "source_site": target_name,
                    "source_url": search_url,
                    "raw_content": cleaned_text
                })
            else:
                logger.warning(f"[{target_name}] İçerik alınamadı: {cleaned_oem}")

        return results


# Global singleton scraper instance
scraper = AutomotiveMarketScraper()
