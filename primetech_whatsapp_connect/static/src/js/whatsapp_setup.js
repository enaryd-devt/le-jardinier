/** @odoo-module **/

import { Component, onWillStart, onWillUnmount, useState } from "@odoo/owl";
import { _t } from "@web/core/l10n/translation";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";
import { standardActionServiceProps } from "@web/webclient/actions/action_service";

const POLL_MS = 2000;
const STATUS_ICONS = { ok: "check_circle", warning: "warning", error: "cancel", info: "info" };

/**
 * Assistant d'installation (WhatsApp > Installation du connecteur), ouvert aussi juste après
 * l'activation du module : liste des prérequis, installation automatique du connecteur Node.js
 * avec le mot de passe administrateur du serveur (jamais enregistré), journal en direct.
 */
export class WhatsAppSetup extends Component {
    static template = "primetech_whatsapp_connect.WhatsAppSetup";
    static props = { ...standardActionServiceProps };

    setup() {
        this.orm = useService("orm");
        this.actionService = useService("action");
        this.notification = useService("notification");
        this.state = useState({
            loading: true, checking: false, data: null, settings: {},
            login: "", password: "",
            install: { running: false, log: "", exit_code: null, hint: "" },
        });
        this.pollTimer = null;
        onWillStart(() => this.refresh());
        onWillUnmount(() => clearTimeout(this.pollTimer));
    }

    statusIcon(status) {
        return STATUS_ICONS[status] || "help";
    }

    get errorCount() {
        return (this.state.data?.checks || []).filter((check) => check.status === "error").length;
    }

    async refresh() {
        this.state.checking = true;
        try {
            const data = await this.orm.call("primetech.whatsapp.setup", "get_setup_state", []);
            this.state.data = data;
            this.state.settings = { ...data.settings };
            this.state.install = data.install;
            if (data.install.running) {
                this.poll();
            }
        } finally {
            this.state.loading = false;
            this.state.checking = false;
        }
    }

    async saveSettings() {
        const data = await this.orm.call("primetech.whatsapp.setup", "save_settings", [this.state.settings]);
        this.state.data = data;
        this.notification.add(_t("Paramètres enregistrés."), { type: "success" });
    }

    async install() {
        this.state.install = await this.orm.call("primetech.whatsapp.setup", "start_install",
            [this.state.settings, this.state.login, this.state.password]);
        // Le mot de passe n'est gardé ni dans la page ni sur le serveur.
        this.state.password = "";
        this.poll();
    }

    poll() {
        clearTimeout(this.pollTimer);
        this.pollTimer = setTimeout(async () => {
            this.state.install = await this.orm.call("primetech.whatsapp.setup", "get_install_status", [], {}, { silent: true });
            if (this.state.install.running) {
                this.poll();
            } else {
                const ok = this.state.install.exit_code === 0;
                this.notification.add(ok ? _t("Connecteur WhatsApp installé.") : _t("L'installation a échoué : voir le journal."),
                    { type: ok ? "success" : "danger" });
                await this.refresh();
            }
        }, POLL_MS);
    }

    copyCommand(command) {
        navigator.clipboard?.writeText(command);
        this.notification.add(_t("Commande copiée."), { type: "info" });
    }

    openAccounts() {
        this.actionService.doAction("primetech_whatsapp_connect.primetech_whatsapp_account_action");
    }
}

registry.category("actions").add("primetech_whatsapp_setup", WhatsAppSetup);
