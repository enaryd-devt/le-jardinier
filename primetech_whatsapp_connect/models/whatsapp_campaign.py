import random
import re
from datetime import timedelta

from odoo import _, api, fields, models
from odoo.exceptions import UserError, ValidationError

# Alternatives « {Bonjour|Salut|Hello} » : une est tirée au hasard pour chaque destinataire.
SPINTAX = re.compile(r"\{([^{}]*\|[^{}]*)\}")
PLACEHOLDERS = re.compile(r"\{(nom|prenom|societe|variation)\}")
# En dessous, les envois risquent d'être détectés comme automatiques par WhatsApp.
MIN_INTERVAL = 30


class WhatsAppCampaign(models.Model):
    _name = "primetech.whatsapp.campaign"
    _description = "Envoi en masse WhatsApp"
    _inherit = ["mail.thread", "mail.activity.mixin"]
    _order = "id desc"

    name = fields.Char(required=True, tracking=True)
    account_id = fields.Many2one("primetech.whatsapp.account", string="Compte WhatsApp", required=True,
                                 default=lambda self: self.env["primetech.whatsapp.account"]._default_sender())
    body = fields.Text(string="Message", required=True,
                       help="Variables : {nom}, {prenom}, {societe}, {variation}. "
                            "Alternatives tirées au hasard : {Bonjour|Salut|Hello}.")
    variation_text = fields.Text(
        string="Phrases variables",
        help="Une phrase par ligne. Une phrase différente, tirée au hasard, est insérée à la place de "
             "{variation} (ou ajoutée en fin de message) pour que chaque message soit unique.")
    attachment_id = fields.Many2one("ir.attachment", string="Pièce jointe (Odoo)")
    # Fichier envoyé depuis l'ordinateur de l'utilisateur (seul le premier est joint aux messages).
    attachment_ids = fields.Many2many("ir.attachment", "primetech_whatsapp_campaign_attachment_rel",
                                      "campaign_id", "attachment_id", string="Pièce jointe")
    partner_ids = fields.Many2many("res.partner", string="Destinataires")
    scheduled_at = fields.Datetime(string="Début des envois", default=fields.Datetime.now)
    interval_min = fields.Integer(string="Intervalle minimum (s)", default=60,
                                  help="Délai minimum entre deux destinataires, en secondes.")
    interval_max = fields.Integer(string="Intervalle maximum (s)", default=180,
                                  help="Délai maximum entre deux destinataires : le délai réel est tiré au hasard.")
    state = fields.Selection([
        ("draft", "Brouillon"), ("scheduled", "Planifiée"), ("running", "En cours"),
        ("done", "Terminée"), ("cancel", "Annulée"),
    ], default="draft", tracking=True, compute="_compute_progress", store=True, readonly=False)
    line_ids = fields.One2many("primetech.whatsapp.campaign.line", "campaign_id")
    message_ids = fields.One2many("primetech.whatsapp.message", "campaign_id")
    recipient_count = fields.Integer(string="Destinataires", compute="_compute_recipient_count")
    sent_count = fields.Integer(string="Envoyés", compute="_compute_progress", store=True)
    delivered_count = fields.Integer(string="Reçus", compute="_compute_progress", store=True,
                                     help="Messages arrivés sur le téléphone du destinataire (deux coches), lus compris.")
    read_count = fields.Integer(string="Lus", compute="_compute_progress", store=True)
    not_delivered_count = fields.Integer(string="Pas encore reçus", compute="_compute_progress", store=True,
                                         help="Messages envoyés mais pas encore arrivés sur le téléphone (une coche).")
    failed_count = fields.Integer(string="Échecs", compute="_compute_progress", store=True)
    pending_count = fields.Integer(string="En attente", compute="_compute_progress", store=True)
    progress = fields.Float(string="Progression", compute="_compute_progress", store=True)
    planned_end_at = fields.Datetime(string="Fin estimée", compute="_compute_progress", store=True)
    preview = fields.Text(string="Aperçu", compute="_compute_preview")

    @api.constrains("interval_min", "interval_max")
    def _check_intervals(self):
        for campaign in self:
            if campaign.interval_min < MIN_INTERVAL:
                raise ValidationError(_("L'intervalle minimum doit être d'au moins %s secondes pour limiter le risque de bannissement.") % MIN_INTERVAL)
            if campaign.interval_max < campaign.interval_min:
                raise ValidationError(_("L'intervalle maximum doit être supérieur ou égal au minimum."))

    @api.depends("partner_ids")
    def _compute_recipient_count(self):
        for campaign in self:
            campaign.recipient_count = len(campaign.partner_ids)

    @api.depends("message_ids.state", "message_ids.scheduled_at")
    def _compute_progress(self):
        for campaign in self:
            messages = campaign.message_ids
            sent = messages.filtered(lambda m: m.state in ("sent", "delivered", "read"))
            failed = messages.filtered(lambda m: m.state == "failed")
            pending = messages.filtered(lambda m: m.state in ("scheduled", "draft"))
            campaign.sent_count = len(sent)
            campaign.delivered_count = len(messages.filtered(lambda m: m.state in ("delivered", "read")))
            campaign.read_count = len(messages.filtered(lambda m: m.state == "read"))
            campaign.not_delivered_count = len(messages.filtered(lambda m: m.state == "sent"))
            campaign.failed_count = len(failed)
            campaign.pending_count = len(pending)
            campaign.progress = 100.0 * (len(sent) + len(failed)) / len(messages) if messages else 0.0
            campaign.planned_end_at = max(messages.mapped("scheduled_at") or [False]) if messages else False
            if campaign.state in ("scheduled", "running") and messages:
                if not pending:
                    campaign.state = "done"
                elif sent or failed:
                    campaign.state = "running"
            elif not campaign.state:
                campaign.state = "draft"

    @api.depends("body", "variation_text", "partner_ids")
    def _compute_preview(self):
        for campaign in self:
            partner = campaign.partner_ids[:1] or self.env.user.partner_id
            campaign.preview = campaign._render_body(partner, random.Random(campaign.id or 0)) if campaign.body else False

    def _render_body(self, partner, rng):
        """Message personnalisé et unique pour un destinataire."""
        self.ensure_one()
        variations = [line.strip() for line in (self.variation_text or "").splitlines() if line.strip()]
        name = partner.name or ""
        values = {
            "nom": name,
            "prenom": name.split()[0] if name else "",
            "societe": partner.parent_id.name or (name if partner.is_company else ""),
            "variation": rng.choice(variations) if variations else "",
        }
        text = SPINTAX.sub(lambda match: rng.choice(match.group(1).split("|")), self.body or "")
        text = PLACEHOLDERS.sub(lambda match: values[match.group(1)], text)
        if variations and "{variation}" not in (self.body or ""):
            text = "%s\n\n%s" % (text.rstrip(), values["variation"])
        return text.strip()

    def action_queue(self):
        """Planifie un message par destinataire : intervalle aléatoire et quotas du compte respectés."""
        Conversation = self.env["primetech.whatsapp.conversation"]
        Message = self.env["primetech.whatsapp.message"]
        for campaign in self:
            if campaign.state not in ("draft", "cancel"):
                raise UserError(_("Cette campagne est déjà planifiée."))
            if not campaign.partner_ids:
                raise UserError(_("Ajoutez au moins un destinataire."))
            account = campaign.account_id
            rng = random.Random()
            moment = max(campaign.scheduled_at or fields.Datetime.now(), fields.Datetime.now())
            planned = {}
            skipped = []
            campaign.line_ids.unlink()
            attachment = campaign.attachment_ids[:1] or campaign.attachment_id
            for partner in campaign.partner_ids:
                phone = (partner.mobile if "mobile" in partner._fields else False) or partner.phone
                if not phone:
                    skipped.append(partner.display_name)
                    continue
                moment = account._mass_next_slot(moment, planned)
                conversation = Conversation.find_or_create(account, phone, partner)
                message = Message.create({
                    "conversation_id": conversation.id, "direction": "outgoing",
                    "body": campaign._render_body(partner, rng),
                    "attachment_id": attachment.id,
                    "message_type": Message._type_from_mimetype(attachment.mimetype) if attachment else "text",
                    "scheduled_at": moment, "state": "scheduled", "campaign_id": campaign.id, "user_id": self.env.uid,
                })
                campaign.line_ids.create({"campaign_id": campaign.id, "partner_id": partner.id, "message_id": message.id})
                moment += timedelta(seconds=rng.randint(campaign.interval_min, campaign.interval_max))
            campaign.state = "scheduled"
            if skipped:
                campaign.message_post(body=_("Destinataires sans numéro de téléphone, ignorés : %s") % ", ".join(skipped))
        return True

    def action_view_report(self):
        """Suivi détaillé des messages de cet envoi (reçus, lus, échecs…)."""
        self.ensure_one()
        action = self.env["ir.actions.act_window"]._for_xml_id("primetech_whatsapp_connect.primetech_whatsapp_report_action")
        action["domain"] = [("campaign_id", "=", self.id)]
        action["context"] = {"search_default_group_state": 1}
        action["name"] = _("Suivi : %s") % self.name
        return action

    def _report_pct(self, value):
        self.ensure_one()
        total = len(self.message_ids)
        return int(round(100.0 * value / total)) if total else 0

    def action_import_contacts(self):
        self.ensure_one()
        return {
            "type": "ir.actions.act_window", "name": _("Importer des contacts (Excel)"),
            "res_model": "primetech.whatsapp.contact.import", "view_mode": "form", "target": "new",
            "context": {"default_campaign_id": self.id},
        }

    def action_report_pdf(self):
        return self.env.ref("primetech_whatsapp_connect.action_report_whatsapp_campaign").report_action(self)

    def action_report_xlsx(self):
        self.ensure_one()
        return {"type": "ir.actions.act_url", "url": "/primetech_whatsapp/campaign/%s/report.xlsx" % self.id, "target": "self"}

    def action_cancel(self):
        for campaign in self:
            campaign.message_ids.filtered(lambda m: m.state == "scheduled").unlink()
            campaign.state = "cancel"
        return True

    def action_reset_draft(self):
        self.filtered(lambda c: c.state == "cancel").write({"state": "draft"})
        return True


class WhatsAppCampaignLine(models.Model):
    _name = "primetech.whatsapp.campaign.line"
    _description = "Destinataire d'un envoi en masse WhatsApp"
    _order = "scheduled_at, id"

    campaign_id = fields.Many2one("primetech.whatsapp.campaign", required=True, ondelete="cascade")
    partner_id = fields.Many2one("res.partner", required=True)
    message_id = fields.Many2one("primetech.whatsapp.message", ondelete="cascade")
    scheduled_at = fields.Datetime(related="message_id.scheduled_at", store=True, string="Envoi prévu")
    body = fields.Text(related="message_id.body", string="Message")
    state = fields.Selection(related="message_id.state")
    error_message = fields.Text(related="message_id.error_message")
