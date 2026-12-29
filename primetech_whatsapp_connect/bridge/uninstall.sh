#!/usr/bin/env bash
# Retire du serveur ce que PrimeTech WhatsApp Connect y a installé (à lancer en root) :
#   sudo BRIDGE_DIR=/opt/primetech_whatsapp_bridge SERVICE=primetech-whatsapp-bridge REMOVE_NODE=0 bash uninstall.sh
# Node.js n'est retiré que si REMOVE_NODE=1 ET s'il avait été installé par le module.
set -uo pipefail
export DEBIAN_FRONTEND=noninteractive
BRIDGE_DIR="${BRIDGE_DIR:-/opt/primetech_whatsapp_bridge}"
SERVICE="${SERVICE:-primetech-whatsapp-bridge}"
REMOVE_NODE="${REMOVE_NODE:-0}"
NODE_BY_MODULE=0

step() { echo; echo "==> $*"; }
[ "$(id -u)" = 0 ] || { echo "ERREUR : ce script doit être lancé avec les droits administrateur (sudo)."; exit 10; }
[ -f "$BRIDGE_DIR/install-state.env" ] && . "$BRIDGE_DIR/install-state.env"

step "Arrêt et suppression du service $SERVICE"
if systemctl list-unit-files "$SERVICE.service" >/dev/null 2>&1 && [ -f "/etc/systemd/system/$SERVICE.service" ]; then
    systemctl disable --now "$SERVICE" 2>/dev/null || true
    rm -f "/etc/systemd/system/$SERVICE.service" "/etc/systemd/system/$SERVICE.service.bak"
    systemctl daemon-reload
    echo "Service supprimé."
else
    echo "Aucun service $SERVICE."
fi

step "Suppression du connecteur et des sessions WhatsApp ($BRIDGE_DIR)"
case "$(basename "$BRIDGE_DIR")" in *whatsapp*) ;; *) echo "ERREUR : dossier refusé (doit contenir « whatsapp ») : $BRIDGE_DIR"; exit 15 ;; esac
case "$BRIDGE_DIR" in
    /|/opt|/usr|/usr/*|/etc|/etc/*|/home|/var|/root) echo "ERREUR : dossier refusé : $BRIDGE_DIR"; exit 15 ;;
esac
if [ -d "$BRIDGE_DIR" ]; then rm -rf "$BRIDGE_DIR"; echo "Dossier supprimé."; else echo "Dossier absent."; fi

if [ "$REMOVE_NODE" = 1 ]; then
    step "Node.js"
    if [ "$NODE_BY_MODULE" = 1 ]; then
        apt-get purge -y -q nodejs
        rm -f /etc/apt/sources.list.d/nodesource.list /etc/apt/sources.list.d/nodesource.sources /etc/apt/keyrings/nodesource.gpg /usr/share/keyrings/nodesource.gpg
        apt-get update -q >/dev/null 2>&1 || true
        echo "Node.js désinstallé."
    else
        echo "Node.js n'a pas été installé par le module : conservé (d'autres programmes peuvent l'utiliser)."
    fi
fi
echo
echo "Désinstallation système terminée."
