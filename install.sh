#!/usr/bin/env bash
# Run on an Ubuntu/Debian VPS:  sudo bash install.sh
set -e
[ "$EUID" -eq 0 ] || { echo "Run as root: sudo bash install.sh"; exit 1; }
DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$DIR"

apt-get update -y && apt-get install -y python3 python3-venv python3-pip
python3 -m venv venv
./venv/bin/pip install --upgrade pip
./venv/bin/pip install -r requirements.txt

if [ ! -f .env ]; then
  read -rsp "Choose a strong panel password: " PW; echo
  printf 'ADMIN_PASSWORD=%s\nSECRET_KEY=%s\nPORT=8000\n' "$PW" "$(python3 -c 'import secrets;print(secrets.token_hex(32))')" > .env
  chmod 600 .env
fi

# -- Domain + HTTPS (required for Telegram webhooks) --
if ! grep -q '^PUBLIC_BASE_URL=' .env; then
  read -rp "Domain name (e.g. bots.example.com) - press Enter to skip: " DOM
  if [ -n "$DOM" ]; then
    read -rp "Email for SSL notices (optional): " MAIL
    apt-get install -y nginx certbot python3-certbot-nginx
    cat > /etc/nginx/sites-available/botpanel <<NGX
server {
    listen 80;
    server_name $DOM;
    client_max_body_size 30m;
    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host \$host;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto \$scheme;
        proxy_read_timeout 300;
    }
}
NGX
    ln -sf /etc/nginx/sites-available/botpanel /etc/nginx/sites-enabled/botpanel
    rm -f /etc/nginx/sites-enabled/default
    nginx -t && systemctl reload nginx
    command -v ufw >/dev/null && ufw allow 80,443/tcp || true
    if [ -n "$MAIL" ]; then CB="-m $MAIL"; else CB="--register-unsafely-without-email"; fi
    certbot --nginx -d "$DOM" --non-interactive --agree-tos $CB --redirect \
      && echo "PUBLIC_BASE_URL=https://$DOM" >> .env \
      || echo "SSL failed - make sure the domain A record points to this VPS IP, then run again"
  fi
fi

cat > /etc/systemd/system/botpanel.service <<UNIT
[Unit]
Description=Telegram Bot Panel
After=network-online.target
Wants=network-online.target

[Service]
WorkingDirectory=$DIR
EnvironmentFile=$DIR/.env
ExecStart=$DIR/venv/bin/gunicorn -w 1 --threads 8 --timeout 300 -b 0.0.0.0:\${PORT} app:app
Restart=always
RestartSec=3
# bots keep running even if the panel restarts
KillMode=process

[Install]
WantedBy=multi-user.target
UNIT

systemctl daemon-reload
systemctl enable botpanel
systemctl restart botpanel
command -v ufw >/dev/null && ufw allow 8000/tcp || true
echo; echo "Panel is running:  http://$(hostname -I | awk '{print $1}'):8000"
grep '^PUBLIC_BASE_URL=' .env || true
