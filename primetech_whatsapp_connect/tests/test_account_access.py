from unittest.mock import patch

from odoo.exceptions import AccessError
from odoo.tests import TransactionCase, new_test_user, tagged


@tagged("post_install", "-at_install")
class TestAccountAccess(TransactionCase):
    """Chaque utilisateur ajoute, connecte et reconnecte ses propres comptes ; il ne voit que ses comptes,
    ceux qui lui sont partagés et les comptes de la société ; l'administrateur voit et configure tout."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        user_group = "primetech_whatsapp_connect.group_primetech_whatsapp_user"
        cls.alice = new_test_user(cls.env, "wa_alice", groups=user_group, name="Alice")
        cls.bob = new_test_user(cls.env, "wa_bob", groups=user_group, name="Bob")
        cls.admin = new_test_user(cls.env, "wa_admin", groups="primetech_whatsapp_connect.group_primetech_whatsapp_manager",
                                  name="Admin WhatsApp")
        Account = cls.env["primetech.whatsapp.account"]
        cls.company_account = Account.create({"name": "Compte de la société", "web_bridge_url": "http://127.0.0.1:3010"})
        cls.alice_account = Account.with_user(cls.alice).create({"name": "WhatsApp d'Alice"})
        cls.conversation = cls.env["primetech.whatsapp.conversation"].create({
            "account_id": cls.alice_account.id, "phone": "237690000001", "name": "Client d'Alice"})

    def setUp(self):
        super().setUp()
        self.calls = []

        def bridge(account, method, path, **kwargs):
            self.calls.append((method, path))
            if method == "GET":
                return {"status": "connected", "receive_blocked": False}
            return {"status": "waiting_qr", "qr": None}

        patcher = patch.object(type(self.env["primetech.whatsapp.account"]), "_bridge_request", bridge)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _visible(self, user):
        return self.env["primetech.whatsapp.account"].with_user(user).search([])

    def test_user_owns_the_account_he_adds(self):
        self.assertEqual(self.alice_account.user_id, self.alice)
        self.assertTrue(self.alice_account.with_user(self.alice).can_manage)
        self.assertFalse(self.alice_account.is_default_sender,
                         "A personal account never sends the company's automatic messages")
        sender = self.env["primetech.whatsapp.account"]._default_sender()
        self.assertTrue(sender, "The company keeps a sender account")
        self.assertFalse(sender.user_id, "The company sender is never a personal account")

    def test_user_sees_own_shared_and_company_accounts_only(self):
        self.assertIn(self.alice_account, self._visible(self.alice))
        self.assertIn(self.company_account, self._visible(self.bob))
        self.assertNotIn(self.alice_account, self._visible(self.bob))
        Conversation = self.env["primetech.whatsapp.conversation"]
        self.assertFalse(Conversation.with_user(self.bob).search([("id", "=", self.conversation.id)]))
        self.alice_account.with_user(self.alice).write({"default_user_ids": [(4, self.bob.id)]})
        self.assertIn(self.alice_account, self._visible(self.bob))
        self.assertTrue(Conversation.with_user(self.bob).search([("id", "=", self.conversation.id)]))

    def test_shared_user_converses_but_cannot_configure_or_reconnect(self):
        self.alice_account.write({"default_user_ids": [(4, self.bob.id)]})
        account = self.alice_account.with_user(self.bob)
        self.assertFalse(account.can_manage)
        with self.assertRaises(AccessError):
            account.write({"name": "Renommé par Bob"})
        with self.assertRaises(AccessError):
            account.wa_reconnect()
        with self.assertRaises(AccessError):
            self.company_account.with_user(self.bob).wa_reconnect()

    def test_owner_cannot_change_technical_settings(self):
        account = self.alice_account.with_user(self.alice)
        account.write({"name": "Commercial Alice", "default_country_code": "33"})
        with self.assertRaises(AccessError):
            account.write({"web_bridge_url": "http://example.com"})
        with self.assertRaises(AccessError):
            account.write({"user_id": self.bob.id})

    def test_owner_reconnects_with_a_new_qr(self):
        self.alice_account.sudo().write({"web_connection_state": "connected"})
        self.alice_account._apply_receive_health(True)
        self.assertTrue(self.alice_account.web_receive_blocked)
        action = self.alice_account.with_user(self.alice).wa_reconnect()
        self.assertEqual(action["res_id"], self.alice_account.id)
        self.assertEqual(action["target"], "new")
        session = "/sessions/%s" % self.alice_account.web_session_id
        self.assertEqual(self.calls[:2], [("DELETE", session), ("POST", "/sessions/start")],
                         "The old link is removed before a new QR code is generated")
        self.assertFalse(self.alice_account.web_receive_blocked)
        self.assertEqual(self.alice_account.web_connection_state, "waiting_qr")

    def test_admin_sees_and_configures_every_account(self):
        self.assertIn(self.alice_account, self._visible(self.admin))
        account = self.alice_account.with_user(self.admin)
        self.assertTrue(account.can_manage)
        account.write({"web_bridge_url": "http://127.0.0.1:3012"})
        account.wa_reconnect()

    def test_receive_health_reported_by_the_bridge(self):
        account = self.alice_account
        account._apply_receive_health(True)
        self.assertTrue(account.web_receive_blocked and account.web_receive_blocked_since)
        self.assertIn("réception bloquée", account.message_ids[:1].body)
        account._apply_receive_health(False)
        self.assertFalse(account.web_receive_blocked or account.web_receive_blocked_since)

    def test_inbox_exposes_account_rights(self):
        result = self.env["primetech.whatsapp.conversation"].with_user(self.alice).wa_inbox(account_id=self.alice_account.id)
        mine = next(acc for acc in result["accounts"] if acc["id"] == self.alice_account.id)
        self.assertTrue(mine["can_manage"])
        self.assertEqual(mine["owner"], "Alice")
        company = next(acc for acc in result["accounts"] if acc["id"] == self.company_account.id)
        self.assertFalse(company["can_manage"])
