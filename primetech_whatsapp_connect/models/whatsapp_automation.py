import logging
import re
from datetime import timedelta

from odoo import _, api, fields, models
from odoo.exceptions import UserError
from odoo.tools.misc import formatLang, format_date

_logger = logging.getLogger(__name__)

# {partenaire}, {document}… et {champ.nom_du_champ} (ex. {champ.client_order_ref}, {champ.user_id.name}).
PLACEHOLDERS = re.compile(r"\{(partenaire|document|montant|date|societe|lien|utilisateur|champ\.[a-z0-9_.]+)\}")

# Modèles de départ de l'assistant : règle d'automatisation Odoo pré-remplie avec une action WhatsApp.
PRESETS = {
    "sale_quotation": {
        "label": "Devis créé", "model": "sale.order", "trigger": "on_create",
        "report": "sale.action_report_saleorder",
        "body": "Bonjour {partenaire},\n\nVotre devis {document} d'un montant de {montant} est disponible : {lien}\n\n{societe}",
        "help": "À la création d'un devis, envoie le devis (PDF) et le lien pour le consulter et le signer en ligne.",
    },
    "sale_confirmed": {
        "label": "Commande confirmée", "model": "sale.order", "trigger": "on_state_set", "state": "sale",
        "report": "sale.action_report_saleorder",
        "body": "Bonjour {partenaire},\n\nNous confirmons votre commande {document} ({montant}). Merci pour votre confiance.\n\n{societe}",
        "help": "Quand un devis devient une commande confirmée.",
    },
    "invoice_posted": {
        "label": "Facture validée", "model": "account.move", "trigger": "on_state_set", "state": "posted",
        "domain": "[('move_type', 'in', ['out_invoice', 'out_refund'])]",
        "report": "account.account_invoices",
        "body": "Bonjour {partenaire},\n\nVotre facture {document} d'un montant de {montant} est disponible : {lien}\n\n{societe}",
        "help": "Quand une facture client est validée (comptabilisée).",
    },
    "invoice_overdue": {
        "label": "Relance de facture en retard", "model": "account.move", "trigger": "on_time",
        "date_field": "invoice_date_due", "range": 3, "range_type": "day", "range_mode": "after",
        "domain": "[('move_type', '=', 'out_invoice'), ('state', '=', 'posted'), ('payment_state', 'in', ['not_paid', 'partial'])]",
        "report": "account.account_invoices",
        "body": "Bonjour {partenaire},\n\nSauf erreur de notre part, la facture {document} ({montant}) arrivée à échéance le {champ.invoice_date_due} reste impayée. Vous pouvez la régler en ligne : {lien}\n\n{societe}",
        "help": "3 jours après la date d'échéance, pour les factures clients encore impayées (délai modifiable).",
    },
    "payment_received": {
        "label": "Paiement reçu", "model": "account.payment", "trigger": "on_create_or_write",
        "watch": ["state"],
        "pre_domain": "[('state', 'not in', ['in_process', 'paid'])]",
        "domain": "[('payment_type', '=', 'inbound'), ('state', 'in', ['in_process', 'paid'])]",
        "report": "account.action_report_payment_receipt",
        "body": "Bonjour {partenaire},\n\nNous avons bien reçu votre paiement de {montant} ({document}). Merci !\n\n{societe}",
        "help": "Quand un paiement client est confirmé : envoie le reçu de paiement.",
    },
    "picking_done": {
        "label": "Livraison validée", "model": "stock.picking", "trigger": "on_state_set", "state": "done",
        "domain": "[('picking_type_code', '=', 'outgoing')]",
        "report": "stock.action_report_delivery",
        "body": "Bonjour {partenaire},\n\nVotre livraison {document} a été expédiée le {date}.\n\n{societe}",
        "help": "Quand un bon de livraison sortant est validé.",
    },
    "partner_created": {
        "label": "Nouveau contact (bienvenue)", "model": "res.partner", "trigger": "on_create",
        "domain": "[('is_company', '=', False)]",
        "body": "Bonjour {partenaire},\n\nBienvenue chez {societe} ! Nous restons à votre écoute sur WhatsApp.",
        "help": "Message de bienvenue à la création d'un contact (personne).",
    },
    "custom": {
        "label": "Personnalisé (n'importe quel document)", "model": False, "trigger": "on_create",
        "body": "Bonjour {partenaire},\n\n{document}\n\n{societe}",
        "help": "Partez d'une règle vide : choisissez le type de document puis, dans la règle, le déclencheur souhaité.",
    },
}


class WhatsAppAutomation(models.Model):
    """Ancien format des envois automatiques (5 événements codés en dur).

    Conservé pour l'historique : les règles sont converties en règles d'automatisation Odoo
    avec l'action « Envoyer un message WhatsApp » (voir _migrate_to_rules).
    """
    _name = "primetech.whatsapp.automation"
    _description = "Envoi automatique WhatsApp (ancien format)"
    _order = "sequence, id"

    name = fields.Char(required=True)
    active = fields.Boolean(default=True)
    sequence = fields.Integer(default=10)
    event = fields.Selection([(key, value["label"]) for key, value in PRESETS.items()] + [("payment_posted", "Paiement enregistré")],
                             string="Déclencheur")
    account_id = fields.Many2one("primetech.whatsapp.account", string="Compte WhatsApp")
    company_id = fields.Many2one("res.company", default=lambda self: self.env.company)
    body = fields.Text(string="Message")
    attach_document = fields.Boolean(string="Joindre le PDF du document", default=True)
    delay_minutes = fields.Integer(string="Délai d'envoi (minutes)", default=0)
    rule_id = fields.Many2one("base.automation", string="Règle d'automatisation", ondelete="set null")

    @api.model
    def _migrate_to_rules(self):
        """Convertit les anciennes règles en règles d'automatisation Odoo (une seule fois)."""
        for old in self.with_context(active_test=False).search([("rule_id", "=", False), ("event", "!=", False)]):
            preset = {"payment_posted": "payment_received"}.get(old.event, old.event)
            wizard = self.env["primetech.whatsapp.automation.wizard"].create({"preset": preset})
            rule = wizard._create_rule(
                name=old.name, body=old.body, account=old.account_id,
                attach=old.attach_document, delay=old.delay_minutes, active=old.active,
            )
            if rule:
                old.write({"rule_id": rule.id, "active": False})

    # ------------------------------------------------------------------
    # Rendu et programmation (utilisés par l'action « Envoyer un message WhatsApp »)
    # ------------------------------------------------------------------

    @api.model
    def _field_value(self, record, path):
        value = record
        for name in path.split("."):
            if not isinstance(value, models.BaseModel) or name not in value._fields:
                return ""
            field = value._fields[name]
            value = value[:1][name]
            if field.type == "date" and value:
                return format_date(self.env, value)
            if field.type == "datetime" and value:
                return format_date(self.env, value)
            if field.type == "selection" and value:
                return dict(field._description_selection(self.env)).get(value, value)
        if isinstance(value, models.BaseModel):
            return ", ".join(value.mapped("display_name"))
        if value is False or value is None:
            return ""
        return str(value)

    @api.model
    def render_body(self, body, record, partner):
        amount = ""
        for field_name in ("amount_total", "amount"):
            if field_name in record._fields:
                currency = getattr(record, "currency_id", False) or self.env.company.currency_id
                amount = formatLang(self.env, record[field_name], currency_obj=currency)
                break
        date_value = False
        for field_name in ("date_done", "invoice_date", "date_order", "date", "create_date"):
            if field_name in record._fields and record[field_name]:
                date_value = record[field_name]
                break
        link = ""
        if hasattr(record, "get_portal_url") and hasattr(record, "access_token"):
            try:
                link = record.get_base_url() + record.get_portal_url()
            except Exception:  # pas de portail pour ce document
                link = ""
        company = record.company_id if "company_id" in record._fields and record.company_id else self.env.company
        values = {
            "partenaire": partner.name or "",
            "document": record.display_name or "",
            "montant": amount,
            "date": format_date(self.env, date_value) if date_value else "",
            "societe": company.name,
            "lien": link,
            "utilisateur": self.env.user.name,
        }

        def replace(match):
            key = match.group(1)
            if key.startswith("champ."):
                return self._field_value(record, key[len("champ."):])
            return values[key]

        return PLACEHOLDERS.sub(replace, body or "").strip()

    @api.model
    def schedule_from_action(self, action, records):
        """Programme un message WhatsApp par document pour une action serveur WhatsApp."""
        Message = self.env["primetech.whatsapp.message"].sudo()
        Conversation = self.env["primetech.whatsapp.conversation"].sudo()
        report_ref = False
        if action.wa_report_id:
            report_ref = action.wa_report_id.get_external_id().get(action.wa_report_id.id) or str(action.wa_report_id.id)
        messages = Message.browse()
        rule = action.base_automation_id
        recent = fields.Datetime.now() - timedelta(minutes=10)
        for record in records:
            # Odoo peut déclencher la même règle plusieurs fois pour un document (écritures successives) :
            # un seul message par règle et par document sur 10 minutes.
            if rule and Message.search_count([
                ("automation_rule_id", "=", rule.id), ("related_document", "=", "%s,%s" % (record._name, record.id)),
                ("create_date", ">=", recent),
            ]):
                continue
            try:
                with self.env.cr.savepoint():
                    if record._name == "res.partner":
                        partner = record
                    elif action.wa_partner_field_id:
                        partner = record[action.wa_partner_field_id.name]
                    else:
                        partner = record.partner_id if "partner_id" in record._fields else self.env["res.partner"]
                    phone = partner and ((partner.mobile if "mobile" in partner._fields else False) or partner.phone)
                    if not phone:
                        continue
                    # Compte de la règle, sinon le compte d'envoi de la société du document : jamais
                    # « le premier compte connecté », qui ferait partir les messages de plusieurs numéros.
                    account = action.wa_account_id
                    if not account:
                        company = record.company_id if "company_id" in record._fields and record.company_id else self.env.company
                        account = self.env["primetech.whatsapp.account"].sudo()._default_sender(company)
                    if not account:
                        continue
                    conversation = Conversation.find_or_create(account, phone, partner)
                    messages |= Message.create({
                        "conversation_id": conversation.id, "direction": "outgoing",
                        "body": self.render_body(action.wa_body, record, partner),
                        "message_type": "document" if report_ref else "text", "state": "scheduled",
                        "scheduled_at": fields.Datetime.now() + timedelta(minutes=max(action.wa_delay_minutes, 0)),
                        "related_document": "%s,%s" % (record._name, record.id),
                        "report_ref": report_ref, "automation_rule_id": action.base_automation_id.id,
                        "user_id": self.env.uid,
                    })
            except Exception:
                _logger.warning("Envoi automatique WhatsApp impossible pour %s", record.display_name, exc_info=True)
        return messages


class WhatsAppAutomationWizard(models.TransientModel):
    """Assistant de création d'un envoi automatique WhatsApp (règle d'automatisation Odoo)."""
    _name = "primetech.whatsapp.automation.wizard"
    _description = "Assistant : nouvel envoi automatique WhatsApp"

    preset = fields.Selection([(key, value["label"]) for key, value in PRESETS.items()],
                              string="Modèle de départ", required=True, default="sale_quotation")
    preset_help = fields.Char(compute="_compute_preset_help")
    model_id = fields.Many2one("ir.model", string="Type de document",
                               domain="[('transient', '=', False)]",
                               help="Document qui déclenche l'envoi (pour une règle personnalisée).")
    account_id = fields.Many2one("primetech.whatsapp.account", string="Compte WhatsApp",
                                 help="Laisser vide pour utiliser le compte d'envoi de la société du document.")

    @api.depends("preset")
    def _compute_preset_help(self):
        for wizard in self:
            wizard.preset_help = PRESETS.get(wizard.preset, {}).get("help", "")

    def _create_rule(self, name=None, body=None, account=None, attach=True, delay=0, active=True):
        self.ensure_one()
        preset = PRESETS[self.preset]
        model_name = preset["model"] or self.model_id.model
        if not model_name:
            raise UserError(_("Choisissez le type de document."))
        model = self.env["ir.model"]._get(model_name)
        if not model or model_name not in self.env:
            _logger.info("Modèle %s absent : règle WhatsApp « %s » non créée", model_name, preset["label"])
            return self.env["base.automation"]
        Field = self.env["ir.model.fields"]
        values = {
            "name": name or _("WhatsApp : %s") % preset["label"],
            "model_id": model.id,
            "trigger": preset["trigger"],
            "active": active,
        }
        if preset.get("state"):
            state_field = Field._get(model_name, "state")
            values["trigger_field_ids"] = [(6, 0, state_field.ids)]
            values["trg_selection_field_id"] = self.env["ir.model.fields.selection"].search(
                [("field_id", "=", state_field.id), ("value", "=", preset["state"])], limit=1).id
        if preset.get("watch"):
            values["trigger_field_ids"] = [(6, 0, [Field._get(model_name, name).id for name in preset["watch"]])]
        if preset.get("date_field"):
            values.update({
                "trg_date_id": Field._get(model_name, preset["date_field"]).id,
                "trg_date_range": preset["range"], "trg_date_range_type": preset["range_type"],
                "trg_date_range_mode": preset["range_mode"],
            })
        if preset.get("domain"):
            values["filter_domain"] = preset["domain"]
        if preset.get("pre_domain"):
            values["filter_pre_domain"] = preset["pre_domain"]
        rule = self.env["base.automation"].create(values)
        partner_field = Field._get(model_name, "partner_id") if model_name != "res.partner" else Field
        report = self.env.ref(preset["report"], raise_if_not_found=False) if preset.get("report") and attach else False
        self.env["ir.actions.server"].create({
            "name": _("Envoyer un message WhatsApp"),
            "model_id": model.id,
            "base_automation_id": rule.id,
            "usage": "base_automation",
            "state": "primetech_whatsapp",
            "wa_body": body or preset["body"],
            "wa_account_id": (account or self.account_id).id,
            "wa_partner_field_id": partner_field.id if partner_field and partner_field.relation == "res.partner" else False,
            "wa_report_id": report.id if report else False,
            "wa_delay_minutes": delay,
        })
        return rule

    def action_create(self):
        rule = self._create_rule()
        if not rule:
            raise UserError(_("Ce modèle nécessite une application qui n'est pas installée."))
        return {
            "type": "ir.actions.act_window", "res_model": "base.automation", "res_id": rule.id,
            "views": [(False, "form")], "target": "current", "name": rule.name,
        }
