"""
On-Par Enterprise ERP - API Dependencies, Authentication, RBAC & Shared Accounting Helpers
"""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import ipaddress
import json
import logging
import re
from typing import Any, Optional

from fastapi import Depends, HTTPException, Request, Response, status
from fastapi.security import OAuth2PasswordBearer
from jose import JWTError, jwt
from passlib.context import CryptContext
from sqlalchemy.orm import Session

from config.settings import settings
from database import SessionLocal, get_db
import models

logger = logging.getLogger("on_par_api.deps")

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")


def verify_password(plain_password: str, hashed_password: str) -> bool:
    return pwd_context.verify(plain_password, hashed_password)


def get_password_hash(password: str) -> str:
    return pwd_context.hash(password)


def _is_public_ip(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_global
    except ValueError:
        return False


def get_client_ip(request: Optional[Request]) -> str:
    """Gerçek istemci IP'si. Vekil başlıklarına yalnız istek tünel/vekilden (özel ağ) geldiyse güvenilir;
    doğrudan internetten bağlanan istemci bu başlıkları uydurup hız sınırını aşamaz."""
    if request is None:
        return "unknown"
    peer = request.client.host if request.client else "unknown"
    if _is_public_ip(peer):
        return peer
    cf_ip = request.headers.get("cf-connecting-ip")
    if cf_ip:
        return cf_ip.strip()
    xff = request.headers.get("x-forwarded-for")
    if xff:
        return xff.split(",")[0].strip()
    return peer


def log_audit_trail(
    db: Session,
    action: str,
    entity_name: str,
    user_id: Optional[int] = None,
    entity_id: Optional[int] = None,
    details: Optional[Any] = None,
    ip_address: Optional[str] = None,
) -> None:
    try:
        details_str = (
            json.dumps(details, ensure_ascii=False)
            if isinstance(details, (dict, list))
            else str(details)
        )
        log_entry = models.AuditLog(
            user_id=user_id,
            action=action,
            entity_name=entity_name,
            entity_id=entity_id,
            details=details_str,
            ip_address=ip_address,
        )
        db.add(log_entry)
        db.commit()
    except Exception as exc:
        logger.error(f"Audit log kaydetme hatasi: {exc}")
        db.rollback()


def dispatch_push_alert(title: str, body: str, data: Optional[dict] = None) -> None:
    """Kayıtlı cihaz tokenlarını taze DB oturumundan okuyup bildirim iletir (Kapalı Session hatasını önler)."""
    from services.notification_service import send_b2b_push_notification

    try:
        with SessionLocal() as db:
            tokens = db.query(models.DeviceToken).all()
            logger.info(
                f"==> [PUSH NOTIFICATION] {len(tokens)} cihaz kaydi icin iletiliyor: '{title}' - '{body}'"
            )
        send_b2b_push_notification(title=title, body=body, data=data or {})
    except Exception as exc:
        logger.error(f"Push bildirim arka plan hatasi: {exc}")

SECRET_KEY = settings.SECRET_KEY
ALGORITHM = settings.ALGORITHM
ACCESS_TOKEN_EXPIRE_MINUTES = settings.ACCESS_TOKEN_EXPIRE_MINUTES
REFRESH_TOKEN_EXPIRE_DAYS = settings.REFRESH_TOKEN_EXPIRE_DAYS

if SECRET_KEY == "ONPAR_ENTERPRISE_SECRET_KEY_SUPER_SECURE_2026_CHANGE_ME":
    logger.warning(
        "GÜVENLİK UYARISI: Varsayılan SECRET_KEY kullanılıyor! Üretim ortamında .env içine güçlü bir SECRET_KEY tanımlayın."
    )

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="login")

# Türkiye İş Günü Zaman Dilimi (UTC+3 - TRT; Windows'ta tzdata olmasa bile güvenle çalışır)
TR_TIMEZONE = timezone(timedelta(hours=3))


def get_utc_now() -> datetime:
    return datetime.now(timezone.utc)


def get_tr_now() -> datetime:
    return datetime.now(TR_TIMEZONE)


def create_access_token(data: dict, expires_delta: Optional[timedelta] = None) -> str:
    to_encode = data.copy()
    expire = get_utc_now() + (
        expires_delta or timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    )
    to_encode.update({"exp": expire, "type": "access"})
    return jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)


def create_refresh_token(data: dict, expires_delta: Optional[timedelta] = None) -> str:
    to_encode = data.copy()
    expire = get_utc_now() + (
        expires_delta or timedelta(days=REFRESH_TOKEN_EXPIRE_DAYS)
    )
    to_encode.update({"exp": expire, "type": "refresh"})
    return jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)


def decode_refresh_token(token: str) -> dict:
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Yenileme anahtarı (refresh token) geçersiz veya süresi dolmuş.",
        headers={"WWW-Authenticate": "Bearer"},
    )
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        if payload.get("type") != "refresh" or not payload.get("sub"):
            raise credentials_exception
        return payload
    except JWTError:
        raise credentials_exception


def sanitize_like_term(query: Optional[str]) -> Optional[str]:
    """SQL LIKE/ILIKE wildcard enjeksiyonlarını (%, _, \\) temizler."""
    if not query:
        return None
    cleaned = re.sub(r"[%_\\]", "", query).strip()
    return cleaned if cleaned else None


def sanitize_search_query(query: Optional[str]) -> Optional[str]:
    """SQL LIKE Injection ve wildcard suistimalini önler."""
    return sanitize_like_term(query)


_TR_UPPER_MAP = str.maketrans({"i": "İ", "ı": "I"})


def normalize_vehicle_plate(plate: Optional[str]) -> Optional[str]:
    """
    Araç plakasını Toros `format_plate` ile aynı biçime getirir: boşluk/tire yok, büyük harf.
    '34 abc 123' -> '34ABC123'. Boş/geçersiz girdi için None döner.
    Türkçe 'i' -> 'İ' dönüşümü yapılır, ardından plakada kullanılmayan noktalı İ -> I'ya indirgenir.
    """
    if plate is None:
        return None
    upper = str(plate).translate(_TR_UPPER_MAP).upper().replace("İ", "I")
    cleaned = re.sub(r"[^A-Z0-9ÇĞÖŞÜ]", "", upper)
    return cleaned[:20] if cleaned else None


def display_vehicle_plate(plate: Optional[str]) -> str:
    """'34ABC123' -> '34 ABC 123' (il kodu + harf grubu + rakam grubu); kalıba uymazsa olduğu gibi."""
    norm = normalize_vehicle_plate(plate) or ""
    m = re.fullmatch(r"(\d{2})([A-ZÇĞÖŞÜ]{1,3})(\d{2,5})", norm)
    return f"{m.group(1)} {m.group(2)} {m.group(3)}" if m else norm


def get_or_create_kasa(
    db: Session,
    kasa_name: str = "TOROS_KASA",
    for_update: bool = False,
    create_if_missing: bool = True,
) -> Optional[models.Toros_Kasa]:
    """
    Çift Kasa (TOROS_KASA & ONPAR_KASA) yöneticisi.
    Aynı kasa tablosu üzerinden her iki şirketin nakit/POS bakiyesini atomik olarak yönetir.
    """
    q = db.query(models.Toros_Kasa).filter(models.Toros_Kasa.name == kasa_name)
    if for_update:
        q = q.with_for_update()
    kasa = q.first()
    if not kasa and create_if_missing:
        now = get_utc_now()
        desc = (
            "Toros Oto Servis & Tamirhane Ana Kasası"
            if kasa_name == "TOROS_KASA"
            else "On-Par Yedek Parça Ana Kasası"
        )
        kasa = models.Toros_Kasa(
            name=kasa_name,
            balance=Decimal("0.00"),
            currency="TRY",
            description=desc,
            created_at=now,
            updated_at=now,
        )
        db.add(kasa)
        db.flush()
    return kasa


def record_cash_transaction(
    db: Session,
    kasa: models.Toros_Kasa,
    direction: str,
    amount: Decimal,
    transaction_type: str,
    payment_method: str = "Nakit",
    reference_type: Optional[str] = None,
    reference_id: Optional[int] = None,
    description: Optional[str] = None,
    user_id: Optional[int] = None,
    created_at: Optional[datetime] = None,
) -> models.CashTransaction:
    """İlgili şirket kasasına (TOROS_KASA / ONPAR_KASA) açıklayıcı kasa hareket kaydı yazar."""
    amt_dec = models.to_decimal(amount)
    bal_after = models.to_decimal(kasa.balance)
    tx = models.CashTransaction(
        register_name=kasa.name,
        direction=direction.upper(),
        amount=amt_dec,
        balance_after=bal_after,
        transaction_type=transaction_type,
        payment_method=(payment_method or "Nakit").strip(),
        reference_type=reference_type,
        reference_id=reference_id,
        description=description,
        user_id=user_id,
        created_at=created_at or get_utc_now(),
    )
    db.add(tx)
    return tx


def is_toros_virman_sale(sale: models.SaleRecord) -> bool:
    """Satış kaydının Toros iç parça kullanım virmanı (TOROS_VIRMAN) olup olmadığını döner."""
    st = (getattr(sale, "sale_type", None) or "").strip().upper()
    pm = (getattr(sale, "payment_method", None) or "").strip().upper()
    return st == "TOROS_VIRMAN" or pm == "TOROS_VIRMAN"


def sync_toros_virman_sales_for_work_order(
    db: Session,
    wo: models.WorkOrder,
    user_id: Optional[int],
    now: Optional[datetime] = None,
    intercompany_tx_id: Optional[int] = None,
) -> list[models.SaleRecord]:
    """
    Toros iş emrinde kullanılan OnPar yedek parçaları için OnPar Satış Defteri'nde
    (sale_records) atomik ve idempotent olarak TOROS_VIRMAN iç satış kayıtları oluşturur.

    KRİTİK KORUMA 1 (STOK): Parçalar iş emrine eklenirken (stock_deducted=True) OnPar
    stoğundan zaten düşüldüğü için burada SparePart.stock_quantity KESİNLİKLE düşülmez!
    KRİTİK KORUMA 2 (KASA): Kasa bakiyesi mahsuplaşma veya doğrudan OnPar tahsilatında
    zaten güncellendiği için burada ONPAR_KASA.balance tekrar artırılmaz.
    """
    ts = now or get_utc_now()
    deducted_items = [
        it
        for it in (wo.items or [])
        if it.item_type == "PART" and it.stock_deducted and models.to_decimal(it.total_price) > Decimal("0.00")
    ]
    if not deducted_items:
        return []

    parts_gross = sum((models.to_decimal(it.total_price) for it in deducted_items), Decimal("0.00"))
    if parts_gross <= Decimal("0.00"):
        return []

    grand = models.to_decimal(wo.grand_total or wo.total_cost)
    effective_parts_total = min(parts_gross, grand) if grand > Decimal("0.00") else parts_gross
    if effective_parts_total <= Decimal("0.00"):
        return []

    plate_str = (
        wo.vehicle_plate
        or (wo.vehicle.plate if getattr(wo, "vehicle", None) else None)
        or "-"
    )
    linked_customer_id = wo.customer_id
    if getattr(wo, "toros_customer", None) is not None:
        buyer_name = wo.toros_customer.full_name
        if linked_customer_id is None and wo.toros_customer.linked_onpar_customer_id:
            linked_customer_id = wo.toros_customer.linked_onpar_customer_id
    elif getattr(wo, "customer", None) is not None:
        buyer_name = wo.customer.name
    else:
        buyer_name = (wo.guest_customer_name or "").strip() or "Toros Servis Müşterisi"

    existing_item_ids = {
        row[0]
        for row in db.query(models.SaleRecord.work_order_item_id)
        .filter(
            models.SaleRecord.work_order_id == wo.id,
            models.SaleRecord.is_deleted == False,
            models.SaleRecord.work_order_item_id.isnot(None),
        )
        .all()
    }

    existing_sales_sum = sum(
        (
            models.to_decimal(s.total_price)
            for s in db.query(models.SaleRecord)
            .filter(
                models.SaleRecord.work_order_id == wo.id,
                models.SaleRecord.sale_type == "TOROS_VIRMAN",
                models.SaleRecord.is_deleted == False,
            )
            .all()
        ),
        Decimal("0.00"),
    )
    remaining_cap = max(Decimal("0.00"), models.to_decimal(effective_parts_total - existing_sales_sum))
    if remaining_cap <= Decimal("0.00"):
        return []

    pending_items = [it for it in deducted_items if it.id not in existing_item_ids]
    if not pending_items:
        return []

    pending_gross = sum((models.to_decimal(it.total_price) for it in pending_items), Decimal("0.00"))
    if pending_gross <= Decimal("0.00"):
        return []

    needs_scaling = remaining_cap < pending_gross
    allocated_so_far = Decimal("0.00")
    created_records: list[models.SaleRecord] = []

    for idx, item in enumerate(pending_items):
        qty_dec = models.to_decimal(item.quantity, "1.00")
        qty_int = max(1, int(qty_dec))
        raw_total = models.to_decimal(item.total_price)

        if not needs_scaling:
            line_total = raw_total
            line_unit = models.to_decimal(item.unit_price)
        else:
            if idx == len(pending_items) - 1:
                line_total = max(Decimal("0.00"), models.to_decimal(remaining_cap - allocated_so_far))
            else:
                ratio = raw_total / pending_gross
                line_total = models.to_decimal(remaining_cap * ratio)
                allocated_so_far = models.to_decimal(allocated_so_far + line_total)
            line_unit = models.to_decimal(line_total / Decimal(str(qty_int)))

        if line_total <= Decimal("0.00"):
            continue

        ref_part_id = item.spare_part_id or item.product_id
        part_obj = item.spare_part
        unit_buy = (
            models.to_decimal(item.unit_cost)
            if item.unit_cost is not None
            else (models.to_decimal(part_obj.buy_price) if part_obj is not None else Decimal("0.00"))
        )
        part_title = (
            (item.description or "").strip()
            or (part_obj.name if part_obj is not None else "Toros Yedek Parça")
        )
        note_text = (
            f"[TOROS_VIRMAN] İş Emri #{wo.order_number} | Plaka: {plate_str} | "
            f"Servis Müşterisi: {buyer_name}"
        )

        rec = models.SaleRecord(
            spare_part_id=ref_part_id,
            part_name=part_title[:200],
            quantity=qty_int,
            unit_price=line_unit,
            unit_buy_price=unit_buy,
            total_price=line_total,
            sale_date=ts,
            user_id=user_id,
            payment_method="TOROS_VIRMAN",
            sale_type="TOROS_VIRMAN",
            work_order_id=wo.id,
            work_order_item_id=item.id,
            intercompany_tx_id=intercompany_tx_id,
            vehicle_plate=plate_str[:20],
            buyer_name=buyer_name[:150],
            note=note_text,
            customer_id=linked_customer_id,
        )
        db.add(rec)
        created_records.append(rec)

    if created_records:
        db.flush()
        total_recorded = sum((models.to_decimal(r.total_price) for r in created_records), Decimal("0.00"))
        db.add(
            models.AuditLog(
                user_id=user_id,
                action="TOROS_VIRMAN_SALE_RECORDED",
                entity_name="sales",
                entity_id=created_records[0].id,
                details=(
                    f"Toros Virman Satışı OnPar Satış Defterine işlendi: İş Emri #{wo.order_number} "
                    f"({plate_str}), {len(created_records)} kalem, Toplam: {total_recorded} TL (Stok düşümü yapılmadı)"
                ),
                created_at=ts,
            )
        )

    return created_records


def get_current_user(
    token: str = Depends(oauth2_scheme),
    db: Session = Depends(get_db),
) -> models.User:
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Oturum süreniz doldu veya kimlik bilgisi geçersiz. Lütfen tekrar giriş yapın.",
        headers={"WWW-Authenticate": "Bearer"},
    )
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        token_type = payload.get("type")
        if token_type is not None and token_type != "access":
            raise credentials_exception
        username: Optional[str] = payload.get("sub")
        if username is None:
            raise credentials_exception
    except JWTError:
        raise credentials_exception

    user = db.query(models.User).filter(models.User.username == username).first()
    if user is None or not user.is_active:
        raise credentials_exception
    return user


# Merkezi yönetici/patron rol kuralı: tüm yetki kontrolleri bu kümeye bağlıdır.
MANAGER_ROLES = frozenset({"admin", "patron", "owner", "yonetici", "yönetici", "manager"})


def is_manager_or_owner(user: Optional[Any]) -> bool:
    """Kullanıcının Patron/Yönetici (tam yetki) rolünde olup olmadığını döner."""
    if user is None:
        return False
    role = (getattr(user, "role", None) or "").strip().lower()
    return role in MANAGER_ROLES or role.replace("ö", "o") in MANAGER_ROLES


def get_app_setting(db: Session, key: str, default: Optional[str] = None) -> Optional[str]:
    """Anahtar/değer ERP ayarını okur (tablo yoksa veya kayıt yoksa varsayılan döner)."""
    try:
        row = db.query(models.AppSetting).filter(models.AppSetting.key == key).first()
        return row.value if row is not None and row.value is not None else default
    except Exception:
        return default


def set_app_setting(db: Session, key: str, value: Optional[str], user_id: Optional[int] = None) -> None:
    row = db.query(models.AppSetting).filter(models.AppSetting.key == key).first()
    if row is None:
        row = models.AppSetting(key=key, value=value, updated_by=user_id)
        db.add(row)
    else:
        row.value = value
        row.updated_by = user_id
        row.updated_at = get_utc_now()


def get_staff_max_discount_percent(db: Session) -> Optional[Decimal]:
    """Personel azami indirim limiti (%). Tanımsız/boş ise None (sınırsız)."""
    raw = get_app_setting(db, "staff_max_discount_percent")
    if raw is None or str(raw).strip() == "":
        return None
    try:
        val = Decimal(str(raw).replace(",", "."))
        return val if val >= Decimal("0") else None
    except Exception:
        return None


def enforce_discount_policy(
    db: Session,
    user: Any,
    gross: Decimal,
    net: Decimal,
    cost: Decimal,
    allow_below_cost: bool = False,
) -> None:
    """İndirim/fiyat düzeltmesi sonrası personel limiti ve zararına satış korumasını uygular.

    - Patron/Yönetici: limitsiz; zararına satış yalnız allow_below_cost=True ile.
    - Personel: indirim oranı limiti aşamaz; zararına satış yapamaz.
    """
    gross = models.to_decimal(gross)
    net = models.to_decimal(net)
    cost = models.to_decimal(cost)
    manager = is_manager_or_owner(user)
    if not manager and gross > Decimal("0.00") and net < gross:
        limit = get_staff_max_discount_percent(db)
        if limit is not None:
            pct = (gross - net) * Decimal("100") / gross
            if pct > limit + Decimal("0.001"):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail=(
                        f"Personel indirim limiti aşıldı: %{pct.quantize(Decimal('0.01'))} "
                        f"(izin verilen en fazla %{limit}). Patron onayı gerekir."
                    ),
                )
    if cost > Decimal("0.00") and net < cost:
        if not manager:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=(
                    f"Zararına satış: net tutar ({net} TL) alış maliyetinin ({cost} TL) altında. "
                    "Yalnızca Patron onaylayabilir."
                ),
            )
        if not allow_below_cost:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"Zararına Satış Uyarısı: net tutar ({net} TL) alış maliyetinin ({cost} TL) altında. "
                    "Onaylıyorsanız işlemi 'zararına satışı onayla' ile tekrar gönderin."
                ),
            )


def enforce_collection_discount(db: Session, user: Any, amount: Decimal, discount: Decimal) -> None:
    """Cari tahsilat iskontosu/yuvarlaması da personel indirim limitine tabidir."""
    if discount > Decimal("0.00"):
        enforce_discount_policy(
            db, user, gross=amount + discount, net=amount, cost=Decimal("0.00")
        )


def inline_pdf_response(filename: str, pdf: bytes) -> Response:
    """PDF'i diske yazmadan, önbelleğe alınmayacak şekilde döner."""
    return Response(
        content=pdf,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'inline; filename="{filename}"',
            "Access-Control-Expose-Headers": "Content-Disposition",
            "Cache-Control": "no-cache, no-store, must-revalidate",
        },
    )


def require_admin(current_user: models.User = Depends(get_current_user)) -> models.User:
    if not is_manager_or_owner(current_user):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Bu işlem için Patron/Yönetici yetkisi gerekir.",
        )
    return current_user
