import os
import tempfile
from unittest.mock import patch

from odoo.exceptions import UserError
from odoo.tests import TransactionCase, tagged

from odoo.addons.primetech_whatsapp_connect.models import whatsapp_setup

UNIT = """[Service]
User=%(user)s
WorkingDirectory=%(dir)s
Environment=PORT=%(port)s
ExecStart=/usr/bin/node %(dir)s/server.js
"""


@tagged("post_install", "-at_install")
class TestMultiInstance(TransactionCase):
    """Plusieurs bases Odoo sur un même serveur : un connecteur (dossier, service, port) par base."""

    def setUp(self):
        super().setUp()
        self.units_dir = tempfile.mkdtemp()
        self.listening = set()
        self.active = set()
        Setup = type(self.env["primetech.whatsapp.setup"])
        for patcher in (
            patch.object(whatsapp_setup, "SYSTEMD_DIR", self.units_dir),
            patch.object(whatsapp_setup, "IS_WINDOWS", False),
            patch.object(Setup, "_port_in_use", staticmethod(lambda port: int(port) in self.listening)),
            patch.object(Setup, "_odoo_user", lambda setup: "odoo_b"),
            patch.object(whatsapp_setup, "_run", lambda argv, timeout=10: (
                0, "active" if argv[:2] == ["systemctl", "is-active"] and argv[2] in self.active else "inactive")),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.params = self.env["ir.config_parameter"].sudo()
        for key in whatsapp_setup.SETTING_KEYS:
            self.params.search([("key", "=", "primetech_whatsapp.%s" % key)]).unlink()
        self.setup_model = self.env["primetech.whatsapp.setup"]

    def _unit(self, service, port, user="odoo_a", folder=None, enabled=True):
        with open(os.path.join(self.units_dir, "%s.service" % service), "w", encoding="utf-8") as handle:
            handle.write(UNIT % {"user": user, "port": port, "dir": folder or "/opt/%s" % service})
        if enabled:
            wants = os.path.join(self.units_dir, "multi-user.target.wants")
            os.makedirs(wants, exist_ok=True)
            open(os.path.join(wants, "%s.service" % service), "w").close()

    def test_disabled_old_connector_frees_its_port(self):
        self._unit("primetech-whatsapp-bridge", 3010, enabled=False)
        self.assertEqual(self.setup_model._settings()["web_bridge_url"], "http://127.0.0.1:3010")

    def test_defaults_are_specific_to_the_database(self):
        settings = self.setup_model._settings()
        slug = whatsapp_setup.re.sub(r"[^a-z0-9]+", "_", self.env.cr.dbname.lower()).strip("_")
        self.assertEqual(settings["bridge_dir"], "/opt/primetech_whatsapp_bridge_%s" % slug)
        self.assertEqual(settings["bridge_service"], "primetech-whatsapp-%s" % slug.replace("_", "-"))
        self.assertEqual(settings["web_bridge_url"], "http://127.0.0.1:3010")
        self.assertEqual(self.params.get_param("primetech_whatsapp.web_bridge_url"), "http://127.0.0.1:3010",
                         "Les valeurs choisies sont enregistrées : elles ne changent plus ensuite.")

    def test_port_of_another_database_is_skipped(self):
        self._unit("primetech-whatsapp-base-a", 3010)
        self.listening.add(3011)  # programme quelconque
        self.assertEqual(self.setup_model._settings()["web_bridge_url"], "http://127.0.0.1:3012")

    def test_conflicting_port_is_refused_and_reported(self):
        self._unit("primetech-whatsapp-base-a", 3010)
        settings = dict(self.setup_model._settings(), web_bridge_url="http://127.0.0.1:3010")
        with self.assertRaisesRegex(UserError, "primetech-whatsapp-base-a"):
            self.setup_model.save_settings(settings)
        self.assertEqual(self.setup_model._port_conflicts(settings), ["primetech-whatsapp-base-a"])

    def test_saving_moves_all_accounts_to_the_database_connector(self):
        account = self.env["primetech.whatsapp.account"].create({"name": "Compte B", "web_bridge_url": "http://127.0.0.1:3010"})
        settings = dict(self.setup_model._settings(), web_bridge_url="http://127.0.0.1:3015")
        with patch.object(type(self.setup_model), "get_setup_state", lambda setup: {}):
            self.setup_model.save_settings(settings)
        self.assertEqual(account.web_bridge_url, "http://127.0.0.1:3015")
        self.assertEqual(self.env["primetech.whatsapp.account"].create({"name": "Nouveau"}).web_bridge_url,
                         "http://127.0.0.1:3015")

    def test_running_connector_of_this_instance_is_adopted(self):
        self._unit("primetech-whatsapp-base-a", 3010, user="odoo_a")
        self._unit("primetech-whatsapp-web", 3014, user="odoo_b", folder="/opt/odoo_b/bridge")
        self.active.update({"primetech-whatsapp-base-a", "primetech-whatsapp-web"})
        self.assertEqual(self.setup_model._adopt_running_bridge(), "primetech-whatsapp-web")
        self.assertEqual(self.setup_model._settings(), {
            "bridge_dir": "/opt/odoo_b/bridge", "bridge_service": "primetech-whatsapp-web",
            "web_bridge_url": "http://127.0.0.1:3014"})

    def test_stopped_connector_is_not_adopted(self):
        self._unit("primetech-whatsapp-bridge", 3010, user="odoo_b", enabled=False)
        self.assertFalse(self.setup_model._adopt_running_bridge())
