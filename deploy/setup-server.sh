#!/usr/bin/env bash
# Installs or updates Aida on an Ubuntu server that may already run other apps.
#
#   sudo bash setup-server.sh <archive.tar.gz> <env-file> <hostname>
#
# Aida gets her own user and folder (/srv/aida), her own ports (8100 store, 8101 phone
# line, both on 127.0.0.1 only), three systemd services and her own nginx site for
# <hostname>, with an HTTPS certificate from Let's Encrypt. Other sites and services
# are left as they are. Running it again updates the code and keeps the databases.
set -euo pipefail

ARCHIVE="$1"
ENV_FILE="$2"
HOST="$3"
HOME_DIR=/srv/aida
STORE_PORT=8100
VOICE_PORT=8101

echo "== 1/6 user and folder"
id aida >/dev/null 2>&1 || useradd --system --home-dir "$HOME_DIR" --create-home --shell /usr/sbin/nologin aida
install -d -o aida -g aida -m 750 "$HOME_DIR"

echo "== 2/6 code"
# Remove the old code but keep .env, the databases and the virtualenv.
find "$HOME_DIR" -mindepth 1 -maxdepth 1 \
    ! -name '.env' ! -name '*.db' ! -name '*.db-wal' ! -name '*.db-shm' \
    ! -name '.venv' ! -name '.local' ! -name '.cache' -exec rm -rf {} +
tar -xzf "$ARCHIVE" -C "$HOME_DIR"
install -o aida -g aida -m 600 "$ENV_FILE" "$HOME_DIR/.env"
chown -R aida:aida "$HOME_DIR"

echo "== 3/6 uv and packages"
if [ ! -x "$HOME_DIR/.local/bin/uv" ]; then
    sudo -u aida env HOME="$HOME_DIR" sh -c 'curl -LsSf https://astral.sh/uv/install.sh | sh' >/dev/null
fi
sudo -u aida env HOME="$HOME_DIR" bash -c "cd $HOME_DIR && .local/bin/uv sync --no-dev --frozen -q"

echo "== 4/6 services"
unit() {  # name, description, command
    cat > "/etc/systemd/system/$1.service" <<EOF
[Unit]
Description=$2
After=network-online.target
Wants=network-online.target

[Service]
User=aida
Group=aida
WorkingDirectory=$HOME_DIR
ExecStart=$HOME_DIR/.venv/bin/$3
Restart=always
RestartSec=5
# A small server shared with other apps: keep Aida from taking all of it.
MemoryMax=300M
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=true
ReadWritePaths=$HOME_DIR

[Install]
WantedBy=multi-user.target
EOF
}
unit aida-store "Aida store backend and console" \
    "uvicorn app.main:app --host 127.0.0.1 --port $STORE_PORT --proxy-headers --forwarded-allow-ips 127.0.0.1"
unit aida-voice "Aida phone line" \
    "uvicorn voice.server:app --host 127.0.0.1 --port $VOICE_PORT --proxy-headers --forwarded-allow-ips 127.0.0.1"
unit aida-chat "Aida Telegram chat" "python -m chat"
# The chat and the phone line need the store.
sed -i "s/^After=network-online.target$/After=network-online.target aida-store.service/" \
    /etc/systemd/system/aida-chat.service /etc/systemd/system/aida-voice.service
systemctl daemon-reload
systemctl enable -q aida-store aida-voice aida-chat
systemctl restart aida-store
sleep 3
systemctl restart aida-voice aida-chat

echo "== 5/6 nginx"
SITE=/etc/nginx/sites-available/aida
if [ ! -f "$SITE" ]; then
    cat > "$SITE" <<EOF
server {
    listen 80;
    listen [::]:80;
    server_name $HOST;
    client_max_body_size 5m;

    # The phone line: Twilio's webhooks and its audio WebSocket.
    location /voice/ {
        proxy_pass http://127.0.0.1:$VOICE_PORT;
        proxy_http_version 1.1;
        proxy_set_header Upgrade \$http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_set_header Host \$host;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto \$scheme;
        proxy_read_timeout 3600s;
    }

    location / {
        proxy_pass http://127.0.0.1:$STORE_PORT;
        proxy_http_version 1.1;
        proxy_set_header Host \$host;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto \$scheme;
    }
}
EOF
    ln -sf "$SITE" /etc/nginx/sites-enabled/aida
fi
nginx -t
systemctl reload nginx

echo "== 6/6 HTTPS"
if [ ! -d "/etc/letsencrypt/live/$HOST" ]; then
    # Uses the server's existing Let's Encrypt account; it doesn't register a new one.
    certbot --nginx -d "$HOST" --non-interactive --redirect
fi
nginx -t && systemctl reload nginx

systemctl --no-pager --lines=0 status aida-store aida-voice aida-chat | grep -E "●|Active:"
