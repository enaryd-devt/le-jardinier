import base64
from unittest.mock import patch

from odoo.tests import TransactionCase, tagged

QR = base64.b64encode(b"\x89PNG\r\n\x1a\nqr-code-1").decode()
QR2 = base64.b64encode(b"\x89PNG\r\n\x1a\nqr-code-2").decode()


@tagged("post_install", "-at_install")
class TestQrConnection(TransactionCase):

    def setUp(self):
        super().setUp()
        self.account = self.env["primetech.whatsapp.account"].create({
            "name": "Compte QR", "web_bridge_url": "http://127.0.0.1:3010",
        })
        self.bridge = {"status": "waiting_qr", "qr": None}
        patcher = patch.object(type(self.account), "_bridge_request",
                               lambda account, method, path, **kwargs: dict(self.bridge))
        patcher.start()
        self.addCleanup(patcher.stop)

    def _notifications(self):
        return self.account.message_ids.filtered(lambda message: "prêt à être scanné" in (message.body or ""))

    def test_no_ready_notification_before_the_qr_exists(self):
        self.account._start_bridge_session()
        self.assertEqual(self.account.web_connection_state, "waiting_qr")
        self.assertFalse(self.account.web_qr_code)
        self.assertFalse(self._notifications(), "Pas de « QR prêt » tant qu'il n'y a pas d'image.")

    def test_poll_fetches_qr_without_bridge_callback(self):
        self.account._start_bridge_session()
        self.bridge["qr"] = QR
        result = self.account.web_poll_status()
        self.assertEqual(result, {"state": "waiting_qr", "has_qr": True})
        self.assertEqual(self.account._web_qr_base64(), QR)
        self.assertEqual(len(self._notifications()), 1)
        # Le QR code se renouvelle : il est remplacé sans nouvelle notification.
        self.bridge["qr"] = QR2
        self.account.web_poll_status()
        self.assertEqual(self.account._web_qr_base64(), QR2)
        self.assertEqual(len(self._notifications()), 1)

    def test_poll_detects_connection(self):
        self.account._start_bridge_session()
        self.bridge.update(status="connected", qr=None)
        self.assertEqual(self.account.web_poll_status()["state"], "connected")
        self.assertFalse(self.account.web_qr_code)

    def test_poll_keeps_waiting_while_bridge_recreates_session(self):
        self.account._start_bridge_session()
        self.bridge.update(status="disconnected", qr=None)
        self.assertEqual(self.account.web_poll_status()["state"], "waiting_qr")
