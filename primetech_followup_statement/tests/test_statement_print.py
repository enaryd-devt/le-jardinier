from odoo.fields import Command
from odoo.tests import TransactionCase, tagged


@tagged("post_install", "-at_install")
class TestStatementPrint(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # Odoo 18 : sans mise en page choisie, l'impression ouvre d'abord l'assistant de mise en page
        if not cls.env.company.external_report_layout_id:
            cls.env.company.external_report_layout_id = cls.env.ref("web.external_layout_standard")
        cls.partner =cls.env["res.partner"].create({"name": "Client relevé test"})
        income = cls.env["account.account"].search([("account_type", "=", "income")], limit=1)
        invoice = cls.env["account.move"].create({
            "move_type": "out_invoice",
            "partner_id": cls.partner.id,
            "invoice_date": "2026-01-10",
            "invoice_date_due": "2026-01-10",
            "invoice_line_ids": [Command.create({"name": "Prestation", "quantity": 1, "price_unit": 75000,
                                                 "account_id": income.id, "tax_ids": [Command.clear()]})],
        })
        invoice.action_post()
        cls.report = cls.env.ref("om_account_followup.action_report_customer_statement")

    def test_wizard_print_like_web_client(self):
        """Le client web demande le PDF sans identifiants dans l'adresse : le relevé ne doit pas être vide."""
        wizard = self.env["primetech.statement.print.wizard"].with_context(
            active_model="res.partner", active_ids=self.partner.ids).create({"tone": "firm"})
        action = wizard.action_print()
        self.assertEqual(action["data"]["partner_ids"], self.partner.ids)
        html, _ = self.report._render_qweb_html(self.report, None, data=action["data"])
        html = html.decode()
        self.assertIn("Client relevé test", html)
        self.assertIn("Relance de paiement", html)
        self.assertIn("75", html)

    def test_tones_change_the_letter(self):
        texts = {}
        for tone in ("statement", "courteous", "firm", "formal_notice"):
            html, _ = self.report._render_qweb_html(
                self.report, self.partner.ids, data={"tone": tone, "payment_days": 10})
            texts[tone] = html.decode()
        self.assertIn("simple oubli", texts["courteous"])
        self.assertIn("sous 10 jours", texts["firm"])
        self.assertIn("mettons en demeure", texts["formal_notice"])
        self.assertNotIn("mettons en demeure", texts["courteous"])
        self.assertIn("Relevé de compte", texts["statement"])

    def test_reference_column_summarises_invoice_lines(self):
        from ..models.report_statement import invoice_summary
        move = self.env["account.move"].search([("partner_id", "=", self.partner.id)], limit=1)
        self.assertEqual(invoice_summary(move), "Prestation")
        income = move.invoice_line_ids.account_id
        move.button_draft()
        move.write({"invoice_line_ids": [
            Command.create({"name": "[HEB] Hébergement annuel de la base Odoo\nDétail : serveur dédié",
                            "quantity": 1, "price_unit": 10, "account_id": income.id}),
            Command.create({"name": "Formation des utilisateurs", "quantity": 1, "price_unit": 10,
                            "account_id": income.id}),
            Command.create({"name": "Maintenance", "quantity": 1, "price_unit": 10, "account_id": income.id}),
        ]})
        summary = invoice_summary(move)
        self.assertTrue(summary.startswith("Prestation ; Hébergement annuel"), summary)
        self.assertIn("(+2 autres)", summary)
        self.assertNotIn("[HEB]", summary)
        self.assertNotIn("Détail", summary)

    def test_summary_shows_billed_period(self):
        from ..models.report_statement import invoice_summary
        move = self.env["account.move"].search([("partner_id", "=", self.partner.id)], limit=1)
        income = move.invoice_line_ids.account_id
        move.button_draft()
        move.invoice_line_ids.unlink()
        move.write({"invoice_line_ids": [
            Command.create({"name": "Contrat CT-01 — Mensuel\nPériode facturée : du 01/03/2026 au 31/03/2026",
                            "quantity": 1, "price_unit": 10, "account_id": income.id}),
            Command.create({"name": "Option sauvegarde 2026-04-01 au 2026-04-30",
                            "quantity": 1, "price_unit": 10, "account_id": income.id}),
        ]})
        summary = invoice_summary(move)
        self.assertTrue(summary.startswith("Contrat CT-01 — Mensuel"), summary)
        self.assertTrue(summary.endswith("· du 01/03/2026 au 30/04/2026"), summary)

    def test_default_tone_is_courteous(self):
        html, _ = self.report._render_qweb_html(self.report, self.partner.ids)
        self.assertIn("Rappel de paiement", html.decode())
