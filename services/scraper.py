"""
On-Par Enterprise ERP - Autonomous AI Web Scraper Engine
Google Shopping Konsensüs Fiyatlandırma ve Çoklu Satıcı Piyasa Kazıma Motoru.
Playwright tabanlı, HTTP Fallback destekli, Anti-Bot algılamalı,
User-Agent rotasyonu, Ortanca (Median) Hesaplamalı Dayanıklı Kazıma Motoru.
"""

import asyncio
import logging
import os
import random
import re
import statistics
import time
import urllib.parse
from datetime import datetime, timezone
from typing import List, Dict, Any, Optional, Tuple
from bs4 import BeautifulSoup
import httpx

from config.settings import settings
from services.structured_logger import agent_logger, AgentStructuredAudit

logger = logging.getLogger("onpar_scraper")

# Yaygın Anti-Bot / WAF / Cloudflare / Google Captcha engel imza listesi
ANTIBOT_PATTERNS = [
    r"just a moment\.\.\.",
    r"cf-browser-verification",
    r"attention required! \| cloudflare",
    r"checking your browser before accessing",
    r"hcaptcha",
    r"g-recaptcha",
    r"recaptcha",
    r"ddos-guard",
    r"perimeterx",
    r"access denied",
    r"robot check",
    r"güvenlik doğrulaması",
    r"unusual traffic",
    r"olağandışı trafik",
    r"sorry/index"
]


def detect_antibot_challenge(content: str) -> bool:
    """HTML veya metin içeriğinde bilinen anti-bot veya Cloudflare meydan okumalarını arar."""
    if not content:
        return False
    lower_content = content.lower()
    for pattern in ANTIBOT_PATTERNS:
        if re.search(pattern, lower_content):
            return True
    return False


def parse_turkish_price_text(text: str) -> Optional[float]:
    """
    Türkçe fiyat formatlarını (örn: '1.450,50 TL', '₺750', '2.199 TL', '450 TL') float sayıya çevirir.
    Hatalı telefon, yıl veya saçma uç değerleri (<= 5 TL veya > 2.000.000 TL) ayıklar.
    """
    if not text:
        return None
    cleaned = text.strip()
    match = re.search(
        r'(?:₺|TL|TRY)?\s*([0-9]{1,3}(?:\.[0-9]{3})+(?:,[0-9]{1,2})?|[0-9]+(?:,[0-9]{1,2})?|[0-9]{1,3}(?:\.[0-9]{3})+)\s*(?:TL|₺|TRY)?',
        cleaned,
        re.IGNORECASE
    )
    if not match:
        return None
    raw_num = match.group(1) or ""
    if not raw_num:
        return None

    if "." in raw_num and "," in raw_num:
        # Örn: 1.450,50 -> 1450.50
        num_str = raw_num.replace(".", "").replace(",", ".")
    elif "," in raw_num:
        # Örn: 450,50 -> 450.50
        num_str = raw_num.replace(",", ".")
    elif "." in raw_num:
        parts = raw_num.split(".")
        if len(parts) == 2 and len(parts[1]) == 3:
            # Örn: 1.250 -> 1250.0 (binlik ayracı)
            num_str = raw_num.replace(".", "")
        else:
            num_str = raw_num
    else:
        num_str = raw_num

    try:
        val = float(num_str)
        if 5.0 <= val <= 2000000.0:
            return round(val, 2)
    except ValueError:
        pass
    return None


def extract_prices_and_cards_from_html(raw_html: str) -> Tuple[List[float], Optional[float], List[Dict[str, Any]]]:
    """
    Google Shopping HTML dökümünden tüm satıcı fiyatlarını ve ürün kartlarını ayıklar.
    Filtrelenmiş fiyat listesinden Ortanca (Median) konsensüs fiyatını hesaplar.
    """
    if not raw_html:
        return [], None, []

    extracted_prices: List[float] = []
    shopping_items: List[Dict[str, Any]] = []

    try:
        soup = BeautifulSoup(raw_html, "html.parser")

        # 1. Google Shopping Kartları
        card_selectors = [
            "div.sh-dgr__content",
            "div.sh-np__click-target",
            "div.xcIrte",
            "div.KZmu8e",
            "[data-docid]",
            "div.pla-unit"
        ]
        cards = soup.select(", ".join(card_selectors))

        for card in cards:
            title_el = card.select_one("h3, .tAxLfc, .sh-np__product-title, .EI11Pd, a[href*='shopping']")
            price_el = card.select_one("span.a8Pemb, span.HRLxBb, span.dD8aL, .OFFNJ, span[aria-hidden='true'], .QI6Zw, span.g-price")
            vendor_el = card.select_one("div.aULzUe, .sh-np__seller-container, .IuHnof, .E5ocAb, .rhsg4")

            title_txt = title_el.get_text(strip=True) if title_el else ""
            price_txt = price_el.get_text(strip=True) if price_el else ""
            vendor_txt = vendor_el.get_text(strip=True) if vendor_el else ""

            parsed_price = parse_turkish_price_text(price_txt)
            if parsed_price is not None:
                extracted_prices.append(parsed_price)
                shopping_items.append({
                    "title": title_txt,
                    "price": parsed_price,
                    "raw_price": price_txt,
                    "vendor": vendor_txt
                })

        # 2. Belirgin Fiyat Etiketleri (Yedek Tarama)
        price_tag_selectors = [
            "span.a8Pemb",
            "span.HRLxBb",
            "span.dD8aL",
            ".OFFNJ",
            "div.QI6Zw",
            "span.g-price"
        ]
        for tag in soup.select(", ".join(price_tag_selectors)):
            txt = tag.get_text(strip=True)
            p = parse_turkish_price_text(txt)
            if p is not None and p not in extracted_prices:
                extracted_prices.append(p)

    except Exception as e:
        logger.warning(f"HTML fiyat ve kart ayıklama hatası: {e}")

    # Ortanca (Median) Fiyat Hesaplama
    median_price = None
    if extracted_prices:
        median_price = round(float(statistics.median(extracted_prices)), 2)

    return extracted_prices, median_price, shopping_items


KNOWN_AUTO_BRANDS = {
    "bosch", "valeo", "opar", "mais", "delphi", "mann", "ferodo", "sachs", "luk", "trw",
    "brembo", "gates", "dayco", "skf", "fag", "ina", "febi", "meyle", "bsg", "mga",
    "kale", "behr", "hella", "vdo", "continental", "denso", "ngk", "mahle", "filtron",
    "champion", "monroe", "kyb", "lemförder", "lemforder", "swag", "magneti", "marelli",
    "fiat", "renault", "ford", "volkswagen", "vw", "peugeot", "citroen", "opel", "toyota",
    "honda", "hyundai", "kia", "bmw", "mercedes", "audi", "seat", "skoda", "dacia", "nissan"
}


def sanitize_brand(brand: Optional[str]) -> Optional[str]:
    """Marka alanındaki serbest kutlama veya etiket metinlerini temizler ve gerçek üreticiyi bulur."""
    if not brand or not brand.strip():
        return None
    b_clean = brand.strip()
    b_lower = b_clean.lower()
    for kb in KNOWN_AUTO_BRANDS:
        if kb in b_lower:
            return kb.capitalize()
    # Mağaza notları veya uzun tebrik metinleri marka sayılamaz
    if len(b_clean.split()) > 3 or any(w in b_lower for w in ["etiket", "barkod", "hayırlı", "on-par", "onpar", "ilk"]):
        return None
    return b_clean


def build_search_query(
    oem_code: Optional[str] = None,
    brand: Optional[str] = None,
    part_name: Optional[str] = None,
    tier: int = 1
) -> str:
    """
    Çok Aşamalı (Multi-Tier) Arama Sorgusu Üretici:
    - Tier 1: Marka + OEM Kodu
    - Tier 2: Marka + Parça Adı (Kullanıcının talep ettiği parça adı ve marka ile arama)
    - Tier 3: Parça Adı + OEM Kodu
    """
    clean_b = sanitize_brand(brand)
    clean_oem = (oem_code or "").strip()
    is_pure_barcode = len(clean_oem) == 13 and clean_oem.isdigit()

    p_name = (part_name or "").strip()
    if p_name:
        p_name = re.sub(r"[^\w\s\-\.]", " ", p_name).strip()

    query_parts = []

    if tier == 1:
        if clean_b:
            query_parts.append(clean_b)
        if clean_oem and not is_pure_barcode:
            query_parts.append(clean_oem)
        elif p_name:
            query_parts.append(p_name)
    elif tier == 2:
        # Parça Adı + Marka Öncelikli Arama
        if clean_b:
            query_parts.append(clean_b)
        if p_name:
            query_parts.append(p_name)
        elif clean_oem:
            query_parts.append(clean_oem)
    else:
        # Parça Adı + OEM Kodu
        if p_name:
            query_parts.append(p_name)
        if clean_oem:
            query_parts.append(clean_oem)

    query_parts.append("oto yedek parça fiyat")
    return " ".join([q for q in query_parts if q])


def build_google_shopping_url(
    oem_code: Optional[str] = None,
    brand: Optional[str] = None,
    part_name: Optional[str] = None,
    template_url: Optional[str] = None,
    tier: int = 1
) -> str:
    """
    Google Shopping arama URL'sini oluşturur (&tbm=shop ile).
    Parça adı, marka ve OEM kodunu çok aşamalı arama stratejisiyle birleştirir.
    """
    query_str = build_search_query(oem_code=oem_code, brand=brand, part_name=part_name, tier=tier)
    encoded_query = urllib.parse.quote_plus(query_str)

    if template_url:
        if "{query}" in template_url:
            url = template_url.format(query=encoded_query)
        elif "{oem_code}" in template_url:
            url = template_url.format(oem_code=encoded_query)
        else:
            url = template_url
        if "tbm=shop" not in url:
            sep = "&" if "?" in url else "?"
            url = f"{url}{sep}tbm=shop"
        return url

    return f"https://www.google.com/search?q={encoded_query}&tbm=shop"


def clean_html_for_llm(
    raw_html: str,
    oem_code: Optional[str] = None,
    brand: Optional[str] = None,
    extracted_prices: Optional[List[float]] = None,
    median_price: Optional[float] = None,
    shopping_items: Optional[List[Dict[str, Any]]] = None,
    max_chars: int = 15000
) -> str:
    """
    HTML'i temizler ve en başa Google Shopping satıcı fiyat konsensüsünü ekler.
    """
    if not raw_html:
        return ""
    try:
        soup = BeautifulSoup(raw_html, "html.parser")
        for tag in soup(["script", "style", "noscript", "svg", "header", "footer", "nav"]):
            tag.decompose()

        text = soup.get_text(separator="\n", strip=True)
        cleaned_text = re.sub(r"\n{3,}", "\n\n", text)
        if len(cleaned_text) > max_chars:
            cleaned_text = cleaned_text[:max_chars] + "\n...[İçerik Kısaltıldı]..."

        # Baş kısma Google Shopping yapılandırılmış konsensüs özetini iliştir
        header_lines = [
            "=== GOOGLE SHOPPING SATICI KONSENSÜS VERİLERİ ===",
            f"Aranan OEM Kodu: {oem_code or 'Belirtilmedi'}",
            f"Katalog Markası: {brand or 'Belirtilmedi'}",
            f"Tespit Edilen Satıcı Fiyatları Adedi: {len(extracted_prices or [])}",
            f"Çekilen Fiyatlar (TL): {extracted_prices or []}",
            f"Hesaplanan Ortanca (Median) Konsensüs Fiyat: {median_price} TL" if median_price else "Ortanca Fiyat: Hesaplanamadı",
        ]

        if shopping_items:
            header_lines.append("Tespit Edilen Başlıca Satıcı Teklifleri:")
            for item in shopping_items[:10]:
                header_lines.append(
                    f"  • {item.get('title', 'İsimsiz')} | Satıcı: {item.get('vendor', 'Bilinmiyor')} | Fiyat: {item.get('price')} TL"
                )

        header_lines.append("==================================================")
        header_text = "\n".join(header_lines)

        return f"{header_text}\n\n{cleaned_text}"
    except Exception as e:
        logger.warning(f"HTML temizleme hatası: {e}")
        return raw_html[:max_chars]


class AutomotiveMarketScraper:
    """
    Otomotiv OEM parçaları için Google Shopping öncelikli çoklu kaynak ve konsensüs kazıma motoru.
    - Playwright (Headless Chromium) ile dinamik JS yürütme
    - Google Shopping result kartlarından tüm fiyatları ayıklama
    - Ortanca (Median) fiyat konsensüsü ile uç değer (outlier) temizliği
    - Hızlı httpx fallback
    - Dinamik rastgele gecikmeler (Polite scraping)
    - Modern User-Agent rotasyonu
    - Ekran görüntüsü ve HTML iz (trace) kaydetme
    - Anti-bot tespiti
    """

    def __init__(self):
        self.timeout = settings.SCRAPER_TIMEOUT_SECONDS * 1000  # ms cinsinden
        self.user_agents = settings.SCRAPER_USER_AGENTS or [settings.SCRAPER_USER_AGENT]
        self.traces_dir = settings.AGENT_TRACES_DIR
        os.makedirs(self.traces_dir, exist_ok=True)

    def get_random_user_agent(self) -> str:
        """Kayıtlı tarayıcı kimlik havuzundan rastgele bir User-Agent döner."""
        return random.choice(self.user_agents)

    async def apply_polite_delay(self, min_sec: Optional[float] = None, max_sec: Optional[float] = None):
        """Web sitelerine aşırı yük bindirmemek için dinamik jitter beklemesi uygular."""
        min_delay = min_sec if min_sec is not None else settings.SCRAPER_MIN_DELAY_SECONDS
        max_delay = max_sec if max_sec is not None else settings.SCRAPER_MAX_DELAY_SECONDS
        delay = random.uniform(min_delay, max_delay)
        agent_logger.debug(f"Polite delay: {delay:.2f} saniye bekleniyor...")
        await asyncio.sleep(delay)

    def _generate_trace_basename(self, oem_code: str, source_name: str, status_code: int) -> str:
        """Trace dosyaları için benzersiz ve güvenli dosya ismi üretir."""
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        safe_oem = re.sub(r"[^a-zA-Z0-9_\-]", "", oem_code) or "UNKNOWN"
        safe_source = re.sub(r"[^a-zA-Z0-9_\-]", "", source_name) or "SOURCE"
        return f"{timestamp}_{safe_oem}_{safe_source}_{status_code}"

    async def _scrape_with_playwright(
        self,
        url: str,
        oem_code: str,
        source_name: str,
        save_trace: bool = True
    ) -> Dict[str, Any]:
        """
        Playwright ile JavaScript destekli Google Shopping sayfa içeriğini,
        tüm satıcı fiyatlarını ve görsel kanıtını çeker.
        """
        start_time = time.time()
        user_agent = self.get_random_user_agent()
        status_code = 0
        raw_html = ""
        trace_html_path = None
        trace_screenshot_path = None
        anti_bot_detected = False
        error_msg = None
        extracted_prices: List[float] = []
        shopping_items: List[Dict[str, Any]] = []

        AgentStructuredAudit.request_started(
            url=url,
            method="PLAYWRIGHT_GOTO",
            user_agent=user_agent,
            source_site=source_name,
            oem_code=oem_code
        )

        try:
            from playwright.async_api import async_playwright, TimeoutError as PlaywrightTimeoutError
            async with async_playwright() as p:
                browser = await p.chromium.launch(
                    headless=settings.SCRAPER_HEADLESS,
                    args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"]
                )
                context = await browser.new_context(
                    user_agent=user_agent,
                    viewport={"width": 1280, "height": 800},
                    locale="tr-TR"
                )

                page = await context.new_page()
                await page.route(
                    "**/*.{woff,woff2,ttf,eot}",
                    lambda route: route.abort()
                )

                try:
                    response = await page.goto(url, timeout=self.timeout, wait_until="domcontentloaded")
                    status_code = response.status if response else 200
                except PlaywrightTimeoutError:
                    error_msg = f"Playwright sayfa yükleme zaman aşımı ({self.timeout}ms)"
                    logger.warning(f"[{source_name}] {error_msg} -> {url}")
                    status_code = 408

                # GÖREV 1: Anti-Bot / Captcha Erken Tespit ve Zombileşme Koruması
                raw_html = await page.content()
                current_url = page.url or ""
                anti_bot_detected = (
                    detect_antibot_challenge(raw_html)
                    or detect_antibot_challenge(current_url)
                    or status_code in (403, 429)
                )

                if anti_bot_detected:
                    logger.warning(f"[{source_name}] CAPTCHA / Anti-Bot engeli tespit edildi! DOM taraması iptal ediliyor -> {url}")
                    await browser.close()
                    raw_html = ""
                    error_msg = "CAPTCHA/ANTIBOT_BLOCK"
                    duration_ms = (time.time() - start_time) * 1000
                    AgentStructuredAudit.response_received(
                        url=url,
                        status_code=status_code,
                        duration_ms=duration_ms,
                        content_length=0,
                        source_site=source_name,
                        oem_code=oem_code,
                        trace_html=None,
                        trace_screenshot=None,
                        anti_bot_detected=True
                    )
                    return {
                        "success": False,
                        "status_code": status_code,
                        "raw_html": "",
                        "trace_html": None,
                        "trace_screenshot": None,
                        "anti_bot_detected": True,
                        "error": "CAPTCHA/ANTIBOT_BLOCK",
                        "engine": "playwright",
                        "extracted_prices": [],
                        "median_price": None,
                        "shopping_items": []
                    }

                # Dinamik DOM render beklemesi
                try:
                    await page.wait_for_timeout(1200)
                except Exception:
                    pass

                # DOM üzerinden Google Shopping kartlarını doğrudan sorgula
                try:
                    card_data = await page.evaluate("""() => {
                        const items = [];
                        const cardElements = document.querySelectorAll('div.sh-dgr__content, div.sh-np__click-target, div.xcIrte, div.KZmu8e, [data-docid]');
                        cardElements.forEach(card => {
                            const titleEl = card.querySelector('h3, .tAxLfc, .sh-np__product-title, .EI11Pd, a[href*="shopping"]');
                            const priceEl = card.querySelector('span.a8Pemb, span.HRLxBb, span.dD8aL, .OFFNJ, span[aria-hidden="true"], .QI6Zw');
                            const vendorEl = card.querySelector('div.aULzUe, .sh-np__seller-container, .IuHnof, .E5ocAb');
                            
                            const title = titleEl ? (titleEl.innerText || titleEl.textContent || '').trim() : '';
                            const price = priceEl ? (priceEl.innerText || priceEl.textContent || '').trim() : '';
                            const vendor = vendorEl ? (vendorEl.innerText || vendorEl.textContent || '').trim() : '';
                            
                            if (price || title) {
                                items.push({ title, price, vendor });
                            }
                        });

                        const directPrices = [];
                        const priceElements = document.querySelectorAll('span.a8Pemb, span.HRLxBb, span.dD8aL, .OFFNJ, div.QI6Zw, span.g-price');
                        priceElements.forEach(el => {
                            const t = (el.innerText || el.textContent || '').trim();
                            if (t) directPrices.push(t);
                        });

                        return { items, directPrices };
                    }""")

                    for p_text in card_data.get("directPrices", []):
                        val = parse_turkish_price_text(p_text)
                        if val is not None and val not in extracted_prices:
                            extracted_prices.append(val)

                    for item in card_data.get("items", []):
                        val = parse_turkish_price_text(item.get("price", ""))
                        if val is not None:
                            extracted_prices.append(val)
                            item["parsed_price"] = val
                        shopping_items.append(item)
                except Exception as dom_err:
                    logger.debug(f"Playwright DOM fiyat ayıklama istisnası: {dom_err}")

                raw_html = await page.content()

                # Kanıt (Trace): Ekran Görüntüsü ve HTML Kaydetme
                if save_trace and raw_html:
                    base_name = self._generate_trace_basename(oem_code, source_name, status_code)
                    trace_html_path = os.path.join(self.traces_dir, f"{base_name}.html")
                    trace_screenshot_path = os.path.join(self.traces_dir, f"{base_name}.png")

                    try:
                        with open(trace_html_path, "w", encoding="utf-8") as f:
                            f.write(raw_html)

                        await page.screenshot(path=trace_screenshot_path, full_page=False)
                    except Exception as trace_err:
                        logger.warning(f"Trace kaydetme hatası: {trace_err}")

                await browser.close()

        except Exception as e:
            error_msg = str(e)
            logger.warning(f"Playwright ile kazıma denemesi başarısız ({url}): {e}. Fallback deneniyor...")

        if anti_bot_detected:
            return {
                "success": False,
                "status_code": status_code,
                "raw_html": "",
                "trace_html": None,
                "trace_screenshot": None,
                "anti_bot_detected": True,
                "error": "CAPTCHA/ANTIBOT_BLOCK",
                "engine": "playwright",
                "extracted_prices": [],
                "median_price": None,
                "shopping_items": []
            }

        # HTML'den de BeautifulSoup ile tamamlayıcı fiyat ayıklaması yap
        if raw_html:
            bs_prices, _, bs_items = extract_prices_and_cards_from_html(raw_html)
            for bp in bs_prices:
                if bp not in extracted_prices:
                    extracted_prices.append(bp)
            if not shopping_items and bs_items:
                shopping_items = bs_items

        median_price = round(float(statistics.median(extracted_prices)), 2) if extracted_prices else None

        duration_ms = (time.time() - start_time) * 1000
        content_length = len(raw_html) if raw_html else 0

        AgentStructuredAudit.response_received(
            url=url,
            status_code=status_code,
            duration_ms=duration_ms,
            content_length=content_length,
            source_site=source_name,
            oem_code=oem_code,
            trace_html=trace_html_path,
            trace_screenshot=trace_screenshot_path,
            anti_bot_detected=anti_bot_detected
        )

        return {
            "success": bool(raw_html and not error_msg),
            "status_code": status_code,
            "raw_html": raw_html,
            "trace_html": trace_html_path,
            "trace_screenshot": trace_screenshot_path,
            "anti_bot_detected": anti_bot_detected,
            "error": error_msg,
            "engine": "playwright",
            "extracted_prices": extracted_prices,
            "median_price": median_price,
            "shopping_items": shopping_items
        }

    async def _scrape_with_httpx(
        self,
        url: str,
        oem_code: str,
        source_name: str,
        save_trace: bool = True
    ) -> Dict[str, Any]:
        """Playwright çalışmadığında veya hata verdiğinde devreye giren hızlı HTTP fallback motoru."""
        start_time = time.time()
        user_agent = self.get_random_user_agent()
        status_code = 0
        raw_html = ""
        trace_html_path = None
        anti_bot_detected = False
        error_msg = None
        extracted_prices: List[float] = []
        median_price = None
        shopping_items: List[Dict[str, Any]] = []

        AgentStructuredAudit.request_started(
            url=url,
            method="HTTPX_GET",
            user_agent=user_agent,
            source_site=source_name,
            oem_code=oem_code
        )

        headers = {
            "User-Agent": user_agent,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
            "Accept-Language": "tr-TR,tr;q=0.9,en-US;q=0.8,en;q=0.7",
            "Upgrade-Insecure-Requests": "1",
            "Sec-Fetch-Dest": "document",
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Site": "none",
            "Sec-Fetch-User": "?1",
        }

        try:
            async with httpx.AsyncClient(
                headers=headers,
                timeout=settings.SCRAPER_TIMEOUT_SECONDS,
                follow_redirects=True,
                verify=False
            ) as client:
                response = await client.get(url)
                status_code = response.status_code
                raw_html = response.text
                anti_bot_detected = (
                    detect_antibot_challenge(raw_html)
                    or detect_antibot_challenge(str(response.url))
                    or status_code in (403, 429)
                )

                # GÖREV 1: Anti-Bot / Captcha Erken Kesme (Zombileşme Çözümü)
                if anti_bot_detected:
                    logger.warning(f"[{source_name}] HTTPX CAPTCHA / Anti-Bot engeli tespit edildi! İşlem kesiliyor -> {url}")
                    raw_html = ""
                    error_msg = "CAPTCHA/ANTIBOT_BLOCK"
                    duration_ms = (time.time() - start_time) * 1000
                    AgentStructuredAudit.response_received(
                        url=url,
                        status_code=status_code,
                        duration_ms=duration_ms,
                        content_length=0,
                        source_site=source_name,
                        oem_code=oem_code,
                        trace_html=None,
                        trace_screenshot=None,
                        anti_bot_detected=True
                    )
                    return {
                        "success": False,
                        "status_code": status_code,
                        "raw_html": "",
                        "trace_html": None,
                        "trace_screenshot": None,
                        "anti_bot_detected": True,
                        "error": "CAPTCHA/ANTIBOT_BLOCK",
                        "engine": "httpx",
                        "extracted_prices": [],
                        "median_price": None,
                        "shopping_items": []
                    }

                # HTML üzerinden fiyatları ve kartları ayıkla
                extracted_prices, median_price, shopping_items = extract_prices_and_cards_from_html(raw_html)

                if save_trace and raw_html:
                    base_name = self._generate_trace_basename(oem_code, source_name, status_code)
                    trace_html_path = os.path.join(self.traces_dir, f"{base_name}.html")
                    try:
                        with open(trace_html_path, "w", encoding="utf-8") as f:
                            f.write(raw_html)
                    except Exception as trace_err:
                        logger.warning(f"HTTPX trace HTML kaydetme hatası: {trace_err}")

        except httpx.TimeoutException:
            error_msg = f"HTTPX istek zaman aşımına uğradı ({settings.SCRAPER_TIMEOUT_SECONDS}s)"
            status_code = 408
            logger.warning(f"[{source_name}] {error_msg} -> {url}")
        except httpx.NetworkError as net_err:
            error_msg = f"Ağ / Bağlantı hatası: {net_err}"
            status_code = 503
            logger.warning(f"[{source_name}] {error_msg} -> {url}")
        except Exception as e:
            error_msg = f"Beklenmeyen HTTPX hatası: {e}"
            logger.error(f"[{source_name}] {error_msg} -> {url}")

        duration_ms = (time.time() - start_time) * 1000
        content_length = len(raw_html) if raw_html else 0

        AgentStructuredAudit.response_received(
            url=url,
            status_code=status_code,
            duration_ms=duration_ms,
            content_length=content_length,
            source_site=source_name,
            oem_code=oem_code,
            trace_html=trace_html_path,
            trace_screenshot=None,
            anti_bot_detected=anti_bot_detected
        )

        return {
            "success": bool(raw_html and status_code == 200),
            "status_code": status_code,
            "raw_html": raw_html,
            "trace_html": trace_html_path,
            "trace_screenshot": None,
            "anti_bot_detected": anti_bot_detected,
            "error": error_msg,
            "engine": "httpx",
            "extracted_prices": extracted_prices,
            "median_price": median_price,
            "shopping_items": shopping_items
        }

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
    ) -> List[Dict[str, Any]]:
        """
        3 katmanlı fiyat ajanı (market_price_agent) ile araştırır. Sonuç bulunursa
        `consensus` alanlı tek bir kayıt döner (pricing_engine LLM'e gerek duymadan kullanır).
        Bulunamazsa ve PRICE_AGENT_LEGACY_GOOGLE açıksa eski Google Shopping yolu denenir.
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
                    )
                )
            except Exception as exc:
                logger.warning(f"Çok katmanlı fiyat ajanı hata verdi: {exc}")
                research = {"status": "ERROR", "count": 0, "sources": [], "warnings": [str(exc)]}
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
            if getattr(settings, "PRICE_AGENT_LEGACY_GOOGLE", False):
                # Yasal uyum: Google Shopping kazıma + UA rotasyonu (robots/ToS ihlali) kalıcı olarak kapalı.
                logger.warning("PRICE_AGENT_LEGACY_GOOGLE yok sayıldı: eski Google kazıma yolu yasal uyum gereği devre dışı.")
            return results
        logger.warning("PRICE_AGENT_MULTI_TIER kapalı; yasal uyumlu fiyat ajanı dışında kaynak kullanılmaz.")
        return results

    async def scrape_google_shopping_legacy(
        self,
        oem_code: Optional[str] = None,
        brand: Optional[str] = None,
        part_name: Optional[str] = None,
        save_traces: Optional[bool] = None
    ) -> List[Dict[str, Any]]:
        """
        (Eski yol) Belirtilen OEM parça numarası, marka ve parça adı için Google Shopping (&tbm=shop) taraması yapar.
        Çok Aşamalı Arama:
        - Önce Marka + OEM arar
        - Sonuç gelmezse veya OEM boşsa Parça Adı + Marka ile arama yapar
        """
        cleaned_oem = (oem_code or "").strip()
        cleaned_brand = (brand or "").strip()
        cleaned_name = (part_name or "").strip()

        if not cleaned_oem and not cleaned_name:
            logger.warning("Arama yapabilmek için en az bir OEM kodu veya parça adı gereklidir.")
            return []

        results: List[Dict[str, Any]] = []
        should_save_traces = save_traces if save_traces is not None else settings.AGENT_SAVE_TRACES

        search_templates = settings.DEFAULT_SEARCH_TEMPLATES or [
            {
                "name": "GoogleShopping",
                "search_url": "https://www.google.com/search?q={query}&tbm=shop"
            }
        ]

        # Tier 1 (OEM + Marka) ve gerekirse Tier 2 (Parça Adı + Marka)
        tiers_to_try = [1]
        if cleaned_name:
            tiers_to_try.append(2)

        for target in search_templates:
            target_name = target.get("name", "GoogleShopping")
            template_url = target.get("search_url", "")

            best_scrape_res = None

            for tier in tiers_to_try:
                search_url = build_google_shopping_url(
                    oem_code=cleaned_oem,
                    brand=cleaned_brand,
                    part_name=cleaned_name,
                    template_url=template_url,
                    tier=tier
                )

                # Kibar kazıma jitter beklemesi
                await self.apply_polite_delay()

                # 1. Playwright ile dinamik JS ve Google Shopping kartlarını tara
                scrape_res = await self._scrape_with_playwright(
                    url=search_url,
                    oem_code=cleaned_oem or cleaned_name[:15],
                    source_name=target_name,
                    save_trace=should_save_traces
                )

                # 2. Playwright başarısız olursa HTTPX Fallback devreye girer
                if not scrape_res.get("success") or not scrape_res.get("raw_html"):
                    logger.info(f"[{target_name}] Playwright yetersiz kaldı, HTTPX Fallback başlatılıyor...")
                    scrape_res = await self._scrape_with_httpx(
                        url=search_url,
                        oem_code=cleaned_oem or cleaned_name[:15],
                        source_name=target_name,
                        save_trace=should_save_traces
                    )

                best_scrape_res = scrape_res
                # Eğer fiyat bulunduysa bir sonraki aşamaya gerek yok
                if scrape_res.get("extracted_prices"):
                    break

            scrape_res = best_scrape_res or {}
            raw_html = scrape_res.get("raw_html", "")
            extracted_prices = scrape_res.get("extracted_prices", [])
            median_price = scrape_res.get("median_price")
            shopping_items = scrape_res.get("shopping_items", [])

            if raw_html:
                cleaned_text = clean_html_for_llm(
                    raw_html=raw_html,
                    oem_code=cleaned_oem,
                    brand=cleaned_brand,
                    extracted_prices=extracted_prices,
                    median_price=median_price,
                    shopping_items=shopping_items
                )
                results.append({
                    "source_site": target_name,
                    "source_url": search_url,
                    "status_code": scrape_res.get("status_code", 0),
                    "raw_content": cleaned_text,
                    "html_trace_path": scrape_res.get("trace_html"),
                    "screenshot_path": scrape_res.get("trace_screenshot"),
                    "anti_bot_detected": scrape_res.get("anti_bot_detected", False),
                    "engine_used": scrape_res.get("engine"),
                    "error": scrape_res.get("error"),
                    "extracted_prices": extracted_prices,
                    "median_price": median_price,
                    "shopping_items": shopping_items,
                    "brand": cleaned_brand,
                    "oem_code": cleaned_oem
                })
            else:
                results.append({
                    "source_site": target_name,
                    "source_url": search_url,
                    "status_code": scrape_res.get("status_code", 0),
                    "raw_content": "",
                    "html_trace_path": scrape_res.get("trace_html"),
                    "screenshot_path": scrape_res.get("trace_screenshot"),
                    "anti_bot_detected": scrape_res.get("anti_bot_detected", False),
                    "engine_used": scrape_res.get("engine"),
                    "error": scrape_res.get("error") or "İçerik çekilemedi",
                    "extracted_prices": [],
                    "median_price": None,
                    "shopping_items": [],
                    "brand": cleaned_brand,
                    "oem_code": cleaned_oem
                })

        return results


# Global singleton scraper instance
scraper = AutomotiveMarketScraper()
