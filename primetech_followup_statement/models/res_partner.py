from odoo import fields, models


class ResPartner(models.Model):
    _inherit = "res.partner"

    followup_reminder_1_done = fields.Boolean(string="1", copy=False, tracking=True)
    followup_reminder_2_done = fields.Boolean(string="2", copy=False, tracking=True)
    followup_reminder_3_done = fields.Boolean(string="3", copy=False, tracking=True)
    followup_reminder_4_done = fields.Boolean(string="4", copy=False, tracking=True)
    followup_reminder_5_done = fields.Boolean(string="5", copy=False, tracking=True)
    followup_reminder_6_done = fields.Boolean(string="6", copy=False, tracking=True)

    def action_followup_print_statement(self):
        """Le bouton « Imprimer les relevés » ouvre d'abord le choix du ton du courrier."""
        partners = self._statement_partners("customer")
        return {
            "type": "ir.actions.act_window",
            "name": "Imprimer le relevé de compte",
            "res_model": "primetech.statement.print.wizard",
            "view_mode": "form",
            "views": [[False, "form"]],
            "target": "new",
            "context": {"default_partner_ids": partners.ids},
        }
