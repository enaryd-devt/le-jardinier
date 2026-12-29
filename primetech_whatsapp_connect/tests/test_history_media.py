import base64
from unittest.mock import patch

from odoo.tests import TransactionCase, tagged

PHOTO = base64.b64encode(b"\xff\xd8\xff photo").decode()


@tagged("post_install", "-at_install")
class TestHistoryMedia(TransactionCase):
    """Anciennes conversations : les fichiers des messages importés sont récupérés après coup."""

    def setUp(self):
        super().setUp()
        self.account = self.env["primetech.whatsapp.account"].create({
            "name": "Compte historique", "web_bridge_url": "http://127.0.0.1:3010", "web_connection_state": "connected",
        })
        self.bridge = {}
        self.calls = []

        def fake_request(account, method, path, **kwargs):
            self.calls.append((path, kwargs.get("params") or {}))
            if path.endswith("/chats"):
                return {"chats": [{"jid": "237690000003@s.whatsapp.net", "phone": "237690000003", "name": "Client historique"}]}
            if path.endswith("/messages"):
                return {"messages": [
                    {"id": "OLDTEXT", "type": "text", "text": "Bonjour", "timestamp": 1796000000},
                    {"id": "OLDPHOTO", "type": "image", "text": "", "timestamp": 1796000100,
                     "media": {"mimetype": "image/jpeg", "filename": "photo.jpg", "size": 1200}},
                    {"id": "OLDVOICE", "type": "audio", "text": "", "timestamp": 1796000200,
                     "media": {"mimetype": "audio/ogg; codecs=opus", "filename": "vocal.ogg", "ptt": True, "seconds": 9}},
                ]}
            if path.endswith("/media"):
                return self.bridge.get(kwargs["params"]["message_id"], {"status": "unknown", "error": "Absent"})
            return {"status": "connected"}

        patcher = patch.object(type(self.account), "_bridge_request", fake_request)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.account._sync_from_bridge()
        Message = self.env["primetech.whatsapp.message"]
        self.text = Message.search([("external_id", "=", "OLDTEXT")])
        self.photo = Message.search([("external_id", "=", "OLDPHOTO")])
        self.voice = Message.search([("external_id", "=", "OLDVOICE")])

    def test_imported_media_messages_are_marked_to_fetch(self):
        self.assertFalse(self.text.media_pending)
        self.assertTrue(self.photo.media_pending)
        self.assertTrue(self.voice.media_pending)
        self.assertTrue(self.voice.is_voice)
        self.assertEqual(self.voice.audio_seconds, 9)

    def test_fetch_media_attaches_the_file(self):
        self.bridge["OLDPHOTO"] = {"status": "ok", "media": {"mimetype": "image/jpeg", "filename": "photo.jpg", "data": PHOTO}}
        result = self.env["primetech.whatsapp.message"].wa_fetch_media(self.photo.ids)
        self.assertFalse(self.photo.media_pending)
        self.assertEqual(self.photo.attachment_id.name, "photo.jpg")
        self.assertEqual(bytes(self.photo.attachment_id.raw), base64.b64decode(PHOTO))
        self.assertFalse(result[0]["media_pending"])
        self.assertEqual(result[0]["attachment"]["mimetype"], "image/jpeg")
        params = next(params for path, params in self.calls if path.endswith("/media"))
        self.assertEqual(params, {"jid": "237690000003@s.whatsapp.net", "message_id": "OLDPHOTO"})

    def test_history_requested_keeps_waiting_then_unavailable_is_reported(self):
        self.bridge["OLDVOICE"] = {"status": "requested"}
        self.assertEqual(self.voice._fetch_media(), self.voice)
        self.assertTrue(self.voice.media_pending)
        self.bridge["OLDVOICE"] = {"status": "failed", "error": "Fichier indisponible chez WhatsApp (410)."}
        self.voice._fetch_media()
        self.assertFalse(self.voice.media_pending)
        self.assertIn("410", self.voice.media_error)
        self.assertEqual(self.voice._wa_format()["media_error"], self.voice.media_error)

    def test_cron_fetches_pending_files(self):
        self.bridge["OLDPHOTO"] = {"status": "ok", "media": {"mimetype": "image/jpeg", "filename": "photo.jpg", "data": PHOTO}}
        self.bridge["OLDVOICE"] = {"status": "ok", "media": {"mimetype": "audio/ogg", "filename": "vocal.ogg", "data": PHOTO, "ptt": True}}
        with patch.object(self.env.cr, "commit"):
            self.env["primetech.whatsapp.message"]._cron_fetch_pending_media()
        self.assertTrue(self.photo.attachment_id)
        self.assertTrue(self.voice.attachment_id)
        self.assertFalse(self.env["primetech.whatsapp.message"].search_count(
            [("media_pending", "=", True), ("account_id", "=", self.account.id)]))
