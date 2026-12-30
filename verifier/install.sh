#!/usr/bin/env bash
# Ставит проверяльщик ящиков на чистый VPS (Ubuntu или Debian). Запускать от root.
#   bash install.sh                 — адрес вида 1-2-3-4.sslip.io, только на пробу
#   bash install.sh check.мойсайт.ru — свой поддомен, заранее направленный на этот сервер
# Повторный запуск обновляет программу, ключ остаётся прежним.
set -euo pipefail

REPO="https://github.com/msbigdata24-sudo/sscout.git"
DIR="/opt/sscout"
ENV_FILE="/etc/smtpverifier.env"
USER_NAME="smtpverifier"

[ "$(id -u)" = "0" ] || { echo "Запустите от root: сначала команда exit, потом снова."; exit 1; }

echo "== 1/6 Ставлю программы"
apt-get update -q
apt-get install -y -q python3 python3-venv git curl openssl nginx certbot python3-certbot-nginx

echo "== 2/6 Проверяю порт 25"
if ! python3 - <<'PY'
import socket, sys
for host in ("mxs.mail.ru", "mx.yandex.ru"):
    try:
        socket.create_connection((host, 25), timeout=10).close()
        sys.exit(0)
    except OSError:
        pass
sys.exit(1)
PY
then
    echo
    echo "Порт 25 закрыт хостером. Дальше ставить незачем."
    echo "Откройте его в панели хостинга или напишите в поддержку, потом запустите команду ещё раз."
    exit 1
fi

IP="$(curl -4 -fsS https://api.ipify.org)"
DOMAIN="${1:-${IP//./-}.sslip.io}"

echo "== 3/6 Скачиваю программу"
id "$USER_NAME" >/dev/null 2>&1 || useradd -m -s /bin/bash "$USER_NAME"
if [ -d "$DIR/.git" ]; then
    git -C "$DIR" pull -q --ff-only
else
    git clone -q --depth 1 "$REPO" "$DIR"
fi
python3 -m venv "$DIR/venv"
"$DIR/venv/bin/pip" install -q -r "$DIR/verifier/requirements.txt"
mkdir -p /var/lib/smtpverifier
chown "$USER_NAME:$USER_NAME" /var/lib/smtpverifier

echo "== 4/6 Настраиваю службу"
KEY="$(sed -n 's/^VERIFIER_KEY=//p' "$ENV_FILE" 2>/dev/null || true)"
[ -n "$KEY" ] || KEY="$(openssl rand -hex 24)"
umask 077
cat > "$ENV_FILE" <<EOF
VERIFIER_KEY=$KEY
SMTP_HELO=$DOMAIN
SIGNAL_SCOUT_DB_PATH=/var/lib/smtpverifier/cache.db
EOF
umask 022

cat > /etc/systemd/system/smtpverifier.service <<EOF
[Unit]
Description=SScout SMTP verifier
After=network-online.target
Wants=network-online.target

[Service]
User=$USER_NAME
WorkingDirectory=$DIR
EnvironmentFile=$ENV_FILE
ExecStart=$DIR/venv/bin/gunicorn --bind 127.0.0.1:5000 --workers 2 --threads 8 --timeout 180 verifier.app:app
Restart=always

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable -q smtpverifier
systemctl restart smtpverifier

echo "== 5/6 Включаю HTTPS для $DOMAIN"
cat > /etc/nginx/sites-available/smtpverifier <<EOF
server {
    listen 80;
    server_name $DOMAIN;
    location / {
        proxy_pass http://127.0.0.1:5000;
        proxy_read_timeout 190s;
    }
}
EOF
ln -sf /etc/nginx/sites-available/smtpverifier /etc/nginx/sites-enabled/smtpverifier
nginx -t -q
systemctl reload nginx
if command -v ufw >/dev/null && ufw status | grep -q "Status: active"; then
    ufw allow 80/tcp >/dev/null
    ufw allow 443/tcp >/dev/null
    ufw delete allow 5000/tcp >/dev/null 2>&1 || true
fi
certbot --nginx -d "$DOMAIN" --non-interactive --agree-tos --register-unsafely-without-email --redirect

echo "== 6/6 Проверяю"
sleep 2
curl -fsS -H "X-API-Key: $KEY" "https://$DOMAIN/health"

echo
echo "Готово. В Render → sscout → Environment добавьте две строки:"
echo
echo "  SMTP_VERIFIER_URL = https://$DOMAIN"
echo "  SMTP_VERIFIER_KEY = $KEY"
echo
echo "Ключ никому не пересылайте и не публикуйте."
