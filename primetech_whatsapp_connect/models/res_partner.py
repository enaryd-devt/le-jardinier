from odoo import _, models
from odoo.exceptions import UserError


class ResPartner(models.Model):
    _inherit = "res.partner"

    def action_open_whatsapp_chat(self):
        self.ensure_one()
        phone = (self.mobile if "mobile" in self._fields else False) or self.phone
        if not phone:
            raise UserError(_("Renseignez un numero de mobile ou de telephone pour ouvrir une conversation WhatsApp."))
        account = self.env["primetech.whatsapp.account"]._default_sender(self.company_id or self.env.company)
        if not account:
            raise UserError(_("Aucun compte WhatsApp actif n'est disponible pour cette société."))
        conversation = self.env["primetech.whatsapp.conversation"].find_or_create(account, phone, self)
        return conversation.action_open_inbox()
