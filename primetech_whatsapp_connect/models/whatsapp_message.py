import base64
import logging
from datetime import datetime, timedelta, timezone

from odoo import _, api, fields, models
from odoo.exceptions import UserError

from .whatsapp_conversation import clean_display_name

_logger = logging.getLogger(__name__)

# Libellés affichés dans la liste des conversations pour les messages sans texte.
OUTGOING_STATES = ("sent", "delivered", "read", "failed")
MEDIA_PREVIEW = {
    "image": "📷 Photo", "video": "🎬 Vidéo", "audio": "🎤 Audio",
    "document": "📄 Document", "sticker": "Autocollant", "other": "Message",
    "location": "📍 Position", "contact": "👤 Contact", "poll": "📊 Sondage",
}

# Délais de WhatsApp : modification d'un message envoyé (15 min), suppression pour tous (environ 2 jours)
EDIT_DELAY = timedelta(minutes=15)
REVOKE_DELAY = timedelta(hours=48)


class WhatsAppMessage(models.Model):
    _name = "primetech.whatsapp.message"
    _description = "Message WhatsApp"
    _order = "date asc, id asc"

    conversation_id = fields.Many2one("primetech.whatsapp.conversation", required=True, ondelete="cascade", index=True)
    account_id = fields.Many2one(related="conversation_id.account_id", store=True)
    partner_id = fields.Many2one(related="conversation_id.partner_id", store=True)
    direction = fields.Selection([( "incoming", "Reçu"), ("outgoing", "Envoyé")], required=True, default="outgoing")
    message_type = fields.Selection([
        ("text", "Texte"), ("document", "Document"), ("image", "Image"), ("video", "Vidéo"),
        ("audio", "Audio"), ("sticker", "Autocollant"), ("location", "Position"), ("contact", "Contact"),
        ("poll", "Sondage"), ("other", "Autre"),
    ], default="text", required=True)
    extra = fields.Json(string="Contenu structuré", copy=False,
                        help="Position, cartes de contact, sondage et votes, aperçu de lien, mentions.")
    body = fields.Text(string="Message")
    is_voice = fields.Boolean(string="Message vocal", help="Enregistré au micro : affiché comme un vocal WhatsApp.")
    audio_seconds = fields.Integer(string="Durée (s)")
    media_pending = fields.Boolean(
        string="Fichier à récupérer", index=True, copy=False,
        help="Message avec un fichier (photo, vocal, document…) pas encore téléchargé depuis WhatsApp, "
             "par exemple dans une ancienne conversation importée.")
    media_error = fields.Char(string="Fichier indisponible", copy=False)
    author_name = fields.Char(string="Auteur", help="Expéditeur dans une discussion de groupe.")
    user_id = fields.Many2one("res.users", string="Envoyé par", help="Utilisateur Odoo qui a envoyé le message.")
    attachment_id = fields.Many2one("ir.attachment", string="Pièce jointe", ondelete="set null")
    external_id = fields.Char(string="ID WhatsApp", copy=False, index=True)
    state = fields.Selection([
        ("draft", "Brouillon"), ("scheduled", "Planifié"), ("sent", "Envoyé"), ("delivered", "Distribué"),
        ("read", "Lu"), ("received", "Reçu"), ("failed", "Échec"),
    ], default="draft", required=True, index=True)
    scheduled_at = fields.Datetime(string="Envoyer le", index=True)
    date = fields.Datetime(default=fields.Datetime.now, required=True)
    error_message = fields.Text(readonly=True)
    related_document = fields.Reference(selection="_related_document_models", string="Document Odoo")
    report_ref = fields.Char(string="Rapport PDF à joindre", help="Rapport du document généré au moment de l'envoi.")
    campaign_id = fields.Many2one("primetech.whatsapp.campaign", string="Envoi en masse", index=True, ondelete="set null")
    automation_id = fields.Many2one("primetech.whatsapp.automation", string="Envoi automatique (ancien)", index=True, ondelete="set null")
    automation_rule_id = fields.Many2one("base.automation", string="Envoi automatique", index=True, ondelete="set null")
    # Gestes de WhatsApp Web : réponse citée, réactions, modification, suppression, transfert, étoile
    author_jid = fields.Char(string="Identifiant de l'auteur", help="Participant d'un groupe (pour répondre ou réagir).")
    reply_to_id = fields.Many2one("primetech.whatsapp.message", string="En réponse à", index=True, ondelete="set null")
    quoted_external_id = fields.Char(string="ID du message cité", copy=False)
    quoted_text = fields.Char(string="Message cité")
    quoted_author = fields.Char(string="Auteur du message cité")
    reactions = fields.Json(string="Réactions", copy=False,
                            help="Réaction de chaque participant : {auteur: {emoji, nom}} ; « me » = ce compte WhatsApp.")
    is_edited = fields.Boolean(string="Modifié", copy=False)
    is_revoked = fields.Boolean(string="Supprimé pour tout le monde", copy=False)
    is_forwarded = fields.Boolean(string="Transféré", copy=False)
    is_starred = fields.Boolean(string="Important", copy=False, index=True)
    hidden_for_me = fields.Boolean(string="Supprimé pour moi", copy=False, index=True)
    delivered_at = fields.Datetime(string="Distribué le", copy=False)
    read_at = fields.Datetime(string="Lu le", copy=False)
    send_origin = fields.Selection([
        ("manual", "Envoi direct"), ("scheduled", "Envoi planifié"),
        ("campaign", "Envoi en masse"), ("automation", "Envoi automatique"),
        ("phone", "Depuis le téléphone"),
    ], string="Origine", compute="_compute_send_origin", store=True, index=True)

    @api.depends("direction", "campaign_id", "automation_id", "automation_rule_id", "scheduled_at", "user_id")
    def _compute_send_origin(self):
        for message in self:
            if message.direction != "outgoing":
                message.send_origin = False
            elif message.campaign_id:
                message.send_origin = "campaign"
            elif message.automation_id or message.automation_rule_id:
                message.send_origin = "automation"
            elif message.scheduled_at:
                message.send_origin = "scheduled"
            elif not message.user_id:
                # Message écrit sur le téléphone puis importé dans Odoo.
                message.send_origin = "phone"
            else:
                message.send_origin = "manual"

    @api.model
    def _related_document_models(self):
        return [(model.model, model.name) for model in self.env["ir.model"].sudo().search([("transient", "=", False)])]

    @api.model
    def _type_from_mimetype(self, mimetype):
        mimetype = mimetype or ""
        if mimetype.startswith("image/") and "svg" not in mimetype:
            return "image"
        if mimetype.startswith("video/"):
            return "video"
        if mimetype.startswith("audio/"):
            return "audio"
        return "document"

    def _preview_text(self, with_prefix=True):
        self.ensure_one()
        if self.is_revoked:
            return _("🚫 Ce message a été supprimé")
        text = (self.body or "").strip().replace("\n", " ")
        extra = self.extra or {}
        if self.message_type == "poll":
            text = "📊 %s" % ((extra.get("poll") or {}).get("name") or text or _("Sondage"))
        elif self.message_type == "contact":
            text = "👤 %s" % ", ".join(card.get("name") or "" for card in extra.get("contacts") or []) or _("Contact")
        elif self.message_type == "location":
            text = "📍 %s" % (text or _("Position"))
        # Mentions : « @237699… » affiché avec le nom du participant, comme WhatsApp.
        for number, name in (extra.get("mentions") or {}).items():
            text = text.replace("@%s" % number, "@%s" % (name or "+" + number))
        if not text:
            text = "🎤 Message vocal" if self.is_voice else MEDIA_PREVIEW.get(self.message_type, "")
            if self.message_type == "document" and self.attachment_id:
                text = "📄 %s" % self.attachment_id.name
        if not with_prefix:
            return text[:200]
        prefix = _("Vous : ") if self.direction == "outgoing" else ("%s : " % self.author_name if self.author_name else "")
        return (prefix + text)[:120]

    @api.model_create_multi
    def create(self, vals_list):
        messages = super().create(vals_list)
        # Met à jour l'aperçu de la conversation avec le message le plus récent.
        # Un message seulement planifié ne change pas l'aperçu de la conversation.
        visible = messages.filtered(lambda m: m.state not in ("scheduled", "draft"))
        for conversation in visible.conversation_id:
            latest = max(visible.filtered(lambda m: m.conversation_id == conversation), key=lambda m: (m.date, m.id))
            if not conversation.last_message_at or latest.date >= conversation.last_message_at:
                conversation.write({"last_message_at": latest.date, "last_message_preview": latest._preview_text()})
        return messages

    def _wa_reply_format(self):
        """Message cité au-dessus de la bulle (réponse)."""
        self.ensure_one()
        quoted = self.reply_to_id
        if quoted:
            author = _("Vous") if quoted.direction == "outgoing" else (quoted.author_name or self.conversation_id.name)
            return {"id": quoted.id, "author": author, "text": quoted._preview_text(with_prefix=False),
                    "type": quoted.message_type, "revoked": quoted.is_revoked}
        if self.quoted_text or self.quoted_external_id:
            return {"id": False, "author": self.quoted_author or "", "text": self.quoted_text or "", "type": "text", "revoked": False}
        return False

    def _wa_reactions(self):
        """Réactions regroupées par emoji, comme sous une bulle WhatsApp."""
        self.ensure_one()
        groups = {}
        for author, reaction in (self.reactions or {}).items():
            emoji = (reaction or {}).get("emoji")
            if not emoji:
                continue
            group = groups.setdefault(emoji, {"emoji": emoji, "count": 0, "mine": False, "names": []})
            group["count"] += 1
            group["mine"] = group["mine"] or author == "me"
            group["names"].append(_("Vous") if author == "me" else ((reaction or {}).get("name") or author.split("@")[0]))
        return sorted(groups.values(), key=lambda group: -group["count"])

    def _wa_can_edit(self):
        return (self.direction == "outgoing" and self.state in ("sent", "delivered", "read") and self.external_id
                and not self.is_revoked and (self.body or "").strip() and self.message_type == "text"
                and fields.Datetime.now() - self.date <= EDIT_DELAY)

    def _wa_can_revoke(self):
        return (self.direction == "outgoing" and self.state in ("sent", "delivered", "read") and self.external_id
                and not self.is_revoked and fields.Datetime.now() - self.date <= REVOKE_DELAY)

    def _wa_format(self):
        self.ensure_one()
        attachment = self.attachment_id
        if self.is_revoked:
            # Comme WhatsApp : le contenu disparaît pour tout le monde.
            return dict(self._wa_format_base(False), body="", type="text", attachment=False, media_pending=False,
                        media_error="", reply=False, reactions=[], can_edit=False, can_revoke=False)
        return self._wa_format_base(attachment)

    def _wa_poll_format(self, poll):
        """Résultats d'un sondage : votes par option, votants, choix de ce compte."""
        votes = poll.get("votes") or {}
        names = poll.get("voter_names") or {}
        conversation = self.conversation_id
        options = []
        for name in poll.get("options") or []:
            voters = [voter for voter, chosen in votes.items() if name in (chosen or [])]
            options.append({
                "name": name, "count": len(voters), "mine": "me" in voters,
                "voters": [_("Vous") if voter == "me" else (names.get(voter) or (conversation.name if not conversation.is_group
                           else voter.split("@")[0])) for voter in voters],
            })
        return {"name": poll.get("name") or "", "multiple": int(poll.get("selectable") or 0) != 1,
                "options": options, "total": sum(1 for chosen in votes.values() if chosen)}

    def _wa_extra_format(self):
        extra = dict(self.extra or {})
        extra.pop("mention_jids", None)
        if extra.get("poll"):
            extra["poll"] = self._wa_poll_format(extra["poll"])
        return extra

    def _wa_format_base(self, attachment):
        self.ensure_one()
        return {
            "extra": self._wa_extra_format(),
            "reply": self._wa_reply_format(),
            "reactions": self._wa_reactions(),
            "edited": self.is_edited,
            "revoked": self.is_revoked,
            "forwarded": self.is_forwarded,
            "starred": self.is_starred,
            "can_edit": bool(self._wa_can_edit()),
            "can_revoke": bool(self._wa_can_revoke()),
            "id": self.id,
            "conversation_id": self.conversation_id.id,
            "body": self.body or "",
            "direction": self.direction,
            "type": self.message_type,
            "is_voice": self.is_voice,
            "seconds": self.audio_seconds,
            "media_pending": self.media_pending and not attachment,
            "media_error": self.media_error or "",
            "state": self.state,
            "error": self.error_message or "",
            "author_name": self.author_name or "",
            # Nom de l'expéditeur Odoo, utile quand plusieurs utilisateurs partagent le compte.
            "sender_name": self.user_id.name if self.user_id and self.user_id != self.env.user else "",
            "date": fields.Datetime.to_string(self.date),
            "scheduled_at": fields.Datetime.to_string(self.scheduled_at) if self.scheduled_at else False,
            "attachment": {
                "id": attachment.id, "name": attachment.name, "mimetype": attachment.mimetype or "",
            } if attachment else False,
        }

    def action_send_now(self):
        for message in self:
            message._send()
        return True

    def action_schedule(self):
        self.write({"state": "scheduled"})
        return True

    def _attach_report(self):
        """Génère le PDF du document lié (envois automatiques ou rapides) juste avant l'envoi."""
        for message in self.filtered(lambda m: m.report_ref and m.related_document and not m.attachment_id):
            document = message.related_document
            ref = message.report_ref
            report = self.env["ir.actions.report"].browse(int(ref)).exists() if ref.isdigit() else self.env.ref(ref, raise_if_not_found=False)
            if not report or not document.exists():
                continue
            try:
                pdf, _format = report.sudo()._render_qweb_pdf(report, document.ids)
            except Exception:
                # Sans PDF (moteur indisponible…), le message part quand même avec son texte.
                _logger.warning("PDF WhatsApp impossible pour %s", document.display_name, exc_info=True)
                continue
            name = "%s.pdf" % (document.display_name or "document").replace("/", "-")
            message.attachment_id = self.env["ir.attachment"].sudo().create({
                "name": name, "raw": pdf, "mimetype": "application/pdf",
                "res_model": message._name, "res_id": message.id,
            })

    def _send(self):
        for message in self:
            conversation = message.conversation_id
            target = {"jid": conversation.jid} if conversation.jid else {}
            try:
                message._attach_report()
                extra = {"quoted": message._bridge_quoted(), "forwarded": message.is_forwarded}
                data = message.extra or {}
                if message.message_type == "poll" and data.get("poll"):
                    poll = data["poll"]
                    result = message.account_id._bridge_send("poll", conversation.phone, name=poll.get("name"),
                                                             options=poll.get("options"), multiple=int(poll.get("selectable") or 0) != 1,
                                                             **target, **extra)
                elif message.message_type == "contact" and data.get("contacts"):
                    result = message.account_id._bridge_send("contact", conversation.phone, contacts=[
                        {"name": card.get("name"), "phone": (card.get("phones") or [""])[0]} for card in data["contacts"]],
                        **target, **extra)
                elif message.message_type == "location" and data.get("location"):
                    location = data["location"]
                    result = message.account_id._bridge_send("location", conversation.phone, lat=location.get("lat"),
                                                             lng=location.get("lng"), name=location.get("name") or "",
                                                             address=location.get("address") or "", **target, **extra)
                elif message.attachment_id:
                    result = message.account_id.send_attachment(
                        conversation.phone, message.attachment_id, message.body, voice=message.is_voice,
                        sticker=message.message_type == "sticker", **target, **extra)
                else:
                    result = message.account_id.send_text(conversation.phone, message.body or "", mentions=data.get("mention_jids"),
                                                          **target, **extra)
                values = {
                    "state": "sent", "date": fields.Datetime.now(),
                    "external_id": (result.get("messages") or [{}])[0].get("id"), "error_message": False,
                }
                if result.get("link"):
                    values["extra"] = dict(data, link=result["link"])
                message.write(values)
                # Le connecteur renvoie l'identifiant WhatsApp réel du destinataire.
                if result.get("jid") and result["jid"] != conversation.jid and not conversation.is_group:
                    conversation.jid = result["jid"]
                conversation.write({"last_message_at": message.date, "last_message_preview": message._preview_text()})
            except Exception as exc:  # Retain the failure on the message and continue the queue.
                message.write({"state": "failed", "error_message": str(exc)})
        return True

    @api.model
    def _cron_send_scheduled_messages(self):
        messages = self.search([("state", "=", "scheduled"), ("scheduled_at", "<=", fields.Datetime.now())],
                               order="scheduled_at, id", limit=100)
        for message in messages:
            message._send()
            # Enregistre chaque envoi : une erreur plus loin ne fait pas renvoyer les précédents.
            self.env.cr.commit()
            if message.state != "failed":
                message.account_id._notify_inbox(message.conversation_id, message)

    @api.model
    def _date_from_timestamp(self, timestamp):
        try:
            value = int(timestamp or 0)
        except (TypeError, ValueError):
            value = 0
        if not value:
            return fields.Datetime.now()
        return datetime.fromtimestamp(value, tz=timezone.utc).replace(tzinfo=None)

    @api.model
    def _values_from_bridge(self, conversation, payload):
        """Valeurs d'un message transmis par le connecteur WhatsApp Web."""
        message_type = payload.get("type") or "text"
        if message_type not in dict(self._fields["message_type"].selection):
            message_type = "other"
        from_me = bool(payload.get("from_me"))
        media = payload.get("media") or {}
        # Message envoyé : dernier état de livraison connu de WhatsApp (envoyé, distribué, lu).
        state = payload.get("state") if payload.get("state") in OUTGOING_STATES else "sent"
        return {
            "conversation_id": conversation.id,
            "direction": "outgoing" if from_me else "incoming",
            "state": state if from_me else "received",
            "message_type": message_type,
            "is_voice": bool(media.get("ptt")),
            "audio_seconds": int(media.get("seconds") or 0),
            "media_pending": bool(media) and not media.get("data"),
            "body": payload.get("text") or "",
            "author_name": clean_display_name(payload.get("author_name")) or False,
            "author_jid": payload.get("author") or False,
            "quoted_external_id": (payload.get("quoted") or {}).get("id") or False,
            "quoted_text": (payload.get("quoted") or {}).get("text") or False,
            "quoted_author": ((payload.get("quoted") or {}).get("participant") or "").split("@")[0] or False,
            "is_forwarded": bool(payload.get("forwarded")),
            "extra": payload.get("extra") or False,
            "external_id": payload.get("id"),
            "date": self._date_from_timestamp(payload.get("timestamp")),
        }

    @api.model
    def receive_from_bridge(self, account, chat, payload):
        """Enregistre un message reçu ou envoyé depuis le téléphone (temps réel)."""
        synced = bool(chat.get("name_synced"))  # connecteur récent : noms exacts du téléphone
        conversation = self.env["primetech.whatsapp.conversation"].find_or_create(
            account, chat.get("phone") or payload.get("phone"), jid=chat.get("jid") or payload.get("jid"),
            name=chat.get("name") or (payload.get("push_name") if not payload.get("from_me") else False),
            is_group=bool(chat.get("is_group")),
            phone_name=(chat.get("name") or "") if synced else None,
            push_name=(chat.get("push_name") or "") if synced else None,
        )
        if not conversation.avatar_checked_at:
            conversation._fetch_avatars(limit=1)
        conversation._apply_chat_state({key: chat[key] for key in ("pinned", "archived", "mute_until", "marked_unread",
                                                                   "ephemeral", "labels") if key in chat})
        if payload.get("id") and self.search_count([("conversation_id", "=", conversation.id), ("external_id", "=", payload["id"])]):
            return self.browse()
        message = self.create(self._values_from_bridge(conversation, payload))
        message._link_quoted()
        media = payload.get("media") or {}
        if media.get("data"):
            message.attachment_id = self.env["ir.attachment"].create({
                "name": media.get("filename") or "whatsapp-%s" % message.id,
                "raw": base64.b64decode(media["data"]), "mimetype": media.get("mimetype") or "application/octet-stream",
                "res_model": message._name, "res_id": message.id,
            })
            if message.message_type == "document":
                conversation.last_message_preview = message._preview_text()
        if message.direction == "incoming":
            conversation.unread_count += 1
        account._notify_inbox(conversation, message)
        return message

    # ------------------------------------------------------------------ fichiers des anciens messages

    def _attach_media(self, media):
        self.ensure_one()
        self.write({
            "attachment_id": self.env["ir.attachment"].sudo().create({
                "name": media.get("filename") or "whatsapp-%s" % self.id,
                "raw": base64.b64decode(media["data"]),
                "mimetype": media.get("mimetype") or "application/octet-stream",
                "res_model": self._name, "res_id": self.id,
            }).id,
            "media_pending": False, "media_error": False,
            "is_voice": self.is_voice or bool(media.get("ptt")),
            "audio_seconds": self.audio_seconds or int(media.get("seconds") or 0),
        })

    def _fetch_media(self):
        """Télécharge depuis le connecteur le fichier des messages qui n'en ont pas encore.
        Renvoie les messages encore en attente (historique demandé au téléphone)."""
        waiting = self.browse()
        for message in self.filtered(lambda m: m.media_pending and not m.attachment_id):
            conversation = message.conversation_id
            account = conversation.account_id
            if not message.external_id or not conversation.jid or account.web_connection_state != "connected":
                waiting |= message
                continue
            try:
                result = account._bridge_request("GET", "/sessions/%s/media" % account.web_session_id, timeout=90,
                                                 params={"jid": conversation.jid, "message_id": message.external_id})
            except Exception as error:
                _logger.info("Fichier WhatsApp %s non récupéré : %s", message.external_id, error)
                waiting |= message
                continue
            status = result.get("status")
            if status == "ok" and (result.get("media") or {}).get("data"):
                message._attach_media(result["media"])
            elif status == "requested":
                waiting |= message
            else:
                # Fichier définitivement indisponible (expiré, trop volumineux, absent de l'historique).
                message.write({"media_pending": False, "media_error": result.get("error") or _("Fichier indisponible.")})
        return waiting

    @api.model
    def wa_fetch_media(self, message_ids):
        """Interface : récupère les fichiers manquants des messages affichés."""
        messages = self.browse(message_ids).exists()
        messages.check_access("read")
        messages.sudo()._fetch_media()
        return [message._wa_format() for message in messages]

    @api.model
    def _cron_fetch_pending_media(self, limit=40):
        """Récupère progressivement les fichiers des anciennes conversations (les plus récents d'abord)."""
        messages = self.search([("media_pending", "=", True), ("attachment_id", "=", False)],
                               order="date desc, id desc", limit=limit)
        for message in messages:
            message._fetch_media()
            self.env.cr.commit()

    @api.model
    def apply_receipt(self, account, external_id, state):
        """Accusé WhatsApp d'un message envoyé : envoyé -> distribué -> lu (jamais de retour en arrière)."""
        order = {"sent": 1, "delivered": 2, "read": 3}
        if not external_id or state not in order:
            return self.browse()
        message = self.search([("account_id", "=", account.id), ("external_id", "=", external_id),
                               ("direction", "=", "outgoing")], limit=1)
        if not message or order.get(message.state, 0) >= order[state]:
            return self.browse()
        values = {"state": state}
        now = fields.Datetime.now()
        if state in ("delivered", "read") and not message.delivered_at:
            values["delivered_at"] = now
        if state == "read":
            values["read_at"] = now
        message.write(values)
        account._notify_receipt(message)
        return message

    @api.model
    def receive_from_webhook(self, account, phone, payload):
        """Compatibilité : ancien format de message (texte seul)."""
        message_type = payload.get("type", "other")
        content = payload.get(message_type, {}) if isinstance(payload.get(message_type), dict) else {}
        text = content.get("body") if message_type == "text" else content.get("caption") or _("Média reçu (%s)") % message_type
        return self.receive_from_bridge(account, {"phone": phone}, {
            "id": payload.get("id"), "timestamp": payload.get("timestamp"),
            "type": message_type if message_type == "text" else "other", "text": text,
        })

    # ------------------------------------------------------------------
    # Gestes de WhatsApp Web
    # ------------------------------------------------------------------

    def _bridge_ref(self):
        """Référence du message pour le connecteur (clé WhatsApp)."""
        self.ensure_one()
        return {"id": self.external_id, "from_me": self.direction == "outgoing", "participant": self.author_jid or "",
                "text": (self.body or "")[:300]}

    def _bridge_quoted(self):
        self.ensure_one()
        quoted = self.reply_to_id
        return quoted._bridge_ref() if quoted and quoted.external_id else None

    def _link_quoted(self):
        """Relie une réponse reçue au message cité quand il est connu dans Odoo."""
        for message in self.filtered(lambda m: m.quoted_external_id and not m.reply_to_id):
            quoted = self.search([("conversation_id", "=", message.conversation_id.id),
                                  ("external_id", "=", message.quoted_external_id)], limit=1)
            if quoted:
                message.reply_to_id = quoted

    def _notify_update(self):
        for message in self:
            message.account_id._notify_message_update(message)

    def _check_wa_access(self, message_ids):
        messages = self.browse(message_ids).exists()
        if not messages:
            raise UserError(_("Ce message n'existe plus."))
        messages.check_access("write")
        return messages

    def _bridge_call(self, path, payload):
        """Action WhatsApp sur ce message ; erreur claire si le compte n'est pas connecté."""
        self.ensure_one()
        account = self.account_id
        if not self.external_id or not self.conversation_id.jid:
            raise UserError(_("Ce message n'a pas encore d'identifiant WhatsApp."))
        if account.web_connection_state != "connected":
            raise UserError(_("Le compte WhatsApp n'est pas connecté."))
        return account._bridge_request("POST", "/sessions/%s/%s" % (account.web_session_id, path),
                                       json=dict(payload, jid=self.conversation_id.jid, message=self._bridge_ref()), timeout=20)

    @api.model
    def wa_react(self, message_id, emoji=""):
        """Ajoute, change ou retire (emoji vide) la réaction du compte sur un message."""
        message = self._check_wa_access([message_id]).sudo()
        mine = ((message.reactions or {}).get("me") or {}).get("emoji")
        emoji = "" if emoji == mine else (emoji or "")
        message._bridge_call("react", {"emoji": emoji})
        message._set_reaction("me", emoji)
        return message._wa_format()

    def _set_reaction(self, author, emoji, name=""):
        self.ensure_one()
        reactions = dict(self.reactions or {})
        if emoji:
            reactions[author] = {"emoji": emoji, "name": name or (reactions.get(author) or {}).get("name") or ""}
        else:
            reactions.pop(author, None)
        self.reactions = reactions
        self._notify_update()

    @api.model
    def wa_edit(self, message_id, body):
        message = self._check_wa_access([message_id]).sudo()
        body = (body or "").strip()
        if not body:
            raise UserError(_("Le message ne peut pas être vide."))
        if not message._wa_can_edit():
            raise UserError(_("WhatsApp ne permet de modifier un message texte que pendant 15 minutes après son envoi."))
        message._bridge_call("edit", {"text": body})
        message.write({"body": body, "is_edited": True})
        message._refresh_preview()
        message._notify_update()
        return message._wa_format()

    @api.model
    def wa_revoke(self, message_id):
        """Supprimer pour tout le monde."""
        message = self._check_wa_access([message_id]).sudo()
        if not message._wa_can_revoke():
            raise UserError(_("Ce message ne peut plus être supprimé pour tout le monde."))
        message._bridge_call("delete", {})
        message.is_revoked = True
        message._refresh_preview()
        message._notify_update()
        return message._wa_format()

    @api.model
    def wa_delete_for_me(self, message_ids):
        """Supprimer pour moi : le message disparaît de la discussion dans Odoo."""
        messages = self._check_wa_access(message_ids).sudo()
        messages.hidden_for_me = True
        for message in messages:
            message._refresh_preview()
            message.account_id._notify_message_update(message, removed=True)
        return True

    @api.model
    def wa_star(self, message_ids, star=True):
        messages = self._check_wa_access(message_ids).sudo()
        for message in messages:
            if message.external_id and message.account_id.web_connection_state == "connected":
                try:
                    message._bridge_call("star", {"star": bool(star)})
                except UserError:
                    _logger.info("Étoile non synchronisée avec le téléphone pour %s", message.external_id)
        messages.is_starred = bool(star)
        messages._notify_update()
        return [message._wa_format() for message in messages]

    @api.model
    def wa_forward(self, message_ids, conversation_ids):
        """Transfère des messages (texte et fichiers) vers d'autres discussions, avec la mention « Transféré »."""
        messages = self._check_wa_access(message_ids).sudo().filtered(lambda m: not m.is_revoked)
        Conversation = self.env["primetech.whatsapp.conversation"]
        targets = Conversation.browse(conversation_ids).exists()
        targets.check_access("write")
        results = []
        for target in targets:
            sent = self.browse()
            for message in messages.sorted(lambda m: (m.date, m.id)):
                copy = self.create({
                    "conversation_id": target.id, "direction": "outgoing", "message_type": message.message_type,
                    "is_voice": message.is_voice, "audio_seconds": message.audio_seconds, "body": message.body or "",
                    "user_id": self.env.uid, "is_forwarded": True,
                })
                if message.attachment_id:
                    copy.attachment_id = message.attachment_id.copy({"res_model": copy._name, "res_id": copy.id})
                sent |= copy
            sent._send()
            results.append({"conversation": target._wa_format(), "messages": [m._wa_format() for m in sent]})
            target.account_id._notify_inbox(target, sent[-1:] if sent else False)
        return results

    @api.model
    def wa_info(self, message_id):
        """Infos du message : envoyé, distribué, lu."""
        message = self._check_wa_access([message_id])
        to_string = lambda value: fields.Datetime.to_string(value) if value else False
        return {"sent_at": to_string(message.date), "delivered_at": to_string(message.delivered_at),
                "read_at": to_string(message.read_at), "state": message.state}

    def _set_poll_vote(self, voter, options, name=""):
        self.ensure_one()
        extra = dict(self.extra or {})
        poll = dict(extra.get("poll") or {})
        poll["votes"] = dict(poll.get("votes") or {}, **{voter: list(options)})
        if name:
            poll["voter_names"] = dict(poll.get("voter_names") or {}, **{voter: name})
        extra["poll"] = poll
        self.extra = extra
        self._notify_update()

    @api.model
    def wa_poll_vote(self, message_id, options):
        """Vote (ou retire son vote avec une liste vide) sur un sondage, comme sur le téléphone."""
        message = self._check_wa_access([message_id]).sudo()
        poll = (message.extra or {}).get("poll")
        if not poll:
            raise UserError(_("Ce message n'est pas un sondage."))
        options = [option for option in options or [] if option in (poll.get("options") or [])]
        if int(poll.get("selectable") or 0) == 1:
            options = options[:1]
        message._bridge_call("poll/vote", {"options": options})
        message._set_poll_vote("me", options)
        return message._wa_format()

    def _refresh_preview(self):
        """Aperçu de la discussion après modification, suppression ou masquage du dernier message."""
        for conversation in self.conversation_id:
            last = self.search([("conversation_id", "=", conversation.id), ("hidden_for_me", "=", False),
                                ("state", "not in", ("scheduled", "draft"))], order="date desc, id desc", limit=1)
            conversation.last_message_preview = last._preview_text() if last else ""

    @api.model
    def apply_bridge_event(self, account, payload):
        """Événement du connecteur : réaction, suppression, modification d'un message, présence d'un contact."""
        kind = payload.get("kind")
        if kind == "presence":
            account._notify_presence(payload)
            return True
        Conversation = self.env["primetech.whatsapp.conversation"]
        if kind in ("ephemeral", "label_assoc"):
            conversation = Conversation.with_context(active_test=False).search(
                [("account_id", "=", account.id), ("jid", "=", payload.get("jid"))], limit=1)
            if not conversation:
                return False
            if kind == "ephemeral":
                conversation._apply_chat_state({"ephemeral": int(payload.get("seconds") or 0)})
                conversation._add_system_message(conversation._ephemeral_notice(int(payload.get("seconds") or 0)))
            else:
                label = self.env["primetech.whatsapp.label"].search(
                    [("account_id", "=", account.id), ("external_id", "=", str(payload.get("label_id") or ""))], limit=1)
                if label:
                    conversation.label_ids = [(4 if payload.get("type") == "add" else 3, label.id)]
            account._notify_conversation(conversation)
            return True
        if kind == "label":
            self.env["primetech.whatsapp.label"]._upsert_from_bridge(account, payload.get("label") or {})
            account._notify_users("primetech_whatsapp_labels", {"account_id": account.id})
            return True
        if kind == "status":
            self.env["primetech.whatsapp.status"]._receive_from_bridge(account, payload.get("status") or {})
            return True
        if kind == "status_revoke":
            self.env["primetech.whatsapp.status"].search(
                [("account_id", "=", account.id), ("external_id", "=", payload.get("id"))]).unlink()
            account._notify_users("primetech_whatsapp_status_update", {"account_id": account.id})
            return True
        message = self.search([("account_id", "=", account.id), ("external_id", "=", payload.get("id"))], limit=1)
        if not message:
            return False
        if kind == "poll_vote":
            message._set_poll_vote(payload.get("voter") or "?", payload.get("options") or [], payload.get("voter_name") or "")
        elif kind == "reaction":
            message._set_reaction(payload.get("author") or "?", payload.get("emoji") or "", payload.get("author_name") or "")
        elif kind == "revoke" and not message.is_revoked:
            message.is_revoked = True
            message._refresh_preview()
            message._notify_update()
        elif kind == "edit" and (payload.get("text") or "") != (message.body or ""):
            message.write({"body": payload.get("text") or "", "is_edited": True})
            message._refresh_preview()
            message._notify_update()
        return True
