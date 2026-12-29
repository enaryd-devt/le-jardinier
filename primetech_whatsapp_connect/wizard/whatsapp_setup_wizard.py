from markupsafe import Markup, escape

from odoo import _, api, fields, models
from odoo.exceptions import UserError

def _default_setting(key):
    return lambda self: self.env["primetech.whatsapp.setup"]._settings()[key]


STATUS_ICONS = {"ok": ("✔", "#12a150"), "warning": ("⚠", "#d18800"), "error": ("✖", "#d92d20"), "info": ("ℹ", "#2e90fa")}


class WhatsAppSetupWizard(models.TransientModel):
    """Fenêtre d'installation ouverte par-dessus la liste des Applications juste après l'activation
    du module : prérequis, paramètres, droits administrateur du serveur et installation du connecteur."""
    _name = "primetech.whatsapp.setup.wizard"
    _description = "Installation de WhatsApp Connect"

    bridge_dir = fields.Char(string="Dossier d'installation", default=_default_setting("bridge_dir"),
                             help="Programme du connecteur et sessions WhatsApp (à sauvegarder).")
    bridge_service = fields.Char(string="Nom du service", default=_default_setting("bridge_service"),
                                 help="Service qui démarre le connecteur avec le serveur.")
    web_bridge_url = fields.Char(string="Adresse locale du connecteur", default=_default_setting("web_bridge_url"),
                                 help="http://127.0.0.1:<port libre>, accessible uniquement depuis le serveur.")
    admin_login = fields.Char(string="Compte administrateur du serveur",
                              help="Compte Linux ayant le droit sudo (ex. ubuntu, debian, administrator). "
                                   "Vide : l'utilisateur qui fait tourner Odoo.")
    # Jamais enregistré : la valeur est transmise une seule fois par le contexte du bouton « Installer ».
    admin_password = fields.Char(string="Mot de passe", compute="_compute_admin_password",
                                 inverse="_inverse_admin_password")

    checks_html = fields.Html(compute="_compute_state", sanitize=False)
    ready = fields.Boolean(compute="_compute_state")
    auto_install = fields.Boolean(compute="_compute_state")
    auto_install_reason = fields.Char(compute="_compute_state")
    needs_password = fields.Boolean(compute="_compute_state")
    odoo_user = fields.Char(compute="_compute_state")
    manual_command = fields.Char(string="Commande d'installation manuelle", compute="_compute_state")
    install_running = fields.Boolean(compute="_compute_state")
    install_log = fields.Text(string="Journal", compute="_compute_state")
    install_message = fields.Html(compute="_compute_state", sanitize=False)

    def _compute_admin_password(self):
        self.admin_password = False

    def _inverse_admin_password(self):
        pass

    @api.depends("bridge_dir", "bridge_service", "web_bridge_url")
    def _compute_state(self):
        setup = self.env["primetech.whatsapp.setup"]
        for wizard in self:
            state = setup.get_setup_state()
            install = state["install"]
            rows = []
            for check in state["checks"]:
                icon, color = STATUS_ICONS.get(check["status"], ("•", "#667085"))
                fix = Markup('<div style="color:#b54708">%s</div>') % check["fix"] if check["fix"] else ""
                rows.append(Markup(
                    '<tr><td style="width:28px;font-size:18px;color:%s;vertical-align:top">%s</td>'
                    '<td style="padding:4px 0 8px"><strong>%s</strong><div class="text-muted small">%s</div>%s</td></tr>'
                ) % (color, icon, check["label"], check["detail"], fix))
            wizard.checks_html = Markup('<table style="width:100%%">%s</table>') % Markup("").join(rows)
            wizard.ready = state["ready"]
            wizard.auto_install = state["auto_install"]
            wizard.auto_install_reason = state["auto_install_reason"]
            wizard.needs_password = state["needs_password"]
            wizard.odoo_user = state["odoo_user"]
            wizard.manual_command = state["manual_command"]
            wizard.install_running = install["running"]
            wizard.install_log = install["log"]
            if install["running"]:
                message = ("info", _("Installation en cours… cliquez sur « Actualiser » pour suivre le journal."))
            elif install["hint"]:
                message = ("danger", install["hint"])
            elif install["exit_code"] == 0:
                message = ("success", _("Installation terminée."))
            elif install["exit_code"] is not None:
                message = ("danger", _("L'installation a échoué (code %s) : voir le journal.") % install["exit_code"])
            else:
                message = None
            wizard.install_message = Markup('<div class="alert alert-%s mb-0" role="status">%s</div>') % (
                message[0], escape(message[1])) if message else False

    def _settings_values(self):
        return {"bridge_dir": self.bridge_dir, "bridge_service": self.bridge_service, "web_bridge_url": self.web_bridge_url}

    def _reopen(self):
        return {
            "type": "ir.actions.act_window", "res_model": self._name, "res_id": self.id,
            "view_mode": "form", "target": "new", "name": _("Installation de WhatsApp Connect"),
        }

    def action_install(self):
        self.ensure_one()
        password = self.env.context.get("primetech_password") or ""
        if self.needs_password and not password:
            raise UserError(_("Saisissez le mot de passe du compte administrateur du serveur."))
        self.env["primetech.whatsapp.setup"].start_install(self._settings_values(), self.admin_login, password)
        return self._reopen()

    def action_refresh(self):
        self.ensure_one()
        self.env["primetech.whatsapp.setup"].save_settings(self._settings_values())
        return self._reopen()

    def action_open_accounts(self):
        return self.env["ir.actions.act_window"]._for_xml_id("primetech_whatsapp_connect.primetech_whatsapp_account_action")
