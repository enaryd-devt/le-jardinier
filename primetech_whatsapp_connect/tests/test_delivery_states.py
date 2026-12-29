from datetime import datetime, timedelta
from unittest.mock import patch

from odoo import fields
from odoo.tests import TransactionCase, tagged


@tagged("post_install", "-at_install")
class TestDeliveryStates(TransactionCase):
    """Anciens messages envoyés : l'état de livraison (envoyé, distribué, lu) est conservé."""

    def setUp(self):
        super().setUp()
        self.account = self.env["primetech.whatsapp.account"].create({
            "name": "Compte états", "web_bridge_url": "http://127.0.0.1:3010", "web_connection_state": "connected",
        })
        self.history = [
            {"id": "OUTREAD", "type": "text", "text": "Facture envoyée", "from_me": True, "state": "read", "timestamp": 1796000000},
            {"id": "OUTDELIV", "type": "text", "text": "Relance", "from_me": True, "state": "delivered", "timestamp": 1796000100},
            {"id": "OUTSENT", "type": "text", "text": "Bonjour", "from_me": True, "timestamp": 1796000200},
            {"id": "IN1", "type": "text", "text": "Merci", "from_me": False, "timestamp": 1796000300},
        ]
        self.calls = []

        def fake_request(account, method, path, **kwargs):
            self.calls.append((method, path, kwargs.get("json")))
            if path.endswith("/chats"):
                return {"chats": [{"jid": "237690000004@s.whatsapp.net", "phone": "237690000004", "name": "Client états"}]}
            if path.endswith("/messages"):
                return {"messages": self.history}
            return {"status": "connected"}

        patcher = patch.object(type(self.account), "_bridge_request", fake_request)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.Message = self.env["primetech.whatsapp.message"]

    def _state(self, external_id):
        return self.Message.search([("external_id", "=", external_id)]).state

    def test_import_keeps_delivery_states(self):
        self.account._sync_from_bridge()
        self.assertEqual(self._state("OUTREAD"), "read")
        self.assertEqual(self._state("OUTDELIV"), "delivered")
        self.assertEqual(self._state("OUTSENT"), "sent")
        self.assertEqual(self._state("IN1"), "received")

    def test_resync_upgrades_but_never_downgrades(self):
        self.account._sync_from_bridge()
        self.history[2]["state"] = "read"       # Bonjour : lu depuis
        self.history[0]["state"] = "delivered"  # état plus ancien renvoyé : ignoré
        self.account._sync_from_bridge()
        self.assertEqual(self._state("OUTSENT"), "read")
        self.assertEqual(self._state("OUTREAD"), "read")

    def test_opening_old_conversation_requests_history(self):
        self.account._sync_from_bridge()
        conversation = self.Message.search([("external_id", "=", "OUTSENT")]).conversation_id
        self.Message.search([("external_id", "=", "OUTSENT")]).date = fields.Datetime.now() - timedelta(hours=2)
        self.calls.clear()
        self.env["primetech.whatsapp.conversation"].wa_messages(conversation.id)
        refresh = [call for call in self.calls if call[1].endswith("/history/refresh")]
        self.assertEqual(refresh[0][2], {"jid": "237690000004@s.whatsapp.net"})

    def test_recent_conversation_does_not_request_history(self):
        self.history = [{"id": "NOW", "type": "text", "text": "Tout de suite", "from_me": True,
                         "timestamp": int(datetime.now().timestamp())}]
        self.account._sync_from_bridge()
        conversation = self.Message.search([("external_id", "=", "NOW")]).conversation_id
        self.calls.clear()
        self.env["primetech.whatsapp.conversation"].wa_messages(conversation.id)
        self.assertFalse([call for call in self.calls if call[1].endswith("/history/refresh")])
