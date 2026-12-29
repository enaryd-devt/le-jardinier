import time

from odoo import _, api, fields, models
from odoo.exceptions import UserError

# Durée maximale de la suppression système (arrêt du service, fichiers, Node.js).
UNINSTALL_TIMEOUT = 10 * 60


class BaseModuleUninstall(models.TransientModel):
    """Désinstallation : propose aussi de retirer du serveur ce que WhatsApp Connect y a installé
    (service, connecteur, sessions et Node.js s'il a été installé par le module)."""
    _inherit = "base.module.uninstall"

    primetech_whatsapp_impacted = fields.Boolean(compute="_compute_primetech_whatsapp")
    primetech_whatsapp_remove_system = fields.Boolean(
        string="Supprimer aussi le connecteur WhatsApp installé sur le serveur")
    primetech_whatsapp_node_by_module = fields.Boolean(compute="_compute_primetech_whatsapp")
    primetech_whatsapp_remove_node = fields.Boolean(string="Désinstaller aussi Node.js (installé par le module)")
    primetech_whatsapp_auto = fields.Boolean(compute="_compute_primetech_whatsapp")
    primetech_whatsapp_reason = fields.Char(compute="_compute_primetech_whatsapp")
    primetech_whatsapp_needs_password = fields.Boolean(compute="_compute_primetech_whatsapp")
    primetech_whatsapp_bridge_dir = fields.Char(compute="_compute_primetech_whatsapp")
    primetech_whatsapp_command = fields.Char(string="Commande manuelle", compute="_compute_primetech_whatsapp")
    primetech_whatsapp_login = fields.Char(string="Compte administrateur du serveur",
                                           help="Compte Linux ayant le droit sudo. Vide : l'utilisateur qui fait tourner Odoo.")
    # Jamais enregistré : transmis une seule fois par le contexte du bouton « Désinstaller ».
    primetech_whatsapp_password = fields.Char(string="Mot de passe", compute="_compute_primetech_whatsapp_password",
                                              inverse="_inverse_primetech_whatsapp_password")

    def _compute_primetech_whatsapp_password(self):
        self.primetech_whatsapp_password = False

    def _inverse_primetech_whatsapp_password(self):
        pass

    @api.depends("module_ids")
    def _compute_primetech_whatsapp(self):
        setup = self.env["primetech.whatsapp.setup"]
        for wizard in self:
            impacted = "primetech_whatsapp_connect" in wizard._get_modules().mapped("name") and self.env.user._is_system()
            wizard.primetech_whatsapp_impacted = impacted
            settings = setup._settings() if impacted else {}
            auto, reason = setup._auto_install_support() if impacted else (False, "")
            wizard.primetech_whatsapp_node_by_module = impacted and setup._installed_state(settings)["node_by_module"]
            wizard.primetech_whatsapp_auto = auto
            wizard.primetech_whatsapp_reason = reason
            wizard.primetech_whatsapp_needs_password = impacted and setup._needs_password()
            wizard.primetech_whatsapp_bridge_dir = settings.get("bridge_dir")
            wizard.primetech_whatsapp_command = setup._manual_command(settings, uninstall=True) if impacted else False

    def action_uninstall(self):
        if self.primetech_whatsapp_impacted and self.primetech_whatsapp_remove_system:
            self._primetech_whatsapp_clean_server()
        return super().action_uninstall()

    def _primetech_whatsapp_clean_server(self):
        """Nettoie le serveur avant de désinstaller : en cas d'échec, le module reste installé."""
        setup = self.env["primetech.whatsapp.setup"]
        if not self.primetech_whatsapp_auto:
            raise UserError(_("Suppression automatique impossible : %(reason)s\n\nLancez cette commande sur le serveur, "
                              "puis désinstallez le module sans cocher la suppression :\n%(command)s",
                              reason=self.primetech_whatsapp_reason, command=self.primetech_whatsapp_command))
        password = self.env.context.get("primetech_password") or ""
        if self.primetech_whatsapp_needs_password and not password:
            raise UserError(_("Saisissez le mot de passe du compte administrateur du serveur."))
        setup.start_uninstall(self.primetech_whatsapp_login, password, self.primetech_whatsapp_remove_node)
        deadline = time.time() + UNINSTALL_TIMEOUT
        status = setup.get_install_status()
        while status["running"] and time.time() < deadline:
            time.sleep(1)
            status = setup.get_install_status()
        if status["exit_code"] != 0:
            raise UserError(_("La suppression du connecteur sur le serveur a échoué : le module n'a pas été désinstallé.\n\n%(hint)s\n\n%(log)s",
                              hint=status["hint"] or "", log=status["log"][-1500:]))
