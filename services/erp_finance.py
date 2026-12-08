"""
On-Par / Toros ERP - Esnek İndirim, Bakiye Düzeltme ve Kısmi/Karma Tahsilat Hesap Çekirdeği.

Tüm fonksiyonlar saf (DB'siz) ve Decimal(10,2) hassasiyetlidir; float kullanılmaz.
Hem OnPar POS sepeti hem Toros iş emri bu çekirdeği kullanır, böylece iki dükkân
aynı indirim kuralını uygular.
"""

from decimal import Decimal, ROUND_HALF_UP
from typing import Iterable, List, Optional, Sequence, Tuple

ZERO = Decimal("0.00")
CENT = Decimal("0.01")

DISCOUNT_MODE_PERCENT = "PERCENT"        # Mod A: Yüzde indirim
DISCOUNT_MODE_AMOUNT = "AMOUNT"          # Mod B: Tutar indirimi (₺)
DISCOUNT_MODE_FINAL_TOTAL = "FINAL_TOTAL"  # Mod C: Anlaşılan son tutar / bakiye

_MODE_ALIASES = {
    "PERCENT": DISCOUNT_MODE_PERCENT,
    "PCT": DISCOUNT_MODE_PERCENT,
    "%": DISCOUNT_MODE_PERCENT,
    "YUZDE": DISCOUNT_MODE_PERCENT,
    "AMOUNT": DISCOUNT_MODE_AMOUNT,
    "TUTAR": DISCOUNT_MODE_AMOUNT,
    "TL": DISCOUNT_MODE_AMOUNT,
    "FINAL_TOTAL": DISCOUNT_MODE_FINAL_TOTAL,
    "FINAL": DISCOUNT_MODE_FINAL_TOTAL,
    "SON_TUTAR": DISCOUNT_MODE_FINAL_TOTAL,
    "NET": DISCOUNT_MODE_FINAL_TOTAL,
}


def d2(val) -> Decimal:
    """Herhangi bir değeri 2 ondalıklı Decimal'e çevirir (None -> 0.00)."""
    if val is None:
        return ZERO
    if isinstance(val, Decimal):
        return val.quantize(CENT, rounding=ROUND_HALF_UP)
    try:
        return Decimal(str(val).replace(",", ".")).quantize(CENT, rounding=ROUND_HALF_UP)
    except Exception:
        return ZERO


def normalize_discount_mode(mode: Optional[str]) -> str:
    key = (mode or DISCOUNT_MODE_AMOUNT).strip().upper()
    if key not in _MODE_ALIASES:
        raise ValueError("Geçersiz indirim modu. PERCENT, AMOUNT veya FINAL_TOTAL olmalıdır.")
    return _MODE_ALIASES[key]


def compute_discount(subtotal, mode: Optional[str], value) -> Decimal:
    """Ara toplama göre iskonto tutarını hesaplar.

    - PERCENT: subtotal * value / 100 (0-100 arası).
    - AMOUNT: value (subtotal'ı aşamaz).
    - FINAL_TOTAL: subtotal - value. Son tutar ara toplamdan büyükse sonuç NEGATİF
      olur (= ek ücret / yukarı yuvarlama) ve tutarlı biçimde işlenir.
    """
    sub = d2(subtotal)
    m = normalize_discount_mode(mode)
    val = d2(value)
    if m == DISCOUNT_MODE_PERCENT:
        if val < ZERO or val > Decimal("100"):
            raise ValueError("Yüzde indirim 0 ile 100 arasında olmalıdır.")
        return d2(sub * val / Decimal("100"))
    if m == DISCOUNT_MODE_AMOUNT:
        if val < ZERO:
            raise ValueError("İndirim tutarı negatif olamaz.")
        if val > sub:
            raise ValueError(f"İndirim tutarı ({val} TL) ara toplamı ({sub} TL) aşamaz.")
        return val
    # FINAL_TOTAL
    if val < ZERO:
        raise ValueError("Anlaşılan son tutar negatif olamaz.")
    return d2(sub - val)


def compute_line_total(unit_price, quantity, line_discount_mode: Optional[str] = None, line_discount_value=None) -> Tuple[Decimal, Decimal, Decimal]:
    """Satır brüt / iskonto / net tutarını döner: (gross, discount, net)."""
    gross = d2(d2(unit_price) * Decimal(str(quantity)))
    if line_discount_value is None or d2(line_discount_value) == ZERO:
        return gross, ZERO, gross
    disc = compute_discount(gross, line_discount_mode or DISCOUNT_MODE_AMOUNT, line_discount_value)
    return gross, disc, d2(gross - disc)


def allocate_proportionally(weights: Sequence, total) -> List[Decimal]:
    """`total` tutarını ağırlıklara orantılı dağıtır; kuruş farkı son kaleme yazılır.

    Toplamın kuruşu kuruşuna korunması garanti edilir (sum(sonuç) == total).
    """
    tot = d2(total)
    ws = [d2(w) for w in weights]
    if not ws:
        return []
    base = sum(ws, ZERO)
    if base == ZERO:
        out = [ZERO] * len(ws)
        out[-1] = tot
        return out
    out: List[Decimal] = []
    acc = ZERO
    for idx, w in enumerate(ws):
        if idx == len(ws) - 1:
            out.append(d2(tot - acc))
        else:
            part = d2(tot * w / base)
            out.append(part)
            acc = d2(acc + part)
    return out


def split_payment(total, payments: Iterable[Tuple[str, object]]) -> Tuple[List[Tuple[str, Decimal]], Decimal]:
    """Karma/kısmi ödeme bölüştürmesi.

    payments: [(yöntem, tutar), ...]  (Açık Hesap satırları yok sayılır: kalan zaten cariye yazılır)
    Dönüş: ([(yöntem, tutar>0), ...], cariye_yazılacak_kalan)
    Ödenen toplam, toplamı aşarsa ValueError.
    """
    tot = d2(total)
    clean: List[Tuple[str, Decimal]] = []
    for method, amount in payments:
        m = (method or "Nakit").strip() or "Nakit"
        if m.lower() in ("açık hesap", "acik hesap", "veresiye", "on_account"):
            continue
        a = d2(amount)
        if a < ZERO:
            raise ValueError("Ödeme tutarı negatif olamaz.")
        if a == ZERO:
            continue
        clean.append((m, a))
    paid = sum((a for _, a in clean), ZERO)
    if paid > tot + CENT:
        raise ValueError(f"Alınan ödeme ({paid} TL) toplam tutarı ({tot} TL) aşamaz.")
    remainder = max(ZERO, d2(tot - paid))
    return clean, remainder


def settle_with_rounding(debt, cash_amount, rounding_discount) -> Tuple[Decimal, Decimal]:
    """Cari tahsilatta iskonto/yuvarlama: (kasaya_giren, bakiyeden_düşen) döner."""
    cash = d2(cash_amount)
    disc = d2(rounding_discount)
    if cash < ZERO or disc < ZERO:
        raise ValueError("Tahsilat ve iskonto tutarı negatif olamaz.")
    return cash, d2(cash + disc)
