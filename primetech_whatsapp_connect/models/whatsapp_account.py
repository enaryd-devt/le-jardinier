import logging
import base64
import secrets
import requests
from datetime import datetime, time, timedelta

import pytz
from dateutil.relativedelta import relativedelta
from urllib.parse import urlencode

from markupsafe import Markup

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError
from odoo.http import request

_logger = logging.getLogger(__name__)


def clean_bridge_json(value):
    """Répare les textes venus du connecteur : un caractère hors BMP coupé en deux (demi-paire UTF-16,
    ex. lettres « gras mathématique » tronquées) ne peut pas être enregistré par PostgreSQL et faisait
    échouer tout le lot de messages. Les paires valides sont recomposées, les moitiés isolées remplacées."""
    if isinstance(value, str):
        try:
            value.encode("utf-8")
            return value
        except UnicodeEncodeError:
            return value.encode("utf-16", "surrogatepass").decode("utf-16", "replace")
    if isinstance(value, dict):
        return {key: clean_bridge_json(item) for key, item in value.items()}
    if isinstance(value, list):
        return [clean_bridge_json(item) for item in value]
    return value

# Description des pièces jointes d'autocollants importés du compte : préfixe + empreinte WhatsApp.
STICKER_KEY_PREFIX = "wa_sticker:"

# Champs qu'un utilisateur peut renseigner sur un compte qu'il a ajouté lui-même. Le reste (connecteur,
# API Cloud, envois de la société, quotas) est réservé aux administrateurs WhatsApp.
OWNER_FIELDS = {
    "name", "active", "is_active", "display_phone_number", "default_country_code", "default_user_ids",
    "notification_sound", "notification_sound_name", "presence_tracking",
}


class WhatsAppAccount(models.Model):
    _name = "primetech.whatsapp.account"
    _description = "Compte WhatsApp Business"
    _inherit = ["mail.thread", "mail.activity.mixin"]

    name = fields.Char(required=True)
    active = fields.Boolean(default=True)
    is_active = fields.Boolean(string="Actif", related="active", readonly=False)
    company_id = fields.Many2one("res.company", default=lambda self: self.env.company, required=True)
    app_id = fields.Char(string="App ID", tracking=True)
    app_secret = fields.Char(string="App Secret", groups="primetech_whatsapp_connect.group_primetech_whatsapp_manager")
    phone_number_id = fields.Char(help="Identifiant technique éventuel du numéro WhatsApp Web.")
    business_account_id = fields.Char(string="ID compte WhatsApp Business")
    # Ces champs sont conservés pour la compatibilité avec les anciennes
    # configurations Meta, mais WhatsApp Web ne les utilise pas.
    access_token = fields.Char(groups="primetech_whatsapp_connect.group_primetech_whatsapp_manager")
    verify_token = fields.Char(groups="primetech_whatsapp_connect.group_primetech_whatsapp_manager")
    api_version = fields.Char(default="v22.0", required=True)
    display_phone_number = fields.Char(string="Numéro affiché")
    webhook_url = fields.Char(string="URL de rappel", readonly=True, copy=False)
    default_user_ids = fields.Many2many(
        "res.users", string="Utilisateurs autorisés", tracking=True,
        help="Utilisateurs qui peuvent lire et répondre aux conversations de ce compte, et qui en reçoivent "
             "les notifications. Laisser vide pour l'ouvrir à tous les utilisateurs WhatsApp de la société "
             "(compte sans propriétaire) ou au seul propriétaire.")
    user_id = fields.Many2one(
        "res.users", string="Propriétaire", index=True, tracking=True, copy=False,
        help="Utilisateur qui a ajouté ce compte : avec les administrateurs WhatsApp, lui seul peut le "
             "configurer et le reconnecter. Vide : compte de la société, géré par les administrateurs.")
    can_manage = fields.Boolean(string="Peut gérer le compte", compute="_compute_can_manage")
    web_receive_blocked = fields.Boolean(
        string="Réception bloquée", readonly=True, copy=False,
        help="Le connecteur a constaté que WhatsApp ne livre plus les messages à ce compte alors qu'il "
             "reste connecté. Le reconnecter (nouveau QR code) rétablit la réception.")
    web_receive_blocked_since = fields.Datetime(string="Réception bloquée depuis", readonly=True, copy=False)
    web_session_id = fields.Char(string="Identifiant de session Web", default=lambda self: secrets.token_urlsafe(18), readonly=True, copy=False)
    web_connection_state = fields.Selection([("disconnected", "Déconnecté"), ("waiting_qr", "En attente du QR code"), ("connected", "Connecté")], string="État WhatsApp Web", default="disconnected", readonly=True, copy=False)
    web_qr_code = fields.Binary(string="QR code WhatsApp Web", readonly=True, copy=False)
    web_bridge_url = fields.Char(string="URL du connecteur WhatsApp Web", default=lambda self: self.env["primetech.whatsapp.setup"]._settings()["web_bridge_url"])
    web_callback_secret = fields.Char(copy=False, groups="primetech_whatsapp_connect.group_primetech_whatsapp_manager")
    web_is_connected = fields.Boolean(compute="_compute_web_connection_ui")
    web_status_message = fields.Char(compute="_compute_web_connection_ui")
    # Quotas des envois en masse (0 = illimité) : le planning des campagnes les respecte.
    notification_sound = fields.Binary(string="Son de notification", attachment=True,
                                       help="Son joué à la réception d'un message (MP3, OGG, WAV, M4A…). "
                                            "Laisser vide pour le son façon WhatsApp.")
    notification_sound_name = fields.Char(string="Fichier du son")
    presence_tracking = fields.Boolean(
        string="Suivi de présence des contacts",
        help="Enregistre quand les contacts suivis sont en ligne et leur dernière présence. WhatsApp ne transmet "
             "cette information qu'à un appareil lui-même « en ligne » : tant que le suivi est actif, le compte "
             "apparaît en ligne et le téléphone peut ne plus afficher les notifications des nouveaux messages.")
    default_country_code = fields.Char(
        string="Indicatif par défaut", default="237",
        help="Ajouté aux numéros saisis sans indicatif (sauf si le pays du contact en indique un autre).")
    mass_limit_day = fields.Integer(string="Limite par jour", default=200,
                                    help="Nombre maximal de messages d'envois en masse par jour (0 = illimité).")
    mass_limit_week = fields.Integer(string="Limite par semaine", default=1000)
    mass_limit_month = fields.Integer(string="Limite par mois", default=3000)
    mass_send_hour = fields.Float(string="Reprise à", default=8.0,
                                  help="Heure de reprise des envois quand un quota est atteint (heure locale).")
    mass_sent_today = fields.Integer(string="Envoyés aujourd'hui", compute="_compute_mass_usage")
    mass_sent_week = fields.Integer(string="Envoyés cette semaine", compute="_compute_mass_usage")
    mass_sent_month = fields.Integer(string="Envoyés ce mois-ci", compute="_compute_mass_usage")
    mass_planned_today = fields.Integer(string="Prévus aujourd'hui", compute="_compute_mass_usage")
    mass_planned_week = fields.Integer(string="Prévus cette semaine", compute="_compute_mass_usage")
    mass_planned_month = fields.Integer(string="Prévus ce mois-ci", compute="_compute_mass_usage")
    last_sync_at = fields.Datetime(string="Dernière synchronisation", readonly=True, copy=False)
    # Horodatage WhatsApp de la discussion la plus récente vue par le rattrapage automatique.
    live_sync_timestamp = fields.Integer(readonly=True, copy=False)
    oauth_state = fields.Char(copy=False, groups="primetech_whatsapp_connect.group_primetech_whatsapp_manager")
    oauth_state_expires_at = fields.Datetime(copy=False, groups="primetech_whatsapp_connect.group_primetech_whatsapp_manager")

    is_default_sender = fields.Boolean(
        string="Compte d'envoi", tracking=True, copy=False,
        help="Compte sélectionné pour les envois planifiés et automatiques de la société : quand plusieurs "
             "comptes sont actifs, les messages partent uniquement de celui-ci (sauf si la règle ou "
             "l'envoi désigne un autre compte). Jamais de repli sur un autre compte s'il est déconnecté : "
             "les messages restent en échec sur ce compte. Un seul compte d'envoi par société.")

    # ------------------------------------------------------------------
    # Compte d'envoi de la société
    # ------------------------------------------------------------------

    @api.model
    def _default_sender(self, company=None):
        """Compte qui envoie les messages de la société quand aucun compte n'est imposé.

        Le compte d'envoi sélectionné, sinon le plus ancien compte actif. Le choix ne dépend jamais
        de l'état de connexion : un compte momentanément déconnecté ne fait pas partir les messages
        d'un autre numéro.
        """
        company = company or self.env.company
        # Les comptes personnels des utilisateurs n'envoient jamais les messages de la société.
        account = self.sudo().search([("company_id", "=", company.id), ("active", "=", True), ("user_id", "=", False)],
                                     order="is_default_sender desc, id", limit=1)
        return account.with_env(self.env)

    def _ensure_single_sender(self):
        """Un seul compte d'envoi par société : les autres comptes de la société perdent la sélection."""
        for account in self.filtered("is_default_sender"):
            others = self.sudo().with_context(active_test=False).search([
                ("company_id", "=", account.company_id.id), ("is_default_sender", "=", True), ("id", "!=", account.id),
            ])
            if others:
                others.write({"is_default_sender": False})

    @api.model
    def _is_whatsapp_admin(self):
        return self.env.su or self.env.user.has_group("primetech_whatsapp_connect.group_primetech_whatsapp_manager")             or self.env.user.has_group("base.group_system")

    @api.depends_context("uid")
    @api.depends("user_id")
    def _compute_can_manage(self):
        admin = self._is_whatsapp_admin()
        for account in self:
            account.can_manage = admin or account.user_id == self.env.user

    def _check_can_manage(self):
        """Connexion, reconnexion et réglages : propriétaire du compte ou administrateur WhatsApp."""
        if not all(self.mapped("can_manage")):
            raise AccessError(_("Seul le propriétaire de ce compte WhatsApp ou un administrateur WhatsApp "
                                "peut le connecter, le reconnecter ou le configurer."))

    def _check_owner_fields(self, vals):
        if self._is_whatsapp_admin():
            return
        forbidden = set(vals) - OWNER_FIELDS - {"user_id", "company_id"}
        if forbidden:
            raise AccessError(_("Ces réglages du compte WhatsApp sont réservés aux administrateurs : %s")
                              % ", ".join(sorted(forbidden)))

    @api.model_create_multi
    def create(self, vals_list):
        if not self._is_whatsapp_admin():
            # Un utilisateur ajoute son propre compte : il en devient le propriétaire.
            vals_list = [dict(vals, user_id=self.env.uid, company_id=self.env.company.id) for vals in vals_list]
            for vals in vals_list:
                self._check_owner_fields(vals)
        accounts = super().create(vals_list)
        for account in accounts:
            # Premier compte de la société : il devient le compte d'envoi (jamais un compte personnel).
            if not account.is_default_sender and account.active and not account.user_id and not self.sudo().search_count([
                ("company_id", "=", account.company_id.id), ("is_default_sender", "=", True), ("id", "!=", account.id),
            ]):
                account.is_default_sender = True
        accounts._ensure_single_sender()
        return accounts

    def write(self, vals):
        if not self._is_whatsapp_admin():
            self._check_can_manage()
            if "user_id" in vals:
                raise AccessError(_("Seul un administrateur WhatsApp peut changer le propriétaire d'un compte."))
            self._check_owner_fields(vals)
        if vals.get("active") is False:
            # Un compte archivé ne peut plus être le compte d'envoi.
            vals = dict(vals, is_default_sender=False)
        res = super().write(vals)
        if vals.get("is_default_sender"):
            self._ensure_single_sender()
        if "presence_tracking" in vals:
            self._push_presence_config()
            if not vals["presence_tracking"]:
                self.env["primetech.whatsapp.conversation"].sudo().search(
                    [("account_id", "in", self.ids), ("presence_online", "=", True)])._set_offline()
        return res

    def action_set_default_sender(self):
        self.ensure_one()
        if not self.active:
            raise UserError(_("Activez d'abord ce compte."))
        self.is_default_sender = True
        return True

    @api.depends("web_connection_state")
    def _compute_web_connection_ui(self):
        labels = {
            "disconnected": _("WhatsApp n'est pas connecté."),
            "waiting_qr": _("En attente de la lecture du QR code…"),
            "connected": _("Compte connecté et prêt à envoyer ou recevoir des messages."),
        }
        for account in self:
            account.web_is_connected = account.web_connection_state == "connected"
            account.web_status_message = labels.get(account.web_connection_state, labels["disconnected"])

    def _api_url(self, suffix):
        self.ensure_one()
        return "https://graph.facebook.com/%s/%s" % (self.api_version, suffix.lstrip("/"))

    # ------------------------------------------------------------------ autocollants du compte

    def _account_sticker_attachments(self):
        """Autocollants importés du compte WhatsApp connecté (favoris et autocollants des discussions)."""
        self.ensure_one()
        return self.env["ir.attachment"].sudo().search([
            ("res_model", "=", self._name), ("res_id", "=", self.id),
            ("description", "=like", STICKER_KEY_PREFIX + "%"),
        ])

    def _import_account_stickers(self):
        """Télécharge les autocollants du compte pas encore importés et renvoie l'ordre du compte
        (clés, plus récents d'abord), ou None si le connecteur est injoignable."""
        self.ensure_one()
        if self.web_connection_state != "connected" or not self.web_bridge_url:
            return None
        known = {attachment.description[len(STICKER_KEY_PREFIX):] for attachment in self._account_sticker_attachments()}
        try:
            result = self._bridge_request("GET", "/sessions/%s/stickers" % self.web_session_id,
                                          params={"known": ",".join(sorted(known))}, timeout=90)
        except UserError as error:
            _logger.info("Autocollants du compte %s non importés : %s", self.display_name, error)
            return None
        values = []
        for sticker in result.get("stickers") or []:
            key = sticker.get("key")
            if not key or key in known or not sticker.get("data"):
                continue
            known.add(key)
            values.append({
                "name": "autocollant-whatsapp.webp", "datas": sticker["data"],
                "mimetype": sticker.get("mimetype") or "image/webp",
                "res_model": self._name, "res_id": self.id, "description": STICKER_KEY_PREFIX + key,
            })
        if values:
            self.env["ir.attachment"].sudo().create(values)
        return result.get("keys") or []

    def _bridge_request(self, method, path, **kwargs):
        self.ensure_one()
        bridge_url = (self.web_bridge_url or "").rstrip("/")
        if not bridge_url:
            raise UserError(_("Renseignez l'URL du connecteur WhatsApp Web."))
        timeout = kwargs.pop("timeout", 45)
        try:
            response = requests.request(method, "%s%s" % (bridge_url, path), timeout=timeout, **kwargs)
            if response.status_code == 400:
                # Erreur métier du connecteur (fichier refusé, conversion impossible…) : on montre sa cause.
                try:
                    detail = response.json().get("error")
                except ValueError:
                    detail = False
                if detail:
                    raise UserError(_("WhatsApp a refusé l'envoi : %s") % detail)
            response.raise_for_status()
            return clean_bridge_json(response.json())
        except requests.RequestException as exc:
            raise UserError(_("Le connecteur WhatsApp Web est indisponible : %s\n\nUn administrateur peut le vérifier "
                              "et l'installer dans WhatsApp > Installation du connecteur.") % exc) from exc

    def action_start_web_connection(self):
        self.ensure_one()
        self._check_can_manage()
        self.sudo()._start_bridge_session()
        return {
            "type": "ir.actions.client", "tag": "display_notification",
            "params": {
                "title": _("Connexion WhatsApp démarrée"),
                "message": _("Le QR code est en cours de génération. La page se mettra à jour dès sa disponibilité."),
                "type": "info", "sticky": False,
                "next": {"type": "ir.actions.client", "tag": "reload"},
            },
        }

    def action_open_conversations(self):
        """Open the WhatsApp inbox already scoped to this account."""
        self.ensure_one()
        return {
            "type": "ir.actions.client",
            "tag": "primetech_whatsapp_inbox",
            "name": _("Conversations WhatsApp"),
            "params": {"account_id": self.id},
        }

    def _start_bridge_session(self):
        self.ensure_one()
        # Le secret de rappel est réservé aux administrateurs : la session est ouverte en superutilisateur,
        # les droits de l'appelant ayant été vérifiés en amont.
        account = self.sudo()
        if not account.web_callback_secret:
            account.web_callback_secret = secrets.token_urlsafe(32)
        callback_url = "%s/primetech_whatsapp/web" % account._public_base_url()
        result = account._bridge_request("POST", "/sessions/start", json={
            "session_id": account.web_session_id, "callback_url": callback_url,
            "secret": account.web_callback_secret,
            # Base de rappel : indispensable quand l'instance Odoo sert plusieurs bases (PROD + TEST).
            "db": self.env.cr.dbname,
        })
        account._apply_web_status(result.get("status", "waiting_qr"), result.get("qr") or False)
        return result

    def _connection_dialog_action(self):
        """Fenêtre de connexion du compte (QR code), ouverte depuis les conversations."""
        self.ensure_one()
        return {
            "type": "ir.actions.act_window",
            "name": _("Connexion WhatsApp"),
            "res_model": self._name,
            "res_id": self.id,
            "views": [[self.env.ref("primetech_whatsapp_connect.primetech_whatsapp_account_view_form_user").id, "form"]],
            "target": "new",
        }

    def action_open_connection(self):
        """Connecter un compte déconnecté depuis les conversations (QR code à scanner)."""
        self.ensure_one()
        self._check_can_manage()
        return self._connection_dialog_action()

    def wa_reconnect(self):
        """Relie de nouveau le compte au téléphone : l'ancienne liaison est supprimée (côté connecteur et
        dans les appareils liés du téléphone) et un nouveau QR code est généré.

        C'est le remède quand WhatsApp ne livre plus les messages à l'appareil Odoo alors qu'il reste
        connecté : un nouvel appareil lié repart avec une file de messages neuve. Les conversations et
        messages déjà enregistrés dans Odoo sont conservés.
        """
        self.ensure_one()
        self._check_can_manage()
        account = self.sudo()
        account._bridge_request("DELETE", "/sessions/%s" % account.web_session_id)
        account.write({"web_receive_blocked": False, "web_receive_blocked_since": False})
        account.message_post(body=Markup("<p><strong>%s</strong><br/>%s</p>") % (
            _("Reconnexion demandée"), _("La liaison avec le téléphone a été supprimée ; un nouveau QR code est à scanner.")))
        account._start_bridge_session()
        return self._connection_dialog_action()

    def _ensure_web_session(self):
        """Restore a bridge session after its service has restarted.

        A persisted Baileys authentication normally reconnects without another QR;
        when WhatsApp requires a new scan, the account is switched to waiting_qr.
        """
        self.ensure_one()
        result = self._bridge_request("GET", "/sessions/%s" % self.web_session_id)
        if "receive_blocked" in result:
            self.sudo()._apply_receive_health(result["receive_blocked"])
        if result.get("status") == "connected":
            if not result.get("db"):
                # Session reprise sans sa base (connecteur plus ancien) : on la lui redonne, sans reconnexion.
                self._start_bridge_session()
            elif result["db"] != self.env.cr.dbname:
                # Base copiée (TEST) : la session appartient à une autre base, on ne la détourne pas.
                _logger.warning("Session WhatsApp %s liée à la base %s : ignorée par %s",
                                self.web_session_id, result["db"], self.env.cr.dbname)
            return
        result = self._start_bridge_session()
        if result.get("status") != "connected":
            raise UserError(_("La session WhatsApp doit être restaurée. Ouvrez le compte WhatsApp et scannez le QR code affiché."))

    @api.model
    def _cron_ensure_web_sessions(self):
        """Keep every connected account attached to the bridge.

        This safety net makes all accounts independent from the inbox currently
        selected by a user.  An unavailable account is logged without preventing
        the remaining accounts from receiving messages.
        """
        accounts = self.sudo().search([
            ("active", "=", True),
            ("web_session_id", "!=", False),
            ("web_bridge_url", "!=", False),
        ])
        for account in accounts:
            try:
                if account.web_connection_state == "connected":
                    account._ensure_web_session()
                else:
                    account._recover_bridge_session()
            except Exception as error:
                _logger.warning("Unable to verify WhatsApp session for account %s: %s", account.id, error)
        return True

    def _recover_bridge_session(self):
        """Compte connecté côté connecteur mais pas dans Odoo (rappel « connecté » perdu) : on le rattache."""
        self.ensure_one()
        result = self._bridge_request("GET", "/sessions/%s" % self.web_session_id, timeout=15)
        if result.get("status") != "connected" or result.get("db") not in (None, False, "", self.env.cr.dbname):
            return  # pas connecté, ou session d'une autre base (copie TEST de la PROD)
        # Redonne à la session sa base et son adresse de rappel, puis rattrape les messages manqués.
        self._start_bridge_session()
        if self.web_connection_state == "connected":
            self._sync_from_bridge()

    def action_refresh_web_connection(self):
        self.ensure_one()
        self._check_can_manage()
        account = self.sudo()
        result = account._bridge_request("GET", "/sessions/%s" % account.web_session_id)
        account._apply_web_status(result.get("status", "disconnected"), result.get("qr") or False)
        return {
            "type": "ir.actions.client", "tag": "display_notification",
            "params": {
                "title": _("État WhatsApp actualisé"), "message": self.web_status_message,
                "type": "success" if self.web_is_connected else "info", "sticky": False,
                "next": {"type": "ir.actions.client", "tag": "reload"},
            },
        }

    def web_poll_status(self):
        """Interrogé par la zone de connexion tant que le QR code n'est pas scanné : récupère l'état et
        le QR code directement auprès du connecteur, sans dépendre de son rappel vers Odoo (adresse
        publique injoignable, proxy…). Le QR code de WhatsApp se renouvelant, il reste ainsi à jour."""
        self.ensure_one()
        self._check_can_manage()
        account = self.sudo()
        result = account._bridge_request("GET", "/sessions/%s" % account.web_session_id, timeout=10)
        status = result.get("status", "disconnected")
        if status == "disconnected" and account.web_connection_state == "waiting_qr" and not account.web_qr_code:
            # Session en cours de (re)création dans le connecteur : on garde l'attente.
            return {"state": account.web_connection_state, "has_qr": False}
        qr = result.get("qr") or False
        if status != account.web_connection_state or (qr and qr != account._web_qr_base64()):
            account._apply_web_status(status, qr)
        return {"state": account.web_connection_state, "has_qr": bool(account.web_qr_code)}

    def _web_qr_base64(self):
        value = self.web_qr_code
        if not value:
            return False
        return value.to_base64() if hasattr(value, "to_base64") else (value.decode() if isinstance(value, bytes) else value)

    def action_disconnect_web(self):
        self.ensure_one()
        self._check_can_manage()
        account = self.sudo()
        account._bridge_request("DELETE", "/sessions/%s" % account.web_session_id)
        account.write({"web_receive_blocked": False, "web_receive_blocked_since": False})
        account._apply_web_status("disconnected", False)
        return {
            "type": "ir.actions.client", "tag": "display_notification",
            "params": {"title": _("WhatsApp déconnecté"), "message": _("La session et les données de connexion ont été supprimées."), "type": "warning", "sticky": False,
                       "next": {"type": "ir.actions.client", "tag": "reload"}},
        }

    def _apply_web_status(self, status, qr=False):
        """Persist bridge state, log the change and notify the configured users."""
        self.ensure_one()
        status = status if status in {"disconnected", "waiting_qr", "connected"} else "disconnected"
        previous = self.web_connection_state
        had_qr = bool(self.web_qr_code)
        self.write({"web_connection_state": status, "web_qr_code": qr or False})
        changed = previous != status
        if not changed and not qr:
            return
        recipients = self._whatsapp_users() | self.default_user_ids | self.create_uid
        if status == "waiting_qr":
            # « Prêt à être scanné » n'est annoncé qu'une fois, quand le premier QR code existe
            # vraiment ; sinon (génération en cours, QR renouvelé) seule la zone de connexion est rafraîchie.
            announce = bool(qr) and (changed or not had_qr)
        else:
            announce = changed
        if not announce:
            for partner in recipients.partner_id:
                partner._bus_send("primetech_whatsapp_status", {"account_id": self.id, "state": status})
            return
        messages = {
            "waiting_qr": (_("Connexion WhatsApp en attente"), _("Le QR code est prêt à être scanné."), "info"),
            "connected": (_("WhatsApp connecté"), _("Le compte est maintenant prêt à communiquer."), "success"),
            "disconnected": (_("WhatsApp déconnecté"), _("La communication WhatsApp a été arrêtée."), "warning"),
        }
        title, message, level = messages[status]
        self.message_post(body=Markup("<p><strong>%s</strong><br/>%s</p>") % (title, message))
        try:
            for partner in recipients.partner_id:
                partner._bus_send("simple_notification", {"title": title, "message": message, "type": level, "sticky": False})
                partner._bus_send("primetech_whatsapp_status", {"account_id": self.id, "state": status})
        except Exception:
            _logger.debug("Live WhatsApp status notification could not be sent", exc_info=True)

    def _apply_receive_health(self, blocked):
        """Réception signalée bloquée (ou rétablie) par le connecteur : bandeau dans les conversations,
        notification et trace dans l'historique du compte."""
        self.ensure_one()
        blocked = bool(blocked)
        if blocked == self.web_receive_blocked:
            return
        # Constat du connecteur, pas un réglage de l'utilisateur : écrit en superutilisateur.
        self.sudo().write({"web_receive_blocked": blocked,
                           "web_receive_blocked_since": fields.Datetime.now() if blocked else False})
        if blocked:
            title = _("WhatsApp : réception bloquée")
            message = _("Le compte %s ne reçoit plus les messages de WhatsApp. Reconnectez-le depuis les "
                        "conversations (bouton « Reconnecter », nouveau QR code à scanner).") % self.name
            level = "danger"
        else:
            title = _("WhatsApp : réception rétablie")
            message = _("Le compte %s reçoit de nouveau les messages.") % self.name
            level = "success"
        self.message_post(body=Markup("<p><strong>%s</strong><br/>%s</p>") % (title, message))
        try:
            for partner in (self._whatsapp_users() | self.user_id).partner_id:
                partner._bus_send("simple_notification", {"title": title, "message": message, "type": level, "sticky": blocked})
                partner._bus_send("primetech_whatsapp_status", {"account_id": self.id, "state": self.web_connection_state})
        except Exception:
            _logger.debug("Live WhatsApp health notification could not be sent", exc_info=True)

    def _public_base_url(self):
        self.ensure_one()
        base_url = self.env["ir.config_parameter"].sudo().get_param("web.base.url")
        try:
            http_request = request.httprequest
            scheme = http_request.headers.get("X-Forwarded-Proto", "").split(",")[0].strip() or http_request.scheme
            base_url = "%s://%s" % (scheme, http_request.host)
        except RuntimeError:
            pass
        return (base_url or "").rstrip("/")

    def action_connect_meta(self):
        """Start Meta OAuth; the callback exchanges the temporary code server-side."""
        self.ensure_one()
        if not self.app_id or not self.app_secret:
            raise UserError(_("Renseignez l'App ID et l'App Secret avant de connecter Meta."))
        base_url = self._public_base_url()
        if not base_url.startswith("https://"):
            raise UserError(_("Meta exige une URL publique sécurisée (HTTPS). Configurez web.base.url avant de connecter le compte."))
        state = secrets.token_urlsafe(32)
        self.write({
            "oauth_state": state,
            "oauth_state_expires_at": fields.Datetime.now() + timedelta(minutes=10),
        })
        params = urlencode({
            "client_id": self.app_id,
            "redirect_uri": "%s/primetech_whatsapp/meta/callback" % base_url,
            "state": state,
            "response_type": "code",
            "scope": "whatsapp_business_management,whatsapp_business_messaging,business_management",
        })
        return {"type": "ir.actions.act_url", "url": "https://www.facebook.com/%s/dialog/oauth?%s" % (self.api_version, params), "target": "self"}

    def _headers(self):
        self.ensure_one()
        return {"Authorization": "Bearer %s" % self.access_token}

    def _request(self, method, suffix, **kwargs):
        self.ensure_one()
        try:
            response = requests.request(method, self._api_url(suffix), headers=self._headers(), timeout=45, **kwargs)
            response.raise_for_status()
            return response.json()
        except requests.RequestException as exc:
            _logger.exception("WhatsApp API call failed for account %s", self.display_name)
            raise UserError(_("L'API WhatsApp a refusé la demande : %s") % exc) from exc

    def action_test_connection(self):
        """Validate the configured token and phone number without sending a message."""
        self.ensure_one()
        if not self.phone_number_id or not self.access_token:
            raise UserError(_("Renseignez l'ID du numéro WhatsApp et le jeton d'accès avant le test."))

        result = self._request(
            "GET",
            self.phone_number_id,
            params={"fields": "id,display_phone_number,verified_name"},
        )
        phone = result.get("display_phone_number") or self.phone_number_id
        verified_name = result.get("verified_name")
        message = _("La connexion à WhatsApp est valide pour le numéro %s.") % phone
        if verified_name:
            message += " " + _("Compte vérifié : %s.") % verified_name
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": _("Connexion WhatsApp réussie"),
                "message": message,
                "type": "success",
                "sticky": False,
            },
        }

    def action_sync_templates(self):
        self.ensure_one()
        if not self.business_account_id:
            raise UserError(_("Renseignez l'ID du compte WhatsApp Business avant de synchroniser les modèles."))
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": _("Synchronisation des modèles"),
                "message": _("La synchronisation des modèles sera disponible dans la prochaine étape de configuration."),
                "type": "info",
                "sticky": False,
            },
        }

    def action_generate_webhook_url(self):
        """Build the callback URL from the server address used by the current user."""
        self.ensure_one()
        base_url = self.env["ir.config_parameter"].sudo().get_param("web.base.url")
        try:
            http_request = request.httprequest
            forwarded_scheme = http_request.headers.get("X-Forwarded-Proto", "").split(",")[0].strip()
            scheme = forwarded_scheme or http_request.scheme
            base_url = "%s://%s" % (scheme, http_request.host)
        except RuntimeError:
            # The action can also be invoked outside an HTTP request (e.g. tests).
            pass

        if not base_url:
            raise UserError(_("Impossible de déterminer l'adresse du serveur Odoo."))
        self.webhook_url = "%s/primetech_whatsapp/webhook" % base_url.rstrip("/")
        # ``reload`` makes the URL and its copy icon immediately available.
        return {
            "type": "ir.actions.client",
            "tag": "reload",
            "params": {
                "title": _("URL de rappel générée"),
                "message": _("Copiez cette URL dans la configuration Webhook de Meta."),
                "type": "success",
                "sticky": False,
            },
        }

    def send_text(self, phone, body, reply_to=None, jid=None, quoted=None, forwarded=False, mentions=None):
        """``quoted`` : message cité (réponse) ; ``forwarded`` : mention « Transféré » ;
        ``mentions`` : identifiants WhatsApp des participants mentionnés (@) dans un groupe."""
        self._ensure_web_session()
        return self._bridge_request("POST", "/sessions/%s/send/text" % self.web_session_id, json={
            "to": phone, "jid": jid, "body": body, "quoted": quoted or None, "forwarded": bool(forwarded),
            "mentions": mentions or []})

    def _bridge_send(self, kind, phone, jid=None, quoted=None, forwarded=False, **values):
        """Envoi d'un sondage, d'une carte de contact ou d'une position."""
        self._ensure_web_session()
        return self._bridge_request("POST", "/sessions/%s/send/%s" % (self.web_session_id, kind), json=dict(
            values, to=phone, jid=jid, quoted=quoted or None, forwarded=bool(forwarded)))

    def upload_media(self, attachment):
        self.ensure_one()
        raw = attachment.raw
        if not raw:
            raise UserError(_("La pièce jointe est vide."))
        files = {"file": (attachment.name, raw, attachment.mimetype or "application/octet-stream")}
        data = {"messaging_product": "whatsapp", "type": attachment.mimetype or "application/octet-stream"}
        result = self._request("POST", self.phone_number_id + "/media", data=data, files=files)
        return result.get("id")

    def send_attachment(self, phone, attachment, caption=False, jid=None, voice=False, sticker=False, quoted=None,
                        forwarded=False):
        """Envoie un fichier ; ``voice`` : message vocal (converti en Ogg/Opus par le connecteur) ;
        ``sticker`` : autocollant (image convertie en WebP 512 × 512 par le connecteur)."""
        self._ensure_web_session()
        return self._bridge_request("POST", "/sessions/%s/send/media" % self.web_session_id, json={
            "to": phone, "jid": jid, "caption": caption or "", "filename": attachment.name,
            "mimetype": attachment.mimetype or "application/octet-stream", "data": base64.b64encode(attachment.raw or b"").decode(),
            "ptt": bool(voice), "sticker": bool(sticker), "quoted": quoted or None, "forwarded": bool(forwarded),
        }, timeout=90)

    def download_media(self, media_id):
        """Return a binary Odoo attachment for an incoming Meta-hosted media."""
        self.ensure_one()
        metadata = self._request("GET", media_id)
        try:
            response = requests.get(metadata["url"], headers=self._headers(), timeout=45)
            response.raise_for_status()
        except requests.RequestException as exc:
            raise UserError(_("Impossible de télécharger le média WhatsApp : %s") % exc) from exc
        return self.env["ir.attachment"].create({
            "name": metadata.get("filename") or (media_id + ".bin"),
            "type": "binary", "raw": response.content,
            "mimetype": metadata.get("mime_type") or response.headers.get("Content-Type"),
        })

    # ------------------------------------------------------------------
    # Discussions du compte WhatsApp connecté
    # ------------------------------------------------------------------

    def _sync_from_bridge(self, chat_limit=300, message_limit=50):
        """Importe les discussions et leurs derniers messages depuis le connecteur."""
        Conversation = self.env["primetech.whatsapp.conversation"]
        for account in self:
            if account.web_connection_state != "connected":
                continue
            # Après un redémarrage du connecteur, la session doit être rouverte avant lecture.
            account._ensure_web_session()
            chats = account._bridge_request("GET", "/sessions/%s/chats" % account.web_session_id,
                                            params={"limit": chat_limit}).get("chats", [])
            for chat in chats:
                account._import_bridge_chat(chat, message_limit)
            try:
                account._sync_names_from_bridge()
            except UserError as error:  # connecteur plus ancien sans /names : noms repris discussion par discussion
                _logger.info("Noms WhatsApp non synchronisés : %s", error)
            Conversation.search([("account_id", "=", account.id)], limit=300)._fetch_avatars()
            try:
                self.env["primetech.whatsapp.label"]._sync_account(account)
            except Exception as error:  # étiquettes : uniquement WhatsApp Business, jamais bloquant
                _logger.info("Étiquettes WhatsApp non synchronisées : %s", error)
            account.last_sync_at = fields.Datetime.now()
        return True

    def _import_bridge_chat(self, chat, message_limit=50):
        """Importe une discussion du connecteur et ses derniers messages manquants ; renvoie leur nombre."""
        self.ensure_one()
        Message = self.env["primetech.whatsapp.message"]
        synced = bool(chat.get("name_synced"))  # connecteur récent : noms exacts du téléphone
        conversation = self.env["primetech.whatsapp.conversation"].find_or_create(
            self, chat.get("phone"), jid=chat.get("jid"), name=chat.get("name") or False,
            is_group=bool(chat.get("is_group")),
            phone_name=(chat.get("name") or "") if synced else None,
            push_name=(chat.get("push_name") or "") if synced else None,
        )
        payloads = self._bridge_request("GET", "/sessions/%s/messages" % self.web_session_id,
                                        params={"jid": chat.get("jid"), "limit": message_limit}).get("messages", [])
        known = set(Message.search([
            ("conversation_id", "=", conversation.id),
            ("external_id", "in", [p.get("id") for p in payloads if p.get("id")]),
        ]).mapped("external_id"))
        values = [Message._values_from_bridge(conversation, p) for p in payloads if p.get("id") not in known]
        if values:
            Message.create(values)
        # Messages déjà importés : leur état de livraison progresse (distribué, lu), jamais en arrière.
        for payload in payloads:
            if payload.get("id") in known and payload.get("from_me") and payload.get("state"):
                Message.apply_receipt(self, payload["id"], payload["state"])
        # N'écrit que ce qui change : une synchronisation ne doit pas verrouiller toutes les discussions.
        if chat.get("unread") is not None and conversation.unread_count != chat["unread"]:
            conversation.unread_count = chat["unread"]
        conversation._apply_chat_state(chat)
        return len(values)

    # Marge (secondes) relue à chaque rattrapage : un message arrivé pendant le passage précédent n'est pas oublié.
    LIVE_SYNC_MARGIN = 300

    def _sync_recent_from_bridge(self, chat_limit=60, message_limit=30):
        """Rattrapage léger : n'importe que les discussions qui ont bougé depuis le passage précédent.

        Filet de sécurité des rappels du connecteur : si l'un d'eux se perd (Odoo occupé, coupure,
        session reconnectée), le message arrive quand même dans Odoo à la minute suivante.
        """
        self.ensure_one()
        chats = self._bridge_request("GET", "/sessions/%s/chats" % self.web_session_id,
                                     params={"limit": chat_limit}, timeout=20).get("chats", [])
        since = self.live_sync_timestamp or 0
        newest, created = since, 0
        for chat in chats:  # triées de la plus récente à la plus ancienne
            stamp = int(chat.get("timestamp") or 0)
            if since and stamp < since - self.LIVE_SYNC_MARGIN:
                break
            created += self._import_bridge_chat(chat, message_limit)
            newest = max(newest, stamp)
        if newest != since:
            self.live_sync_timestamp = newest
        # Lu / non lu sur le téléphone : aligné pour toutes les discussions récentes, même sans nouveau message.
        unread_by_jid = {chat["jid"]: int(chat["unread"]) for chat in chats
                         if chat.get("jid") and chat.get("unread") is not None}
        changed = False
        for conversation in self.env["primetech.whatsapp.conversation"].search(
                [("account_id", "=", self.id), ("jid", "in", list(unread_by_jid))]):
            unread = unread_by_jid[conversation.jid]
            if conversation.unread_count != unread:
                conversation.unread_count = unread
                changed = True
                if not unread:
                    self._notify_read(conversation)
        if created:
            _logger.info("WhatsApp : %s message(s) rattrapé(s) pour le compte %s", created, self.id)
        if created or changed:
            for partner in self._whatsapp_users().partner_id:
                partner._bus_send("primetech_whatsapp_refresh", {"account_id": self.id})
        return created

    def _sync_names_from_bridge(self):
        """Noms des discussions = noms du téléphone (carnet d'adresses, nom du groupe) ; renvoie le nombre modifié.

        Un contact enregistré, renommé ou retiré du carnet sur le téléphone l'est aussi dans Odoo.
        Un seul appel au connecteur ; seules les discussions dont le nom change sont écrites.
        """
        self.ensure_one()
        entries = self._bridge_request("GET", "/sessions/%s/names" % self.web_session_id, timeout=30).get("names", [])
        by_jid = {entry["jid"]: entry for entry in entries if entry.get("jid")}
        if not by_jid:
            return 0
        changed = 0
        conversations = self.env["primetech.whatsapp.conversation"].with_context(active_test=False).search(
            [("account_id", "=", self.id), ("jid", "in", list(by_jid))])
        for conversation in conversations:
            entry = by_jid[conversation.jid]
            values = {}
            name = entry.get("name") or False
            if (name or not conversation.is_group) and name != (conversation.whatsapp_name or False):
                values["whatsapp_name"] = name
            push = (entry.get("push_name") or False) if not conversation.is_group else conversation.push_name
            if push != (conversation.push_name or False):
                values["push_name"] = push
            if values:
                conversation.write(values)
                changed += 1
        if changed:
            _logger.info("WhatsApp : %s nom(s) de discussion aligné(s) sur le téléphone (compte %s)", changed, self.id)
            for partner in self._whatsapp_users().partner_id:
                partner._bus_send("primetech_whatsapp_refresh", {"account_id": self.id})
        return changed

    @api.model
    def _cron_sync_recent(self):
        """Synchronisation automatique de tous les comptes connectés, même sans rappel du connecteur."""
        accounts = self.sudo().search([
            ("active", "=", True), ("web_connection_state", "=", "connected"),
            ("web_session_id", "!=", False), ("web_bridge_url", "!=", False),
        ])
        for account in accounts:
            # Même verrou que les rappels : jamais deux synchronisations d'un compte en même temps.
            self.env.cr.execute("SELECT pg_try_advisory_xact_lock(%s, %s)", (74200, account.id))
            if not self.env.cr.fetchone()[0]:
                continue
            try:
                account._sync_recent_from_bridge()
                self.env.cr.commit()
            except Exception as error:
                self.env.cr.rollback()
                _logger.warning("Rattrapage WhatsApp impossible pour le compte %s : %s", account.id, error)
                continue
            try:
                account._sync_names_from_bridge()
                self.env.cr.commit()
            except Exception as error:
                self.env.cr.rollback()
                _logger.info("Noms WhatsApp non synchronisés pour le compte %s : %s", account.id, error)
        return True

    def _sync_history_pages_from_bridge(self, jids):
        """Importe uniquement la page ancienne demandée par l'utilisateur.

        Le connecteur remet cette page à disposition une seule fois : cela évite de recharger
        tout l'historique de tous les contacts lorsqu'on remonte une seule conversation.
        """
        Conversation = self.env["primetech.whatsapp.conversation"]
        Message = self.env["primetech.whatsapp.message"]
        for account in self:
            if account.web_connection_state != "connected":
                continue
            for jid in set(jids or []):
                conversation = Conversation.search([("account_id", "=", account.id), ("jid", "=", jid)], limit=1)
                if not conversation:
                    continue
                payloads = account._bridge_request(
                    "GET", "/sessions/%s/history/messages" % account.web_session_id,
                    params={"jid": jid}, timeout=45,
                ).get("messages", [])
                external_ids = [payload.get("id") for payload in payloads if payload.get("id")]
                known = set(Message.search([
                    ("conversation_id", "=", conversation.id), ("external_id", "in", external_ids),
                ]).mapped("external_id"))
                values = [Message._values_from_bridge(conversation, payload)
                          for payload in payloads if payload.get("id") and payload["id"] not in known]
                if values:
                    Message.create(values)
        return True

    def _whatsapp_users(self):
        """Utilisateurs autorisés sur le compte : propriétaire et utilisateurs choisis ; tous les utilisateurs
        WhatsApp de la société pour un compte de la société sans liste."""
        if self.user_id or self.default_user_ids:
            return (self.user_id | self.default_user_ids).filtered("active")
        group = self.env.ref("primetech_whatsapp_connect.group_primetech_whatsapp_user", raise_if_not_found=False)
        if not group:
            return self.env["res.users"]
        return group.sudo().users.filtered(lambda user: self.company_id in user.company_ids)

    def _notify_users(self, channel, payload):
        self.ensure_one()
        for partner in self._whatsapp_users().partner_id:
            partner._bus_send(channel, payload)

    def _notify_conversation(self, conversation):
        """Discussion modifiée (étiquettes, messages éphémères…) : mise à jour de la liste."""
        self._notify_users("primetech_whatsapp_conversation", {"account_id": self.id, "conversation": conversation._wa_format()})

    def _notify_receipt(self, message):
        """Met à jour en direct les coches d'un message dans l'interface de discussion."""
        self.ensure_one()
        payload = {"account_id": self.id, "conversation_id": message.conversation_id.id,
                   "message_id": message.id, "state": message.state}
        for partner in self._whatsapp_users().partner_id:
            partner._bus_send("primetech_whatsapp_receipt", payload)

    def _notify_read(self, conversation):
        """Conversation lue (dans Odoo ou sur le téléphone) : badges retirés chez tous les utilisateurs du compte."""
        self.ensure_one()
        payload = {"account_id": self.id, "conversation_id": conversation.id}
        for partner in self._whatsapp_users().partner_id:
            partner._bus_send("primetech_whatsapp_read", payload)

    def _notify_message_update(self, message, removed=False):
        """Message modifié en direct (réaction, modification, suppression, étoile…)."""
        self.ensure_one()
        payload = {"account_id": self.id, "conversation_id": message.conversation_id.id, "removed": bool(removed),
                   "message_id": message.id, "message": False if removed else message._wa_format(),
                   "preview": message.conversation_id.last_message_preview or ""}
        for partner in self._whatsapp_users().partner_id:
            partner._bus_send("primetech_whatsapp_update", payload)

    def _push_presence_config(self):
        """Envoie au connecteur l'état du suivi et la liste des contacts suivis (jamais bloquant)."""
        for account in self.sudo():
            if account.web_connection_state != "connected" or not account.web_session_id:
                continue
            jids = self.env["primetech.whatsapp.conversation"].sudo().search([
                ("account_id", "=", account.id), ("presence_tracked", "=", True), ("is_group", "=", False),
                ("jid", "!=", False)]).mapped("jid")
            try:
                account._bridge_request("POST", "/sessions/%s/presence/config" % account.web_session_id,
                                        json={"enabled": account.presence_tracking, "jids": jids}, timeout=30)
            except Exception as error:
                _logger.info("Suivi de présence non transmis au connecteur (%s) : %s", account.name, error)

    def _notify_presence(self, event):
        """Présence d'un contact (en ligne, écrit…, enregistre un vocal…, vu à…)."""
        self.ensure_one()
        conversation = self.env["primetech.whatsapp.conversation"].sudo().search(
            [("account_id", "=", self.id), ("jid", "=", event.get("jid"))], limit=1)
        if not conversation:
            return
        if not conversation.is_group:
            conversation._apply_presence(event.get("state") or "", int(event.get("last_seen") or 0))
        payload = {"account_id": self.id, "conversation_id": conversation.id, "participant": event.get("participant") or "",
                   "state": event.get("state") or "", "last_seen": int(event.get("last_seen") or 0),
                   "presence": conversation._presence_format()}
        for partner in self._whatsapp_users().partner_id:
            partner._bus_send("primetech_whatsapp_presence", payload)

    def _notify_inbox(self, conversation, message=False):
        """Prévient en direct les utilisateurs WhatsApp de la société (interface de discussion)."""
        self.ensure_one()
        users = self._whatsapp_users()
        payload = {
            "account_id": self.id,
            # Discussion en sourdine : pas de son (le badge des non lus reste)
            "muted": bool(conversation._is_muted()),
            "sound_url": "/web/content/primetech.whatsapp.account/%s/notification_sound?unique=%s" % (
                self.id, fields.Datetime.to_string(self.write_date))
            if self.notification_sound and not conversation._is_muted() else False,
            "conversation": conversation._wa_format(),
            "message": message._wa_format() if message else False,
        }
        for partner in users.partner_id:
            partner._bus_send("primetech_whatsapp_message", payload)

    # ------------------------------------------------------------------
    # Quotas des envois en masse
    # ------------------------------------------------------------------

    def _mass_tz(self):
        return pytz.timezone(self.env.user.tz or self.env.company.partner_id.tz or "UTC")

    def _mass_period_bounds(self, moment, period):
        """Début et fin (UTC naïfs) du jour, de la semaine ou du mois local contenant `moment`."""
        tz = self._mass_tz()
        local = pytz.utc.localize(moment).astimezone(tz)
        day = local.date()
        if period == "day":
            start, end = day, day + timedelta(days=1)
        elif period == "week":
            start = day - timedelta(days=day.weekday())
            end = start + timedelta(days=7)
        else:
            start = day.replace(day=1)
            end = start + relativedelta(months=1)
        to_utc = lambda d: tz.localize(datetime.combine(d, time.min)).astimezone(pytz.utc).replace(tzinfo=None)
        return to_utc(start), to_utc(end)

    def _mass_count(self, start, end, states):
        """Messages d'envois en masse du compte prévus (ou envoyés) entre deux instants."""
        return self.env["primetech.whatsapp.message"].sudo().search_count([
            ("account_id", "=", self.id), ("campaign_id", "!=", False), ("state", "in", states),
            ("scheduled_at", ">=", start), ("scheduled_at", "<", end),
        ])

    @api.depends("mass_limit_day")
    def _compute_mass_usage(self):
        now = fields.Datetime.now()
        sent_states = ["sent", "delivered", "read"]
        for account in self:
            if not account.id:
                account.update({name: 0 for name in (
                    "mass_sent_today", "mass_sent_week", "mass_sent_month",
                    "mass_planned_today", "mass_planned_week", "mass_planned_month")})
                continue
            for period, suffix in (("day", "today"), ("week", "week"), ("month", "month")):
                start, end = account._mass_period_bounds(now, period)
                account["mass_sent_%s" % suffix] = account._mass_count(start, end, sent_states)
                account["mass_planned_%s" % suffix] = account._mass_count(start, end, ["scheduled"])

    def _mass_next_slot(self, moment, planned):
        """Premier instant >= `moment` où aucun quota (jour, semaine, mois) n'est atteint.

        `planned` compte les messages déjà placés en mémoire par période (clé : (période, début)).
        """
        self.ensure_one()
        limits = (("day", self.mass_limit_day), ("week", self.mass_limit_week), ("month", self.mass_limit_month))
        states = ["scheduled", "sent", "delivered", "read"]
        tz = self._mass_tz()
        for _attempt in range(400):
            blocked_until = None
            for period, limit in limits:
                if limit <= 0:
                    continue
                start, end = self._mass_period_bounds(moment, period)
                key = (period, start)
                if key not in planned:
                    planned[key] = self._mass_count(start, end, states)
                if planned[key] >= limit:
                    blocked_until = max(blocked_until or end, end)
            if not blocked_until:
                for period, limit in limits:
                    if limit > 0:
                        planned[(period, self._mass_period_bounds(moment, period)[0])] += 1
                return moment
            # Reprise à l'heure configurée au début de la période suivante.
            local_start = pytz.utc.localize(blocked_until).astimezone(tz)
            hours = int(self.mass_send_hour)
            minutes = int(round((self.mass_send_hour - hours) * 60))
            resume = tz.localize(datetime.combine(local_start.date(), time(min(hours, 23), min(minutes, 59))))
            moment = max(blocked_until, resume.astimezone(pytz.utc).replace(tzinfo=None))
        raise UserError(_("Impossible de planifier l'envoi : vérifiez les limites d'envoi du compte."))
