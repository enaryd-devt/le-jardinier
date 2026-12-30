from odoo import _, api, fields, models
from odoo.exceptions import UserError


class FollowupSend(models.TransientModel):
    _inherit = "followup.send"

    channel = fields.Selection(
        selection="_get_channel_selection", string="Canal d'envoi", default="email", required=True,
    )
    whatsapp_available = fields.Boolean(compute="_compute_whatsapp_options")
    # Le module ne dépend pas de WhatsApp : le compte est une liste de choix (identifiant du compte) plutôt
    # qu'un lien vers le modèle des comptes, qui peut ne pas être installé.
    whatsapp_account = fields.Selection(
        selection="_get_whatsapp_account_selection", string="Compte WhatsApp",
        compute="_compute_whatsapp_account", store=True, readonly=False, compute_sudo=False,
        help="Compte WhatsApp qui envoie la relance, parmi ceux auxquels vous avez accès.",
    )
    whatsapp_account_count = fields.Integer(compute="_compute_whatsapp_account_count")
    whatsapp_warning = fields.Char(compute="_compute_whatsapp_options")

    @api.model
    def _get_channel_selection(self):
        options = [("email", _("Email"))]
        if "primetech.whatsapp.account" in self.env and "primetech.whatsapp.message" in self.env:
            options.append(("whatsapp", _("WhatsApp")))
        return options

    @api.model
    def _whatsapp_accounts(self):
        """Comptes WhatsApp actifs de la société que l'utilisateur peut utiliser (règles d'accès du compte :
        utilisateurs autorisés, ou tous les comptes pour un gestionnaire WhatsApp), le compte d'envoi d'abord."""
        if "primetech.whatsapp.account" not in self.env or "primetech.whatsapp.message" not in self.env:
            return False
        Account = self.env["primetech.whatsapp.account"]
        if not self.env.user.has_group("primetech_whatsapp_connect.group_primetech_whatsapp_user"):
            return Account
        return Account.search([("company_id", "=", self.env.company.id), ("active", "=", True)],
                              order="is_default_sender desc, id")

    @api.model
    def _get_whatsapp_account_selection(self):
        accounts = self._whatsapp_accounts()
        return [(str(account.id), account.display_name) for account in accounts] if accounts else []

    @api.depends("channel")
    def _compute_whatsapp_account(self):
        accounts = self._whatsapp_accounts()
        for wizard in self:
            if not accounts:
                wizard.whatsapp_account = False
            elif not wizard.whatsapp_account or int(wizard.whatsapp_account) not in accounts.ids:
                # Un seul compte : il est choisi d'office ; plusieurs : le compte d'envoi de la société.
                wizard.whatsapp_account = str(accounts[0].id)

    @api.depends("channel")
    def _compute_whatsapp_account_count(self):
        count = len(self._whatsapp_accounts() or [])
        for wizard in self:
            wizard.whatsapp_account_count = count

    def _whatsapp_sender(self):
        """Compte choisi, contrôlé parmi les comptes accessibles à l'utilisateur."""
        self.ensure_one()
        accounts = self._whatsapp_accounts()
        if not accounts:
            return False
        if len(accounts) == 1:
            return accounts
        return accounts.filtered(lambda account: str(account.id) == self.whatsapp_account)

    @api.depends("partner_ids", "channel", "whatsapp_account")
    def _compute_whatsapp_options(self):
        installed = "primetech.whatsapp.account" in self.env and "primetech.whatsapp.message" in self.env
        for wizard in self:
            wizard.whatsapp_available = installed
            wizard.whatsapp_warning = False
            if wizard.channel != "whatsapp" or not installed:
                continue
            if not wizard._whatsapp_accounts():
                wizard.whatsapp_warning = _("Vous n'avez accès à aucun compte WhatsApp actif de cette société.")
            missing = wizard.partner_ids.filtered(lambda partner: not wizard._whatsapp_recipient(partner))
            if missing:
                wizard.whatsapp_warning = _(
                    "Numéro de téléphone manquant pour : %s", ", ".join(missing.mapped("display_name"))
                )

    @api.depends("partner_ids", "send_email", "recipient_ids", "channel", "whatsapp_account")
    def _compute_warning(self):
        super()._compute_warning()
        for wizard in self:
            if wizard.channel == "whatsapp":
                wizard.warning = wizard.whatsapp_warning

    def _whatsapp_recipient(self, partner):
        """Return the partner/contact carrying the WhatsApp number."""
        partner = partner.commercial_partner_id
        candidates = partner | partner.child_ids.filtered(lambda child: child.type in ("contact", "invoice"))
        return candidates.filtered(lambda contact: (contact.mobile if "mobile" in contact._fields else False) or contact.phone)[:1]

    def _send_whatsapp(self, partners):
        if "primetech.whatsapp.account" not in self.env or "primetech.whatsapp.message" not in self.env:
            raise UserError(_("Le connecteur WhatsApp n'est pas installé."))
        account = self._whatsapp_sender()
        if not account:
            if self._whatsapp_accounts():
                raise UserError(_("Choisissez le compte WhatsApp qui envoie la relance."))
            raise UserError(_("Vous n'avez accès à aucun compte WhatsApp actif de cette société."))
        conversation_model = self.env["primetech.whatsapp.conversation"]
        message_model = self.env["primetech.whatsapp.message"]
        report = self.env.ref("om_account_followup.action_report_customer_statement")
        sent, failed = [], []
        for partner in partners:
            recipient = self._whatsapp_recipient(partner)
            phone = ((recipient.mobile if "mobile" in recipient._fields else False) or recipient.phone) if recipient else False
            if not phone:
                failed.append(_("%s (numéro manquant)") % partner.display_name)
                continue
            try:
                pdf, _report_type = report._render_qweb_pdf(report, partner.ids, data={
                    "tone": "level", "payment_days": 8, "partner_ids": partner.ids,
                })
                attachment = self.env["ir.attachment"].sudo().create({
                    "name": _("Relevé de relance - %s.pdf") % partner.display_name,
                    "type": "binary", "raw": pdf, "mimetype": "application/pdf",
                    "res_model": "res.partner", "res_id": partner.id,
                })
                conversation = conversation_model.find_or_create(account, phone, recipient)
                message = message_model.create({
                    "conversation_id": conversation.id,
                    "direction": "outgoing",
                    "message_type": "document",
                    "body": _("Veuillez trouver ci-joint votre relevé de relance."),
                    "attachment_id": attachment.id,
                    "related_document": "res.partner,%s" % partner.id,
                    "user_id": self.env.uid,
                    "state": "draft",
                })
                message.action_send_now()
                if message.state == "failed":
                    raise UserError(message.error_message or _("échec de l'envoi WhatsApp"))
                sent.append(partner.display_name)
            except Exception as error:
                failed.append(_("%s (%s)") % (partner.display_name, error))
        return sent, failed

    def action_send(self):
        self.ensure_one()
        if self.channel != "whatsapp":
            return super().action_send()
        partners = self.partner_ids.filtered(lambda partner: not partner.followup_excluded)
        if not partners:
            raise UserError(_("Les clients sélectionnés sont exclus des relances."))
        missing = partners.filtered(lambda partner: not self._whatsapp_recipient(partner))
        if missing:
            raise UserError(_("Numéro de téléphone manquant pour : %s") % ", ".join(missing.mapped("display_name")))
        partners._followup_process(send_email=False, print_letter=False)
        sent, failed = self._send_whatsapp(partners)
        if not sent and failed:
            raise UserError(_("Aucun message WhatsApp n'a été envoyé : %s") % "; ".join(failed))
        message = _("%(count)s relevé(s) envoyé(s) par WhatsApp.", count=len(sent))
        if failed:
            message += " " + _("Échecs : %s", "; ".join(failed))
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": _("WhatsApp"),
                "message": message,
                "type": "warning" if failed else "success",
                "next": {"type": "ir.actions.act_window_close"},
            },
        }
