#!/usr/bin/env bash
# Yedekten geri yükleme. Yedek önce ayrı bir veritabanına açılır; ancak hatasız biterse canlıyla
# yer değiştirir. Eski canlı veritabanı silinmez, "<ad>_eski_<tarih>" adıyla saklanır.
# Kullanım: bash scripts/restore_db.sh [--evet] <yedek.dump | yedek.dump.enc>
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="${ENV_FILE:-$ROOT_DIR/.env}"
DB_CONTAINER="${DB_CONTAINER:-toros_postgres}"
API_CONTAINER="${API_CONTAINER:-toros_fastapi}"

log() { echo "$(date '+%F %T') $*"; }
die() { log "HATA: $*" >&2; exit 1; }

assume_yes=0
if [ "${1:-}" = "--evet" ]; then assume_yes=1; shift; fi
[ $# -eq 1 ] || die "Kullanım: bash scripts/restore_db.sh [--evet] <yedek dosyası>"
backup="$1"
[ -f "$backup" ] || die "Yedek dosyası bulunamadı: $backup"

if [ -z "${BACKUP_PASSPHRASE:-}" ] && [ -f "$ENV_FILE" ]; then
  BACKUP_PASSPHRASE="$(sed -n 's/^BACKUP_PASSPHRASE=//p' "$ENV_FILE" | tail -n 1 | tr -d "\r\"'")"
fi
export BACKUP_PASSPHRASE="${BACKUP_PASSPHRASE:-}"

decrypt() { openssl enc -d -aes-256-cbc -pbkdf2 -iter 200000 -pass env:BACKUP_PASSPHRASE -in "$backup"; }
case "$backup" in
  *.enc)
    [ -n "$BACKUP_PASSPHRASE" ] || die "Yedek şifreli ama BACKUP_PASSPHRASE tanımlı değil."
    decrypt > /dev/null || die "Şifre çözülemedi: BACKUP_PASSPHRASE yanlış veya dosya bozuk."
    # Dosyanın tamamı yukarıda doğrulandı; okuyan tarafın erken kapanması burada hata sayılmaz.
    read_backup() { decrypt 2> /dev/null || true; }
    ;;
  *) read_backup() { cat "$backup" 2> /dev/null || true; } ;;
esac

db_user="$(docker exec "$DB_CONTAINER" printenv POSTGRES_USER)" || die "$DB_CONTAINER çalışmıyor."
db_name="$(docker exec "$DB_CONTAINER" printenv POSTGRES_DB)" || die "POSTGRES_DB okunamadı."
stamp="$(date +%Y%m%d_%H%M%S)"
new_db="${db_name}_yeni_${stamp}"
old_db="${db_name}_eski_${stamp}"
psql_admin() { docker exec "$DB_CONTAINER" psql -q -v ON_ERROR_STOP=1 -U "$db_user" -d postgres "$@"; }

read_backup | docker exec -i "$DB_CONTAINER" pg_restore --list > /dev/null || die "Geçerli bir pg_dump yedeği değil."

if [ "$assume_yes" != 1 ]; then
  echo "Canlı '$db_name' veritabanı şu yedekle değiştirilecek: $backup"
  echo "Yedekten sonra girilen satış, kasa ve iş emri kayıtları canlıda GÖRÜNMEZ."
  read -r -p "Devam etmek için EVET yazın: " answer || true
  [ "${answer:-}" = "EVET" ] || die "Vazgeçildi; hiçbir şey değişmedi."
fi

new_db_created=0
api_stopped=0
cleanup() {
  if [ "$new_db_created" = 1 ]; then
    docker exec "$DB_CONTAINER" dropdb --if-exists -U "$db_user" "$new_db" || true
  fi
  if [ "$api_stopped" = 1 ]; then
    docker start "$API_CONTAINER" > /dev/null || log "UYARI: $API_CONTAINER başlatılamadı; elle başlatın." >&2
  fi
}
trap cleanup EXIT

# API önce durur: geri yükleme sürerken yeni satış girilip eski veritabanında kalmasın.
log "API durduruluyor"
docker stop "$API_CONTAINER" > /dev/null || die "$API_CONTAINER durdurulamadı."
api_stopped=1

log "Yedek geçici veritabanına açılıyor: $new_db"
docker exec "$DB_CONTAINER" createdb -T template0 -U "$db_user" "$new_db" || die "Geçici veritabanı oluşturulamadı."
new_db_created=1
read_backup | docker exec -i "$DB_CONTAINER" pg_restore --no-owner --exit-on-error -U "$db_user" -d "$new_db" \
  || die "Geri yükleme başarısız; canlı veritabanına dokunulmadı."

log "Veritabanları yer değiştiriyor"
psql_admin -c "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = '$db_name'" > /dev/null
psql_admin -1 -c "ALTER DATABASE \"$db_name\" RENAME TO \"$old_db\"" -c "ALTER DATABASE \"$new_db\" RENAME TO \"$db_name\"" \
  || die "Yer değiştirme başarısız; canlı veritabanı eski halinde."
new_db_created=0

log "Tamam. Önceki veritabanı saklandı: $old_db"
echo "Kontrolden sonra silmek için:"
echo "  docker exec $DB_CONTAINER dropdb -U $db_user $old_db"
