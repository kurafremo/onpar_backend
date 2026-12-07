"""
On-Par Enterprise ERP - Asynchronous AI Report & Smart Barcode Router
Cloudflare 524 Timeout sorununu ortadan kaldıran Asenkron Job Queue + Polling Mimarisi.
"""

import os
import re
import json
import uuid
import logging
from datetime import datetime, timezone
from typing import Dict, Any, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy.orm import Session
from google import genai

import models
from config.settings import settings
from database import SessionLocal, get_db
from api.deps import get_current_user, require_admin
from schemas.onpar import SmartBarcodeRequest
from services.llm_extractor import (
    GeminiServiceError,
    clean_llm_json_response,
    format_turkish_ai_error_message,
    generate_gemini_text_with_fallback,
)

logger = logging.getLogger("on_par_api.ai_router")

ai_router = APIRouter(tags=["Yapay Zeka (Asenkron Analiz & Akıllı Barkod)"])

# Bellek içi (In-Memory) Asenkron Görev Havuzu (Job Store)
# Yapı: { job_id: { "job_id": str, "status": "pending"|"processing"|"completed"|"failed", "result": Optional[str], "error": Optional[str], "created_at": str, "updated_at": str } }
AI_REPORT_JOBS: Dict[str, Dict[str, Any]] = {}
MAX_STORED_JOBS = 200


class AIReportRequest(BaseModel):
    prompt: Optional[str] = None


class AIJobCreatedResponse(BaseModel):
    job_id: str
    status: str
    message: str


class AIJobStatusResponse(BaseModel):
    job_id: str
    status: str  # 'pending', 'processing', 'completed', 'failed'
    result: Optional[str] = None
    error: Optional[str] = None
    created_at: Optional[str] = None
    updated_at: Optional[str] = None


def _get_utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _cleanup_old_jobs() -> None:
    """Bellek şişmesini önlemek için en eski görev kayıtlarını temizler."""
    if len(AI_REPORT_JOBS) > MAX_STORED_JOBS:
        sorted_keys = sorted(
            AI_REPORT_JOBS.keys(),
            key=lambda k: AI_REPORT_JOBS[k].get("created_at", ""),
        )
        for old_key in sorted_keys[: len(AI_REPORT_JOBS) - MAX_STORED_JOBS]:
            AI_REPORT_JOBS.pop(old_key, None)


def _build_default_prompt_from_db(db: Session) -> str:
    """İstemci boş prompt gönderirse veritabanından güncel mağaza özetini derler."""
    parts = (
        db.query(models.SparePart)
        .filter(models.SparePart.is_deleted == False)
        .limit(60)
        .all()
    )
    sales = (
        db.query(models.SaleRecord)
        .filter(models.SaleRecord.is_deleted == False)
        .order_by(models.SaleRecord.sale_date.desc())
        .limit(50)
        .all()
    )
    suppliers = (
        db.query(models.Supplier)
        .filter(models.Supplier.is_deleted == False)
        .limit(30)
        .all()
    )

    parts_info = "\n".join(
        f"- {p.name} (Stok: {p.stock_quantity}, Alış: {p.buy_price}₺, Satış: {p.sell_price}₺)"
        for p in parts
    )
    sales_info = "\n".join(
        f"- {s.quantity} adet {s.part_name} satıldı (Toplam: {s.total_price}₺)."
        for s in sales
    )
    suppliers_info = "\n".join(f"- {sup.name}" for sup in suppliers)

    return f"""
Sen On-Par Otomotiv B2B ERP sisteminin Baş Finans ve İşletme Analistisin.
Aşağıda dükkanımızın anlık verileri bulunmaktadır:

MEVCUT PARÇALAR (İlk 60):
{parts_info if parts_info else "Veritabanında hiç yedek parça bulunmamaktadır."}

SON SATIŞLAR (İlk 50):
{sales_info if sales_info else "Henüz hiç satış yapılmamıştır."}

TEDARİKÇİLER:
{suppliers_info if suppliers_info else "Kayıtlı tedarikçi bulunmamaktadır."}

Lütfen şu başlıklar altında kurumsal, net ve aksiyon odaklı bir işletme raporu hazırla:
1. Genel Durum ve Stok Sağlığı
2. Kritik/Tükenmek Üzere Olan Ürünler & Sipariş Tavsiyesi
3. Satış Trendleri ve En Çok Kazandıran Parçalar
4. Tedarikçi İlişkileri & Fiyat/Maliyet İpuçları
5. Gelecek Hafta İçin 3 Kritik Eylem Önerisi
"""


def _process_ai_report_job(job_id: str, prompt_text: Optional[str]) -> None:
    """
    Arka planda çalışan (Non-blocking) Gemini AI Rapor Üretim İşçisi (Worker).
    Durumu sırasıyla 'pending' -> 'processing' -> 'completed' / 'failed' olarak günceller.
    """
    job = AI_REPORT_JOBS.get(job_id)
    if not job:
        return

    job["status"] = "processing"
    job["updated_at"] = _get_utc_iso()

    api_key = (os.getenv("GEMINI_API_KEY") or settings.GEMINI_API_KEY or "").strip()
    if not api_key:
        logger.error(f"[AI JOB {job_id}] Sunucuda GEMINI_API_KEY tanımlı değil.")
        job["status"] = "failed"
        job["error"] = (
            "Yapay zeka servis anahtarı (GEMINI_API_KEY) sunucuda tanımlı değil. "
            "Lütfen sistem yöneticisine bildirin."
        )
        job["updated_at"] = _get_utc_iso()
        return

    try:
        effective_prompt = (prompt_text or "").strip()
        if not effective_prompt:
            with SessionLocal() as db:
                effective_prompt = _build_default_prompt_from_db(db)

        if len(effective_prompt) > 30000:
            effective_prompt = effective_prompt[:30000] + "\n...[Veri Özeti Kısaltıldı]..."

        report_text, used_model = generate_gemini_text_with_fallback(
            api_key=api_key,
            prompt=effective_prompt,
            primary_model=settings.GEMINI_MODEL,
            context_tag=f"AI JOB {job_id}",
        )
        job["status"] = "completed"
        job["result"] = report_text
        job["model_used"] = used_model
        job["error"] = None
        job["updated_at"] = _get_utc_iso()
        logger.info(f"[AI JOB {job_id}] Rapor başarıyla tamamlandı (Kullanılan Model: {used_model}).")
        return

    except GeminiServiceError as gem_err:
        logger.error(
            f"[AI JOB {job_id}] Tüm Gemini modelleri başarısız oldu (Son HTTP={gem_err.status_code}): "
            f"{gem_err.upstream_error}"
        )
        job["status"] = "failed"
        job["error"] = gem_err.user_message
        job["updated_at"] = _get_utc_iso()

    except Exception as exc:
        logger.exception(f"[AI JOB {job_id}] Kritik arka plan hatası: {exc}")
        job["status"] = "failed"
        job["error"] = format_turkish_ai_error_message(exc)
        job["updated_at"] = _get_utc_iso()


@ai_router.post(
    "/api/ai/generate-report",
    response_model=AIJobCreatedResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
@ai_router.post(
    "/api/ai/generate-report/",
    response_model=AIJobCreatedResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
@ai_router.post(
    "/ai/generate-report",
    response_model=AIJobCreatedResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
@ai_router.post(
    "/generate_report",
    response_model=AIJobCreatedResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def start_ai_report_job(
    payload: AIReportRequest,
    background_tasks: BackgroundTasks,
    current_user: models.User = Depends(require_admin),
):
    """
    Cloudflare 524 Timeout Hatasını Önleyen Asenkron Başlatıcı Uç Nokta:
    İstemci (Frontend) istek attığında işlemi hemen arka planda başlatır ve
    milisaniyeler içinde `job_id` ile `status: "pending"` döner.
    """
    _cleanup_old_jobs()

    job_id = str(uuid.uuid4())
    now_iso = _get_utc_iso()

    AI_REPORT_JOBS[job_id] = {
        "job_id": job_id,
        "status": "pending",
        "result": None,
        "error": None,
        "created_at": now_iso,
        "updated_at": now_iso,
        "user_id": current_user.id,
    }

    background_tasks.add_task(_process_ai_report_job, job_id, payload.prompt)

    return AIJobCreatedResponse(
        job_id=job_id,
        status="pending",
        message="Yapay zeka analiz görevi başlatıldı.",
    )


@ai_router.get(
    "/api/ai/generate-report/status/{job_id}",
    response_model=AIJobStatusResponse,
)
@ai_router.get(
    "/ai/generate-report/status/{job_id}",
    response_model=AIJobStatusResponse,
)
@ai_router.get(
    "/api/ai/jobs/{job_id}",
    response_model=AIJobStatusResponse,
)
@ai_router.get(
    "/ai/jobs/{job_id}",
    response_model=AIJobStatusResponse,
)
async def get_ai_report_job_status(
    job_id: str,
    current_user: models.User = Depends(require_admin),
):
    """
    Frontend'in her 3 saniyede bir (Polling) sorguladığı görev durum uç noktası.
    Durumlar: 'pending', 'processing', 'completed', 'failed'.
    """
    job = AI_REPORT_JOBS.get(job_id)
    if not job:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Belirtilen job_id ile eşleşen bir analiz görevi bulunamadı.",
        )

    is_admin = (current_user.role or "").lower() in ("admin", "patron")
    if job.get("user_id") != current_user.id and not is_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Bu analiz görevine erişim yetkiniz bulunmuyor.",
        )

    return AIJobStatusResponse(
        job_id=job["job_id"],
        status=job["status"],
        result=job.get("result"),
        error=job.get("error"),
        created_at=job.get("created_at"),
        updated_at=job.get("updated_at"),
    )


@ai_router.post("/api/ai/smart-barcode")
@ai_router.post("/api/ai/smart-barcode/")
@ai_router.post("/ai/smart-barcode")
@ai_router.post("/ai/smart-barcode/")
def ai_smart_barcode(
    payload: SmartBarcodeRequest,
    current_user: models.User = Depends(get_current_user),
):
    """
    Barkod ve opsiyonel ipucunu Google Gemini AI ile analiz eder.
    Parçanın adı, markası, uyumlu araçları ve OEM kodunu JSON formatında döndürür.
    """
    effective_key = (
        os.getenv("GEMINI_API_KEY") or settings.GEMINI_API_KEY or ""
    ).strip()
    if not effective_key:
        logger.error("[SMART_BARCODE] Sunucuda GEMINI_API_KEY tanımlı değil.")
        raise HTTPException(
            status_code=400,
            detail="Yapay zeka servis anahtarı (GEMINI_API_KEY) sunucuda tanımlı değil. Lütfen sistem yöneticisine bildirin.",
        )

    prompt = f"""
    Sen otomotiv yedek parça ve oto sanayi uzmanısın.
    Aşağıdaki barkod / parça bilgisini analiz et:
    Barkod / Kod: "{payload.barcode}"
    Ek İpucu: "{payload.prompt_hint or 'Yok'}"

    Lütfen bu parçayı tespit et ve SADECE aşağıdaki JSON şemasına uygun geçerli bir JSON çıktısı ver:
    {{
        "name": "Parçanın tam ticari adı (Örn: Debriyaj Seti)",
        "brand": "Üretici veya Araç Markası (Örn: Valeo veya Renault)",
        "model": "Uyumlu Araç Modelleri (Örn: Clio 4 / Megane 3 1.5 dCi)",
        "oem_code": "Varsa OEM / Referans numarası",
        "category": "Parça Kategorisi (Örn: Motor, Fren, Filtre, Debriyaj)",
        "estimated_sell_price": 0.0,
        "description": "Kısa teknik bilgi"
    }}
    JSON dışında hiçbir açıklama veya markdown backtick (```json) ekleme.
    """

    try:
        raw_text, used_model = generate_gemini_text_with_fallback(
            api_key=effective_key,
            prompt=prompt,
            primary_model=settings.GEMINI_MODEL,
            context_tag="SMART_BARCODE",
        )
        cleaned = clean_llm_json_response(raw_text)
        parsed_data = json.loads(cleaned)
        if isinstance(parsed_data, dict):
            if not parsed_data.get("compatible_vehicles") and parsed_data.get("model"):
                parsed_data["compatible_vehicles"] = parsed_data["model"]
            elif not parsed_data.get("model") and parsed_data.get("compatible_vehicles"):
                parsed_data["model"] = parsed_data["compatible_vehicles"]
            if not parsed_data.get("oem_code") and payload.barcode:
                parsed_data["oem_code"] = payload.barcode.strip()
        return {"status": "success", "model_used": used_model, "data": parsed_data}
    except GeminiServiceError as gem_err:
        logger.error(
            f"[SMART_BARCODE] Gemini servisi başarısız: {gem_err.upstream_error}"
        )
        raise HTTPException(status_code=502, detail=gem_err.user_message)
    except Exception as exc:
        logger.exception(f"[SMART_BARCODE] Beklenmeyen analiz hatası: {exc}")
        raise HTTPException(
            status_code=502, detail=format_turkish_ai_error_message(exc)
        )
