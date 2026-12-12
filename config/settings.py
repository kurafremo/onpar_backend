"""
On-Par Enterprise ERP - AI Pricing & Opportunity Agent Settings
"""

import os
from typing import List
from dotenv import load_dotenv

load_dotenv()


def parse_origins(raw: str, allow_wildcard: bool) -> List[str]:
    """Virgüllü origin listesini çözer; üretimde `*` yok sayılır."""
    origins = [o.strip().rstrip("/") for o in raw.split(",") if o.strip()]
    return [o for o in origins if allow_wildcard or o != "*"]


class Settings:
    # --- PROJE VE GÜVENLİK AYARLARI ---
    PROJECT_NAME: str = "On-Par Otomotiv ERP"
    VERSION: str = "4.7.0"
    APP_LATEST_VERSION: str = os.getenv("APP_LATEST_VERSION", "4.7.0")
    APP_MIN_SUPPORTED_VERSION: str = os.getenv("APP_MIN_SUPPORTED_VERSION", "4.0.0")
    APP_RELEASE_NOTES: str = os.getenv(
        "APP_RELEASE_NOTES",
        "Faz 7 Kurumsal Sürüm: Çift Kasa Virman Defteri, Gelişmiş Güvenlik, Açık/Koyu Tema, A4 PDF Önizleme ve Excel Dışa Aktarma.",
    )
    APP_DOWNLOAD_URL: str = os.getenv(
        "APP_DOWNLOAD_URL",
        "https://torosoto.com/downloads/OnPar_Toros_ERP_Setup_v4.7.0.exe",
    )

    # "production" / "prod": API dokümantasyonu kapanır, CORS yalnız ALLOWED_ORIGINS listesine açılır.
    ENVIRONMENT: str = (os.getenv("ENV") or os.getenv("ENVIRONMENT") or "development").strip().lower()
    IS_PRODUCTION: bool = ENVIRONMENT in ("production", "prod")

    SECRET_KEY: str = os.getenv(
        "SECRET_KEY",
        "ONPAR_ENTERPRISE_SECRET_KEY_SUPER_SECURE_2026_CHANGE_ME",
    )
    ALGORITHM: str = os.getenv("ALGORITHM", "HS256")
    ACCESS_TOKEN_EXPIRE_MINUTES: int = int(
        os.getenv("ACCESS_TOKEN_EXPIRE_MINUTES", str(60 * 24))
    )
    REFRESH_TOKEN_EXPIRE_DAYS: int = int(
        os.getenv("REFRESH_TOKEN_EXPIRE_DAYS", "30")
    )
    # Yeni yönetici (admin/patron) kaydı için sunucu tarafında doğrulanan anahtar
    ADMIN_MASTER_KEY: str = os.getenv("ADMIN_MASTER_KEY", "").strip()
    # Virgülle ayrılmış izinli CORS origin listesi (eski ad: CORS_ALLOWED_ORIGINS)
    CORS_ALLOWED_ORIGINS: List[str] = parse_origins(
        os.getenv("ALLOWED_ORIGINS")
        or os.getenv("CORS_ALLOWED_ORIGINS")
        or (
            "https://torosoto.com,https://www.torosoto.com"
            if IS_PRODUCTION
            else "https://api.torosoto.com,https://torosoto.com,http://localhost:3000,http://localhost:8000,http://127.0.0.1:8000"
        ),
        allow_wildcard=not IS_PRODUCTION,
    )

    # --- AI MODEL AYARLARI & OTOMATİK YEDEK (FALLBACK) ZİNCİRİ ---
    GEMINI_API_KEY: str = os.getenv("GEMINI_API_KEY", "")
    CLAUDE_API_KEY: str = os.getenv("CLAUDE_API_KEY", "")
    DEFAULT_LLM_PROVIDER: str = os.getenv("DEFAULT_LLM_PROVIDER", "gemini")  # 'gemini' veya 'claude'
    GEMINI_MODEL: str = os.getenv("GEMINI_MODEL", "gemini-4-hydrogen").strip() or "gemini-4-hydrogen"
    DEFAULT_GEMINI_FALLBACK_MODELS: List[str] = [
        "gemini-4-hydrogen",
        "gemini-3.5-flash-lite",
        "gemini-3.1-flash-lite",
        "gemini-3.8-flash",
    ]
    GEMINI_MODELS: List[str] = list(
        dict.fromkeys(
            [GEMINI_MODEL]
            + [
                m.strip()
                for m in os.getenv("GEMINI_MODELS", "").split(",")
                if m.strip()
            ]
            + DEFAULT_GEMINI_FALLBACK_MODELS
        )
    )
    GEMINI_REQUEST_TIMEOUT_MS: int = max(
        10000, int(os.getenv("GEMINI_REQUEST_TIMEOUT_MS", "45000"))
    )
    GEMINI_MAX_RETRIES_PER_MODEL: int = max(
        1, int(os.getenv("GEMINI_MAX_RETRIES_PER_MODEL", "2"))
    )
    GEMINI_RETRY_BASE_DELAY_SECONDS: float = float(
        os.getenv("GEMINI_RETRY_BASE_DELAY_SECONDS", "1.2")
    )
    CLAUDE_MODEL: str = os.getenv("CLAUDE_MODEL", "claude-3-5-sonnet-20241022")

    # --- FİYAT GÜVENLİK DUVARI (GUARDRAILS) & ZERO-TOUCH ONAY POLİTİKASI ---
    # Zero-Touch Onay Politikası: True ise, doğrulamadan geçen TÜM fiyatlar doğrudan DB'ye yazılmaz;
    # proposed_buy_price ve needs_manual_review = True olarak işaretlenir ve onay masasına iletilir.
    REQUIRE_MANUAL_APPROVAL_FOR_ALL: bool = os.getenv("REQUIRE_MANUAL_APPROVAL_FOR_ALL", "true").lower() in ("true", "1", "yes")

    # Değişim bu yüzdenin üzerindeyse otomatik güncellenmez, onaya düşer (%15 Kuralı)
    PRICE_GUARDRAIL_PERCENT: float = float(os.getenv("PRICE_GUARDRAIL_PERCENT", "15.0"))

    # --- FIRSAT ÜRÜNÜ (OPPORTUNITY) EŞİKLERİ ---
    # Normal alış fiyatımızın veya piyasa ortalamasının altında yakalanan indirim marjı eşiği (%)
    OPPORTUNITY_DISCOUNT_THRESHOLD_PERCENT: float = float(
        os.getenv("OPPORTUNITY_DISCOUNT_THRESHOLD_PERCENT", "15.0")
    )

    # --- KATASTROFİK VERİ GÜVENLİK DUVARI (SANITY CHECKS) ---
    # Fiyat farkı bu yüzdenin üzerindeyse (> %500) veri kesinlikle reddedilir / bayraklanır
    MAX_PRICE_DEVIATION_PERCENT: float = float(os.getenv("MAX_PRICE_DEVIATION_PERCENT", "500.0"))
    # Fiyat düşüşü bu yüzdenin üzerindeyse (> %85) aksesuar/yanlış DOM elementi şüphesiyle reddedilir
    MIN_PRICE_DROP_PERCENT: float = float(os.getenv("MIN_PRICE_DROP_PERCENT", "85.0"))

    # --- DRY-RUN (TEST) VE İZLEME (OBSERVABILITY) AYARLARI ---
    # True iken veritabanına hiçbir yazma/güncelleme yapılmaz; sadece log ve iz üretilir
    AGENT_DRY_RUN: bool = os.getenv("AGENT_DRY_RUN", "false").lower() in ("true", "1", "yes")
    AGENT_SAVE_TRACES: bool = os.getenv("AGENT_SAVE_TRACES", "true").lower() in ("true", "1", "yes")
    AGENT_TRACES_DIR: str = os.getenv("AGENT_TRACES_DIR", "logs/agent_traces")
    AGENT_LOG_FILE: str = os.getenv("AGENT_LOG_FILE", "logs/pricing_agent.log")

    # --- KAZIMA (SCRAPER) AYARLARI ---
    SCRAPER_HEADLESS: bool = os.getenv("SCRAPER_HEADLESS", "true").lower() in ("true", "1", "yes")
    SCRAPER_TIMEOUT_SECONDS: int = int(os.getenv("SCRAPER_TIMEOUT_SECONDS", "30"))
    
    # Kibar kazıma (Polite scraping) gecikme aralığı (saniye cinsinden dinamik jitter)
    SCRAPER_MIN_DELAY_SECONDS: float = float(os.getenv("SCRAPER_MIN_DELAY_SECONDS", "1.5"))
    SCRAPER_MAX_DELAY_SECONDS: float = float(os.getenv("SCRAPER_MAX_DELAY_SECONDS", "3.5"))

    # User-Agent rotasyonu için modern tarayıcı kimlik havuzu
    SCRAPER_USER_AGENTS: List[str] = [
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:125.0) Gecko/20100101 Firefox/125.0",
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 14.4; rv:125.0) Gecko/20100101 Firefox/125.0",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36 Edg/124.0.0.0",
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_4_1) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4.1 Safari/605.1.15",
    ]
    SCRAPER_USER_AGENT: str = os.getenv(
        "SCRAPER_USER_AGENT",
        SCRAPER_USER_AGENTS[0]
    )

    # Telegram Yaşam Döngüsü Bildirimleri
    TELEGRAM_NOTIFY_PER_PRODUCT: bool = os.getenv("TELEGRAM_NOTIFY_PER_PRODUCT", "false").lower() in ("true", "1", "yes")
    # Taranacak varsayılan B2B / Otomotiv yedek parça arama kaynakları (Google Shopping Öncelikli)
    DEFAULT_SEARCH_TEMPLATES: List[dict] = [
        {
            "name": "GoogleShopping",
            "search_url": "https://www.google.com/search?q={query}&tbm=shop",
            "selector": "div.sh-dgr__content, div.sh-np__click-target, div.xcIrte, div.KZmu8e, [data-docid]"
        }
    ]

    # 3 katmanlı fiyat ajanı (Türk siteleri + Gemini Grounding + ddgs). Eski Google Shopping
    # (Playwright) yolu yalnız PRICE_AGENT_LEGACY_GOOGLE=true ise yedek olarak denenir.
    PRICE_AGENT_MULTI_TIER: bool = os.getenv("PRICE_AGENT_MULTI_TIER", "true").lower() in ("true", "1", "yes")
    PRICE_AGENT_LEGACY_GOOGLE: bool = os.getenv("PRICE_AGENT_LEGACY_GOOGLE", "false").lower() in ("true", "1", "yes")

    # --- ZAMANLAYICI (SCHEDULER - CRON) AYARLARI ---
    # Günde 2 kez çalışma saati (Örn: Sabah 09:00 ve Öğleden sonra 15:00)
    SCHEDULER_ENABLED: bool = os.getenv("SCHEDULER_ENABLED", "true").lower() in ("true", "1", "yes")
    SCHEDULER_CRON_HOURS: str = os.getenv("SCHEDULER_CRON_HOURS", "9,15")
    SCHEDULER_CRON_MINUTE: str = os.getenv("SCHEDULER_CRON_MINUTE", "0")
    
    # Her taramada incelenecek maksimum parça sayısı (Sunucu kaynaklarını korumak için)
    MAX_PARTS_PER_RUN: int = int(os.getenv("MAX_PARTS_PER_RUN", "30"))

settings = Settings()
