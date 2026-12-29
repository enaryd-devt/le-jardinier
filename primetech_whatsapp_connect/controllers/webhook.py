import logging

from odoo import http
from odoo.http import request

_logger = logging.getLogger(__name__)


class WhatsAppWebController(http.Controller):
    """Private callbacks emitted by the local WhatsApp Web connector."""

    def _account(self, payload):
        account = request.env["primetech.whatsapp.account"].sudo().search([
            ("web_session_id", "=", payload.get("session_id")),
            ("web_callback_secret", "=", payload.get("secret")),
        ], limit=1)
        return account

    def _sync(self, account, history_jids=False):
        """Importe les discussions du connecteur puis rafraîchit les interfaces ouvertes.

        Une seule synchronisation complète à la fois par compte : à la reconnexion, le téléphone renvoie
        l'historique en plusieurs paquets et des synchronisations simultanées se bloqueraient entre elles
        (tous les workers occupés, site indisponible). Les paquets suivants n'importent que leurs pages.
        """
        request.env.cr.execute("SELECT pg_try_advisory_xact_lock(%s, %s)", (74200, account.id))
        full_sync = request.env.cr.fetchone()[0]
        try:
            if full_sync:
                account._sync_from_bridge()
            if history_jids:
                account._sync_history_pages_from_bridge(history_jids)
        except Exception:  # le connecteur peut redémarrer : la synchronisation sera relancée plus tard
            _logger.warning("WhatsApp synchronisation failed for account %s", account.id, exc_info=True)
            return
        for partner in account._whatsapp_users().partner_id:
            partner._bus_send("primetech_whatsapp_refresh", {"account_id": account.id})

    @http.route("/primetech_whatsapp/web/ping", type="http", auth="none", methods=["GET"], csrf=False)
    def web_ping(self, **kwargs):
        """Contrôle de l'assistant d'installation : le connecteur joint-il Odoo ?"""
        return request.make_json_response({"ok": True})

    @http.route("/primetech_whatsapp/web/status", type="http", auth="public", methods=["POST"], csrf=False)
    def web_status(self, **kwargs):
        payload = request.httprequest.get_json(silent=True) or {}
        account = self._account(payload)
        if not account:
            return request.make_json_response({"ok": False}, status=403)
        previous = account.web_connection_state
        account._apply_web_status(
            payload.get("status", "disconnected"), payload.get("qr") or False,
        )
        if "receive_blocked" in payload:
            # Le connecteur constate que WhatsApp ne livre plus (ou de nouveau) les messages à ce compte.
            account._apply_receive_health(payload["receive_blocked"])
        if account.web_connection_state != previous:
            # Connecteur reconnecté ou coupé : les présences « en ligne » ne sont plus sûres.
            request.env["primetech.whatsapp.conversation"].sudo().search(
                [("account_id", "=", account.id), ("presence_online", "=", True)])._set_offline()
        if account.web_connection_state == "connected" and previous != "connected":
            account._push_presence_config()
            self._sync(account)
        return request.make_json_response({"ok": True})

    @http.route("/primetech_whatsapp/web/history", type="http", auth="public", methods=["POST"], csrf=False)
    def web_history(self, **kwargs):
        payload = request.httprequest.get_json(silent=True) or {}
        account = self._account(payload)
        if not account:
            return request.make_json_response({"ok": False}, status=403)
        self._sync(account, payload.get("jids"))
        return request.make_json_response({"ok": True})

    @http.route("/primetech_whatsapp/web/receipt", type="http", auth="public", methods=["POST"], csrf=False)
    def web_receipt(self, **kwargs):
        payload = request.httprequest.get_json(silent=True) or {}
        account = self._account(payload)
        if not account:
            return request.make_json_response({"ok": False}, status=403)
        request.env["primetech.whatsapp.message"].sudo().apply_receipt(account, payload.get("id"), payload.get("state"))
        return request.make_json_response({"ok": True})

    @http.route("/primetech_whatsapp/web/read", type="http", auth="public", methods=["POST"], csrf=False)
    def web_read(self, **kwargs):
        """Discussion lue sur le téléphone : on retire aussi les badges dans Odoo."""
        payload = request.httprequest.get_json(silent=True) or {}
        account = self._account(payload)
        if not account:
            return request.make_json_response({"ok": False}, status=403)
        conversation = request.env["primetech.whatsapp.conversation"].sudo().search(
            [("account_id", "=", account.id), ("jid", "=", payload.get("jid"))], limit=1)
        if conversation and conversation.unread_count:
            conversation.unread_count = 0
            account._notify_read(conversation)
        return request.make_json_response({"ok": True})

    @http.route("/primetech_whatsapp/web/event", type="http", auth="public", methods=["POST"], csrf=False)
    def web_event(self, **kwargs):
        """Réaction, suppression ou modification d'un message ; présence d'un contact."""
        payload = request.httprequest.get_json(silent=True) or {}
        account = self._account(payload)
        if not account:
            return request.make_json_response({"ok": False}, status=403)
        request.env["primetech.whatsapp.message"].sudo().apply_bridge_event(account, payload)
        return request.make_json_response({"ok": True})

    @http.route("/primetech_whatsapp/web/message", type="http", auth="public", methods=["POST"], csrf=False)
    def web_message(self, **kwargs):
        payload = request.httprequest.get_json(silent=True) or {}
        account = self._account(payload)
        if not account:
            return request.make_json_response({"ok": False}, status=403)
        Message = request.env["primetech.whatsapp.message"].sudo()
        if payload.get("chat"):
            Message.receive_from_bridge(account, payload["chat"], payload.get("message") or {})
        else:
            Message.receive_from_webhook(account, payload.get("phone"), payload.get("message") or {})
        return request.make_json_response({"ok": True})
