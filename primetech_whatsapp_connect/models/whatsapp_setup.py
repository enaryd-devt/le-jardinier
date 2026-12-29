import hashlib
import importlib.util
import os
import platform
import re
import shlex
import shutil
import socket
import subprocess
import sys
import time

import requests

from odoo import _, api, models
from odoo.exceptions import AccessError, UserError
from odoo.tools import config

MODULE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BRIDGE_SRC = os.path.join(MODULE_DIR, "bridge")
IS_WINDOWS = os.name == "nt"
MIN_NODE = 20
# Anciennes valeurs uniques : une seule base Odoo par serveur pouvait avoir son connecteur.
LEGACY = {
    "bridge_dir": os.path.join(os.environ.get("ProgramData", r"C:\ProgramData"), "primetech_whatsapp_bridge")
    if IS_WINDOWS else "/opt/primetech_whatsapp_bridge",
    "bridge_service": "primetech-whatsapp-bridge",
    "web_bridge_url": "http://127.0.0.1:3010",
}
SETTING_KEYS = tuple(LEGACY)
# Plage de ports des connecteurs : un par base Odoo du serveur.
FIRST_PORT, LAST_PORT = 3010, 3099
SYSTEMD_DIR = "/etc/systemd/system"
PYTHON_LIBS = ("xlsxwriter", "openpyxl", "requests")


def _run(argv, timeout=10):
    try:
        result = subprocess.run(argv, capture_output=True, text=True, timeout=timeout,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return result.returncode, (result.stdout or result.stderr or "").strip()
    except (OSError, subprocess.SubprocessError) as exc:
        return -1, str(exc)


def _check(key, label, status, detail, fix=""):
    return {"key": key, "label": label, "status": status, "detail": detail, "fix": fix}


def _is_admin():
    """Le processus Odoo a-t-il déjà les droits administrateur (root / administrateur Windows) ?"""
    if IS_WINDOWS:
        try:
            import ctypes
            return bool(ctypes.windll.shell32.IsUserAnAdmin())
        except (AttributeError, OSError):
            return False
    return os.geteuid() == 0


class WhatsAppSetup(models.AbstractModel):
    """Assistant d'installation : vérifie tout ce dont le module a besoin et installe le connecteur
    WhatsApp Web (Node.js + service) avec les droits administrateur, sous Linux comme sous Windows."""
    _name = "primetech.whatsapp.setup"
    _description = "Installation du connecteur WhatsApp"

    # ------------------------------------------------------------------
    # Paramètres
    # ------------------------------------------------------------------

    def _check_admin(self):
        if not self.env.user._is_system():
            raise AccessError(_("Seul un administrateur Odoo (Paramètres) peut installer le connecteur WhatsApp."))

    def _settings(self):
        """Paramètres du connecteur de cette base. À la première lecture, des valeurs propres à la base
        (dossier, service, port libre) sont choisies puis enregistrées, pour que plusieurs bases Odoo
        d'un même serveur aient chacune leur connecteur sans se gêner."""
        params = self.env["ir.config_parameter"].sudo()
        settings = {key: params.get_param("primetech_whatsapp.%s" % key) for key in SETTING_KEYS}
        if all(settings.values()):
            return settings
        defaults = self._instance_defaults()
        for key in SETTING_KEYS:
            if not settings[key]:
                settings[key] = defaults[key]
                params.set_param("primetech_whatsapp.%s" % key, settings[key])
        return settings

    def _instance_defaults(self):
        slug = re.sub(r"[^a-z0-9]+", "_", self.env.cr.dbname.lower()).strip("_")[:40] or "odoo"
        base_dir = os.path.join(os.environ.get("ProgramData", r"C:\ProgramData"), "primetech_whatsapp_bridge_%s" % slug) \
            if IS_WINDOWS else "/opt/primetech_whatsapp_bridge_%s" % slug
        service = "primetech-whatsapp-%s" % slug.replace("_", "-")
        return {"bridge_dir": base_dir, "bridge_service": service,
                "web_bridge_url": "http://127.0.0.1:%s" % self._free_port(service)}

    @staticmethod
    def _port_in_use(port):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.settimeout(0.3)
            return probe.connect_ex(("127.0.0.1", int(port))) == 0

    def _bridge_units(self, details=False):
        """{service: port} des connecteurs WhatsApp déclarés sur ce serveur (toutes bases confondues) ;
        avec ``details``, {service: {"port", "user", "dir"}}."""
        units = {}
        if IS_WINDOWS or not os.path.isdir(SYSTEMD_DIR):
            return units
        for name in os.listdir(SYSTEMD_DIR):
            if not (name.startswith("primetech-whatsapp") and name.endswith(".service")):
                continue
            try:
                with open(os.path.join(SYSTEMD_DIR, name), encoding="utf-8") as handle:
                    content = handle.read()
            except OSError:
                continue
            port = re.search(r"^Environment=PORT=(\d+)\s*$", content, re.M)
            service = name[:-len(".service")]
            if not port or not self._unit_in_use(service):
                continue
            if details:
                user = re.search(r"^User=(\S+)\s*$", content, re.M)
                folder = re.search(r"^WorkingDirectory=(\S+)\s*$", content, re.M)
                units[service] = {"port": port.group(1), "user": user and user.group(1), "dir": folder and folder.group(1)}
            else:
                units[service] = port.group(1)
        return units

    @staticmethod
    def _unit_in_use(service):
        """Un connecteur désactivé et arrêté (ancienne installation) ne réserve plus son port."""
        enabled = os.path.exists(os.path.join(SYSTEMD_DIR, "multi-user.target.wants", "%s.service" % service))
        return enabled or _run(["systemctl", "is-active", service])[1] == "active"

    def _adopt_running_bridge(self):
        """Base sans réglages enregistrés : reprend le connecteur déjà actif sous l'utilisateur système de
        cette instance Odoo (installation antérieure). Renvoie False s'il n'y en a pas."""
        user = self._odoo_user()
        for service, unit in self._bridge_units(details=True).items():
            if unit["user"] == user and unit["dir"] and _run(["systemctl", "is-active", service])[1] == "active":
                params = self.env["ir.config_parameter"].sudo()
                for key, value in (("bridge_dir", unit["dir"]), ("bridge_service", service),
                                   ("web_bridge_url", "http://127.0.0.1:%s" % unit["port"])):
                    if not params.get_param("primetech_whatsapp.%s" % key):
                        params.set_param("primetech_whatsapp.%s" % key, value)
                return service
        return False

    def _free_port(self, service):
        taken = {port for name, port in self._bridge_units().items() if name != service}
        for port in range(FIRST_PORT, LAST_PORT + 1):
            if str(port) not in taken and not self._port_in_use(port):
                return port
        raise UserError(_("Aucun port libre entre %(first)s et %(last)s pour le connecteur WhatsApp.",
                          first=FIRST_PORT, last=LAST_PORT))

    def _port_conflicts(self, settings):
        """Autres connecteurs (autres bases Odoo) déclarés sur le même port que celui de cette base."""
        port = self._port(settings)
        return [name for name, used in self._bridge_units().items()
                if used == port and name != settings["bridge_service"]]

    def _port(self, settings):
        match = re.search(r":(\d+)$", settings["web_bridge_url"])
        return match.group(1) if match else "3010"

    @api.model
    def _bridge_version(self):
        digest = hashlib.sha256()
        for name in ("server.js", "package.json"):
            with open(os.path.join(BRIDGE_SRC, name), "rb") as handle:
                digest.update(handle.read())
        return digest.hexdigest()[:12]

    def _odoo_user(self):
        try:
            import pwd
            return pwd.getpwuid(os.geteuid()).pw_name
        except (ImportError, KeyError):
            return os.environ.get("USERNAME") or os.environ.get("USER") or "odoo"

    def _needs_password(self):
        """Mot de passe à demander ? Non quand Odoo a déjà les droits (root, administrateur Windows)."""
        return not IS_WINDOWS and not _is_admin()

    def _nssm(self):
        """NSSM livré par l'installeur Odoo pour Windows (…\\Odoo\\nssm\\win64\\nssm.exe)."""
        arch = "win64" if platform.machine().endswith("64") else "win32"
        folder = os.path.dirname(sys.executable)
        for _level in range(4):
            candidate = os.path.join(folder, "nssm", arch, "nssm.exe")
            if os.path.isfile(candidate):
                return candidate
            folder = os.path.dirname(folder)
        return shutil.which("nssm") or ""

    def _auto_install_support(self):
        """(bool, raison) : l'installation automatique est-elle possible sur ce serveur ?"""
        if IS_WINDOWS:
            if not _is_admin():
                return False, _("Odoo ne tourne pas avec les droits administrateur Windows : lancez la commande "
                                "d'installation manuelle dans PowerShell « Exécuter en tant qu'administrateur ».")
            return True, ""
        if platform.system() != "Linux":
            return False, _("Système %s : installation automatique disponible pour Linux (Debian/Ubuntu) et Windows.") % platform.system()
        if not shutil.which("apt-get"):
            return False, _("apt-get introuvable : l'installation automatique Linux est prévue pour Debian/Ubuntu.")
        if not os.path.isdir("/run/systemd/system"):
            return False, _("systemd n'est pas actif : lancez le connecteur à la main (node bridge/server.js).")
        return True, ""

    def _manual_command(self, settings, uninstall=False):
        if IS_WINDOWS:
            script = os.path.join(BRIDGE_SRC, "uninstall.ps1" if uninstall else "install.ps1")
            command = 'powershell -ExecutionPolicy Bypass -File "%s" -BridgeDir "%s" -Service "%s"' % (
                script, settings["bridge_dir"], settings["bridge_service"])
            if not uninstall:
                command += " -Port %s" % self._port(settings)
            nssm = self._nssm()
            return command + (' -Nssm "%s"' % nssm if nssm else "") + (" [-RemoveNode]" if uninstall else "")
        if uninstall:
            return "sudo BRIDGE_DIR=%s SERVICE=%s REMOVE_NODE=0 bash %s" % (
                shlex.quote(settings["bridge_dir"]), shlex.quote(settings["bridge_service"]),
                shlex.quote(os.path.join(BRIDGE_SRC, "uninstall.sh")))
        return "sudo BRIDGE_DIR=%s SERVICE=%s PORT=%s RUN_USER=%s bash %s" % (
            shlex.quote(settings["bridge_dir"]), shlex.quote(settings["bridge_service"]), self._port(settings),
            shlex.quote(self._odoo_user()), shlex.quote(os.path.join(BRIDGE_SRC, "install.sh")))

    # ------------------------------------------------------------------
    # Vérifications
    # ------------------------------------------------------------------

    def _find_program(self, name):
        found = shutil.which(name)
        if found:
            return found
        candidates = [os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), "nodejs", name + (".cmd" if name == "npm" else ".exe"))] \
            if IS_WINDOWS else ["/usr/bin/%s" % name, "/usr/local/bin/%s" % name]
        return next((path for path in candidates if os.path.isfile(path)), None)

    def _service_check(self, service):
        if IS_WINDOWS:
            code, output = _run(["sc", "query", service])
            if code == 0:
                running = "RUNNING" in output
                return _check("service", _("Service Windows %s") % service, "ok" if running else "error",
                              _("En cours d'exécution") if running else _("Arrêté"),
                              "" if running else _("Cliquez sur « Installer le connecteur » (redémarre le service)."))
            code, output = _run(["schtasks", "/Query", "/TN", service])
            if code == 0:
                return _check("service", _("Tâche planifiée %s") % service, "ok", _("Démarrage automatique avec Windows"))
            return _check("service", _("Service Windows %s") % service, "error", _("Absent"),
                          _("Cliquez sur « Installer le connecteur » (crée le service)."))
        if not shutil.which("systemctl"):
            return None
        active = _run(["systemctl", "is-active", service])[1]
        enabled = _run(["systemctl", "is-enabled", service])[1]
        return _check(
            "service", _("Service %s") % service, "ok" if active == "active" else "error",
            _("État : %(active)s, démarrage automatique : %(enabled)s", active=active or "?", enabled=enabled or "?"),
            "" if active == "active" else _("Cliquez sur « Installer le connecteur » (crée et démarre le service)."))

    def _checks(self, settings):
        checks = []
        missing = [name for name in PYTHON_LIBS if not importlib.util.find_spec(name)]
        checks.append(_check(
            "python", _("Bibliothèques Python"), "error" if missing else "ok",
            _("Manquantes : %s") % ", ".join(missing) if missing else ", ".join(PYTHON_LIBS),
            _("pip install %s (dans l'environnement Python d'Odoo), puis redémarrez Odoo.") % " ".join(missing) if missing else ""))

        supported, reason = self._auto_install_support()
        checks.append(_check(
            "system", _("Système du serveur"), "ok" if supported else "warning",
            "%s %s" % (platform.system(), platform.release()) + (_(" — installation automatique possible") if supported else " — %s" % reason),
            "" if supported else _("Utilisez la commande d'installation manuelle ci-dessous.")))

        node = self._find_program("node")
        code, version = _run([node, "--version"]) if node else (-1, "")
        match = re.match(r"v(\d+)", version) if code == 0 else None
        major = int(match.group(1)) if match else 0
        checks.append(_check(
            "node", _("Node.js %s ou plus") % MIN_NODE, "ok" if major >= MIN_NODE else "error",
            version if major else _("Non installé"),
            "" if major >= MIN_NODE else _("Installé automatiquement par « Installer le connecteur » (Node.js 22).")))
        npm = self._find_program("npm")
        checks.append(_check(
            "npm", _("npm (gestionnaire de paquets Node)"), "ok" if npm else "error",
            _run([npm, "--version"])[1] if npm else _("Non installé"),
            "" if npm else _("Fourni avec Node.js par « Installer le connecteur ».")))

        ffmpeg = shutil.which("ffmpeg")
        checks.append(_check(
            "ffmpeg", _("ffmpeg (messages vocaux)"), "ok" if ffmpeg else "warning",
            ffmpeg or _("Non installé : les vocaux enregistrés dans Odoo ne peuvent pas être envoyés."),
            "" if ffmpeg else (_("Installez ffmpeg (https://ffmpeg.org) et ajoutez-le au PATH.") if IS_WINDOWS
                               else _("Installé automatiquement par « Installer le connecteur » (paquet ffmpeg)."))))

        bridge_dir = settings["bridge_dir"]
        installed = os.path.isfile(os.path.join(bridge_dir, "server.js"))
        deps = os.path.isdir(os.path.join(bridge_dir, "node_modules", "@whiskeysockets", "baileys"))
        checks.append(_check(
            "files", _("Fichiers du connecteur"), "ok" if installed and deps else "error",
            (_("%s (dépendances installées)") if deps else _("%s : dépendances Node manquantes")) % bridge_dir
            if installed else _("Absent de %s") % bridge_dir,
            "" if installed and deps else _("Cliquez sur « Installer le connecteur ».")))

        service = self._service_check(settings["bridge_service"])
        if service:
            checks.append(service)

        conflicts = self._port_conflicts(settings)
        checks.append(_check(
            "port", _("Port du connecteur de cette base (%s)") % self._port(settings), "error" if conflicts else "ok",
            _("Déjà attribué à %s (autre base Odoo du serveur)") % ", ".join(conflicts) if conflicts
            else _("Réservé à la base %(db)s, service %(service)s", db=self.env.cr.dbname, service=settings["bridge_service"]),
            _("Changez l'adresse locale du connecteur (port libre suggéré : %s), enregistrez puis installez.")
            % self._free_port(settings["bridge_service"]) if conflicts else ""))
        if conflicts:
            # Le connecteur qui répond sur ce port est celui d'une autre base : inutile de l'interroger.
            return checks + self._odoo_checks()

        url = settings["web_bridge_url"].rstrip("/")
        try:
            response = requests.get("%s/health" % url, timeout=5)
            health = response.json() if response.ok else {"error": "HTTP %s" % response.status_code}
        except (requests.RequestException, ValueError) as exc:
            health = {"error": exc.__class__.__name__}
        expected = self._bridge_version()
        if health.get("ok"):
            current = health.get("version") == expected
            checks.append(_check(
                "bridge", _("Connecteur joignable (%s)") % url, "ok" if current else "warning",
                _("Node %(node)s, version %(version)s", node=health.get("node"), version=health.get("version"))
                + ("" if current else _(" — le module contient la version %s") % expected),
                "" if current else _("Cliquez sur « Installer le connecteur » pour le mettre à jour.")))
            base_url = self.env["primetech.whatsapp.account"].new({})._public_base_url()
            callback = "%s/primetech_whatsapp/web/ping" % base_url
            try:
                result = requests.post("%s/check-callback" % url, json={"url": callback}, timeout=15).json()
            except (requests.RequestException, ValueError) as exc:
                result = {"ok": False, "error": exc.__class__.__name__}
            checks.append(_check(
                "callback", _("Le connecteur joint Odoo"), "ok" if result.get("ok") else "error",
                callback if result.get("ok") else _("%(url)s injoignable depuis le connecteur (%(error)s)",
                                                     url=callback, error=result.get("error") or result.get("status")),
                "" if result.get("ok") else _("Vérifiez le paramètre système web.base.url (adresse d'Odoo vue du serveur), le DNS et HTTPS.")))
        else:
            checks.append(_check(
                "bridge", _("Connecteur joignable (%s)") % url, "error",
                _("Ne répond pas (%s), ou version trop ancienne pour être contrôlée.") % health.get("error"),
                _("Cliquez sur « Installer le connecteur ».")))
        return checks + self._odoo_checks()

    def _odoo_checks(self):
        checks = []
        crons = config.get("max_cron_threads") or 0
        checks.append(_check(
            "cron", _("Tâches planifiées d'Odoo"), "ok" if crons else "error",
            _("max_cron_threads = %s") % crons,
            "" if crons else _("Mettez max_cron_threads = 1 (ou plus) dans le fichier de configuration d'Odoo : "
                               "sinon les messages planifiés et les envois en masse ne partent pas.")))

        workers = config.get("workers") or 0
        checks.append(_check(
            "realtime", _("Temps réel (notifications, bulles)"), "info" if workers else "ok",
            _("Mode multi-processus (workers = %(workers)s) : le proxy (Nginx/Caddy) doit envoyer /websocket vers le port %(port)s.",
              workers=workers, port=config.get("gevent_port") or 8072) if workers else _("Mode simple processus : rien à configurer.")))
        return checks

    @api.model
    def get_setup_state(self):
        self._check_admin()
        settings = self._settings()
        supported, reason = self._auto_install_support()
        checks = self._checks(settings)
        return {
            "checks": checks,
            # L'avertissement « installation automatique impossible » ne bloque pas un connecteur déjà en place.
            "ready": all(check["status"] in ("ok", "info") or (check["key"] == "system" and check["status"] == "warning")
                         for check in checks),
            "settings": settings,
            "odoo_user": self._odoo_user(),
            "is_windows": IS_WINDOWS,
            # Pas de mot de passe à demander quand Odoo a déjà les droits (root, administrateur Windows).
            "needs_password": self._needs_password(),
            "auto_install": supported,
            "auto_install_reason": reason,
            "manual_command": self._manual_command(settings),
            "manual_uninstall_command": self._manual_command(settings, uninstall=True),
            "installed": self._installed_state(settings),
            "install": self.get_install_status(),
        }

    # ------------------------------------------------------------------
    # Installation
    # ------------------------------------------------------------------

    def _log_path(self):
        folder = os.path.join(config["data_dir"], "primetech_whatsapp")
        os.makedirs(folder, exist_ok=True)
        return os.path.join(folder, "install.log")

    @api.model
    def save_settings(self, settings):
        self._check_admin()
        clean = {
            "bridge_dir": (settings.get("bridge_dir") or "").strip().rstrip("/\\"),
            "bridge_service": (settings.get("bridge_service") or "").strip(),
            "web_bridge_url": (settings.get("web_bridge_url") or "").strip().rstrip("/"),
        }
        path_pattern = r"[A-Za-z]:\\[\w .\\-]+" if IS_WINDOWS else r"/[\w./-]+"
        if not re.fullmatch(path_pattern, clean["bridge_dir"]) or ".." in clean["bridge_dir"]                 or "whatsapp" not in os.path.basename(clean["bridge_dir"]).lower():
            raise UserError(_("Dossier d'installation invalide : chemin absolu dont le dernier dossier contient « whatsapp », ex. %s.")
                            % ("/opt/primetech_whatsapp_bridge_%s" % self.env.cr.dbname.lower()))
        if not re.fullmatch(r"[\w.@-]+", clean["bridge_service"]):
            raise UserError(_("Nom de service invalide : lettres, chiffres et tirets uniquement."))
        if not re.fullmatch(r"http://(127\.0\.0\.1|localhost):\d{2,5}", clean["web_bridge_url"]):
            raise UserError(_("Adresse du connecteur invalide : http://127.0.0.1:<port>, ex. http://127.0.0.1:3010."))
        conflicts = self._port_conflicts(clean)
        if conflicts:
            raise UserError(_("Le port %(port)s est déjà attribué au connecteur %(services)s (autre base Odoo de ce serveur). "
                              "Choisissez un autre port, par exemple %(free)s.",
                              port=self._port(clean), services=", ".join(conflicts),
                              free=self._free_port(clean["bridge_service"])))
        params = self.env["ir.config_parameter"].sudo()
        for key, value in clean.items():
            params.set_param("primetech_whatsapp.%s" % key, value)
        # Tous les comptes de la base passent par le connecteur de la base.
        self.env["primetech.whatsapp.account"].sudo().with_context(active_test=False).search(
            [("web_bridge_url", "!=", clean["web_bridge_url"])]).web_bridge_url = clean["web_bridge_url"]
        return self.get_setup_state()

    def _launch(self, action, settings, login, password, extra=()):
        """Lance install/uninstall en tâche de fond. Le mot de passe n'est ni enregistré ni journalisé."""
        supported, reason = self._auto_install_support()
        if not supported:
            raise UserError(reason)
        if self.get_install_status()["running"]:
            raise UserError(_("Une opération est déjà en cours sur le connecteur."))
        odoo_user = self._odoo_user()
        login = (login or "").strip()
        if IS_WINDOWS:
            mode = "windows"
        elif _is_admin():
            mode = "root"
        elif not login or login == odoo_user:
            mode = "sudo"
        elif re.fullmatch(r"[a-z_][\w.-]*\$?", login):
            mode = "su"
        else:
            raise UserError(_("Compte administrateur invalide."))
        if mode in ("sudo", "su") and not password:
            raise UserError(_("Saisissez le mot de passe du compte administrateur du serveur."))
        log_path = self._log_path()
        with open(log_path, "w", encoding="utf-8") as log:
            log.write((_("Démarrage de la désinstallation…") if action == "uninstall" else _("Démarrage de l'installation…")) + "\n")
        process = subprocess.Popen(
            [sys.executable, os.path.join(BRIDGE_SRC, "run_privileged.py"), mode, login or odoo_user, log_path,
             "ACTION=%s" % action, "BRIDGE_SRC=%s" % BRIDGE_SRC, "BRIDGE_DIR=%s" % settings["bridge_dir"],
             "SERVICE=%s" % settings["bridge_service"], "PORT=%s" % self._port(settings),
             "RUN_USER=%s" % odoo_user, "NSSM=%s" % (self._nssm() if IS_WINDOWS else ""), *extra],
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True,
            **({"creationflags": subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP}
               if IS_WINDOWS else {"start_new_session": True}),
        )
        process.stdin.write(((password or "") + "\n").encode())
        process.stdin.close()
        return self.get_install_status()

    @api.model
    def start_install(self, settings, login, password):
        self._check_admin()
        self.save_settings(settings)
        return self._launch("install", self._settings(), login, password)

    def _installed_state(self, settings):
        """Ce que l'installation a mis sur le serveur (lu dans le dossier du connecteur)."""
        bridge_dir = settings["bridge_dir"]
        node_by_module = False
        for name in ("install-state.env", "install-state.json"):
            path = os.path.join(bridge_dir, name)
            try:
                with open(path, encoding="utf-8-sig") as handle:
                    content = handle.read()
            except OSError:
                continue
            node_by_module = bool(re.search(r'NODE_BY_MODULE=1|"NodeByModule":\s*true', content))
        return {"bridge_dir": os.path.isdir(bridge_dir), "node_by_module": node_by_module}

    @api.model
    def start_uninstall(self, login, password, remove_node=False):
        """Retire du serveur le service, le connecteur, ses sessions et, sur demande, Node.js
        (seulement s'il avait été installé par le module)."""
        self._check_admin()
        return self._launch("uninstall", self._settings(), login, password,
                            extra=["REMOVE_NODE=%s" % (1 if remove_node else 0)])

    @api.model
    def get_install_status(self):
        self._check_admin()
        path = self._log_path()
        if not os.path.exists(path):
            return {"running": False, "exit_code": None, "log": "", "hint": ""}
        with open(path, encoding="utf-8", errors="replace") as handle:
            text = handle.read()
        match = re.search(r"__EXIT__ (-?\d+)\s*$", text)
        exit_code = int(match.group(1)) if match else None
        log = re.sub(r"\n?__EXIT__ -?\d+\s*$", "", text)
        hint = ""
        if exit_code not in (None, 0):
            lowered = log.lower()
            if any(text in lowered for text in ("authentication failure", "échec d'authentification",
                                                "mot de passe refusé", "incorrect password", "sorry, try again")):
                hint = _("Mot de passe refusé : vérifiez le compte administrateur et son mot de passe.")
            elif any(text in lowered for text in ("not in the sudoers", "sudoers", "may not run sudo")):
                hint = _("Ce compte n'a pas le droit sudo : indiquez un compte administrateur du serveur.")
            elif "no new privileges" in lowered or "effective uid is not 0" in lowered:
                hint = _("Le service Odoo interdit l'élévation de privilèges (NoNewPrivileges) : "
                         "lancez la commande d'installation manuelle dans un terminal.")
            elif "must be run from a terminal" in lowered:
                hint = _("su refuse de s'exécuter ici : lancez la commande d'installation manuelle dans un terminal.")
        # Sans ligne de fin depuis plus de 35 minutes, l'installation a été interrompue.
        stale = exit_code is None and os.path.getmtime(path) < time.time() - 35 * 60
        return {"running": exit_code is None and not stale, "exit_code": exit_code, "log": log[-20000:], "hint": hint}
