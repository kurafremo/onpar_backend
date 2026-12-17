#!/usr/bin/env bash
# İsteğe bağlı elle PostgreSQL yedeği: pg_dump -Fc, isteğe bağlı AES-256 şifreleme, 14 gün saklama.
# Sunucudaki root akşam yedeğinden bağımsızdır; yalnız kendi klasöründeki dosyaları temizler.
# Kullanım: scripts/README.md
set -euo pipefail
umask 077

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="${ENV_FILE:-$ROOT_DIR/.env}"
DB_CONTAINER="${DB_CONTAINER:-toros_postgres}"
BACKUP_DIR="${BACKUP_DIR:-$HOME/onpar_yedekler}"
RETENTION_DAYS="${RETENTION_DAYS:-14}"

log() { echo "$(date '+%F %T') $*"; }
die() { log "HATA: $*" >&2; exit 1; }

# Kabukta .env yüklü değildir; yalnız bu anahtar okunur (dosya kabukta çalıştırılmaz).
if [ -z "${BACKUP_PASSPHRASE:-}" ] && [ -f "$ENV_FILE" ]; then
  BACKUP_PASSPHRASE="$(sed -n 's/^BACKUP_PASSPHRASE=//p' "$ENV_FILE" | tail -n 1 | tr -d "\r\"'")"
fi
export BACKUP_PASSPHRASE="${BACKUP_PASSPHRASE:-}"

[[ "$RETENTION_DAYS" =~ ^[1-9][0-9]*$ ]] || die "RETENTION_DAYS pozitif tam sayı olmalı."
command -v docker > /dev/null || die "docker komutu bulunamadı."
mkdir -p "$BACKUP_DIR"

# Kullanıcı ve veritabanı adı konteynerin kendi ortamından gelir; betikte şifre tutulmaz.
dump_db() { docker exec "$DB_CONTAINER" sh -c 'exec pg_dump -Fc -U "$POSTGRES_USER" -d "$POSTGRES_DB"'; }
encrypt() { openssl enc -aes-256-cbc -pbkdf2 -iter 200000 -salt -pass env:BACKUP_PASSPHRASE; }
decrypt() { openssl enc -d -aes-256-cbc -pbkdf2 -iter 200000 -pass env:BACKUP_PASSPHRASE -in "$1"; }
check_dump() { docker exec -i "$DB_CONTAINER" pg_restore --list > /dev/null; }

name="onpar_db_$(date +%F_%H%M%S).dump"
# Yarım kalan yedek bu adla durur ve sonraki çalışmada üzerine yazılır; tamamlanınca asıl adını alır.
part="$BACKUP_DIR/.yarim_yedek"

log "Yedek alınıyor: $DB_CONTAINER"
if [ -n "$BACKUP_PASSPHRASE" ]; then
  name="$name.enc"
  # Şifresiz kopya diske hiç yazılmaz.
  dump_db | encrypt > "$part" || die "Yedek alınamadı veya şifrelenemedi; eski yedeklere dokunulmadı."
  decrypt "$part" > /dev/null || die "Şifreli yedek geri açılamadı; eski yedeklere dokunulmadı."
  # pg_restore --list yalnız baştaki içindekiler tablosunu okur; openssl'in erken kesilmesi hata değildir.
  { decrypt "$part" 2> /dev/null || true; } | check_dump || die "Yedek geçerli değil; eski yedeklere dokunulmadı."
else
  log "UYARI: BACKUP_PASSPHRASE tanımlı değil; yedek ŞİFRESİZ kaydediliyor."
  dump_db > "$part" || die "Yedek alınamadı; eski yedeklere dokunulmadı."
  check_dump < "$part" || die "Yedek geçerli değil; eski yedeklere dokunulmadı."
fi

mv "$part" "$BACKUP_DIR/$name"
log "Tamam: $BACKUP_DIR/$name ($(du -h "$BACKUP_DIR/$name" | cut -f1))"

# Temizlik yalnız başarılı yedekten sonra: yedekleme bozulursa eldeki son yedekler silinmez.
find "$BACKUP_DIR" -maxdepth 1 -type f \( -name 'onpar_db_*.dump' -o -name 'onpar_db_*.dump.enc' \) \
  -mtime "+$((RETENTION_DAYS - 1))" -print -delete | sed 's/^/Eski yedek silindi: /'
