#!/usr/bin/env bash
# Installe ou met à jour le connecteur WhatsApp Web (Node.js) de PrimeTech WhatsApp Connect.
# À lancer en root (sudo). Lancé par l'assistant d'Odoo ou à la main :
#   sudo BRIDGE_DIR=/opt/primetech_whatsapp_bridge_<base> SERVICE=primetech-whatsapp-<base> PORT=3011 \
#        RUN_USER=odoo bash <module>/bridge/install.sh
# Un connecteur par base Odoo : dossier, service et port propres (l'assistant d'Odoo les choisit).
# Systèmes pris en charge : Debian / Ubuntu (apt) avec systemd.
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive

BRIDGE_SRC="${BRIDGE_SRC:-$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)}"
BRIDGE_DIR="${BRIDGE_DIR:-/opt/primetech_whatsapp_bridge}"
SERVICE="${SERVICE:-primetech-whatsapp-bridge}"
PORT="${PORT:-3010}"
RUN_USER="${RUN_USER:-odoo}"
NODE_MAJOR="${NODE_MAJOR:-22}"
MIN_NODE=20

step() { echo; echo "==> $*"; }
fail() { echo "ERREUR : $*"; exit "${2:-1}"; }

[ "$(id -u)" = 0 ] || fail "ce script doit être lancé avec les droits administrateur (sudo)." 10
command -v apt-get >/dev/null || fail "apt-get introuvable : installation automatique possible uniquement sur Debian/Ubuntu. Installez Node.js >= $MIN_NODE à la main puis relancez." 11
command -v systemctl >/dev/null && [ -d /run/systemd/system ] || fail "systemd est requis pour faire tourner le connecteur en service." 12
id "$RUN_USER" >/dev/null 2>&1 || fail "l'utilisateur système « $RUN_USER » n'existe pas." 13
[ -f "$BRIDGE_SRC/server.js" ] && [ -f "$BRIDGE_SRC/package.json" ] || fail "fichiers du connecteur introuvables dans $BRIDGE_SRC." 14
RUN_GROUP="$(id -gn "$RUN_USER")"
# Ce que le module a lui-même installé (relu par uninstall.sh) : rien n'est retiré s'il était déjà là.
STATE="$BRIDGE_DIR/install-state.env"
NODE_BY_MODULE=0
[ -f "$STATE" ] && . "$STATE"

node_major() { command -v node >/dev/null && node -p 'process.versions.node.split(".")[0]' || echo 0; }
missing=""
# ffmpeg : conversion des messages vocaux enregistrés dans Odoo au format WhatsApp (Ogg/Opus).
for pkg in curl ca-certificates gnupg ffmpeg; do
    dpkg -s "$pkg" >/dev/null 2>&1 || missing="$missing $pkg"
done
if [ "$(node_major)" -ge "$MIN_NODE" ]; then
    echo "Déjà présent : Node.js $(node --version) (pas de réinstallation)."
fi
if [ -n "$missing" ]; then
    step "Paquets système manquants :$missing"
    apt-get update -q
    apt-get install -y -q $missing
else
    echo "Déjà présents : curl, ca-certificates, gnupg, ffmpeg."
fi
if [ "$(node_major)" -lt "$MIN_NODE" ]; then
    step "Installation de Node.js $NODE_MAJOR (dépôt officiel NodeSource)"
    curl -fsSL "https://deb.nodesource.com/setup_${NODE_MAJOR}.x" | bash -
    apt-get install -y -q nodejs
    NODE_BY_MODULE=1
fi
[ "$(node_major)" -ge "$MIN_NODE" ] || fail "Node.js >= $MIN_NODE n'a pas pu être installé." 20
command -v npm >/dev/null || fail "npm est introuvable après l'installation de Node.js." 21
NODE_BIN="$(command -v node)"
echo "Node.js $(node --version) · npm $(npm --version)"

# Un connecteur par base Odoo : le port doit être libre ou déjà tenu par ce même service. Contrôlé
# avant toute copie, pour ne jamais toucher au connecteur en place en cas de refus.
step "Contrôle du port $PORT"
OWN_PID="$(systemctl show -p MainPID --value "$SERVICE" 2>/dev/null || echo 0)"
if command -v ss >/dev/null && ss -ltnH "sport = :$PORT" | grep -q .; then
    if [ "${OWN_PID:-0}" = 0 ] || ! ss -ltnpH "sport = :$PORT" | grep -q "pid=$OWN_PID,"; then
        ss -ltnpH "sport = :$PORT" || true
        fail "le port $PORT est déjà utilisé par un autre programme (connecteur d'une autre base Odoo ?). Choisissez un autre port dans l'assistant d'installation." 31
    fi
fi
for other in /etc/systemd/system/primetech-whatsapp*.service; do
    other_name="$(basename "$other" .service)"
    [ -f "$other" ] && [ "$other_name" != "$SERVICE" ] || continue
    # Un connecteur désactivé et arrêté (ancienne installation) ne réserve plus son port.
    systemctl is-enabled --quiet "$other_name" 2>/dev/null || systemctl is-active --quiet "$other_name" || continue
    if grep -qx "Environment=PORT=$PORT" "$other"; then
        fail "le port $PORT est déjà attribué au service $other_name (autre base Odoo). Choisissez un autre port." 32
    fi
done
echo "Port $PORT disponible pour $SERVICE."

step "Copie du connecteur dans $BRIDGE_DIR"
install -d -m 750 -o "$RUN_USER" -g "$RUN_GROUP" "$BRIDGE_DIR" "$BRIDGE_DIR/sessions"
install -m 644 -o "$RUN_USER" -g "$RUN_GROUP" "$BRIDGE_SRC/server.js" "$BRIDGE_SRC/package.json" "$BRIDGE_DIR/"
printf 'NODE_BY_MODULE=%s
SERVICE=%s
' "$NODE_BY_MODULE" "$SERVICE" > "$STATE"
chown -R "$RUN_USER:$RUN_GROUP" "$BRIDGE_DIR"

step "Installation des dépendances Node (npm install)"
cd "$BRIDGE_DIR"
runuser -u "$RUN_USER" -- env HOME="$BRIDGE_DIR" npm_config_cache="$BRIDGE_DIR/.npm" \
    npm install --omit=dev --no-audit --no-fund --loglevel=error

step "Service systemd $SERVICE (port $PORT, utilisateur $RUN_USER)"
UNIT="/etc/systemd/system/$SERVICE.service"
[ -f "$UNIT" ] && cp -p "$UNIT" "$UNIT.bak"
cat > "$UNIT" <<UNIT
[Unit]
Description=PrimeTech WhatsApp Web bridge (Odoo)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=$RUN_USER
Group=$RUN_GROUP
WorkingDirectory=$BRIDGE_DIR
Environment=NODE_ENV=production
Environment=PORT=$PORT
Environment=WA_SESSION_DIR=$BRIDGE_DIR/sessions
ExecStart=$NODE_BIN $BRIDGE_DIR/server.js
Restart=always
RestartSec=5
RestartPreventExitStatus=78

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable "$SERVICE" >/dev/null 2>&1
systemctl restart "$SERVICE"

step "Vérification du connecteur sur http://127.0.0.1:$PORT"
for _ in $(seq 1 30); do
    if curl -fsS "http://127.0.0.1:$PORT/health" >/dev/null 2>&1; then
        curl -fsS "http://127.0.0.1:$PORT/health"; echo
        echo "Installation terminée : le connecteur WhatsApp fonctionne."
        exit 0
    fi
    sleep 1
done
journalctl -u "$SERVICE" -n 20 --no-pager || true
fail "le service $SERVICE ne répond pas sur le port $PORT (voir le journal ci-dessus)." 30
