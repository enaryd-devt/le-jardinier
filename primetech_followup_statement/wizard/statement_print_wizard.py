from odoo import api, fields, models
from odoo.exceptions import UserError

from ..models.statement_letter import DEFAULT_TONE, TONES


class StatementPrintWizard(models.TransientModel):
    _name = "primetech.statement.print.wizard"
    _description = "Impression du relevé client"

    partner_ids = fields.Many2many("res.partner", string="Clients", required=True)
    tone = fields.Selection(TONES, string="Ton du courrier", default=DEFAULT_TONE, required=True)
    payment_days = fields.Integer(string="Délai de paiement accordé (jours)", default=8)

    @api.model
    def default_get(self, fields_list):
        values = super().default_get(fields_list)
        context = self.env.context
        if "partner_ids" in fields_list and not values.get("partner_ids") \
                and context.get("active_model") == "res.partner":
            values["partner_ids"] = [fields.Command.set(context.get("active_ids") or [])]
        return values

    def action_print(self):
        self.ensure_one()
        if self.payment_days < 1:
            raise UserError("Le délai de paiement doit être d'au moins un jour.")
        partners = self.partner_ids._statement_partners("customer")
        label = dict(TONES)[self.tone]
        for partner in partners:
            partner._followup_message_post(body=f"Relevé imprimé — ton : {label}.")
        report = self.env.ref("om_account_followup.action_report_customer_statement")
        # Avec « data », le client web télécharge le PDF sans les identifiants dans l'adresse :
        # ils sont donc transmis aussi dans « data » (voir report_statement._get_report_values).
        action = report.report_action(partners, data={
            "tone": self.tone, "payment_days": self.payment_days, "partner_ids": partners.ids,
        })
        action["close_on_report_download"] = True
        return action
