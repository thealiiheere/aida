#!/usr/bin/env bash
# Installs or updates Aida on an Ubuntu server that may already run other apps.
#
#   sudo bash setup-server.sh <archive.tar.gz> <env-file> <hostname>
#
# Aida gets her own user and folder (/srv/aida), her own ports (8100 store, 8101 Twilio
# phone line, 8102 dashboard with the SIP number, all on 127.0.0.1 only), four systemd
# services and her own nginx site for <hostname>, with an HTTPS certificate from Let's
# Encrypt. Other sites and services are left as they are. Running it again updates the
# code and keeps the databases and the dashboard's data (studio/data).
#
# The dashboard is at https://<hostname>/admin/. Its chief admin's login and password are
# made the first time and kept in /srv/aida/.env.studio. SIP calls' sound uses UDP ports
# 40000-40099: the script opens them in ufw; open them in the cloud's firewall too.
set -euo pipefail

ARCHIVE="$1"
ENV_FILE="$2"
HOST="$3"
HOME_DIR=/srv/aida
STORE_PORT=8100
VOICE_PORT=8101
STUDIO_PORT=8102
RTP_PORTS=40000-40099

echo "== 1/6 user and folder"
id aida >/dev/null 2>&1 || useradd --system --home-dir "$HOME_DIR" --create-home --shell /usr/sbin/nologin aida
install -d -o aida -g aida -m 750 "$HOME_DIR"

echo "== 2/6 code"
# Remove the old code but keep .env, the databases, the dashboard's data and the virtualenv.
KEEP=$(mktemp -d)
[ -d "$HOME_DIR/studio/data" ] && mv "$HOME_DIR/studio/data" "$KEEP/data"
find "$HOME_DIR" -mindepth 1 -maxdepth 1 \
    ! -name '.env' ! -name '.env.studio' ! -name '*.db' ! -name '*.db-wal' ! -name '*.db-shm' \
    ! -name '.venv' ! -name '.local' ! -name '.cache' -exec rm -rf {} +
tar -xzf "$ARCHIVE" -C "$HOME_DIR"
[ -d "$KEEP/data" ] && mv "$KEEP/data" "$HOME_DIR/studio/data"
rmdir "$KEEP" 2>/dev/null || true
install -o aida -g aida -m 600 "$ENV_FILE" "$HOME_DIR/.env"
# The dashboard's chief admin, made once: read it with  sudo cat /srv/aida/.env.studio
if [ ! -f "$HOME_DIR/.env.studio" ]; then
    printf 'ADMIN_LOGIN=admin\nSTUDIO_PASSWORD=%s\n' "$(openssl rand -base64 18 | tr -d '/+=')" > "$HOME_DIR/.env.studio"
fi
chmod 600 "$HOME_DIR/.env.studio"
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
# The dashboard and the SIP number. The store and the chat already run above.
unit aida-studio "Aida dashboard and SIP number" "python -m studio.hosted"
sed -i "/^\[Service\]$/a EnvironmentFile=$HOME_DIR/.env.studio\nEnvironment=HOST=127.0.0.1 PORT=$STUDIO_PORT RUN_STORE=0 RUN_BOT=0 SIP_RTP_PORTS=$RTP_PORTS" \
    /etc/systemd/system/aida-studio.service
# The chat and the phone line need the store.
sed -i "s/^After=network-online.target$/After=network-online.target aida-store.service/" \
    /etc/systemd/system/aida-chat.service /etc/systemd/system/aida-voice.service
systemctl daemon-reload
systemctl enable -q aida-store aida-voice aida-chat aida-studio
systemctl restart aida-store
sleep 3
systemctl restart aida-voice aida-chat aida-studio

echo "== 5/6 nginx"
SITE=/etc/nginx/sites-available/aida
if [ ! -f "$SITE" ]; then
    cat > "$SITE" <<EOF
server {
    listen 80;
    listen [::]:80;
    server_name $HOST;
    client_max_body_size 5m;

    # The dashboard, with the SIP number's settings.
    location /admin {
        proxy_pass http://127.0.0.1:$STUDIO_PORT;
        proxy_http_version 1.1;
        proxy_set_header Upgrade \$http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_set_header Host \$host;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto \$scheme;
        proxy_read_timeout 3600s;
    }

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
elif ! grep -q "location /admin" "$SITE"; then
    # A site from an earlier run: add the dashboard in front of the first location.
    python3 - "$SITE" "$STUDIO_PORT" <<'PY'
import sys
site, port = sys.argv[1], sys.argv[2]
text = open(site).read()
block = f"""    # The dashboard, with the SIP number's settings.
    location /admin {{
        proxy_pass http://127.0.0.1:{port};
        proxy_http_version 1.1;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_read_timeout 3600s;
    }}

"""
first = text.index("    # The phone line")
open(site, "w").write(text[:first] + block + text[first:])
PY
fi
nginx -t
systemctl reload nginx

# The SIP calls' sound. The SIP connection itself goes out, so it needs nothing opened.
if ufw status | grep -q "Status: active"; then
    ufw allow "${RTP_PORTS/-/:}/udp" comment "Aida SIP call audio" >/dev/null
fi

echo "== 6/6 HTTPS"
if [ ! -d "/etc/letsencrypt/live/$HOST" ]; then
    # Uses the server's existing Let's Encrypt account; it doesn't register a new one.
    certbot --nginx -d "$HOST" --non-interactive --redirect
fi
nginx -t && systemctl reload nginx

systemctl --no-pager --lines=0 status aida-store aida-voice aida-chat aida-studio | grep -E "●|Active:"
