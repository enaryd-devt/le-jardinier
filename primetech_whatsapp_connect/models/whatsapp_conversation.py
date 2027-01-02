import base64
import logging
import unicodedata

from datetime import timedelta

from odoo import _, api, fields, models
from odoo.exceptions import UserError
from odoo.tools import SQL

from .whatsapp_account import STICKER_KEY_PREFIX

_logger = logging.getLogger(__name__)

# Les listes sont paginées : ne jamais charger l'historique complet dans le navigateur.
INBOX_PAGE_SIZE = 50
MESSAGE_PAGE_SIZE = 50
# Au-delà, un message envoyé resté « Envoyé » a probablement manqué ses accusés (ancien historique).
STALE_STATE_MINUTES = 10
# Caractères de remplissage utilisés comme « nom invisible » sur WhatsApp (affichés en case barrée).
FILLER_CHARACTERS = {0x3164, 0x115F, 0x1160, 0xFFA0, 0x2800, 0x180E, 0x034F}


def clean_display_name(value):
    """Nom affichable : retire les caractères sans glyphe (zone privée comme le logo Apple U+F8FF,
    caractères de format, de remplissage…) ; chaîne vide s'il ne reste rien de lisible."""
    text = "".join(char for char in (value or "") if ord(char) not in FILLER_CHARACTERS
                   and unicodedata.category(char) not in ("Cc", "Cf", "Co", "Cn", "Cs"))
    text = " ".join(text.split())
    if not any(unicodedata.category(char)[0] in "LN" or unicodedata.category(char) == "So" for char in text):
        return ""
    return text


def format_phone_number(digits):
    """Numéro affiché comme sur le téléphone pour un contact non enregistré : +237 6 99 41 06 78."""
    digits = "".join(char for char in (digits or "") if char.isdigit())
    if not digits:
        return ""
    try:
        import phonenumbers
        number = phonenumbers.parse("+" + digits)
        if phonenumbers.is_possible_number(number):
            return phonenumbers.format_number(number, phonenumbers.PhoneNumberFormat.INTERNATIONAL)
    except Exception:  # bibliothèque absente ou numéro non reconnu
        pass
    if digits.startswith("237") and len(digits) == 12:  # Cameroun, comme l'affiche le téléphone
        national = digits[3:]
        return "+237 %s %s %s %s %s" % (national[0], national[1:3], national[3:5], national[5:7], national[7:9])
    return "+" + digits


# Nombre d'autocollants proposés dans le panneau d'envoi (compte WhatsApp puis échanges récents).
STICKER_LIBRARY_SIZE = 96


class WhatsAppConversation(models.Model):
    _name = "primetech.whatsapp.conversation"
    _description = "Conversation WhatsApp"
    _inherit = ["mail.thread", "mail.activity.mixin"]
    # Même ordre que WhatsApp : épinglées d'abord, puis la plus récente activité.
    _order = "pin_order desc, last_message_at desc nulls last, id desc"

    name = fields.Char(compute="_compute_name", store=True)
    account_id = fields.Many2one("primetech.whatsapp.account", required=True, tracking=True)
    partner_id = fields.Many2one("res.partner", tracking=True)
    phone = fields.Char(required=True, index=True, help="Format international sans le signe +.")
    jid = fields.Char(string="Identifiant WhatsApp", index=True, copy=False,
                      help="Identifiant de la discussion côté WhatsApp (contact, groupe…).")
    whatsapp_name = fields.Char(string="Nom WhatsApp", help="Nom affiché par le téléphone : contact enregistré "
                                "dans son carnet d'adresses, ou nom du groupe.")
    push_name = fields.Char(string="Nom choisi par le contact",
                            help="Nom que le contact s'est donné sur WhatsApp (« ~Nom » sur le téléphone).")
    is_group = fields.Boolean(string="Groupe")
    unread_count = fields.Integer(string="Non lus", default=0)
    pin_order = fields.Integer(string="Épinglée", default=0,
                               help="Horodatage d'épinglage sur WhatsApp (0 = non épinglée).")
    archived = fields.Boolean(string="Archivée sur WhatsApp")
    mute_until = fields.Integer(string="En sourdine jusqu'au", default=0,
                                help="Horodatage de fin de sourdine (secondes) ; -1 = toujours ; 0 = son actif.")
    marked_unread = fields.Boolean(string="Marquée comme non lue")
    presence_tracked = fields.Boolean(string="Suivre la présence", help="Enregistre quand ce contact est en ligne.")
    presence_online = fields.Boolean(string="En ligne", readonly=True)
    presence_since = fields.Datetime(string="En ligne depuis", readonly=True)
    last_seen_at = fields.Datetime(string="Dernière présence", readonly=True)
    presence_log_ids = fields.One2many("primetech.whatsapp.presence.log", "conversation_id", string="Historique de présence")
    ephemeral_seconds = fields.Integer(string="Messages éphémères (s)", default=0,
                                       help="Durée de vie des messages de la discussion (0 = désactivé).")
    label_ids = fields.Many2many("primetech.whatsapp.label", "primetech_whatsapp_conversation_label_rel",
                                 "conversation_id", "label_id", string="Étiquettes")
    avatar_128 = fields.Image(string="Photo WhatsApp", max_width=128, max_height=128)
    avatar_checked_at = fields.Datetime(string="Photo vérifiée le", copy=False)
    last_message_preview = fields.Char(string="Dernier message")
    message_ids = fields.One2many("primetech.whatsapp.message", "conversation_id")
    last_message_at = fields.Datetime(index=True)
    active = fields.Boolean(default=True)
    composer_body = fields.Text(string="Message à envoyer", copy=False)
    composer_attachment_id = fields.Many2one("ir.attachment", string="Pièce jointe", copy=False)

    _sql_constraints = [
        ("whatsapp_conversation_unique", "unique(account_id, phone)",
         "Une conversation existe déjà pour ce numéro et ce compte."),
    ]

    @api.depends("partner_id", "whatsapp_name", "push_name", "phone", "jid", "is_group", "account_id.web_session_id")
    def _compute_name(self):
        """Même nom que sur le téléphone (compte WhatsApp Web) : contact enregistré dans son carnet,
        nom du groupe, sinon le numéro. Compte API Meta (sans carnet) : contact Odoo d'abord."""
        for conversation in self:
            saved = clean_display_name(conversation.whatsapp_name)
            if conversation.account_id.web_session_id and not conversation.is_group:
                if (conversation.jid or "").endswith("@lid"):
                    # Numéro masqué par WhatsApp : le nom choisi par le contact vaut mieux qu'un identifiant.
                    name = saved or clean_display_name(conversation.push_name) or conversation.phone
                else:
                    name = saved or format_phone_number(conversation.phone) or conversation.phone
            else:
                name = (clean_display_name(conversation.partner_id.display_name) if not conversation.is_group else "") \
                    or saved or conversation.phone
            conversation.name = name

    @api.model
    def normalize_phone(self, phone):
        return "".join(char for char in (phone or "") if char.isdigit())

    @api.model
    def international_phone(self, phone, partner=False, account=False):
        """Numéro au format international sans « + » : ajoute l'indicatif du pays s'il manque
        (699 41 06 78 -> 237699410678 pour un contact ou une société au Cameroun)."""
        raw = (phone or "").strip()
        digits = self.normalize_phone(raw)
        if raw.startswith("00"):
            return digits[2:]
        if raw.startswith("+") or not digits:
            return digits
        # Indicatif : pays du contact, sinon indicatif par défaut du compte (+237).
        country = partner and partner.country_id
        code = str(country.phone_code or "") if country else ""
        code = code or (account and account.default_country_code or "") or "237"
        code = "".join(char for char in code if char.isdigit())
        if code and not (digits.startswith(code) and len(digits) > 9):
            digits = code + digits.lstrip("0")
        return digits

    @api.model
    def _find_partner(self, phone):
        """Contact dont le téléphone correspond, quel que soit son format (+237 699 41 06 78…)."""
        partner_model = self.env["res.partner"]
        phone = self.normalize_phone(phone)
        if len(phone) < 8:
            return partner_model
        columns = ["phone"] + (["mobile"] if "mobile" in partner_model._fields and partner_model._fields["mobile"].store else [])
        # Comparaison des seuls chiffres des 9 derniers caractères significatifs.
        condition = SQL(" OR ").join(
            SQL("regexp_replace(COALESCE(%s, ''), '[^0-9]', '', 'g') LIKE %s", SQL.identifier(column), "%" + phone[-9:])
            for column in columns
        )
        self.env.cr.execute(SQL("SELECT id FROM res_partner WHERE active AND (%s) ORDER BY id LIMIT 20", condition))
        ids = [row[0] for row in self.env.cr.fetchall()]
        # La recherche ORM réapplique les droits d'accès de l'utilisateur.
        return partner_model.search([("id", "in", ids)], limit=1) if ids else partner_model

    @api.model
    def find_or_create(self, account, phone, partner=False, jid=False, name=False, is_group=False,
                       phone_name=None, push_name=None):
        """phone_name / push_name (connecteur) : noms du téléphone, appliqués tels quels, même vides
        (contact retiré du carnet -> le numéro s'affiche de nouveau, comme sur le téléphone)."""
        if phone_name is not None and not phone_name and is_group:
            phone_name = None  # nom du groupe pas encore reçu : on garde celui qu'on connaît
        if phone_name is not None:
            name = phone_name or False
        if jid:
            phone = self.normalize_phone(phone) or self.normalize_phone(jid)
        else:
            # Numéro saisi dans Odoo (fiche contact…) : on complète l'indicatif et l'identifiant WhatsApp.
            phone = self.international_phone(phone, partner, account)
            jid = "%s@s.whatsapp.net" % phone if len(phone) >= 8 else False
        conversation = self.browse()
        if jid:
            conversation = self.with_context(active_test=False).search(
                [("account_id", "=", account.id), ("jid", "=", jid)], limit=1)
        if not conversation:
            conversation = self.with_context(active_test=False).search(
                [("account_id", "=", account.id), ("phone", "=", phone)], limit=1)
        if not conversation:
            if not partner and not is_group:
                partner = self._find_partner(phone)
            conversation = self.create({
                "account_id": account.id, "phone": phone, "partner_id": partner.id if partner else False,
                "jid": jid or False, "whatsapp_name": name or False, "is_group": is_group,
                "push_name": push_name or False,
            })
        else:
            values = {}
            if jid and not conversation.jid:
                values["jid"] = jid
            if phone_name is not None:
                if (name or False) != (conversation.whatsapp_name or False):
                    values["whatsapp_name"] = name or False
            elif name and name != conversation.whatsapp_name:
                values["whatsapp_name"] = name
            if push_name is not None and (push_name or False) != (conversation.push_name or False):
                values["push_name"] = push_name or False
            if not conversation.active:
                values["active"] = True
            if not conversation.partner_id and not conversation.is_group and not is_group:
                found = partner or self._find_partner(phone)
                if found:
                    values["partner_id"] = found.id
            if values:
                conversation.write(values)
        return conversation

    def _fetch_avatars(self, limit=40):
        """Récupère la photo de profil WhatsApp des conversations (au plus une fois par semaine)."""
        stale = fields.Datetime.now() - timedelta(days=7)
        todo = self.filtered(lambda c: c.jid and (not c.avatar_checked_at or c.avatar_checked_at < stale))[:limit]
        for conversation in todo:
            account = conversation.account_id
            values = {"avatar_checked_at": fields.Datetime.now()}
            try:
                result = account._bridge_request("GET", "/sessions/%s/avatar" % account.web_session_id,
                                                 params={"jid": conversation.jid}, timeout=15)
                if result.get("data"):
                    values["avatar_128"] = result["data"]
            except UserError:
                continue  # connecteur indisponible : nouvel essai à la prochaine synchronisation
            conversation.write(values)

    # ------------------------------------------------------------------
    # Formulaire (conservé : utile depuis la fiche contact)
    # ------------------------------------------------------------------

    def action_send_composer(self):
        self.ensure_one()
        if not self.composer_body and not self.composer_attachment_id:
            raise UserError(_("Saisissez un message ou ajoutez une pièce jointe."))
        message = self.env["primetech.whatsapp.message"].create({
            "conversation_id": self.id,
            "direction": "outgoing",
            "message_type": "document" if self.composer_attachment_id else "text",
            "body": self.composer_body or "",
            "attachment_id": self.composer_attachment_id.id,
        })
        message.action_send_now()
        self.write({"composer_body": False, "composer_attachment_id": False})
        return {"type": "ir.actions.client", "tag": "reload"}

    def action_new_message(self):
        self.ensure_one()
        return {
            "type": "ir.actions.act_window", "name": _("Nouveau message"),
            "res_model": "primetech.whatsapp.message", "view_mode": "form", "target": "new",
            "context": {"default_conversation_id": self.id, "default_direction": "outgoing"},
        }

    def action_open_inbox(self):
        """Ouvre l'interface de discussion WhatsApp sur cette conversation."""
        self.ensure_one()
        return {
            "type": "ir.actions.client", "tag": "primetech_whatsapp_inbox",
            "name": _("Conversations WhatsApp"),
            "params": {"conversation_id": self.id, "account_id": self.account_id.id},
        }

    @api.model
    def action_open_from_chatter(self, model_name, record_id):
        """Open the recipient's WhatsApp thread from any document chatter."""
        record = self.env[model_name].browse(record_id).exists()
        if not record:
            raise UserError(_("Ce document n'existe plus."))
        record.check_access("read")
        if model_name == "res.partner":
            partner = record
        elif "partner_id" in record._fields:
            partner = record.partner_id
        elif model_name == "res.users":
            partner = record.partner_id
        else:
            raise UserError(_("Ce document n'a pas de contact destinataire pour WhatsApp."))
        if not partner:
            raise UserError(_("Aucun contact destinataire n'est renseigné sur ce document."))
        phone = (partner.mobile if "mobile" in partner._fields else False) or partner.phone
        if not phone:
            raise UserError(_("Le contact %s n'a pas de numéro de téléphone.") % partner.display_name)
        company = getattr(record, "company_id", False) or self.env.company
        account = self.env["primetech.whatsapp.account"]._default_sender(company)
        if not account:
            raise UserError(_("Aucun compte WhatsApp actif n'est disponible pour cette société."))
        conversation = self.find_or_create(account, phone, partner)
        return conversation.action_open_inbox()

    # ------------------------------------------------------------------
    # API de l'interface de discussion (client action primetech_whatsapp_inbox)
    # ------------------------------------------------------------------

    def _wa_format(self):
        self.ensure_one()
        return {
            "id": self.id,
            "name": self.name or self.phone,
            "phone": self.phone,
            # Contact non enregistré sur le téléphone : « ~Nom » qu'il s'est donné, affiché sous le numéro.
            "saved_name": bool(clean_display_name(self.whatsapp_name)),
            "push_name": clean_display_name(self.push_name),
            "jid": self.jid or "",
            "is_group": self.is_group,
            "partner_id": self.partner_id.id or False,
            "account_id": self.account_id.id,
            "unread_count": self.unread_count,
            "pinned": bool(self.pin_order),
            "pin_order": self.pin_order,
            "archived": self.archived,
            "muted": bool(self._is_muted()),
            "marked_unread": self.marked_unread,
            "ephemeral": self.ephemeral_seconds,
            "presence": self._presence_format(),
            "labels": [label._wa_format() for label in self.label_ids],
            "avatar": bool(self.avatar_128),
            "avatar_unique": fields.Datetime.to_string(self.avatar_checked_at) if self.avatar_checked_at else "",
            "preview": self.last_message_preview or "",
            "last_message_at": fields.Datetime.to_string(self.last_message_at) if self.last_message_at else False,
        }

    # ------------------------------------------------------------------ présence (en ligne / vu à)

    def _presence_format(self):
        self.ensure_one()
        to_string = lambda value: fields.Datetime.to_string(value) if value else False
        return {"online": self.presence_online, "since": to_string(self.presence_since),
                "last_seen": to_string(self.last_seen_at), "tracked": self.presence_tracked}

    def _apply_presence(self, state, last_seen=0):
        """Présence reçue de WhatsApp : ouvre ou ferme une période « en ligne » dans l'historique.
        « écrit… » et « enregistre… » comptent comme en ligne ; seuls les changements sont écrits."""
        self.ensure_one()
        now = fields.Datetime.now()
        Log = self.env["primetech.whatsapp.presence.log"].sudo()
        online = state in ("available", "composing", "recording", "paused")
        if online and not self.presence_online:
            self.sudo().write({"presence_online": True, "presence_since": now})
            Log.create({"conversation_id": self.id, "start_at": now})
        elif state == "unavailable":
            seen = self.env["primetech.whatsapp.message"]._date_from_timestamp(last_seen) if last_seen else now
            if self.presence_online:
                self._set_offline(seen)
            elif not self.last_seen_at or seen > self.last_seen_at:
                self.sudo().last_seen_at = seen

    def _set_offline(self, when=False):
        """Clôt les périodes en ligne ouvertes (contact hors ligne, connecteur déconnecté, suivi arrêté)."""
        when = when or fields.Datetime.now()
        for conversation in self.sudo():
            open_logs = conversation.presence_log_ids.filtered(lambda log: not log.end_at)
            for log in open_logs:
                log.end_at = max(when, log.start_at)
            conversation.write({"presence_online": False, "presence_since": False, "last_seen_at": when})

    @api.model
    def wa_presence_track(self, conversation_id, track=True):
        """Suivre (ou ne plus suivre) la présence d'un contact."""
        conversation = self._check_conversation(conversation_id)
        if conversation.is_group:
            raise UserError(_("La présence ne se suit que pour un contact, pas pour un groupe."))
        conversation.presence_tracked = bool(track)
        if not track and conversation.presence_online:
            conversation._set_offline()
        conversation.account_id._push_presence_config()
        return self.wa_presence_history(conversation.id)

    @api.model
    def wa_presence_history(self, conversation_id, limit=30):
        """Panneau « Présence » : état, dernière présence, temps en ligne et dernières connexions."""
        conversation = self.browse(conversation_id).exists()
        if not conversation:
            raise UserError(_("Cette conversation n'existe plus."))
        now = fields.Datetime.now()
        tz_now = fields.Datetime.context_timestamp(self, now)
        day_start = fields.Datetime.to_datetime(now) - (tz_now - tz_now.replace(hour=0, minute=0, second=0, microsecond=0))
        Log = self.env["primetech.whatsapp.presence.log"].sudo()

        def minutes_since(start):
            total = 0
            for log in Log.search([("conversation_id", "=", conversation.id), "|", ("end_at", "=", False), ("end_at", ">=", start)]):
                begin, end = max(log.start_at, start), log.end_at or now
                total += max((end - begin).total_seconds(), 0)
            return round(total / 60)

        logs = Log.search([("conversation_id", "=", conversation.id)], order="start_at desc", limit=limit)
        to_string = fields.Datetime.to_string
        return {
            "presence": conversation._presence_format(),
            "account_tracking": conversation.account_id.presence_tracking,
            "can_configure": self.env.user.has_group("primetech_whatsapp_connect.group_primetech_whatsapp_manager"),
            "today_minutes": minutes_since(day_start),
            "week_minutes": minutes_since(now - timedelta(days=7)),
            "sessions": [{"start": to_string(log.start_at), "end": to_string(log.end_at) if log.end_at else False,
                          "minutes": round(((log.end_at or now) - log.start_at).total_seconds() / 60)} for log in logs],
        }

    @api.model
    def wa_presence_enable_account(self, account_id, enabled=True):
        """Active le suivi de présence du compte (gestionnaires WhatsApp)."""
        if not self.env.user.has_group("primetech_whatsapp_connect.group_primetech_whatsapp_manager"):
            raise UserError(_("Seul un gestionnaire WhatsApp peut activer le suivi de présence."))
        account = self._wa_accounts().filtered(lambda a: a.id == account_id)
        if not account:
            raise UserError(_("Ce compte WhatsApp n'est pas accessible."))
        account.presence_tracking = bool(enabled)
        return True

    def _is_muted(self):
        self.ensure_one()
        return self.mute_until == -1 or self.mute_until > int(fields.Datetime.now().timestamp())

    @api.model
    def _wa_accounts(self):
        return self.env["primetech.whatsapp.account"].search([("company_id", "in", self.env.companies.ids)])

    @api.model
    def wa_inbox(self, account_id=False, search="", archived=False, offset=0, limit=INBOX_PAGE_SIZE, filter_by="all"):
        """Page de conversations, de la plus récente à la plus ancienne."""
        offset = max(int(offset or 0), 0)
        limit = min(max(int(limit or INBOX_PAGE_SIZE), 1), 100)
        accounts = self._wa_accounts()
        account = accounts.filtered(lambda a: a.id == account_id)[:1] if account_id else accounts.browse()
        if not account:
            # Le compte d'envoi de la société en premier, sinon un compte connecté.
            account = accounts.filtered("is_default_sender")[:1] \
                or accounts.filtered(lambda a: a.web_connection_state == "connected")[:1] or accounts[:1]
        conversations = self.browse()
        archived_count = 0
        if account:
            domain = [("account_id", "=", account.id)]
            archived_count = self.search_count(domain + [("archived", "=", True)])
            if not search:
                # Comme WhatsApp : les discussions archivées sont rangées à part.
                domain.append(("archived", "=", bool(archived)))
            if search:
                domain += ["|", "|", ("name", "ilike", search), ("phone", "ilike", search),
                           ("last_message_preview", "ilike", search)]
            if filter_by == "unread":
                domain += ["|", ("unread_count", ">", 0), ("marked_unread", "=", True)]
            elif filter_by == "groups":
                domain.append(("is_group", "=", True))
            elif filter_by == "online":
                domain.append(("presence_online", "=", True))
            elif str(filter_by or "").startswith("label:"):
                domain.append(("label_ids", "in", [int(str(filter_by).split(":", 1)[1] or 0)]))
            conversations = self.search(domain, offset=offset, limit=limit + 1)
        has_more = len(conversations) > limit
        conversations = conversations[:limit]
        return {
            "accounts": [{
                "id": acc.id, "name": acc.name, "state": acc.web_connection_state,
                "phone": acc.display_phone_number or "",
                "last_sync_at": fields.Datetime.to_string(acc.last_sync_at) if acc.last_sync_at else False,
                # Connexion et reconnexion : propriétaire du compte ou administrateur WhatsApp.
                "can_manage": acc.can_manage,
                "owner": acc.user_id.name or "",
                "receive_blocked": acc.web_receive_blocked,
                "receive_blocked_since": fields.Datetime.to_string(acc.web_receive_blocked_since)
                if acc.web_receive_blocked_since else False,
            } for acc in accounts],
            "can_add_account": self.env.user.has_group("primetech_whatsapp_connect.group_primetech_whatsapp_user"),
            "account_id": account.id or False,
            "archived_count": archived_count,
            "conversations": [conversation._wa_format() for conversation in conversations],
            "has_more": has_more,
        }

    @api.model
    def wa_pending_notifications(self, limit=6):
        """Unread conversations used to restore the WhatsApp alert bubbles.

        Bus events are ephemeral: a browser refresh must not make an unread
        WhatsApp message disappear from the user's alerts.  The unread state is
        stored per conversation, therefore it is the authoritative source.
        """
        limit = min(max(int(limit or 6), 1), 20)
        accounts = self._wa_accounts()
        conversations = self.search([
            ("account_id", "in", accounts.ids),
            "|", ("unread_count", ">", 0), ("marked_unread", "=", True),
        ], limit=limit)
        return [conversation._wa_format() for conversation in conversations]

    def _apply_chat_state(self, chat):
        """Épinglage, archivage et date d'activité de la discussion sur le téléphone."""
        self.ensure_one()
        values = {}
        if "pinned" in chat and int(chat.get("pinned") or 0) != self.pin_order:
            values["pin_order"] = int(chat.get("pinned") or 0)
        if "archived" in chat and bool(chat.get("archived")) != self.archived:
            values["archived"] = bool(chat.get("archived"))
        if "mute_until" in chat and int(chat.get("mute_until") or 0) != self.mute_until:
            values["mute_until"] = int(chat.get("mute_until") or 0)
        if "marked_unread" in chat and bool(chat.get("marked_unread")) != self.marked_unread:
            values["marked_unread"] = bool(chat.get("marked_unread"))
        if "ephemeral" in chat and int(chat.get("ephemeral") or 0) != self.ephemeral_seconds:
            values["ephemeral_seconds"] = int(chat.get("ephemeral") or 0)
        if "labels" in chat:
            labels = self.env["primetech.whatsapp.label"].search([
                ("account_id", "=", self.account_id.id), ("external_id", "in", [str(i) for i in chat.get("labels") or []])])
            # Les étiquettes créées seulement dans Odoo (compte non Business) ne viennent pas du téléphone.
            labels |= self.label_ids.filtered(lambda label: (label.external_id or "").startswith("odoo-"))
            if labels != self.label_ids:
                values["label_ids"] = [(6, 0, labels.ids)]
        if chat.get("timestamp"):
            activity = self.env["primetech.whatsapp.message"]._date_from_timestamp(chat["timestamp"])
            if not self.last_message_at or activity > self.last_message_at:
                values["last_message_at"] = activity
        if values:
            self.write(values)

    @api.model
    def wa_sync(self, account_id):
        account = self._wa_accounts().filtered(lambda a: a.id == account_id)
        if not account:
            raise UserError(_("Ce compte WhatsApp n'est pas accessible."))
        # Une synchronisation déjà en cours pour ce compte suffit (évite les blocages entre workers).
        self.env.cr.execute("SELECT pg_try_advisory_xact_lock(%s, %s)", (74200, account.id))
        if self.env.cr.fetchone()[0]:
            account._sync_from_bridge()
        return self.wa_inbox(account.id)

    @api.model
    def wa_messages(self, conversation_id, before_id=False, limit=MESSAGE_PAGE_SIZE):
        conversation = self.browse(conversation_id).exists()
        if not conversation:
            raise UserError(_("Cette conversation n'existe plus."))
        limit = min(max(int(limit or MESSAGE_PAGE_SIZE), 1), 100)
        domain = [("conversation_id", "=", conversation.id), ("hidden_for_me", "=", False)]
        if before_id:
            anchor = self.env["primetech.whatsapp.message"].browse(before_id).exists()
            if not anchor or anchor.conversation_id != conversation:
                raise UserError(_("Le repère de l'historique n'est plus disponible."))
            domain += ["|", ("date", "<", anchor.date), "&", ("date", "=", anchor.date), ("id", "<", anchor.id)]
        messages = self.env["primetech.whatsapp.message"].search(domain, order="date desc, id desc", limit=limit + 1)
        has_more = len(messages) > limit
        messages = messages[:limit].sorted(lambda m: (m.date, m.id))
        history_pending = False
        # Quand la base locale arrive à son plus ancien message, demander au téléphone la page
        # précédente. La réponse est asynchrone et déclenche un rafraîchissement par bus.
        if before_id and not messages and not has_more:
            history_pending = conversation._request_older_history()
        stale = fields.Datetime.now() - timedelta(minutes=STALE_STATE_MINUTES)
        if messages.filtered(lambda m: m.direction == "outgoing" and m.state == "sent" and m.external_id and m.date < stale):
            conversation._request_history_refresh()
        return {
            "conversation": conversation._wa_format(),
            "messages": [message._wa_format() for message in messages],
            "has_more": has_more,
            "history_pending": history_pending,
        }

    def _request_history_refresh(self):
        """Ancienne conversation dont des messages envoyés sont restés « Envoyé » : on demande au
        téléphone de renvoyer l'historique ; les états distribué / lu arrivent alors par la
        synchronisation, et l'écran se met à jour en direct."""
        self.ensure_one()
        account = self.account_id.sudo()
        if not self.jid or account.web_connection_state != "connected":
            return False
        try:
            account._bridge_request("POST", "/sessions/%s/history/refresh" % account.web_session_id,
                                    json={"jid": self.jid}, timeout=15)
        except Exception as error:  # le connecteur peut être en cours de redémarrage
            _logger.info("Historique WhatsApp non demandé pour %s : %s", self.jid, error)
            return False
        return True

    def _request_older_history(self):
        """Demande une page antérieure au plus vieux message connu par le connecteur."""
        self.ensure_one()
        account = self.account_id.sudo()
        if not self.jid or account.web_connection_state != "connected":
            return False
        try:
            result = account._bridge_request("POST", "/sessions/%s/history/older" % account.web_session_id,
                                             json={"jid": self.jid}, timeout=15)
            return result.get("status") == "requested"
        except UserError:
            return False

    @api.model
    def wa_send(self, conversation_id, body="", files=None, scheduled_at=False, reply_to_id=False, mentions=None):
        conversation = self.browse(conversation_id).exists()
        if not conversation:
            raise UserError(_("Cette conversation n'existe plus."))
        body = (body or "").strip()
        files = files or []
        if not body and not files:
            raise UserError(_("Saisissez un message ou ajoutez une pièce jointe."))
        Message = self.env["primetech.whatsapp.message"]
        messages = Message.browse()
        for index, upload in enumerate(files):
            mimetype = upload.get("mimetype") or "application/octet-stream"
            voice = bool(upload.get("voice")) and mimetype.startswith("audio/")
            sticker = bool(upload.get("sticker")) and mimetype.startswith("image/")
            message = Message.create({
                "conversation_id": conversation.id, "direction": "outgoing",
                "message_type": "sticker" if sticker else Message._type_from_mimetype(mimetype),
                "is_voice": voice, "audio_seconds": int(upload.get("seconds") or 0) if voice else 0,
                "body": body if index == 0 else "", "user_id": self.env.uid,
            })
            message.attachment_id = self.env["ir.attachment"].create({
                "name": upload.get("name") or "fichier", "raw": base64.b64decode(upload.get("data") or ""), "mimetype": mimetype,
                "res_model": message._name, "res_id": message.id,
            })
            messages |= message
        if not files:
            messages = Message.create({
                "conversation_id": conversation.id, "direction": "outgoing",
                "message_type": "text", "body": body, "user_id": self.env.uid,
                "extra": conversation._mention_extra(body, mentions),
            })
        if reply_to_id:
            quoted = Message.browse(int(reply_to_id)).exists()
            if quoted and quoted.conversation_id == conversation:
                messages[:1].reply_to_id = quoted
        if conversation.marked_unread:
            conversation.marked_unread = False
        if scheduled_at and fields.Datetime.to_datetime(scheduled_at) > fields.Datetime.now():
            # Envoi planifié : la file d'envoi s'en charge à l'heure prévue.
            messages.write({"state": "scheduled", "scheduled_at": scheduled_at})
        else:
            messages._send()
        return {
            "conversation": conversation._wa_format(),
            "messages": [message._wa_format() for message in messages],
        }

    # ------------------------------------------------------------------ autocollants

    def _sticker_messages(self, limit=200):
        self.ensure_one()
        return self.env["primetech.whatsapp.message"].search([
            ("account_id", "=", self.account_id.id), ("message_type", "=", "sticker"), ("attachment_id", "!=", False),
        ], order="date desc, id desc", limit=limit)

    def _sticker_attachments(self, import_from_account=False):
        """Bibliothèque d'autocollants : ceux du compte WhatsApp connecté (dans l'ordre du téléphone,
        favoris d'abord), puis ceux échangés dans Odoo, sans doublons."""
        self.ensure_one()
        account = self.account_id.sudo()
        order = account._import_account_stickers() if import_from_account else None
        imported = account._account_sticker_attachments()
        if order:
            rank = {key: index for index, key in enumerate(order)}
            imported = imported.sorted(lambda a: (rank.get(a.description[len(STICKER_KEY_PREFIX):], len(rank)), -a.id))
        else:
            imported = imported.sorted("id", reverse=True)
        seen, attachments = set(), self.env["ir.attachment"].sudo()
        for attachment in imported | self._sticker_messages().attachment_id.sudo():
            key = attachment.checksum or attachment.id
            if key in seen:
                continue
            seen.add(key)
            attachments |= attachment
            if len(attachments) >= STICKER_LIBRARY_SIZE:
                break
        return attachments

    @api.model
    def wa_stickers(self, conversation_id):
        """Autocollants du compte WhatsApp connecté et autocollants récents, pour les envoyer d'un clic."""
        conversation = self.browse(conversation_id).exists()
        if not conversation:
            return []
        return [{"id": attachment.id, "url": "/web/image/%s" % attachment.id}
                for attachment in conversation._sticker_attachments(import_from_account=True)]

    @api.model
    def wa_send_sticker(self, conversation_id, attachment_id):
        """Envoie un autocollant de la bibliothèque du compte."""
        conversation = self.browse(conversation_id).exists()
        if not conversation:
            raise UserError(_("Cette conversation n'existe plus."))
        sources = conversation.account_id.sudo()._account_sticker_attachments() | conversation._sticker_messages().attachment_id
        source = sources.filtered(lambda a: a.id == attachment_id)
        if not source:
            raise UserError(_("Cet autocollant n'est plus disponible."))
        source = source.sudo()
        return self.wa_send(conversation.id, files=[{
            "name": source.name or "autocollant.webp", "mimetype": source.mimetype or "image/webp",
            "data": base64.b64encode(bytes(source.raw or b"")).decode(), "sticker": True,
        }])

    @api.model
    def wa_unread_total(self):
        """Nombre de discussions non lues visibles par l'utilisateur : pastille de l'application WhatsApp."""
        if not self.env.user.has_group("primetech_whatsapp_connect.group_primetech_whatsapp_user"):
            return 0
        return self.search_count([
            ("archived", "=", False), "|", ("unread_count", ">", 0), ("marked_unread", "=", True),
        ])

    @api.model
    def wa_mark_all_read(self, account_id, conversation_ids=False):
        """Marque lues d'un coup les discussions choisies, ou toutes les non lues du compte ; renvoie leur nombre.

        Le téléphone est prévenu par un seul appel au connecteur, qui traite la liste en arrière-plan.
        """
        domain = [("account_id", "=", account_id), "|", ("unread_count", ">", 0), ("marked_unread", "=", True)]
        if conversation_ids:
            domain.append(("id", "in", conversation_ids))
        conversations = self.search(domain)
        if not conversations:
            return 0
        conversations.write({"unread_count": 0, "marked_unread": False})
        account = conversations.account_id
        for conversation in conversations:
            account._notify_read(conversation)
        jids = conversations.filtered("jid").mapped("jid")
        if jids and account.web_connection_state == "connected":
            try:
                account._bridge_request("POST", "/sessions/%s/read-many" % account.web_session_id,
                                        json={"jids": jids}, timeout=15)
            except UserError:
                pass  # l'accusé de lecture côté téléphone est facultatif
        return len(conversations)

    @api.model
    def wa_mark_read(self, conversation_id):
        conversation = self.browse(conversation_id).exists()
        if conversation and conversation.marked_unread:
            conversation.marked_unread = False
            conversation._chat_bridge_action("mark_read")
        if not conversation or not conversation.unread_count:
            return True
        conversation.unread_count = 0
        account = conversation.account_id
        account._notify_read(conversation)
        if conversation.jid and account.web_connection_state == "connected":
            try:
                account._bridge_request("POST", "/sessions/%s/read" % account.web_session_id,
                                        json={"jid": conversation.jid}, timeout=10)
            except UserError:
                pass  # l'accusé de lecture côté téléphone est facultatif
        return True

    @api.model
    def wa_export(self, conversation_id):
        """Discussion au format texte de l'export WhatsApp : « [jj/mm/aaaa hh:mm] Nom : message »."""
        conversation = self.browse(conversation_id).exists()
        if not conversation:
            raise UserError(_("Cette conversation n'existe plus."))
        lines = []
        for message in conversation.message_ids.sorted(lambda m: (m.date, m.id)):
            if message.state in ("scheduled", "draft"):
                continue
            moment = fields.Datetime.context_timestamp(self, message.date).strftime("%d/%m/%Y %H:%M")
            if message.direction == "outgoing":
                author = message.user_id.name or conversation.account_id.name
            else:
                author = message.author_name or conversation.name
            text = message.body or ""
            if message.attachment_id:
                text = ("%s (%s)" % (message.attachment_id.name, _("pièce jointe")) + ("\n" + text if text else ""))
            lines.append("[%s] %s : %s" % (moment, author, text))
        safe_name = "".join(char if char.isalnum() or char in " -_" else "_" for char in conversation.name or "conversation")
        return {"filename": "Discussion WhatsApp - %s.txt" % safe_name.strip(), "content": "\n".join(lines)}

    @api.model
    def wa_new_conversation(self, account_id, phone):
        account = self._wa_accounts().filtered(lambda a: a.id == account_id)
        if not account:
            raise UserError(_("Ce compte WhatsApp n'est pas accessible."))
        if len(self.normalize_phone(phone)) < 8:
            raise UserError(_("Saisissez le numéro au format international, par exemple 237699410678."))
        conversation = self.find_or_create(account, phone)
        return conversation._wa_format()

    # ------------------------------------------------------------------
    # Actions sur la discussion (comme WhatsApp Web)
    # ------------------------------------------------------------------

    def _chat_bridge_action(self, action, **extra):
        """Répercute l'action sur le téléphone quand c'est possible (jamais bloquant)."""
        self.ensure_one()
        account = self.account_id.sudo()
        if not self.jid or account.web_connection_state != "connected":
            return False
        try:
            account._bridge_request("POST", "/sessions/%s/chat" % account.web_session_id,
                                    json=dict(extra, jid=self.jid, action=action), timeout=15)
            return True
        except Exception as error:
            _logger.info("Action WhatsApp %s non synchronisée pour %s : %s", action, self.jid, error)
            return False

    def _mention_extra(self, body, mentions):
        """Mentions @ d'un groupe : identifiants à transmettre et noms à afficher (@numéro -> nom)."""
        jids = [jid for jid in (mentions or []) if isinstance(jid, str) and "@" in jid]
        jids = [jid for jid in jids if "@%s" % jid.split("@")[0] in (body or "")]
        if not jids:
            return False
        names = {}
        for jid in jids:
            number = jid.split("@")[0]
            known = self.search([("account_id", "=", self.account_id.id), ("phone", "=", number)], limit=1)
            names[number] = known.name if known else ""
        return {"mention_jids": jids, "mentions": names}

    def _add_system_message(self, text):
        """Message d'information au centre de la discussion (messages éphémères activés…)."""
        self.ensure_one()
        message = self.env["primetech.whatsapp.message"].sudo().create({
            "conversation_id": self.id, "direction": "incoming", "state": "received", "message_type": "other",
            "body": text, "extra": {"system": True},
        })
        self.account_id._notify_inbox(self, message)
        return message

    @api.model
    def _ephemeral_notice(self, seconds):
        if not seconds:
            return _("Les messages éphémères sont désactivés.")
        return _("Les nouveaux messages disparaîtront de cette discussion %s après leur envoi.") % self._ephemeral_label(seconds)

    @api.model
    def _ephemeral_label(self, seconds):
        days = int(seconds or 0) // 86400
        return _("24 heures") if days <= 1 else _("%s jours") % days

    def _new_outgoing(self, message_type, body="", extra=False, reply_to_id=False):
        """Crée et envoie un message structuré (sondage, contact, position)."""
        self.ensure_one()
        Message = self.env["primetech.whatsapp.message"]
        message = Message.create({
            "conversation_id": self.id, "direction": "outgoing", "message_type": message_type,
            "body": body, "user_id": self.env.uid, "extra": extra,
        })
        if reply_to_id:
            quoted = Message.browse(int(reply_to_id)).exists()
            if quoted and quoted.conversation_id == self:
                message.reply_to_id = quoted
        message._send()
        return {"conversation": self._wa_format(), "messages": [message._wa_format()]}

    def _check_conversation(self, conversation_id):
        conversation = self.browse(conversation_id).exists()
        if not conversation:
            raise UserError(_("Cette conversation n'existe plus."))
        conversation.check_access("write")
        return conversation

    @api.model
    def wa_send_poll(self, conversation_id, name, options, multiple=False, reply_to_id=False):
        conversation = self._check_conversation(conversation_id)
        name = (name or "").strip()
        options = [option.strip() for option in options or [] if option and option.strip()]
        options = list(dict.fromkeys(options))[:12]
        if not name or len(options) < 2:
            raise UserError(_("Un sondage demande une question et au moins deux options différentes."))
        poll = {"name": name, "options": options, "selectable": 0 if multiple else 1, "votes": {}}
        return conversation._new_outgoing("poll", name, {"poll": poll}, reply_to_id)

    @api.model
    def wa_send_contacts(self, conversation_id, contacts, reply_to_id=False):
        """Partage de cartes de contact : [{name, phone}] (contacts Odoo ou saisis)."""
        conversation = self._check_conversation(conversation_id)
        cards = []
        for contact in contacts or []:
            phone = self.international_phone(contact.get("phone") or "", account=conversation.account_id)
            if len(phone) >= 8:
                cards.append({"name": (contact.get("name") or phone).strip(), "phones": [phone]})
        if not cards:
            raise UserError(_("Choisissez au moins un contact avec un numéro de téléphone."))
        return conversation._new_outgoing("contact", "", {"contacts": cards[:20]}, reply_to_id)

    @api.model
    def wa_send_location(self, conversation_id, lat, lng, name="", address="", reply_to_id=False):
        conversation = self._check_conversation(conversation_id)
        try:
            lat, lng = float(lat), float(lng)
        except (TypeError, ValueError):
            raise UserError(_("Coordonnées invalides.")) from None
        if not (-90 <= lat <= 90 and -180 <= lng <= 180):
            raise UserError(_("Coordonnées invalides."))
        body = "\n".join(value for value in ((name or "").strip(), (address or "").strip()) if value)
        location = {"lat": lat, "lng": lng, "name": (name or "").strip(), "address": (address or "").strip()}
        return conversation._new_outgoing("location", body, {"location": location}, reply_to_id)

    @api.model
    def wa_open_contact(self, account_id, phone, name=False):
        """Carte de contact reçue : ouvre (ou crée) la discussion avec ce numéro."""
        account = self._wa_accounts().filtered(lambda a: a.id == account_id)
        if not account:
            raise UserError(_("Ce compte WhatsApp n'est pas accessible."))
        conversation = self.find_or_create(account, phone, jid="%s@s.whatsapp.net" % self.normalize_phone(phone), name=name)
        return conversation._wa_format()

    @api.model
    def wa_save_contact(self, name, phone):
        """Carte de contact reçue : l'ajoute aux contacts Odoo (ou retrouve le contact existant)."""
        partner = self._find_partner(phone)
        if not partner:
            partner = self.env["res.partner"].create({"name": name or "+%s" % phone, "phone": "+%s" % self.normalize_phone(phone)})
        self.search([("phone", "=", self.normalize_phone(phone)), ("partner_id", "=", False)]).partner_id = partner
        return {"id": partner.id, "name": partner.display_name}

    # ------------------------------------------------------------------ infos du contact / du groupe

    def _bridge_profile(self):
        account = self.account_id.sudo()
        if not self.jid or account.web_connection_state != "connected":
            return {}
        try:
            return account._bridge_request("GET", "/sessions/%s/profile" % account.web_session_id,
                                           params={"jid": self.jid}, timeout=30)
        except UserError as error:
            _logger.info("Infos WhatsApp de %s indisponibles : %s", self.jid, error)
            return {"error": _("Infos WhatsApp indisponibles pour le moment (connecteur injoignable).")}

    @api.model
    def wa_profile(self, conversation_id):
        """Panneau « Infos du contact » / « Infos du groupe » de WhatsApp Web."""
        conversation = self.browse(conversation_id).exists()
        if not conversation:
            raise UserError(_("Cette conversation n'existe plus."))
        profile = conversation._bridge_profile()
        Message = self.env["primetech.whatsapp.message"]
        base = [("conversation_id", "=", conversation.id), ("hidden_for_me", "=", False), ("is_revoked", "=", False)]
        profile.update({
            "conversation": conversation._wa_format(),
            "media_count": Message.search_count(base + [("message_type", "in", ("image", "video"))]),
            "document_count": Message.search_count(base + [("message_type", "=", "document")]),
            "link_count": Message.search_count(base + [("body", "ilike", "http")]),
            "starred_count": Message.search_count(base + [("is_starred", "=", True)]),
            "ephemeral": profile.get("ephemeral", conversation.ephemeral_seconds) or 0,
            "ephemeral_label": conversation._ephemeral_label(profile.get("ephemeral") or conversation.ephemeral_seconds)
            if (profile.get("ephemeral") or conversation.ephemeral_seconds) else "",
        })
        if profile.get("participants"):
            known = {c.phone: c for c in self.search([("account_id", "=", conversation.account_id.id),
                                                       ("phone", "in", [p.get("phone") for p in profile["participants"] if p.get("phone")])])}
            for participant in profile["participants"]:
                match = known.get(participant.get("phone"))
                participant["name"] = (_("Vous") if participant.get("me") else
                                       (match.name if match else participant.get("name") or ("+%s" % participant["phone"] if participant.get("phone") else participant.get("id", "").split("@")[0])))
                participant["conversation_id"] = match.id if match else False
            order = {"superadmin": 0, "admin": 1}
            profile["participants"].sort(key=lambda p: (not p.get("me"), order.get(p.get("admin") or "", 2), (p.get("name") or "").lower()))
        if conversation.partner_id:
            partner = conversation.partner_id
            profile["partner"] = {"id": partner.id, "name": partner.display_name, "email": partner.email or "",
                                  "company": partner.parent_id.display_name or ""}
        return profile

    @api.model
    def wa_media(self, conversation_id, kind="media", offset=0, limit=60):
        """« Médias, liens et documents » de la discussion."""
        conversation = self.browse(conversation_id).exists()
        if not conversation:
            return []
        domain = [("conversation_id", "=", conversation.id), ("hidden_for_me", "=", False), ("is_revoked", "=", False)]
        if kind == "media":
            domain += [("message_type", "in", ("image", "video")), ("attachment_id", "!=", False)]
        elif kind == "documents":
            domain += [("message_type", "=", "document"), ("attachment_id", "!=", False)]
        else:
            domain += [("body", "ilike", "http")]
        messages = self.env["primetech.whatsapp.message"].search(domain, order="date desc, id desc", offset=offset, limit=limit)
        return [message._wa_format() for message in messages]

    @api.model
    def wa_group_action(self, conversation_id, action, value=False, participants=None):
        """Administration du groupe : nom, description, participants, réglages, lien, quitter."""
        conversation = self._check_conversation(conversation_id)
        if not conversation.is_group:
            raise UserError(_("Cette discussion n'est pas un groupe."))
        account = conversation.account_id.sudo()
        if account.web_connection_state != "connected":
            raise UserError(_("Le compte WhatsApp n'est pas connecté."))
        members = []
        for participant in participants or []:
            participant = str(participant)
            members.append(participant if "@" in participant else self.international_phone(participant, account=account))
        result = account._bridge_request("POST", "/sessions/%s/group" % account.web_session_id, json={
            "jid": conversation.jid, "action": action, "value": value, "participants": members}, timeout=30)
        if action == "subject" and value:
            conversation.whatsapp_name = value
        failed = [p for p in result.get("participants") or [] if p.get("status") not in ("200", "201", "202", "207")]
        if failed:
            raise UserError(_("WhatsApp a refusé l'opération pour : %s (numéro sans WhatsApp, confidentialité ou droits "
                              "insuffisants).") % ", ".join("+" + p["jid"].split("@")[0] for p in failed))
        if action == "leave":
            conversation.archived = True
        return dict(self.wa_profile(conversation.id), invite=result.get("invite") or False) if action != "leave" else {}

    @api.model
    def wa_create_group(self, account_id, subject, phones):
        account = self._wa_accounts().filtered(lambda a: a.id == account_id).sudo()
        if not account:
            raise UserError(_("Ce compte WhatsApp n'est pas accessible."))
        subject = (subject or "").strip()
        members = [self.international_phone(phone, account=account) for phone in phones or [] if phone]
        if not subject or not members:
            raise UserError(_("Donnez un nom au groupe et choisissez au moins un participant."))
        result = account._bridge_request("POST", "/sessions/%s/group/create" % account.web_session_id,
                                         json={"subject": subject[:100], "participants": members}, timeout=40)
        conversation = self.find_or_create(account, result["jid"].split("@")[0], jid=result["jid"],
                                           name=result.get("subject") or subject, is_group=True)
        conversation.last_message_at = fields.Datetime.now()
        return conversation._wa_format()

    @api.model
    def wa_block(self, conversation_id, block=True):
        conversation = self._check_conversation(conversation_id)
        account = conversation.account_id.sudo()
        if account.web_connection_state != "connected":
            raise UserError(_("Le compte WhatsApp n'est pas connecté."))
        account._bridge_request("POST", "/sessions/%s/block" % account.web_session_id,
                                json={"jid": conversation.jid, "block": bool(block)}, timeout=20)
        return {"blocked": bool(block)}

    @api.model
    def wa_label_toggle(self, conversation_id, label_id):
        """Ajoute ou retire une étiquette sur la discussion (synchronisée avec WhatsApp Business)."""
        conversation = self._check_conversation(conversation_id)
        label = self.env["primetech.whatsapp.label"].browse(label_id).exists()
        if not label or label.account_id != conversation.account_id:
            raise UserError(_("Cette étiquette n'existe plus."))
        add = label not in conversation.label_ids
        conversation.label_ids = [(4 if add else 3, label.id)]
        if label.external_id and not label.external_id.startswith("odoo-"):
            conversation._chat_bridge_action("label_add" if add else "label_remove", label_id=label.external_id)
        return conversation._wa_format()

    @api.model
    def wa_chat_action(self, conversation_id, action, duration=False):
        """Épingler, mettre en sourdine, marquer comme (non) lue, archiver une discussion."""
        conversation = self.browse(conversation_id).exists()
        if not conversation:
            raise UserError(_("Cette conversation n'existe plus."))
        conversation.check_access("write")
        extra = {}
        if action == "pin":
            pinned = self.search_count([("account_id", "=", conversation.account_id.id), ("pin_order", ">", 0)])
            if pinned >= 3:
                raise UserError(_("Vous ne pouvez épingler que 3 discussions."))
            conversation.pin_order = int(fields.Datetime.now().timestamp())
        elif action == "unpin":
            conversation.pin_order = 0
        elif action == "mute":
            now = int(fields.Datetime.now().timestamp())
            until = {"8h": now + 8 * 3600, "1w": now + 7 * 86400}.get(duration, -1)
            conversation.mute_until = until
            extra["until"] = until
        elif action == "unmute":
            conversation.mute_until = 0
        elif action == "mark_unread":
            conversation.marked_unread = True
        elif action == "mark_read":
            return self.wa_mark_read(conversation.id) and conversation._wa_format()
        elif action in ("archive", "unarchive"):
            conversation.archived = action == "archive"
        elif action == "ephemeral":
            seconds = int(duration or 0)
            if seconds not in (0, 86400, 7 * 86400, 90 * 86400):
                raise UserError(_("Durée de messages éphémères non prise en charge."))
            if conversation.account_id.sudo().web_connection_state != "connected":
                raise UserError(_("Le compte WhatsApp n'est pas connecté."))
            conversation.account_id.sudo()._bridge_request(
                "POST", "/sessions/%s/chat" % conversation.account_id.sudo().web_session_id,
                json={"jid": conversation.jid, "action": "ephemeral", "seconds": seconds}, timeout=20)
            conversation.ephemeral_seconds = seconds
            conversation._add_system_message(self._ephemeral_notice(seconds))
            return conversation._wa_format()
        else:
            raise UserError(_("Action inconnue."))
        conversation._chat_bridge_action(action, **extra)
        return conversation._wa_format()

    @api.model
    def wa_presence(self, conversation_id, state=False, subscribe=False):
        """S'abonne à la présence du contact, ou indique « en train d'écrire » / « a arrêté »."""
        conversation = self.browse(conversation_id).exists()
        if not conversation or not conversation.jid:
            return False
        account = conversation.account_id.sudo()
        if account.web_connection_state != "connected":
            return False
        try:
            account._bridge_request("POST", "/sessions/%s/presence" % account.web_session_id,
                                    json={"jid": conversation.jid, "state": state or "paused", "subscribe": bool(subscribe)},
                                    timeout=10)
        except Exception:
            return False
        return True

    @api.model
    def wa_search_messages(self, conversation_id, query, limit=50):
        """Recherche dans une discussion (du plus récent au plus ancien)."""
        conversation = self.browse(conversation_id).exists()
        query = (query or "").strip()
        if not conversation or len(query) < 2:
            return []
        messages = self.env["primetech.whatsapp.message"].search([
            ("conversation_id", "=", conversation.id), ("hidden_for_me", "=", False), ("is_revoked", "=", False),
            ("body", "ilike", query),
        ], order="date desc, id desc", limit=min(int(limit or 50), 100))
        return [message._wa_format() for message in messages]

    @api.model
    def wa_messages_around(self, conversation_id, message_id):
        """Page de messages jusqu'au message demandé (recherche, message cité ancien)."""
        conversation = self.browse(conversation_id).exists()
        target = self.env["primetech.whatsapp.message"].browse(message_id).exists()
        if not conversation or not target or target.conversation_id != conversation:
            raise UserError(_("Ce message n'est plus disponible."))
        domain = [("conversation_id", "=", conversation.id), ("hidden_for_me", "=", False),
                  "|", ("date", ">", target.date), "&", ("date", "=", target.date), ("id", ">=", target.id)]
        newer = self.env["primetech.whatsapp.message"].search(domain, order="date asc, id asc", limit=500)
        before = self.env["primetech.whatsapp.message"].search([
            ("conversation_id", "=", conversation.id), ("hidden_for_me", "=", False),
            "|", ("date", "<", target.date), "&", ("date", "=", target.date), ("id", "<", target.id),
        ], order="date desc, id desc", limit=10)
        messages = (before | newer).sorted(lambda m: (m.date, m.id))
        return {"messages": [message._wa_format() for message in messages], "has_more": bool(before)}

    @api.model
    def wa_starred(self, account_id, conversation_id=False):
        """Messages importants du compte (ou d'une discussion)."""
        domain = [("account_id", "=", account_id), ("is_starred", "=", True), ("hidden_for_me", "=", False)]
        if conversation_id:
            domain.append(("conversation_id", "=", conversation_id))
        messages = self.env["primetech.whatsapp.message"].search(domain, order="date desc, id desc", limit=200)
        return [dict(message._wa_format(), conversation_name=message.conversation_id.name) for message in messages]
