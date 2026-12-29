"""
On-Par Enterprise ERP - LLM Market Data Extractor
Gemini ve Claude destekli, Pydantic doğrulamalı,
Sıkı Marka Doğrulamalı (Strict Brand Matching) ve Konsensüs Fiyat Ayıklayıcı.
"""

import asyncio
import json
import logging
import os
import re
import time
from typing import Optional, Dict, Any, List, Tuple

# Google Gemini SDK
from google import genai
from google.genai import types as genai_types
from config.settings import settings
from schemas.pricing import ExtractedMarketData

logger = logging.getLogger("onpar_llm_extractor")


class GeminiServiceError(Exception):
    """Tüm yedek Gemini modelleri denendikten sonra istemciye Türkçe mesaj taşıyan hata sınıfı."""

    def __init__(self, user_message: str, upstream_error: Optional[Exception] = None, status_code: Optional[int] = None, overloaded: bool = False):
        super().__init__(user_message)
        self.overloaded = overloaded  # denenen tüm modeller 503/504 döndürdü
        self.user_message = user_message
        self.upstream_error = upstream_error
        self.status_code = status_code


def build_gemini_model_chain(
    primary_model: Optional[str] = None,
    configured_models: Optional[List[str]] = None,
) -> List[str]:
    """Birincil modeli (settings.GEMINI_MODEL / env) koruyarak yedek (fallback) model zincirini üretir."""
    env_primary = os.getenv("GEMINI_MODEL", "").strip()
    effective_primary = env_primary or (primary_model or settings.GEMINI_MODEL or "gemini-4-hydrogen").strip()
    env_list = [
        m.strip()
        for m in os.getenv("GEMINI_MODELS", "").split(",")
        if m.strip()
    ]
    base_list = configured_models if configured_models is not None else settings.GEMINI_MODELS
    fallbacks = getattr(
        settings,
        "DEFAULT_GEMINI_FALLBACK_MODELS",
        ["gemini-4-hydrogen", "gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemini-3.8-flash"],
    )
    return list(dict.fromkeys([effective_primary] + env_list + list(base_list) + list(fallbacks)))


def all_models_overloaded(codes: List[Optional[int]]) -> bool:
    """Model başına son hata kodları: hepsi 503/504 mü? Var olmayan (404) modeller sayılmaz."""
    real = [c for c in codes if c != 404]
    return bool(real) and all(c in (503, 504) for c in real)


def classify_gemini_error(exc: Exception) -> Tuple[Optional[int], bool, bool]:
    """
    Google Gemini API / ağ hatalarını sınıflandırır.
    Dönüş: (http_code, ayni_modelde_tekrar_dene, sonraki_modele_gec)
    """
    code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
    if isinstance(code, str) and code.isdigit():
        code = int(code)
    elif not isinstance(code, int):
        code = None

    raw = str(exc)
    lower = raw.lower()
    if code is None:
        for candidate in (404, 429, 503, 504, 502, 500, 401, 403, 400):
            if re.search(rf"\b{candidate}\b", raw):
                code = candidate
                break

    if code in (401, 403) or "api_key_invalid" in lower or "api key not valid" in lower:
        return code or 401, False, False

    if code == 404 or "not_found" in lower or "not found" in lower:
        return 404, False, True

    is_timeout = (
        code == 504
        or isinstance(exc, TimeoutError)
        or "deadline_exceeded" in lower
        or "timed out" in lower
        or "timeout" in lower
    )
    if is_timeout:
        return code or 504, True, True

    if (
        code in (429, 500, 502, 503)
        or "unavailable" in lower
        or "resource_exhausted" in lower
        or "overloaded" in lower
        or "high demand" in lower
        or "connection" in lower
    ):
        return code or 503, True, True

    return code, False, True


def format_turkish_ai_error_message(exc: Optional[Exception]) -> str:
    """Ham Google API / 503 JSON hatasını son kullanıcı için net Türkçe mesaja dönüştürür."""
    if exc is None:
        return "Yapay zeka analizi şu an tamamlanamadı. Lütfen kısa bir süre sonra tekrar deneyin."
    if isinstance(exc, GeminiServiceError):
        return exc.user_message

    code, _, _ = classify_gemini_error(exc)
    lower = str(exc).lower()

    if code in (401, 403) or "api_key_invalid" in lower or "api key not valid" in lower:
        return (
            "Yapay zeka servis anahtarı (GEMINI_API_KEY) geçersiz veya yetkisiz görünüyor. "
            "Lütfen sunucu yapılandırmasını kontrol edin."
        )
    if code == 429 or "resource_exhausted" in lower or "quota" in lower:
        return (
            "Yapay zeka servisinin anlık istek kotası doldu. "
            "Lütfen yaklaşık 30 saniye bekleyip tekrar deneyin."
        )
    if code == 504 or "deadline_exceeded" in lower or "timeout" in lower or "timed out" in lower:
        return (
            "Yapay zeka analiz servisi zaman aşımına uğradı. "
            "Lütfen birkaç saniye sonra tekrar deneyin."
        )
    if code == 503 or "unavailable" in lower or "overloaded" in lower or "high demand" in lower:
        return (
            "Google yapay zeka sunucularında anlık yoğunluk yaşanıyor. "
            "Yedek modeller dahil tüm kanallar denendi ancak yanıt alınamadı; lütfen kısa bir süre sonra tekrar deneyin."
        )
    if code == 404 or "not_found" in lower:
        return (
            "Yapay zeka model uç noktasına şu an erişilemiyor. "
            "Lütfen kısa bir süre sonra tekrar deneyin veya sistem yöneticisine bildirin."
        )
    return (
        "Yapay zeka analizi sırasında geçici bir servis hatası oluştu. "
        "Lütfen birkaç saniye bekleyip tekrar deneyin."
    )


def create_configured_gemini_client(api_key: str, timeout_ms: Optional[int] = None) -> genai.Client:
    """Minimum 10sn kuralına tam uyumlu HttpOptions(timeout=...) ile google-genai istemcisi üretir."""
    effective_timeout = max(
        10000,
        int(timeout_ms if timeout_ms is not None else getattr(settings, "GEMINI_REQUEST_TIMEOUT_MS", 45000)),
    )
    return genai.Client(
        api_key=api_key,
        http_options=genai_types.HttpOptions(timeout=effective_timeout),
    )


def generate_gemini_text_with_fallback(
    api_key: str,
    prompt: Any,
    primary_model: Optional[str] = None,
    max_retries_per_model: Optional[int] = None,
    base_delay_seconds: Optional[float] = None,
    timeout_ms: Optional[int] = None,
    client: Optional[Any] = None,
    context_tag: str = "AI",
    config: Optional[Any] = None,
) -> Tuple[str, str]:
    """
    Senkron Gemini metin üretimi (prompt: metin veya [Part, metin]; config: GenerateContentConfig):
    - settings.GEMINI_MODEL ile başlar
    - 429/500/502/503/504/timeout hatalarında kısa bekleme ile tekrar dener (retry)
    - 404 veya tekrar deneme başarısızlığında otomatik olarak yedek modele (fallback) geçer
    - Gerçek Google API hatasını sunucu loglarına açıkça yazar; başarısızlıkta GeminiServiceError fırlatır.
    """
    candidates = build_gemini_model_chain(primary_model=primary_model)
    max_attempts = max(
        1,
        int(
            max_retries_per_model
            if max_retries_per_model is not None
            else getattr(settings, "GEMINI_MAX_RETRIES_PER_MODEL", 2)
        ),
    )
    base_delay = (
        float(base_delay_seconds)
        if base_delay_seconds is not None
        else float(getattr(settings, "GEMINI_RETRY_BASE_DELAY_SECONDS", 1.2))
    )
    gemini_client = client or create_configured_gemini_client(api_key=api_key, timeout_ms=timeout_ms)

    last_exc: Optional[Exception] = None
    last_code: Optional[int] = None
    model_codes: Dict[str, Optional[int]] = {}

    for model_idx, model_name in enumerate(candidates, start=1):
        for attempt in range(1, max_attempts + 1):
            try:
                extra = {"config": config} if config is not None else {}
                response = gemini_client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                    **extra,
                )
                text_out = (getattr(response, "text", None) or "").strip()
                if text_out:
                    if model_idx > 1 or attempt > 1:
                        logger.info(
                            f"[{context_tag}] Gemini yanıtı alındı (Model: {model_name}, ModelSıra: {model_idx}/{len(candidates)}, Deneme: {attempt})."
                        )
                    return text_out, model_name
                raise ValueError(f"Model '{model_name}' boş yanıt döndürdü.")
            except Exception as exc:
                last_exc = exc
                code, retry_same, allow_fallback = classify_gemini_error(exc)
                last_code = code
                model_codes[model_name] = code
                detail = str(exc).replace(api_key, "***") if api_key else str(exc)
                logger.error(
                    f"[{context_tag}] Google Gemini API Hatası | Model='{model_name}' "
                    f"({model_idx}/{len(candidates)}) | Deneme={attempt}/{max_attempts} | "
                    f"HTTP={code} | HataDetayı={type(exc).__name__}: {detail[:500]}"
                )
                if not allow_fallback:
                    raise GeminiServiceError(
                        user_message=format_turkish_ai_error_message(exc),
                        upstream_error=exc,
                        status_code=code,
                    ) from exc

                if retry_same and attempt < max_attempts:
                    sleep_sec = max(0.0, base_delay * attempt)
                    if sleep_sec > 0:
                        time.sleep(sleep_sec)
                    continue
                # Bu model tükendi (veya 404 döndü), sıradaki yedek modele geç
                break

    raise GeminiServiceError(
        user_message=format_turkish_ai_error_message(last_exc),
        upstream_error=last_exc,
        status_code=last_code,
        overloaded=all_models_overloaded(list(model_codes.values())),
    )


def clean_llm_json_response(raw_text: str) -> str:
    """LLM yanıtındaki markdown kod bloklarını ve gereksiz karakterleri temizler."""
    text = raw_text.strip()
    text = re.sub(r"^```json\s*", "", text, flags=re.IGNORECASE)
    text = re.sub(r"^```\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    return text.strip()


def check_brand_compatibility(catalog_brand: Optional[str], detected_brand: Optional[str]) -> Tuple[bool, str]:
    """
    Katalog markası ile webden çekilen markayı karşılaştırır.
    Örn: Katalog markası 'Bosch' iken çekilen ürün 'Opar' veya 'MGA' ise kesin uyumsuzluk (BRAND_MISMATCH).
    Eğer katalog markası mağaza notu/tebrik metni ise (örn: 'ON-PAR İLK BARKOD...') filtreleyerek eşleşmeyi engellemez.
    """
    if not catalog_brand or not catalog_brand.strip():
        return True, "NO_CATALOG_BRAND"
    
    cb_raw = catalog_brand.strip().lower()
    # Mağaza kutlama veya etiket notu ise gerçek otomotiv markası sayılamaz
    if len(cb_raw.split()) > 3 or any(w in cb_raw for w in ["etiket", "barkod", "hayırlı", "on-par", "onpar", "ilk"]):
        return True, "INVALID_CATALOG_BRAND_IGNORED"

    if not detected_brand or not detected_brand.strip():
        return True, "NO_DETECTED_BRAND"

    db = detected_brand.strip().lower()

    if cb_raw == db or cb_raw in db or db in cb_raw:
        return True, "MATCH"

    return False, f"BRAND_MISMATCH: Katalog='{catalog_brand}' vs Tespit='{detected_brand}'"


class LLMExtractor:
    """
    Web kazıma metinlerinden OEM parça fiyatı, stok, konsensüs ortanca fiyatı ve
    özellikle katalog markası ile eşleşme durumunu (Strict Brand Matching)
    ayıklayan ve Pydantic ile doğrulayan servis.
    """

    def __init__(self):
        self.gemini_model = settings.GEMINI_MODEL
        self.gemini_models = settings.GEMINI_MODELS
        self.claude_api_key = settings.CLAUDE_API_KEY

        self.gemini_client = None
        if settings.GEMINI_API_KEY:
            self.gemini_client = create_configured_gemini_client(settings.GEMINI_API_KEY)

    def get_candidate_models(self) -> List[str]:
        """GEMINI_MODEL ortam değişkenini önceliklendirerek yedek (fallback) aday model listesini döndürür."""
        return build_gemini_model_chain(
            primary_model=self.gemini_model,
            configured_models=self.gemini_models,
        )

    def _build_prompt(
        self,
        oem_code: str,
        raw_content: str,
        brand: Optional[str] = None,
        part_name: Optional[str] = None,
        median_price: Optional[float] = None,
        extracted_prices: Optional[List[float]] = None
    ) -> str:
        expected_brand_str = brand.strip() if brand and brand.strip() else "Belirtilmedi (Marka Serbest)"
        median_str = f"{median_price:.2f} TL" if median_price else "Hesaplanamadı"
        prices_str = str(extracted_prices[:15]) if extracted_prices else "Yok"

        return f"""Sen otomotiv yedek parça ve B2B fiyat analizi konusunda uzmanlaşmış kıdemli bir yapay zekasın.
Sana bir Google Shopping arama sayfasının metin dökümü, çekilen satıcı fiyatları, aranan OEM kodu ve katalogdaki İSTENEN MARKA verilecek.

GÖREVİN VE KESİN TALİMATLAR:
1. MARKA EŞLEŞTİRME (STRICT BRAND MATCHING - ÇOK KRİTİK):
   Katalogdaki İstenen Marka: "{expected_brand_str}"
   - Sayfadaki ürünün üretici/parça markasını tespit et ("brand_detected").
   - EĞER katalogda belirli bir marka isteniyorsa (Örn: 'Bosch') ve sayfadaki ürün/fiyat farklı bir muadil/yan sanayi markaya aitse (Örn: 'Opar', 'MGA', 'Kale', 'Valeo', 'Febi', 'BSG', 'Mais'):
     -> "brand_match": false
     -> "validation_error": "BRAND_MISMATCH"
     -> "notes": "Marka uyuşmazlığı: İstenen '{expected_brand_str}' yerine '{expected_brand_str}' harici tespit edildi."
   - EĞER ürün katalog markasıyla tam uyuşuyorsa veya katalogda marka belirtilmemişse:
     -> "brand_match": true
     -> "validation_error": null

2. KONSENSÜS VE ORTANCA (MEDIAN) FİYAT:
   Google Shopping Satıcı Fiyatları: {prices_str}
   Google Shopping Ortanca (Median) Konsensüs: {median_str}
   - Tek bir satıcının hatalı uç fiyatı (outlier, örn 50 TL'lik parçaya 5000 TL yazılması) yerine konsensüs ortanca fiyatı ({median_str}) veya en güvenilir satıcı fiyatını baz al.
   - Fiyatı sayısal float olarak yaz (örn: 1250.0). Para birimi simgesi ekleme.

3. STOK VE İNDİRİM:
   - Fiyat bulunamazsa "price": 0.0 ve "in_stock": false döndür.

AŞAĞIDAKİ JSON ŞEMASINA TAM UYGUN BİR ÇIKTI VER:
{{
    "oem_code": "{oem_code}",
    "part_name": "Parçanın ticari tam adı",
    "brand": "{expected_brand_str if brand else 'Tespit Edilen Marka'}",
    "brand_detected": "Sayfada tespit edilen üretici markası",
    "brand_match": true,
    "validation_error": null,
    "price": {median_price if median_price else 0.0},
    "currency": "TRY",
    "in_stock": true,
    "stock_status": "Stokta Var",
    "is_discounted": false,
    "original_price": null,
    "discount_percentage": null,
    "notes": "Fiyat ve marka analiz özeti"
}}

ÖNEMLİ: Çıktı SADECE saf JSON formatında olmalıdır. Markdown (```json) veya JSON harici hiçbir metin yazma!

--- METİN DÖKÜMÜ BAŞLANGICI ---
{raw_content}
--- METİN DÖKÜMÜ BİTİŞİ ---
"""

    async def _extract_with_gemini(self, prompt: str) -> Optional[dict]:
        """Google Gemini API ile çıkarma yapar (otomatik retry + yedek model zinciri ile)."""
        if not self.gemini_client:
            logger.warning("Gemini API anahtarı tanımlı değil.")
            return None

        candidates = self.get_candidate_models()
        max_attempts = max(1, int(getattr(settings, "GEMINI_MAX_RETRIES_PER_MODEL", 2)))
        base_delay = float(getattr(settings, "GEMINI_RETRY_BASE_DELAY_SECONDS", 1.2))
        last_error = None

        for model_idx, model_name in enumerate(candidates, start=1):
            for attempt in range(1, max_attempts + 1):
                try:
                    response = await self.gemini_client.aio.models.generate_content(
                        model=model_name,
                        contents=prompt,
                    )
                    if response and response.text:
                        cleaned_json = clean_llm_json_response(response.text)
                        return json.loads(cleaned_json)
                    raise ValueError(f"Model '{model_name}' boş yanıt döndürdü.")
                except json.JSONDecodeError as json_err:
                    logger.warning(
                        f"Gemini {model_name} JSON ayrıştırma hatası (Deneme {attempt}/{max_attempts}): {json_err}"
                    )
                    last_error = json_err
                    break
                except Exception as e:
                    last_error = e
                    code, retry_same, allow_fallback = classify_gemini_error(e)
                    logger.error(
                        f"[LLM_EXTRACTOR] Google Gemini API Hatası | Model='{model_name}' "
                        f"({model_idx}/{len(candidates)}) | Deneme={attempt}/{max_attempts} | "
                        f"HTTP={code} | Hata={type(e).__name__}: {e}"
                    )
                    if not allow_fallback:
                        return None
                    if retry_same and attempt < max_attempts:
                        await asyncio.sleep(max(0.0, base_delay * attempt))
                        continue
                    break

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
        brand: Optional[str] = None,
        part_name: Optional[str] = None,
        source_site: Optional[str] = None,
        source_url: Optional[str] = None,
        median_price: Optional[float] = None,
        extracted_prices: Optional[List[float]] = None
    ) -> Optional[ExtractedMarketData]:
        """
        Ham web dökümünü LLM'e gönderir, sonucu Pydantic şeması ile doğrular.
        Programatik Strict Brand Matching güvenlik denetimi uygular.
        """
        if not raw_content or not raw_content.strip():
            logger.warning(f"OEM: {oem_code} için boş metin dökümü.")
            return None

        prompt = self._build_prompt(
            oem_code=oem_code,
            raw_content=raw_content,
            brand=brand,
            part_name=part_name,
            median_price=median_price,
            extracted_prices=extracted_prices
        )
        parsed_dict = None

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
            if source_site:
                parsed_dict["source_site"] = source_site
            if source_url:
                parsed_dict["source_url"] = source_url
            if not parsed_dict.get("oem_code"):
                parsed_dict["oem_code"] = oem_code
            if extracted_prices:
                parsed_dict["extracted_prices"] = extracted_prices
            if median_price:
                parsed_dict["median_price"] = median_price

            # Fiyat 0 dönmüş ancak konsensüs ortanca fiyatı mevcutsa ortanca fiyatı kullan
            if (not parsed_dict.get("price") or parsed_dict.get("price") <= 0.0) and median_price and median_price > 0:
                parsed_dict["price"] = median_price
                parsed_dict["in_stock"] = True

            # PROGRAMATİK SIKI MARKA EŞLEŞTİRME DENETİMİ (STRICT BRAND MATCHING GUARDRAIL)
            detected_brand = parsed_dict.get("brand_detected") or parsed_dict.get("brand")
            if brand and brand.strip():
                is_compat, compat_msg = check_brand_compatibility(brand, detected_brand)
                if not is_compat:
                    parsed_dict["brand_match"] = False
                    parsed_dict["validation_error"] = "BRAND_MISMATCH"
                    logger.warning(f"🚨 Sıkı Marka Uyuşmazlığı: Katalog='{brand}' vs Tespit='{detected_brand}' (OEM={oem_code})")

            validated_data = ExtractedMarketData(**parsed_dict)
            return validated_data
        except Exception as val_err:
            logger.error(f"Pydantic doğrulama hatası ({oem_code}): {val_err} | Gelen veri: {parsed_dict}")
            return None


# Global singleton instance
llm_extractor = LLMExtractor()
