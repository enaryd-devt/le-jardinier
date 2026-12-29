from odoo.tests import TransactionCase, tagged


@tagged("post_install", "-at_install")
class TestSenderAccount(TransactionCase):
    """Plusieurs comptes actifs : les envois planifiés et automatiques partent du seul compte d'envoi."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.company = cls.env["res.company"].create({"name": "Société WhatsApp test"})
        cls.env = cls.env(context=dict(cls.env.context, allowed_company_ids=[cls.company.id]))
        Account = cls.env["primetech.whatsapp.account"]
        cls.first = Account.create({"name": "Compte commercial", "company_id": cls.company.id})
        cls.second = Account.create({"name": "Compte support", "company_id": cls.company.id})
        # Le second compte est connecté, le premier non : avant, les envois partaient du compte connecté.
        cls.second.web_connection_state = "connected"
        wizard = cls.env["primetech.whatsapp.automation.wizard"].create({"preset": "partner_created"})
        cls.rule = wizard._create_rule()

    def _automatic_message(self, name):
        partner = self.env["res.partner"].create({
            "name": name, "phone": "+237 690 00 00 %02d" % (len(name) % 100), "company_id": self.company.id})
        return self.env["primetech.whatsapp.message"].search([
            ("related_document", "=", "res.partner,%s" % partner.id), ("automation_rule_id", "=", self.rule.id)])

    def test_first_account_is_the_sender_and_only_one_per_company(self):
        self.assertTrue(self.first.is_default_sender, "The first account of the company becomes the sender")
        self.assertFalse(self.second.is_default_sender)
        self.second.action_set_default_sender()
        self.assertTrue(self.second.is_default_sender)
        self.assertFalse(self.first.is_default_sender, "Only one sender account per company")

    def test_automatic_messages_leave_only_from_the_sender_account(self):
        message = self._automatic_message("Client automatique")
        self.assertEqual(len(message), 1)
        self.assertEqual(message.account_id, self.first,
                         "The sender account is used even when another account is connected")
        self.second.action_set_default_sender()
        message = self._automatic_message("Autre client automatique")
        self.assertEqual(message.account_id, self.second)

    def test_rule_account_wins_over_the_sender_account(self):
        self.rule.action_server_ids.wa_account_id = self.second
        message = self._automatic_message("Client de la règle")
        self.assertEqual(message.account_id, self.second)

    def test_archived_sender_hands_over_to_the_oldest_active_account(self):
        self.first.is_default_sender = True
        self.first.active = False
        self.assertFalse(self.first.is_default_sender)
        self.assertEqual(self.env["primetech.whatsapp.account"]._default_sender(self.company), self.second)

    def test_quick_send_and_campaign_default_to_the_sender_account(self):
        partner = self.env["res.partner"].create({"name": "Contact", "phone": "690000001", "company_id": self.company.id})
        values = self.env["primetech.whatsapp.composer"].with_context(
            default_res_model="res.partner", default_res_id=partner.id).default_get(["account_id", "res_model", "res_id"])
        self.assertEqual(values["account_id"], self.first.id)
        campaign = self.env["primetech.whatsapp.campaign"].with_company(self.company).create(
            {"name": "Campagne", "body": "Bonjour"})
        self.assertEqual(campaign.account_id, self.first)
