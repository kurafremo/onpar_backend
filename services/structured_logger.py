"""
On-Par Enterprise ERP - Structured Logger & Audit Trail Module
JSON-line formatında yapılandırılmış loglar ve konsol çıktısı üretir.
Denetim izi (Audit Trail) ve izlenebilirlik (Observability) için tasarlanmıştır.
"""

import json
import logging
import os
import sys
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from typing import Any, Dict, Optional

from config.settings import settings


class JsonFormatter(logging.Formatter):
    """Log kayıtlarını standart JSON formatında satır satır biçimlendirir."""
    def format(self, record: logging.LogRecord) -> str:
        log_entry = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        # Ekstra structured alanlar varsa ekle
        if hasattr(record, "structured_data") and isinstance(record.structured_data, dict):
            log_entry.update(record.structured_data)

        if record.exc_info:
            log_entry["exception"] = self.formatException(record.exc_info)

        return json.dumps(log_entry, ensure_ascii=False)


def setup_agent_logger() -> logging.Logger:
    """Ajan için konsol ve döngüsel dosya handler'ına sahip yapılandırılmış logger kurar."""
    logger = logging.getLogger("onpar_agent")
    logger.setLevel(logging.INFO)
    
    # Çoklu kurulumu engelle
    if logger.handlers:
        return logger

    # Log ve trace klasörlerinin varlığını garanti et
    log_file_path = settings.AGENT_LOG_FILE
    log_dir = os.path.dirname(log_file_path) or "logs"
    os.makedirs(log_dir, exist_ok=True)
    os.makedirs(settings.AGENT_TRACES_DIR, exist_ok=True)

    # 1. Konsol Handler (İnsan tarafından okunabilir renkli/temiz format)
    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setLevel(logging.INFO)
    console_format = logging.Formatter(
        "%(asctime)s [%(levelname)s] [AGENT] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S"
    )
    console_handler.setFormatter(console_format)
    logger.addHandler(console_handler)

    # 2. Dönen Dosya Handler (Makine tarafından okunabilir JSON Lines - 10MB max, 5 yedek)
    try:
        file_handler = RotatingFileHandler(
            log_file_path,
            maxBytes=10 * 1024 * 1024,
            backupCount=5,
            encoding="utf-8"
        )
        file_handler.setLevel(logging.INFO)
        file_handler.setFormatter(JsonFormatter())
        logger.addHandler(file_handler)
    except Exception as e:
        logger.warning(f"Dosya log handler oluşturulamadı ({log_file_path}): {e}")

    return logger


agent_logger = setup_agent_logger()


class AgentStructuredAudit:
    """
    Ajanın her adımında (HTTP isteği, DOM yanıtı, LLM çıkarma, Sanity Check, DB kararı)
    denetim izini yapılandırılmış olarak kaydeden yardımcı sınıf.
    """

    @staticmethod
    def log(event: str, level: str = "INFO", message: Optional[str] = None, **kwargs):
        data = {
            "event": event,
            **kwargs
        }
        msg = message or f"[{event}] " + ", ".join(f"{k}={v}" for k, v in kwargs.items())
        
        extra = {"structured_data": data}
        log_level = getattr(logging, level.upper(), logging.INFO)
        agent_logger.log(log_level, msg, extra=extra)

    @classmethod
    def request_started(cls, url: str, method: str, user_agent: str, source_site: str, oem_code: str):
        cls.log(
            event="SCRAPER_HTTP_REQUEST_STARTED",
            level="INFO",
            message=f"🌐 [{source_site}] HTTP GET isteği gönderiliyor -> {url} (OEM: {oem_code})",
            url=url,
            method=method,
            user_agent=user_agent,
            source_site=source_site,
            oem_code=oem_code
        )

    @classmethod
    def response_received(cls, url: str, status_code: int, duration_ms: float, 
                          content_length: int, source_site: str, oem_code: str, 
                          trace_html: Optional[str] = None, trace_screenshot: Optional[str] = None,
                          anti_bot_detected: bool = False):
        level = "WARNING" if status_code >= 400 or anti_bot_detected else "INFO"
        cls.log(
            event="SCRAPER_HTTP_RESPONSE_RECEIVED",
            level=level,
            message=f"📥 [{source_site}] HTTP Yanıt: {status_code} ({duration_ms:.0f}ms, {content_length} bytes, AntiBot={anti_bot_detected})",
            url=url,
            status_code=status_code,
            duration_ms=round(duration_ms, 2),
            content_length=content_length,
            source_site=source_site,
            oem_code=oem_code,
            trace_html=trace_html,
            trace_screenshot=trace_screenshot,
            anti_bot_detected=anti_bot_detected
        )

    @classmethod
    def price_parsed(cls, oem_code: str, price: float, currency: str, in_stock: bool, 
                     source_site: str, source_url: str, dry_run: bool):
        cls.log(
            event="PRICE_PARSED",
            level="INFO",
            message=f"🏷️ [Fiyat Ayrıştırıldı] OEM: {oem_code} -> Fiyat: {price} {currency} | Stok: {in_stock} (Kaynak: {source_site}){' [DRY-RUN]' if dry_run else ''}",
            oem_code=oem_code,
            price=price,
            currency=currency,
            in_stock=in_stock,
            source_site=source_site,
            source_url=source_url,
            dry_run=dry_run
        )

    @classmethod
    def validation_failed(cls, oem_code: str, catalog_price: float, scraped_price: float, 
                          reason: str, diff_percent: Optional[float] = None):
        cls.log(
            event="DATA_VALIDATION_SANITY_FAILED",
            level="WARNING",
            message=f"🛡️ [SANITY CHECK RED] OEM: {oem_code} | Katalog: {catalog_price} TL | Çekilen: {scraped_price} TL | Sebep: {reason}",
            oem_code=oem_code,
            catalog_price=catalog_price,
            scraped_price=scraped_price,
            diff_percent=diff_percent,
            reason=reason
        )

    @classmethod
    def action_decided(cls, oem_code: str, action: str, note: str, dry_run: bool, 
                       old_price: Optional[float] = None, new_price: Optional[float] = None):
        cls.log(
            event="DECISION_ACTION_TAKEN",
            level="INFO",
            message=f"⚖️ [Karar: {action}] OEM: {oem_code} -> {note}{' [DRY-RUN: DB Değişikliği Yapılmadı]' if dry_run else ''}",
            oem_code=oem_code,
            action=action,
            note=note,
            dry_run=dry_run,
            old_price=old_price,
            new_price=new_price
        )

    @classmethod
    def product_error(cls, oem_code: str, error_message: str, exc_info: bool = False):
        cls.log(
            event="PRODUCT_SCRAPE_FAILED",
            level="ERROR",
            message=f"❌ [Ürün İşleme Hatası] OEM: {oem_code} -> {error_message}",
            oem_code=oem_code,
            error=error_message
        )
