import base64
import logging
from datetime import timedelta

from odoo import _, api, fields, models
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)

# Couleurs des étiquettes WhatsApp Business (20 couleurs prédéfinies, dans l'ordre de l'application).
LABEL_COLORS = [
    "#ff9485", "#64c4ff", "#ffd429", "#dfaef0", "#99b6c1", "#55ccb3", "#ff9dff", "#d3a91d", "#6d7cce", "#d7e752",
    "#00d0e2", "#ffc5c7", "#93ceac", "#f74848", "#00a0f2", "#83e422", "#ffaf04", "#b5ebff", "#9ba6ff", "#9368cf",
]
# Durée de vie d'un statut WhatsApp.
STATUS_LIFETIME = timedelta(hours=24)


class WhatsAppLabel(models.Model):
    """Étiquette WhatsApp Business (Nouveau client, Commande en attente…), synchronisée avec le téléphone."""
    _name = "primetech.whatsapp.label"
    _description = "Étiquette WhatsApp"
    _order = "sequence, id"

    account_id = fields.Many2one("primetech.whatsapp.account", required=True, ondelete="cascade", index=True)
    external_id = fields.Char(string="ID WhatsApp", index=True)
    name = fields.Char(required=True)
    color = fields.Integer(string="Couleur", default=0, help="Index de couleur WhatsApp (0 à 19).")
    sequence = fields.Integer(default=10)
    active = fields.Boolean(default=True)
    conversation_ids = fields.Many2many("primetech.whatsapp.conversation", "primetech_whatsapp_conversation_label_rel",
                                        "label_id", "conversation_id", string="Discussions")

    _sql_constraints = [
        ("label_unique", "unique(account_id, external_id)", "Cette étiquette existe déjà pour ce compte."),
    ]

    def _wa_format(self):
        self.ensure_one()
        return {"id": self.id, "name": self.name, "color": LABEL_COLORS[self.color % len(LABEL_COLORS)],
                "color_index": self.color, "count": len(self.conversation_ids)}

    @api.model
    def _upsert_from_bridge(self, account, label):
        """Étiquette créée, modifiée ou supprimée sur le téléphone."""
        external_id = str(label.get("id") or "")
        if not external_id:
            return self.browse()
        record = self.with_context(active_test=False).search(
            [("account_id", "=", account.id), ("external_id", "=", external_id)], limit=1)
        if label.get("deleted"):
            record.active = False
            return record
        values = {"name": label.get("name") or _("Étiquette %s", external_id), "color": int(label.get("color") or 0),
                  "active": True}
        if record:
            record.write(values)
        else:
            record = self.create(dict(values, account_id=account.id, external_id=external_id,
                                      sequence=int(external_id) if external_id.isdigit() else 10))
        return record

    @api.model
    def _sync_account(self, account):
        """Importe toutes les étiquettes du compte et leurs discussions (au moment de la synchronisation)."""
        result = account._bridge_request("GET", "/sessions/%s/labels" % account.web_session_id, timeout=20)
        for label in result.get("labels") or []:
            self._upsert_from_bridge(account, label)
        Conversation = self.env["primetech.whatsapp.conversation"]
        for jid, ids in (result.get("chats") or {}).items():
            conversation = Conversation.with_context(active_test=False).search(
                [("account_id", "=", account.id), ("jid", "=", jid)], limit=1)
            if conversation:
                conversation._apply_chat_state({"labels": ids})

    # ------------------------------------------------------------------ interface

    @api.model
    def wa_labels(self, account_id):
        account = self.env["primetech.whatsapp.conversation"]._wa_accounts().filtered(lambda a: a.id == account_id)
        return [label._wa_format() for label in self.search([("account_id", "in", account.ids)])]

    @api.model
    def wa_label_save(self, account_id, label_id=False, name="", color=0):
        """Crée ou renomme une étiquette ; répercutée sur le téléphone (WhatsApp Business)."""
        account = self.env["primetech.whatsapp.conversation"]._wa_accounts().filtered(lambda a: a.id == account_id)
        if not account:
            raise UserError(_("Ce compte WhatsApp n'est pas accessible."))
        name = (name or "").strip()
        if not name:
            raise UserError(_("Donnez un nom à l'étiquette."))
        label = self.browse(label_id).exists() if label_id else self.browse()
        account = account.sudo()
        external_id = label.external_id or False
        if account.web_connection_state == "connected":
            try:
                result = account._bridge_request("POST", "/sessions/%s/labels" % account.web_session_id,
                                                 json={"id": external_id, "name": name, "color": int(color or 0)}, timeout=20)
                external_id = result.get("id") or external_id
            except UserError:
                _logger.info("Étiquette WhatsApp non synchronisée avec le téléphone (compte non Business ?)")
        values = {"name": name, "color": int(color or 0)}
        if label:
            label.write(dict(values, external_id=external_id or label.external_id))
        else:
            label = self.create(dict(values, account_id=account.id, external_id=external_id or "odoo-%s" % fields.Datetime.now().timestamp()))
        return label._wa_format()

    @api.model
    def wa_label_delete(self, label_id):
        label = self.browse(label_id).exists()
        if not label:
            return True
        account = label.account_id.sudo()
        if account.web_connection_state == "connected" and label.external_id and not label.external_id.startswith("odoo-"):
            try:
                account._bridge_request("POST", "/sessions/%s/labels" % account.web_session_id,
                                        json={"id": label.external_id, "action": "delete"}, timeout=20)
            except UserError:
                _logger.info("Suppression de l'étiquette %s non synchronisée", label.external_id)
        label.write({"active": False, "conversation_ids": [(5, 0, 0)]})
        return True


class WhatsAppPresenceLog(models.Model):
    """Période pendant laquelle un contact suivi était en ligne sur WhatsApp."""
    _name = "primetech.whatsapp.presence.log"
    _description = "Présence WhatsApp"
    _order = "start_at desc, id desc"

    conversation_id = fields.Many2one("primetech.whatsapp.conversation", required=True, ondelete="cascade", index=True)
    account_id = fields.Many2one(related="conversation_id.account_id", store=True, index=True)
    start_at = fields.Datetime(string="En ligne à", required=True, index=True)
    end_at = fields.Datetime(string="Hors ligne à")
    duration = fields.Float(string="Durée (min)", compute="_compute_duration", store=True)

    @api.depends("start_at", "end_at")
    def _compute_duration(self):
        for log in self:
            log.duration = round((log.end_at - log.start_at).total_seconds() / 60, 1) if log.end_at and log.start_at else 0

    @api.model
    def _cron_cleanup(self, days=90):
        """Historique conservé 90 jours."""
        self.search([("start_at", "<", fields.Datetime.now() - timedelta(days=days))]).unlink()


class WhatsAppStatus(models.Model):
    """Statut WhatsApp (photo, vidéo ou texte visible 24 heures par les contacts)."""
    _name = "primetech.whatsapp.status"
    _description = "Statut WhatsApp"
    _order = "date desc, id desc"

    account_id = fields.Many2one("primetech.whatsapp.account", required=True, ondelete="cascade", index=True)
    external_id = fields.Char(string="ID WhatsApp", index=True)
    author_jid = fields.Char(string="Auteur", index=True, help="« me » pour les statuts de ce compte.")
    author_name = fields.Char(string="Nom de l'auteur")
    from_me = fields.Boolean(string="Mon statut")
    status_type = fields.Selection([("text", "Texte"), ("image", "Photo"), ("video", "Vidéo"), ("audio", "Audio"),
                                    ("other", "Autre")], default="text", required=True)
    body = fields.Text(string="Texte")
    background = fields.Char(string="Couleur de fond")
    attachment_id = fields.Many2one("ir.attachment", string="Média", ondelete="set null")
    date = fields.Datetime(required=True, default=fields.Datetime.now, index=True)
    expire_at = fields.Datetime(string="Expire le", index=True)
    viewed = fields.Boolean(string="Vu")
    user_id = fields.Many2one("res.users", string="Publié par")

    @api.model
    def _status_accounts(self, account_id):
        account = self.env["primetech.whatsapp.conversation"]._wa_accounts().filtered(lambda a: a.id == account_id)
        if not account:
            raise UserError(_("Ce compte WhatsApp n'est pas accessible."))
        return account

    @api.model
    def _receive_from_bridge(self, account, payload):
        if not payload.get("id"):
            return self.browse()
        existing = self.search([("account_id", "=", account.id), ("external_id", "=", payload["id"])], limit=1)
        if existing:
            return existing
        Message = self.env["primetech.whatsapp.message"]
        date = Message._date_from_timestamp(payload.get("timestamp"))
        if date + STATUS_LIFETIME < fields.Datetime.now():
            return self.browse()
        status_type = payload.get("type") if payload.get("type") in ("text", "image", "video", "audio") else "other"
        author = payload.get("author") or "?"
        status = self.create({
            "account_id": account.id, "external_id": payload["id"], "author_jid": author,
            "author_name": payload.get("author_name") or False, "from_me": bool(payload.get("from_me")) or author == "me",
            "status_type": status_type, "body": payload.get("text") or False, "background": payload.get("background") or False,
            "date": date, "expire_at": date + STATUS_LIFETIME,
        })
        media = payload.get("media") or {}
        if media.get("data"):
            status.attachment_id = self.env["ir.attachment"].create({
                "name": media.get("filename") or "statut-%s" % status.id, "raw": base64.b64decode(media["data"]),
                "mimetype": media.get("mimetype") or "application/octet-stream", "res_model": self._name, "res_id": status.id,
            })
        account._notify_users("primetech_whatsapp_status_update", {"account_id": account.id})
        return status

    def _author_conversation(self):
        self.ensure_one()
        if self.from_me or "@" not in (self.author_jid or ""):
            return self.env["primetech.whatsapp.conversation"]
        return self.env["primetech.whatsapp.conversation"].search(
            [("account_id", "=", self.account_id.id), ("jid", "=", self.author_jid)], limit=1)

    def _wa_format(self):
        self.ensure_one()
        attachment = self.attachment_id
        return {
            "id": self.id, "type": self.status_type, "body": self.body or "", "background": self.background or "#128C7E",
            "date": fields.Datetime.to_string(self.date), "viewed": self.viewed or self.from_me,
            "attachment": {"id": attachment.id, "mimetype": attachment.mimetype or ""} if attachment else False,
        }

    @api.model
    def wa_statuses(self, account_id):
        """Statuts des dernières 24 heures, regroupés par contact (non vus d'abord), et ceux du compte."""
        account = self._status_accounts(account_id)
        now = fields.Datetime.now()
        self.sudo().search([("account_id", "=", account.id), ("expire_at", "<", now)]).unlink()
        statuses = self.search([("account_id", "=", account.id), ("expire_at", ">=", now)], order="date asc, id asc")
        groups, mine = {}, []
        for status in statuses:
            if status.from_me:
                mine.append(status._wa_format())
                continue
            group = groups.get(status.author_jid)
            if not group:
                conversation = status._author_conversation()
                group = groups[status.author_jid] = {
                    "author": status.author_jid,
                    "name": conversation.name or status.author_name or (status.author_jid or "").split("@")[0],
                    "conversation": conversation._wa_format() if conversation else False,
                    "items": [],
                }
            group["items"].append(status._wa_format())
        contacts = list(groups.values())
        for group in contacts:
            group["unseen"] = sum(1 for item in group["items"] if not item["viewed"])
            group["last"] = group["items"][-1]["date"]
        # Comme WhatsApp : mises à jour récentes (non vues) d'abord, puis déjà vues ; les plus récentes en tête.
        contacts.sort(key=lambda group: group["last"], reverse=True)
        contacts.sort(key=lambda group: group["unseen"] == 0)
        return {"mine": mine, "contacts": contacts}

    @api.model
    def wa_status_view(self, status_id):
        """Statut affiché : marqué comme vu dans Odoo et signalé à l'auteur (comme le téléphone)."""
        status = self.browse(status_id).exists()
        if not status or status.viewed or status.from_me:
            return True
        status.viewed = True
        account = status.account_id.sudo()
        if account.web_connection_state == "connected" and status.external_id:
            try:
                account._bridge_request("POST", "/sessions/%s/status/read" % account.web_session_id,
                                        json={"id": status.external_id, "author": status.author_jid}, timeout=15)
            except UserError:
                _logger.info("Vue du statut %s non transmise à WhatsApp", status.external_id)
        return True

    @api.model
    def wa_status_post(self, account_id, text="", background="#128C7E", font=0, file=None):
        """Publie un statut (texte sur fond coloré, ou photo/vidéo avec légende) visible par les contacts."""
        account = self._status_accounts(account_id).sudo()
        if account.web_connection_state != "connected":
            raise UserError(_("Le compte WhatsApp n'est pas connecté."))
        text = (text or "").strip()
        if not text and not file:
            raise UserError(_("Écrivez un texte ou choisissez une photo ou une vidéo."))
        # Audience : les contacts individuels du compte (WhatsApp applique ensuite la confidentialité du téléphone).
        jids = self.env["primetech.whatsapp.conversation"].sudo().search([
            ("account_id", "=", account.id), ("is_group", "=", False), ("jid", "like", "%@s.whatsapp.net"),
        ], order="last_message_at desc nulls last", limit=2000).mapped("jid")
        payload = {"text": text, "background": background or "#128C7E", "font": int(font or 0), "jids": jids}
        if file:
            payload.update(data=file.get("data"), mimetype=file.get("mimetype") or "image/jpeg")
        result = account._bridge_request("POST", "/sessions/%s/status" % account.web_session_id, json=payload, timeout=120)
        now = fields.Datetime.now()
        mimetype = (file or {}).get("mimetype") or ""
        status = self.sudo().create({
            "account_id": account.id, "external_id": result.get("id"), "author_jid": "me", "from_me": True,
            "status_type": "video" if mimetype.startswith("video/") else "image" if file else "text",
            "body": text or False, "background": background, "date": now, "expire_at": now + STATUS_LIFETIME,
            "viewed": True, "user_id": self.env.uid,
        })
        if file:
            status.attachment_id = self.env["ir.attachment"].sudo().create({
                "name": file.get("name") or "statut", "raw": base64.b64decode(file.get("data") or ""),
                "mimetype": mimetype or "image/jpeg", "res_model": self._name, "res_id": status.id,
            })
        return status._wa_format()

    @api.model
    def wa_status_reply(self, status_id, body):
        """Répond à un statut : le message part dans la discussion de l'auteur, avec le statut cité."""
        status = self.browse(status_id).exists()
        body = (body or "").strip()
        if not status or not body:
            raise UserError(_("Écrivez une réponse."))
        Conversation = self.env["primetech.whatsapp.conversation"]
        conversation = status._author_conversation() or Conversation.find_or_create(
            status.account_id, (status.author_jid or "").split("@")[0], jid=status.author_jid, name=status.author_name)
        label = status.body or dict(self._fields["status_type"].selection).get(status.status_type)
        return Conversation.wa_send(conversation.id, body="↪ %s « %s »\n%s" % (_("Statut"), (label or "")[:80], body))
