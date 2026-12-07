"""
On-Par & Toros ERP - PDF Unicode (Türkçe) Font Kaydı

Tüm ReportLab PDF'leri (Toros Servis Formu, OnPar Satış Fişi, Cari Ekstre, İş Emri Faturası)
bu modüldeki TTF ailesini kullanır. Standart Type1 fontlar (Helvetica) Türkçe glifleri
(İ, ı, Ş, ş, Ğ, ğ, ₺) içermez ve Linux Docker konteynerinde siyah kare (■) basar; bu yüzden
Helvetica'ya **asla** geri düşülmez.

Arama sırası:
1. Proje içine gömülü `assets/fonts/Roboto-*.ttf` (Apache 2.0, depoyla birlikte gelir)
2. Docker imajındaki `fonts-dejavu-core` paketi (`/usr/share/fonts/truetype/dejavu`)
3. Windows geliştirme makinesi (Arial)
"""

import os
import threading
from typing import List, NamedTuple, Optional, Tuple

from reportlab import rl_config
from reportlab.lib.fonts import addMapping
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.pdfmetrics import registerFontFamily
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus.tables import CellStyle

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ASSET_FONT_DIR = os.path.join(BASE_DIR, "assets", "fonts")

FONT_REGULAR = "ERPUnicode"
FONT_BOLD = "ERPUnicode-Bold"
FONT_ITALIC = "ERPUnicode-Italic"
FONT_BOLD_ITALIC = "ERPUnicode-BoldItalic"
FAMILY = "ERPUnicode"

# PDF'te mutlaka doğru basılması gereken karakterler (test ve çalışma zamanı kontrolü)
REQUIRED_GLYPHS = "ŞĞÜİÖÇşğüıöç₺"


class FontSet(NamedTuple):
    regular: str
    bold: str
    italic: str
    bold_italic: str
    source: str


_CANDIDATES: List[Tuple[str, str, str, str, str]] = [
    (
        "assets/fonts (Roboto)",
        os.path.join(ASSET_FONT_DIR, "Roboto-Regular.ttf"),
        os.path.join(ASSET_FONT_DIR, "Roboto-Bold.ttf"),
        os.path.join(ASSET_FONT_DIR, "Roboto-Italic.ttf"),
        os.path.join(ASSET_FONT_DIR, "Roboto-BoldItalic.ttf"),
    ),
    (
        "fonts-dejavu-core",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Oblique.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-BoldOblique.ttf",
    ),
    (
        "Windows Arial",
        r"C:\Windows\Fonts\arial.ttf",
        r"C:\Windows\Fonts\arialbd.ttf",
        r"C:\Windows\Fonts\ariali.ttf",
        r"C:\Windows\Fonts\arialbi.ttf",
    ),
]

_lock = threading.Lock()
_registered: Optional[FontSet] = None


def _font_has_glyphs(font: TTFont, chars: str) -> bool:
    cmap = font.face.charToGlyph
    return all(ord(ch) in cmap for ch in chars)


def register_unicode_fonts() -> FontSet:
    """TTF ailesini bir kez kaydeder ve adlarını döndürür (thread-safe, idempotent).

    `<b>` / `<i>` Paragraph etiketlerinin de Unicode fonta eşlenmesi için
    `registerFontFamily` + `addMapping` yapılır (aksi halde ReportLab kalın metinde
    Helvetica-Bold'a düşebilir).

    Hiçbir aday bulunamazsa RuntimeError fırlatır: Türkçe karakterleri bozacak bir
    Helvetica PDF'i sessizce üretmek yerine hata açıkça loglanır.
    """
    global _registered
    if _registered is not None:
        return _registered

    with _lock:
        if _registered is not None:
            return _registered

        errors = []
        for source, reg, bold, ital, bold_ital in _CANDIDATES:
            if not (os.path.exists(reg) and os.path.exists(bold)):
                continue
            try:
                regular_font = TTFont(FONT_REGULAR, reg)
                if not _font_has_glyphs(regular_font, REQUIRED_GLYPHS):
                    errors.append(f"{source}: Türkçe glif eksik")
                    continue
                pdfmetrics.registerFont(regular_font)
                pdfmetrics.registerFont(TTFont(FONT_BOLD, bold))
                pdfmetrics.registerFont(
                    TTFont(FONT_ITALIC, ital if os.path.exists(ital) else reg)
                )
                pdfmetrics.registerFont(
                    TTFont(
                        FONT_BOLD_ITALIC,
                        bold_ital if os.path.exists(bold_ital) else bold,
                    )
                )
                registerFontFamily(
                    FAMILY,
                    normal=FONT_REGULAR,
                    bold=FONT_BOLD,
                    italic=FONT_ITALIC,
                    boldItalic=FONT_BOLD_ITALIC,
                )
                # Paragraph içinde fontName=FONT_BOLD + <i> gibi kombinasyonlar için
                for name in (FONT_REGULAR, FONT_BOLD, FONT_ITALIC, FONT_BOLD_ITALIC):
                    addMapping(name, 0, 0, FONT_REGULAR)
                    addMapping(name, 1, 0, FONT_BOLD)
                    addMapping(name, 0, 1, FONT_ITALIC)
                    addMapping(name, 1, 1, FONT_BOLD_ITALIC)
                # Paragraph yerine düz metin hücresi kullanan tablolar da (TableStyle'da
                # FONTNAME verilmemişse) Helvetica yerine Unicode fontla çizilsin.
                CellStyle.fontname = FONT_REGULAR
                # Canvas başlangıç fontu da (sayfa numarası, drawString vb.) Unicode olsun;
                # aksi halde her PDF'e kullanılmasa bile /Helvetica kaynağı eklenir.
                rl_config.canvas_basefontname = FONT_REGULAR
                _registered = FontSet(
                    FONT_REGULAR, FONT_BOLD, FONT_ITALIC, FONT_BOLD_ITALIC, source
                )
                return _registered
            except Exception as exc:  # bozuk/okunamayan TTF -> sonraki aday
                errors.append(f"{source}: {exc}")

        raise RuntimeError(
            "PDF için Türkçe destekli TTF font bulunamadı. "
            f"'{ASSET_FONT_DIR}' içinde Roboto-*.ttf olmalı veya Docker imajına "
            "'fonts-dejavu-core' kurulmalı. Ayrıntı: " + "; ".join(errors)
        )
