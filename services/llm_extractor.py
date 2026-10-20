"""
On-Par Enterprise ERP - LLM Market Data Extractor
Gemini ve Claude destekli, Pydantic doğrulamalı piyasa veri ayıklayıcı.
"""

import json
import logging
import re
from typing import Optional, Dict, Any

# YENİ PAKET: google-genai
from google import genai
from config.settings import settings
from schemas.pricing import ExtractedMarketData

logger = logging.getLogger("onpar_llm_extractor")

def clean_llm_json_response(raw_text: str) -> str:
    """LLM yanıtındaki markdown kod bloklarını ve gereksiz karakterleri temizler."""
    text = raw_text.strip()
    text = re.sub(r"^```json\s*", "", text, flags=re.IGNORECASE)
    text = re.sub(r"^```\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    return text.strip()

class LLMExtractor:
    """
    Web kazıma metinlerinden OEM parça fiyatı, stok ve marka bilgilerini
    ayıklayan ve Pydantic ile doğrulayan servis.
    """

    def __init__(self):
        self.gemini_models = settings.GEMINI_MODELS
        self.claude_api_key = settings.CLAUDE_API_KEY
        
        # YENİ YAPI: Gemini Client'ı başlatıyoruz
        self.gemini_client = None
        if settings.GEMINI_API_KEY:
            self.gemini_client = genai.Client(api_key=settings.GEMINI_API_KEY)

    def _build_prompt(self, oem_code: str, raw_content: str, part_name: Optional[str] = None) -> str:
        return f"""Sen otomotiv yedek parça ve B2B fiyat analizi konusunda uzmanlaşmış kıdemli bir yapay zekasın.
Sana bir web sayfasının metin/HTML dökümü ve aranan OEM parça numarası verilecek.

GÖREVİN VE KESİN TALİMAT:
Bu metinden aranan OEM kodlu parçanın güncel satış/alış fiyatını, marka bilgisini, stok durumunu ve indirimde olup olmadığını bul; JSON döndür.

Aranan OEM Kodu: {oem_code}
Referans Parça Adı: {part_name or 'Belirtilmedi'}

AŞAĞIDAKİ JSON ŞEMASINA TAM UYGUN BİR ÇIKTI VER:
{{
    "oem_code": "{oem_code}",
    "part_name": "Parçanın ticari tam adı (Örn: Ön Fren Balatası, Debriyaj Seti)",
    "brand": "Parça veya üretici markası (Örn: Bosch, Valeo, Ferodo, Renault vb.)",
    "price": 0.0,
    "currency": "TRY",
    "in_stock": true,
    "stock_status": "Stokta Var",
    "is_discounted": false,
    "original_price": null,
    "discount_percentage": null,
    "notes": "Parça veya teklif ile ilgili kısa özet bilgi"
}}

ÖNEMLİ KURALLAR:
1. Eğer metinde aranan parçaya ait net bir fiyat bulunamazsa "price": 0.0 ve "in_stock": false döndür.

2. Fiyatı sadece sayısal float olarak yaz (örn: 1850.50). Para birimi simgeleri (TL, ₺) ekleme.
3. Eğer sitede liste fiyatı ile indirimli fiyat birlikte geçiyorsa veya olağanüstü bir indirim/kampanya varsa: "is_discounted": true yap, "original_price" ve "discount_percentage" değerlerini hesaplayıp yaz.
4. Çıktı SADECE ve SADECE saf JSON formatında olmalıdır. Markdown backtick (```json) veya JSON harici hiçbir metin yazma!

--- METİN DÖKÜMÜ BAŞLANGICI ---
{raw_content}
--- METİN DÖKÜMÜ BİTİŞİ ---
"""

    async def _extract_with_gemini(self, prompt: str) -> Optional[dict]:
        """Google Gemini API ile çıkarma yapar (Yeni google-genai kütüphanesi)."""
        if not self.gemini_client:
            logger.warning("Gemini API anahtarı tanımlı değil.")
            return None

        last_error = None
        for model_name in self.gemini_models:
            try:
                # YENİ SDK MİMARİSİ: Asenkron (aio) çağrı ile sistemi kilitlemeden istek atıyoruz
                response = await self.gemini_client.aio.models.generate_content(
                    model=model_name,
                    contents=prompt
                )
                if response and response.text:
                    cleaned_json = clean_llm_json_response(response.text)
                    return json.loads(cleaned_json)
            except Exception as e:
                logger.warning(f"Gemini {model_name} ile çıkarma hatası: {e}")
                last_error = e
                continue

        logger.error(f"Tüm Gemini modelleri başarısız oldu: {last_error}")
        return None

    async def _extract_with_claude(self, prompt: str) -> Optional[dict]:
        """Anthropic Claude API ile çıkarma yapar (opsiyonel fallback)."""
        if not self.claude_api_key:
            return None
        try:
            import anthropic
            client = anthropic.AsyncAnthropic(api_key=self.claude_api_key)
            message = await client.messages.create(
                model=settings.CLAUDE_MODEL,
                max_tokens=1024,
                messages=[{"role": "user", "content": prompt}]
            )
            raw_text = message.content[0].text
            cleaned_json = clean_llm_json_response(raw_text)
            return json.loads(cleaned_json)
        except Exception as e:
            logger.error(f"Claude ile çıkarma hatası: {e}")
            return None

    async def extract_part_data(
        self,
        oem_code: str,
        raw_content: str,
        part_name: Optional[str] = None,
        source_site: Optional[str] = None,
        source_url: Optional[str] = None
    ) -> Optional[ExtractedMarketData]:
        """
        Ham web dökümünü LLM'e gönderir, sonucu Pydantic şeması ile doğrular.
        """
        if not raw_content or not raw_content.strip():
            logger.warning(f"OEM: {oem_code} için boş metin dökümü.")
            return None

        prompt = self._build_prompt(oem_code, raw_content, part_name)
        parsed_dict = None

        # Tercih edilen LLM sağlayıcısına göre çağır
        if settings.DEFAULT_LLM_PROVIDER.lower() == "claude" and self.claude_api_key:
            parsed_dict = await self._extract_with_claude(prompt)
            if not parsed_dict:
                parsed_dict = await self._extract_with_gemini(prompt)
        else:
            parsed_dict = await self._extract_with_gemini(prompt)
            if not parsed_dict and self.claude_api_key:
                parsed_dict = await self._extract_with_claude(prompt)

        if not parsed_dict:
            logger.warning(f"LLM'den geçerli veri ayıklanamadı: OEM={oem_code}")
            return None

        # Pydantic ile doğrulama ve veri temizleme
        try:
            # Kaynak bilgilerini ekle
            if source_site:
                parsed_dict["source_site"] = source_site
            if source_url:
                parsed_dict["source_url"] = source_url
            if not parsed_dict.get("oem_code"):
                parsed_dict["oem_code"] = oem_code

            validated_data = ExtractedMarketData(**parsed_dict)
            return validated_data
        except Exception as val_err:
            logger.error(f"Pydantic doğrulama hatası ({oem_code}): {val_err} | Gelen veri: {parsed_dict}")
            return None

# Global singleton instance
llm_extractor = LLMExtractor()