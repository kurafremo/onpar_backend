"""
On-Par Enterprise ERP - AI Pricing & Opportunity Agent Settings
"""

import os
from typing import List
from dotenv import load_dotenv

load_dotenv()

class Settings:
    # --- PROJE VE GÜVENLİK AYARLARI ---
    PROJECT_NAME: str = "On-Par Otomotiv ERP"
    VERSION: str = "4.0.0"

    # --- AI MODEL AYARLARI ---
    GEMINI_API_KEY: str = os.getenv("GEMINI_API_KEY", "")
    CLAUDE_API_KEY: str = os.getenv("CLAUDE_API_KEY", "")
    DEFAULT_LLM_PROVIDER: str = os.getenv("DEFAULT_LLM_PROVIDER", "gemini")  # 'gemini' veya 'claude'
    GEMINI_MODELS: List[str] = [
        "gemini-3.8-flash",
        "gemini-2.5-flash",
        "gemini-1.5-flash"
    ]
    CLAUDE_MODEL: str = os.getenv("CLAUDE_MODEL", "claude-3-5-sonnet-20241022")

    # --- FİYAT GÜVENLİK DUVARI (GUARDRAILS) ---
    # Değişim bu yüzdenin üzerindeyse otomatik güncellenmez, onaya düşer (%15 Kuralı)
    PRICE_GUARDRAIL_PERCENT: float = float(os.getenv("PRICE_GUARDRAIL_PERCENT", "15.0"))

    # --- FIRSAT ÜRÜNÜ (OPPORTUNITY) EŞİKLERİ ---
    # Normal alış fiyatımızın veya piyasa ortalamasının altında yakalanan indirim marjı eşiği (%)
    OPPORTUNITY_DISCOUNT_THRESHOLD_PERCENT: float = float(
        os.getenv("OPPORTUNITY_DISCOUNT_THRESHOLD_PERCENT", "15.0")
    )

    # --- KAZIMA (SCRAPER) AYARLARI ---
    SCRAPER_HEADLESS: bool = os.getenv("SCRAPER_HEADLESS", "true").lower() in ("true", "1", "yes")
    SCRAPER_TIMEOUT_SECONDS: int = int(os.getenv("SCRAPER_TIMEOUT_SECONDS", "30"))
    SCRAPER_USER_AGENT: str = os.getenv(
        "SCRAPER_USER_AGENT",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
    )
    # Taranacak varsayılan B2B / Otomotiv yedek parça arama kaynakları (URL şablonları)
    DEFAULT_SEARCH_TEMPLATES: List[dict] = [
        {
            "name": "OtoParcaPazari",
            "search_url": "https://www.google.com/search?q={oem_code}+oto+yedek+parca+fiyati",
            "selector": "div#search"
        },
        {
            "name": "B2BYedekParca",
            "search_url": "https://duckduckgo.com/html/?q={oem_code}+yedek+parca+fiyat",
            "selector": "body"
        }
    ]

    # --- ZAMANLAYICI (SCHEDULER - CRON) AYARLARI ---
    # Günde 2 kez çalışma saati (Örn: Sabah 09:00 ve Öğleden sonra 15:00)
    SCHEDULER_ENABLED: bool = os.getenv("SCHEDULER_ENABLED", "true").lower() in ("true", "1", "yes")
    SCHEDULER_CRON_HOURS: str = os.getenv("SCHEDULER_CRON_HOURS", "9,15")
    SCHEDULER_CRON_MINUTE: str = os.getenv("SCHEDULER_CRON_MINUTE", "0")
    
    # Her taramada incelenecek maksimum parça sayısı (Sunucu kaynaklarını korumak için)
    MAX_PARTS_PER_RUN: int = int(os.getenv("MAX_PARTS_PER_RUN", "30"))

settings = Settings()
