import base64
from unittest.mock import patch

from odoo.tests import HttpCase, TransactionCase, tagged

VOICE = base64.b64encode(b"\x1aE\xdf\xa3 enregistrement webm").decode()


@tagged("post_install", "-at_install")
class TestVoiceMessages(TransactionCase):

    def setUp(self):
        super().setUp()
        self.account = self.env["primetech.whatsapp.account"].create({
            "name": "Compte vocal", "web_bridge_url": "http://127.0.0.1:3010", "web_connection_state": "connected",
        })
        self.conversation = self.env["primetech.whatsapp.conversation"].create({
            "account_id": self.account.id, "phone": "237690000001", "name": "Client vocal",
        })
        self.calls = []

        def fake_request(account, method, path, **kwargs):
            self.calls.append((path, kwargs.get("json") or {}))
            return {"status": "connected", "messages": [{"id": "WAVOICE1"}]}

        patcher = patch.object(type(self.account), "_bridge_request", fake_request)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_recorded_voice_is_sent_as_voice_note(self):
        result = self.env["primetech.whatsapp.conversation"].wa_send(self.conversation.id, files=[{
            "name": "vocal-20261207-101500.webm", "mimetype": "audio/webm", "data": VOICE, "voice": True, "seconds": 7,
        }])
        message = self.env["primetech.whatsapp.message"].browse(result["messages"][0]["id"])
        self.assertEqual(message.message_type, "audio")
        self.assertTrue(message.is_voice)
        self.assertEqual(message.audio_seconds, 7)
        self.assertEqual(message.state, "sent")
        path, payload = next(call for call in self.calls if call[0].endswith("/send/media"))
        self.assertTrue(payload["ptt"], "Le connecteur reçoit la consigne « message vocal ».")
        self.assertEqual(payload["mimetype"], "audio/webm")
        self.assertEqual(result["messages"][0]["is_voice"], True)
        self.assertEqual(self.conversation.last_message_preview, "Vous : 🎤 Message vocal")

    def test_audio_file_stays_a_regular_audio(self):
        self.env["primetech.whatsapp.conversation"].wa_send(self.conversation.id, files=[{
            "name": "annonce.mp3", "mimetype": "audio/mpeg", "data": VOICE,
        }])
        payload = next(call[1] for call in self.calls if call[0].endswith("/send/media"))
        self.assertFalse(payload["ptt"])

    def test_received_voice_note(self):
        message = self.env["primetech.whatsapp.message"].receive_from_bridge(self.account, {
            "jid": "237690000001@s.whatsapp.net", "phone": "237690000001", "name": "Client vocal",
        }, {
            "id": "INCOMINGVOICE", "type": "audio", "text": "", "timestamp": 1796630400,
            "media": {"mimetype": "audio/ogg; codecs=opus", "filename": "audio-1.ogg", "ptt": True, "seconds": 12,
                      "data": base64.b64encode(b"OggS...").decode()},
        })
        self.assertTrue(message.is_voice)
        self.assertEqual(message.audio_seconds, 12)
        self.assertEqual(message.attachment_id.mimetype, "audio/ogg; codecs=opus")
        self.assertEqual(message._wa_format()["seconds"], 12)
        self.assertIn("Message vocal", message.conversation_id.last_message_preview)


@tagged("post_install", "-at_install")
class TestVoiceInterface(HttpCase):

    def test_inbox_shows_mic_and_voice_bubble(self):
        admin = self.env.ref("base.user_admin")
        admin.groups_id = [(4, self.env.ref("primetech_whatsapp_connect.group_primetech_whatsapp_manager").id)]
        account = self.env["primetech.whatsapp.account"].create({
            "name": "Compte interface", "web_bridge_url": "http://127.0.0.1:3010", "web_connection_state": "connected",
            "default_user_ids": [(4, admin.id)],
        })
        conversation = self.env["primetech.whatsapp.conversation"].create({
            "account_id": account.id, "phone": "237690000002", "name": "Contact vocal",
        })
        message = self.env["primetech.whatsapp.message"].create({
            "conversation_id": conversation.id, "direction": "incoming", "state": "received",
            "message_type": "audio", "is_voice": True, "audio_seconds": 65,
        })
        message.attachment_id = self.env["ir.attachment"].create({
            "name": "vocal.ogg", "raw": b"OggS", "mimetype": "audio/ogg", "res_model": message._name, "res_id": message.id,
        })
        with patch.object(type(account), "_bridge_request", lambda acc, method, path, **kw: {"status": "connected", "chats": [], "messages": []}):
            self.start_tour("/odoo/action-primetech_whatsapp_connect.primetech_whatsapp_inbox_action",
                            "primetech_whatsapp_voice_ui", login="admin")
