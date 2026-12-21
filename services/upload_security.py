"""Yüklenen dosyalar için uzantı + gerçek içerik imzası (magic byte) + boyut doğrulaması.

Yeni bir `UploadFile` ucu eklerken içeriği `read_validated_upload` ile oku; diske yazılacaksa adı
`stored_filename` ile üret (istemcinin gönderdiği ad asla yol olarak kullanılmaz).
"""

import io
import os
import uuid
import zipfile

from fastapi import HTTPException, UploadFile

MAX_IMAGE_BYTES = 5 * 1024 * 1024
MAX_LIST_BYTES = 10 * 1024 * 1024
MAX_XLSX_UNCOMPRESSED_BYTES = 200 * 1024 * 1024  # zip bombası koruması

IMAGE_EXTENSIONS = frozenset({".jpg", ".jpeg", ".png", ".webp"})
LIST_EXTENSIONS = frozenset({".csv", ".xlsx"})
MAX_INVOICE_BYTES = 10 * 1024 * 1024
INVOICE_EXTENSIONS = frozenset({".xml", ".pdf", ".jpg", ".jpeg", ".png"})

# CSV düz metindir; bu imzalarla başlayan içerik uzantısı değiştirilmiş ikili dosyadır.
_BINARY_PREFIXES = (b"MZ", b"PK\x03\x04", b"%PDF", b"\x7fELF", b"\xd0\xcf\x11\xe0", b"\xff\xd8\xff", b"\x89PNG", b"GIF8")


def file_extension(filename: str) -> str:
    return os.path.splitext(filename or "")[1].lower()


def _is_xlsx(content: bytes) -> bool:
    if not content.startswith(b"PK\x03\x04"):
        return False
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as zf:
            names = set(zf.namelist())
            total = sum(i.file_size for i in zf.infolist())
    except (zipfile.BadZipFile, ValueError, OSError):
        return False
    return (
        "[Content_Types].xml" in names
        and "xl/workbook.xml" in names
        and total <= MAX_XLSX_UNCOMPRESSED_BYTES
    )


def _is_plain_csv(content: bytes) -> bool:
    if content.startswith(_BINARY_PREFIXES) or b"\x00" in content:
        return False
    # HTML / SVG / XML "<" ile başlar; gerçek fiyat listesi başlamaz.
    return not content.removeprefix(b"\xef\xbb\xbf").lstrip().startswith(b"<")


def _is_xml(content: bytes) -> bool:
    """Yalnız biçim kontrolü; DTD/varlık reddi services/invoice_parser.py içindedir."""
    if b"\x00" in content[:1024]:  # UTF-16/32 veya ikili; GİB faturaları UTF-8'dir
        return False
    head = content.removeprefix(b"\xef\xbb\xbf").lstrip()[:200].lower()
    return head.startswith(b"<") and not head.startswith((b"<!doctype html", b"<html", b"<svg"))


def signature_matches(ext: str, content: bytes) -> bool:
    if ext in (".jpg", ".jpeg"):
        return content.startswith(b"\xff\xd8\xff")
    if ext == ".png":
        return content.startswith(b"\x89PNG\r\n\x1a\n")
    if ext == ".webp":
        return content[:4] == b"RIFF" and content[8:12] == b"WEBP"
    if ext == ".xlsx":
        return _is_xlsx(content)
    if ext == ".csv":
        return _is_plain_csv(content)
    if ext == ".xml":
        return _is_xml(content)
    if ext == ".pdf":
        return content.startswith(b"%PDF-")
    return False


def validate_upload(filename: str, content: bytes, allowed: frozenset, max_bytes: int) -> None:
    ext = file_extension(filename)
    if ext not in allowed:
        hint = " Eski .xls dosyasını .xlsx veya .csv olarak kaydedin." if ext == ".xls" else ""
        raise HTTPException(
            status_code=400,
            detail=f"Bu dosya türü desteklenmiyor. İzin verilen türler: {', '.join(sorted(allowed))}.{hint}",
        )
    if not content:
        raise HTTPException(status_code=400, detail="Dosya boş.")
    if len(content) > max_bytes:
        raise HTTPException(
            status_code=413, detail=f"Dosya çok büyük. En fazla {max_bytes // (1024 * 1024)} MB yüklenebilir."
        )
    if not signature_matches(ext, content):
        raise HTTPException(
            status_code=400, detail=f"Dosya içeriği {ext} biçimiyle uyuşmuyor; bozuk veya uzantısı değiştirilmiş olabilir."
        )


async def read_validated_upload(file: UploadFile, allowed: frozenset, max_bytes: int) -> bytes:
    content = await file.read(max_bytes + 1)
    validate_upload(file.filename or "", content, allowed, max_bytes)
    return content


def stored_filename(original: str) -> str:
    """Sunucuya kaydedilecek dosya adı: uuid4 + doğrulanmış uzantı."""
    return f"{uuid.uuid4().hex}{file_extension(original)}"
