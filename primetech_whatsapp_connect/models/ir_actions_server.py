from odoo import _, api, fields, models
from odoo.exceptions import ValidationError


class IrActionsServer(models.Model):
    """Action « Envoyer un message WhatsApp », utilisable avec tous les déclencheurs des
    règles d'automatisation (création, état, étape, date, archivage, message reçu…)."""
    _inherit = "ir.actions.server"

    state = fields.Selection(selection_add=[("primetech_whatsapp", "Envoyer un message WhatsApp")],
                             ondelete={"primetech_whatsapp": "cascade"})
    wa_account_id = fields.Many2one(
        "primetech.whatsapp.account", string="Compte WhatsApp",
        help="Laisser vide pour utiliser le compte d'envoi de la société du document "
             "(case « Compte d'envoi » sur la fiche du compte). Les messages ne partent que de ce compte.")
    wa_partner_field_id = fields.Many2one(
        "ir.model.fields", string="Destinataire",
        domain="[('model_id', '=', model_id), ('ttype', '=', 'many2one'), ('relation', '=', 'res.partner')]",
        help="Champ contact du document qui reçoit le message (Client, Contact…). "
             "Sur une fiche contact, c'est le contact lui-même.")
    wa_body = fields.Text(
        string="Message WhatsApp",
        help="Variables : {partenaire}, {document}, {montant}, {date}, {societe}, {lien}, {utilisateur}, "
             "et tout champ du document avec {champ.nom_du_champ} (ex. {champ.user_id.name}).")
    wa_report_id = fields.Many2one(
        "ir.actions.report", string="Joindre le PDF",
        domain="[('model', '=', model_name), ('report_type', '=', 'qweb-pdf')]")
    wa_delay_minutes = fields.Integer(string="Délai d'envoi (minutes)", default=0,
                                      help="Envoi différé après le déclenchement (0 = dès que possible).")

    # Odoo 18 : pas d'avertissements calculés sur l'action (_get_warning_messages arrive en 19) ; le message
    # est obligatoire dans le formulaire et vérifié ici. Le nom automatique de l'action (règles
    # d'automatisation) reprend déjà le libellé du type « Envoyer un message WhatsApp ».
    @api.constrains("state", "wa_body")
    def _check_wa_body(self):
        for action in self:
            if action.state == "primetech_whatsapp" and not (action.wa_body or "").strip():
                raise ValidationError(_("Saisissez le message WhatsApp à envoyer."))

    def _run_action_primetech_whatsapp_multi(self, eval_context=None):
        records = eval_context.get("records") or eval_context.get("record")
        if not records:
            return False
        # Le message passe par la file d'envoi : le document est validé même si WhatsApp est indisponible.
        self.env["primetech.whatsapp.automation"].schedule_from_action(self, records)
        return False
