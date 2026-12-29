from odoo import _, api, fields, models
from odoo.exceptions import UserError


class WhatsAppComposer(models.TransientModel):
    """Envoi rapide d'un message WhatsApp au partenaire du document affiché (bouton du chatter)."""

    _name = "primetech.whatsapp.composer"
    _description = "Envoyer un message WhatsApp"

    res_model = fields.Char(required=True)
    res_id = fields.Integer(required=True)
    partner_id = fields.Many2one("res.partner", string="Destinataire")
    phone = fields.Char(string="Numéro WhatsApp", required=True)
    account_id = fields.Many2one("primetech.whatsapp.account", string="Compte WhatsApp", required=True)
    body = fields.Text(string="Message")
    report_id = fields.Many2one("ir.actions.report", string="Document PDF",
                                domain="[('model', '=', res_model), ('report_type', '=', 'qweb-pdf')]")
    attach_document = fields.Boolean(string="Joindre le document en PDF")
    scheduled_at = fields.Datetime(string="Planifier l'envoi", help="Laisser vide pour envoyer immédiatement.")

    @api.model
    def default_get(self, fields_list):
        values = super().default_get(fields_list)
        model, res_id = values.get("res_model"), values.get("res_id")
        if not model or not res_id:
            return values
        record = self.env[model].browse(res_id).exists()
        if not record:
            return values
        record.check_access("read")
        partner = record if model == "res.partner" else (record.partner_id if "partner_id" in record._fields else False)
        if model == "res.users":
            partner = record.partner_id
        if partner:
            values["partner_id"] = partner.id
            values["phone"] = (partner.mobile if "mobile" in partner._fields else False) or partner.phone
        company = getattr(record, "company_id", False) or self.env.company
        # Compte d'envoi de la société (modifiable dans la fenêtre), jamais « le premier connecté ».
        values["account_id"] = self.env["primetech.whatsapp.account"]._default_sender(company).id
        report = self.env["ir.actions.report"].search(
            [("model", "=", model), ("report_type", "=", "qweb-pdf")], order="id", limit=1)
        values["report_id"] = report.id
        values["attach_document"] = bool(report) and model != "res.partner"
        greeting = _("Bonjour %s,", partner.name) if partner else _("Bonjour,")
        values["body"] = greeting + ("\n\n%s" % record.display_name if model != "res.partner" else "\n\n")
        return values

    def action_send(self):
        self.ensure_one()
        if not self.body and not self.attach_document:
            raise UserError(_("Saisissez un message ou joignez le document."))
        record = self.env[self.res_model].browse(self.res_id)
        conversation = self.env["primetech.whatsapp.conversation"].find_or_create(self.account_id, self.phone, self.partner_id)
        scheduled = self.scheduled_at and self.scheduled_at > fields.Datetime.now()
        message = self.env["primetech.whatsapp.message"].create({
            "conversation_id": conversation.id, "direction": "outgoing", "body": self.body or "",
            "message_type": "document" if self.attach_document else "text",
            "related_document": "%s,%s" % (record._name, record.id),
            "report_ref": (self.report_id.get_external_id().get(self.report_id.id) or str(self.report_id.id)) if self.attach_document and self.report_id else False,
            "scheduled_at": self.scheduled_at if scheduled else False,
            "state": "scheduled" if scheduled else "draft", "user_id": self.env.uid,
        })
        if not scheduled:
            message._send()
            if message.state == "failed":
                raise UserError(_("Le message n'a pas pu être envoyé : %s") % message.error_message)
        if hasattr(record, "message_post"):
            record.message_post(body=_("Message WhatsApp %s à %s : %s") % (
                _("planifié") if scheduled else _("envoyé"), self.partner_id.display_name or self.phone, self.body or ""))
        return {
            "type": "ir.actions.client", "tag": "display_notification",
            "params": {
                "title": _("WhatsApp"), "type": "success",
                "message": _("Message planifié.") if scheduled else _("Message envoyé."),
                "next": {"type": "ir.actions.act_window_close"},
            },
        }
