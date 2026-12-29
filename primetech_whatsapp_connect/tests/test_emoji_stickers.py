import base64
from unittest.mock import patch

from odoo.exceptions import UserError
from odoo.tests import HttpCase, TransactionCase, tagged

WEBP = base64.b64encode(b"RIFF\x00\x00\x00\x00WEBPVP8 autocollant").decode()
PNG = base64.b64encode(b"\x89PNG\r\n\x1a\n image").decode()


def bridge_stub(calls):
    def fake_request(account, method, path, **kwargs):
        calls.append((path, kwargs.get("json") or {}))
        return {"status": "connected", "messages": [{"id": "WASTICKER%s" % len(calls)}], "chats": []}
    return fake_request


@tagged("post_install", "-at_install")
class TestEmojiStickers(TransactionCase):

    def setUp(self):
        super().setUp()
        Account = self.env["primetech.whatsapp.account"]
        self.account = Account.create({"name": "Compte autocollants", "web_bridge_url": "http://127.0.0.1:3010",
                                       "web_connection_state": "connected"})
        self.other = Account.create({"name": "Autre compte", "web_bridge_url": "http://127.0.0.1:3011",
                                     "web_connection_state": "connected"})
        Conversation = self.env["primetech.whatsapp.conversation"]
        self.conversation = Conversation.create({"account_id": self.account.id, "phone": "237690000005"})
        self.foreign = Conversation.create({"account_id": self.other.id, "phone": "237690000006"})
        self.calls = []
        patcher = patch.object(type(self.account), "_bridge_request", bridge_stub(self.calls))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.Conversation = Conversation

    def _received_sticker(self, conversation, data=WEBP):
        message = self.env["primetech.whatsapp.message"].create({
            "conversation_id": conversation.id, "direction": "incoming", "state": "received", "message_type": "sticker",
        })
        message.attachment_id = self.env["ir.attachment"].create({
            "name": "autocollant.webp", "raw": base64.b64decode(data), "mimetype": "image/webp",
            "res_model": message._name, "res_id": message.id,
        })
        return message

    def test_emoji_text_is_sent_as_is(self):
        self.Conversation.wa_send(self.conversation.id, body="Merci 🙏😀")
        payload = next(call[1] for call in self.calls if call[0].endswith("/send/text"))
        self.assertEqual(payload["body"], "Merci 🙏😀")

    def test_image_sent_as_sticker(self):
        result = self.Conversation.wa_send(self.conversation.id, files=[{
            "name": "logo.png", "mimetype": "image/png", "data": PNG, "sticker": True,
        }])
        self.assertEqual(result["messages"][0]["type"], "sticker")
        payload = next(call[1] for call in self.calls if call[0].endswith("/send/media"))
        self.assertTrue(payload["sticker"])
        self.assertFalse(payload["ptt"])

    def test_library_is_deduplicated_and_per_account(self):
        first = self._received_sticker(self.conversation)
        self._received_sticker(self.conversation)  # même autocollant reçu deux fois
        self._received_sticker(self.foreign)
        library = self.Conversation.wa_stickers(self.conversation.id)
        self.assertEqual(len(library), 1)
        self.assertEqual(library[0]["url"], "/web/image/%s" % library[0]["id"])
        result = self.Conversation.wa_send_sticker(self.conversation.id, first.attachment_id.id)
        sent = self.env["primetech.whatsapp.message"].browse(result["messages"][0]["id"])
        self.assertEqual(sent.message_type, "sticker")
        self.assertNotEqual(sent.attachment_id, first.attachment_id, "L'autocollant est copié pour le nouveau message.")
        payload = [call[1] for call in self.calls if call[0].endswith("/send/media")][-1]
        self.assertTrue(payload["sticker"])

    def test_stickers_imported_from_connected_account(self):
        own = self._received_sticker(self.conversation, PNG)
        account_sticker = base64.b64encode(b"RIFF\x00\x00\x00\x00WEBPVP8 favori du telephone").decode()
        requests_made = []

        def fake_request(account, method, path, **kwargs):
            requests_made.append((path, kwargs.get("params") or {}))
            if path.endswith("/stickers"):
                known = set(filter(None, (kwargs.get("params") or {}).get("known", "").split(",")))
                stickers = [{"key": "FAV1", "favorite": True, "mimetype": "image/webp", "data": account_sticker},
                            {"key": "DUP", "favorite": False, "mimetype": "image/webp", "data": WEBP}]
                return {"keys": ["FAV1", "DUP"], "stickers": [s for s in stickers if s["key"] not in known]}
            return {"status": "connected", "messages": [{"id": "WASENT"}], "chats": []}

        with patch.object(type(self.account), "_bridge_request", fake_request):
            library = self.Conversation.wa_stickers(self.conversation.id)
            # Deuxième ouverture : rien n'est retéléchargé.
            self.Conversation.wa_stickers(self.conversation.id)
            imported = self.account._account_sticker_attachments()
            self.assertEqual(len(imported), 2)
            favorite = imported.filtered(lambda a: a.description == "wa_sticker:FAV1")
            self.assertEqual(library[0]["id"], favorite.id, "Les autocollants du compte passent en premier.")
            self.assertIn(own.attachment_id.id, [s["id"] for s in library])
            self.assertEqual(requests_made[-1][1]["known"], "DUP,FAV1")
            self.Conversation.wa_send_sticker(self.conversation.id, favorite.id)
        self.assertEqual(len(self.other._account_sticker_attachments()), 0, "Import propre à chaque compte.")

    def test_account_stickers_are_not_shared_between_accounts(self):
        attachment = self.env["ir.attachment"].create({
            "name": "autocollant-whatsapp.webp", "raw": base64.b64decode(WEBP), "mimetype": "image/webp",
            "res_model": self.other._name, "res_id": self.other.id, "description": "wa_sticker:AUTRE",
        })
        with self.assertRaises(UserError):
            self.Conversation.wa_send_sticker(self.conversation.id, attachment.id)

    def test_sticker_of_another_account_is_refused(self):
        foreign = self._received_sticker(self.foreign)
        with self.assertRaises(UserError):
            self.Conversation.wa_send_sticker(self.conversation.id, foreign.attachment_id.id)


@tagged("post_install", "-at_install")
class TestEmojiStickersInterface(HttpCase):

    def test_emoji_picker_and_sticker_panel(self):
        admin = self.env.ref("base.user_admin")
        admin.groups_id = [(4, self.env.ref("primetech_whatsapp_connect.group_primetech_whatsapp_manager").id)]
        account = self.env["primetech.whatsapp.account"].create({
            "name": "Compte UI autocollants", "web_bridge_url": "http://127.0.0.1:3010",
            "web_connection_state": "connected", "default_user_ids": [(4, admin.id)],
        })
        conversation = self.env["primetech.whatsapp.conversation"].create({"account_id": account.id, "phone": "237690000007"})
        message = self.env["primetech.whatsapp.message"].create({
            "conversation_id": conversation.id, "direction": "incoming", "state": "received", "message_type": "sticker",
        })
        message.attachment_id = self.env["ir.attachment"].create({
            "name": "autocollant.webp", "raw": base64.b64decode(WEBP), "mimetype": "image/webp",
            "res_model": message._name, "res_id": message.id,
        })
        calls = []
        with patch.object(type(account), "_bridge_request", bridge_stub(calls)):
            self.start_tour("/odoo/action-primetech_whatsapp_connect.primetech_whatsapp_inbox_action",
                            "primetech_whatsapp_emoji_stickers", login="admin")
        self.assertTrue([call for call in calls if call[0].endswith("/send/media") and call[1].get("sticker")],
                        "L'autocollant choisi dans le panneau est envoyé.")
