from unittest import SkipTest

from odoo.exceptions import UserError
from odoo.tests import TransactionCase, new_test_user, tagged


@tagged("post_install", "-at_install")
class TestWhatsAppAccountChoice(TransactionCase):
    """Relance par WhatsApp : le compte d'envoi se choisit parmi les comptes accessibles à l'utilisateur."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        if "primetech.whatsapp.account" not in cls.env:
            raise SkipTest("WhatsApp n'est pas installé")
        cls.user = new_test_user(
            cls.env, login="relance_wa", groups="account.group_account_user,"
                                                "primetech_whatsapp_connect.group_primetech_whatsapp_user")
        cls.other_user = new_test_user(
            cls.env, login="autre_wa", groups="primetech_whatsapp_connect.group_primetech_whatsapp_user")
        Account = cls.env["primetech.whatsapp.account"]
        Account.search([]).write({"active": False})
        cls.shop = Account.create({"name": "Boutique", "default_user_ids": [(6, 0, cls.user.ids)]})
        cls.office = Account.create({"name": "Bureau", "default_user_ids": [(6, 0, cls.user.ids)]})
        cls.private = Account.create({"name": "Direction", "default_user_ids": [(6, 0, cls.other_user.ids)]})
        cls.office.is_default_sender = True
        cls.partner = cls.env["res.partner"].create({"name": "Client WhatsApp", "mobile": "690000001"})

    def _wizard(self):
        return self.env["followup.send"].with_user(self.user).create({
            "partner_ids": [(6, 0, self.partner.ids)], "channel": "whatsapp",
        })

    def test_several_accounts_are_offered(self):
        wizard = self._wizard()
        self.assertEqual(wizard.whatsapp_account_count, 2, "le compte d'un autre utilisateur n'est pas proposé")
        offered = {value for value, _label in wizard._get_whatsapp_account_selection()}
        self.assertEqual(offered, {str(self.shop.id), str(self.office.id)})
        self.assertEqual(wizard._whatsapp_sender(), self.office, "le compte d'envoi de la société par défaut")
        wizard.whatsapp_account = str(self.shop.id)
        self.assertEqual(wizard._whatsapp_sender(), self.shop)

    def test_single_account_is_used_directly(self):
        self.office.default_user_ids = [(6, 0, self.other_user.ids)]
        wizard = self._wizard()
        self.assertEqual(wizard.whatsapp_account_count, 1, "pas de choix à faire")
        self.assertEqual(wizard.whatsapp_account, str(self.shop.id))
        self.assertEqual(wizard._whatsapp_sender(), self.shop)

    def test_forbidden_account_is_refused(self):
        wizard = self._wizard()
        # valeur forgée (appel direct) : le compte d'un autre utilisateur n'est jamais retenu
        wizard.flush_recordset()
        wizard.env.cr.execute("UPDATE followup_send SET whatsapp_account = %s WHERE id = %s",
                              (str(self.private.id), wizard.id))
        wizard.invalidate_recordset(["whatsapp_account"])
        self.assertFalse(wizard._whatsapp_sender())
        with self.assertRaises(UserError):
            wizard._send_whatsapp(self.partner)

    def test_no_account(self):
        (self.shop | self.office).default_user_ids = [(6, 0, self.other_user.ids)]
        wizard = self._wizard()
        self.assertEqual(wizard.whatsapp_account_count, 0)
        self.assertIn("aucun compte WhatsApp", wizard.warning)
