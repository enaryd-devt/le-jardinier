/** @odoo-module **/

import { Component, onMounted, onWillUnmount, useState } from "@odoo/owl";
import { _t } from "@web/core/l10n/translation";
import { registry } from "@web/core/registry";
import { busSubscribe } from "./whatsapp_common";
import { useService } from "@web/core/utils/hooks";
import { standardFieldProps } from "@web/views/fields/standard_field_props";

// Au-delà de ce délai sans QR code, on prévient que le connecteur ne répond pas.
const GENERATION_TIMEOUT_MS = 60000;
// Tant que le QR code n'est pas scanné, l'état est relu directement auprès du connecteur : le QR
// s'affiche même si le connecteur ne parvient pas à rappeler Odoo, et suit ses renouvellements.
const POLL_MS = 3000;

/**
 * Zone de connexion WhatsApp du compte : bouton « Connecter », indicateur de chargement pendant la
 * génération du QR code, QR code à scanner puis confirmation, mis à jour par le bus et par sondage.
 */
export class WhatsAppQrField extends Component {
    static template = "primetech_whatsapp_connect.WhatsAppQrField";
    static props = { ...standardFieldProps };

    setup() {
        this.orm = useService("orm");
        this.notification = useService("notification");
        this.busService = useService("bus_service");
        this.state = useState({ starting: false, slow: false, error: false });
        this.slowTimer = null;
        this.pollTimer = null;
        onMounted(() => {
            this.unsubscribe = busSubscribe(this.busService, "primetech_whatsapp_status", ({ account_id }) => {
                if (account_id === this.props.record.resId) {
                    this.refresh();
                }
            });
            if (this.isGenerating) {
                this.watchSlowness();
            }
            if (this.connectionState === "waiting_qr") {
                this.schedulePoll();
            }
        });
        onWillUnmount(() => {
            this.unsubscribe?.();
            clearTimeout(this.slowTimer);
            clearTimeout(this.pollTimer);
        });
    }

    get data() {
        return this.props.record.data;
    }

    get connectionState() {
        return this.data.web_connection_state;
    }

    get hasQr() {
        return Boolean(this.data[this.props.name]);
    }

    get isGenerating() {
        return this.connectionState !== "connected" && (this.state.starting || (this.connectionState === "waiting_qr" && !this.hasQr));
    }

    get loadingTitle() {
        return this.state.starting ? _t("Génération du QR code…") : _t("Connexion à WhatsApp en cours…");
    }

    get qrUrl() {
        const unique = encodeURIComponent(this.data.write_date || Date.now());
        return `/web/image/${this.props.record.resModel}/${this.props.record.resId}/${this.props.name}?unique=${unique}`;
    }

    watchSlowness() {
        clearTimeout(this.slowTimer);
        this.state.slow = false;
        this.slowTimer = setTimeout(() => {
            if (this.isGenerating) {
                this.state.slow = true;
            }
        }, GENERATION_TIMEOUT_MS);
    }

    schedulePoll() {
        clearTimeout(this.pollTimer);
        this.pollTimer = setTimeout(() => this.poll(), POLL_MS);
    }

    async poll() {
        if (!this.props.record.resId || this.connectionState === "connected") {
            return;
        }
        try {
            await this.orm.call(this.props.record.resModel, "web_poll_status", [[this.props.record.resId]], {}, { silent: true });
            this.state.error = false;
            await this.refresh();
        } catch (error) {
            // Connecteur arrêté ou injoignable : on l'indique au lieu de patienter indéfiniment.
            this.state.error = error.data?.message || error.message || _t("Le connecteur WhatsApp ne répond pas.");
            this.state.starting = false;
            clearTimeout(this.slowTimer);
            return;
        }
        if (this.state.starting || this.connectionState === "waiting_qr") {
            this.schedulePoll();
        }
    }

    async refresh() {
        // Ne pas écraser une saisie en cours dans le formulaire.
        if (!(await this.props.record.isDirty())) {
            await this.props.record.load();
        }
        if (this.hasQr || this.connectionState === "connected") {
            this.state.starting = false;
            this.state.slow = false;
            clearTimeout(this.slowTimer);
        }
        if (this.connectionState === "connected") {
            clearTimeout(this.pollTimer);
        }
    }

    async connect() {
        if (this.state.starting) {
            return;
        }
        this.state.starting = true;
        this.state.error = false;
        this.watchSlowness();
        try {
            if (this.props.record.isNew || (await this.props.record.isDirty())) {
                const saved = await this.props.record.save();
                if (!saved) {
                    this.state.starting = false;
                    return;
                }
            }
            await this.orm.call(this.props.record.resModel, "action_start_web_connection", [[this.props.record.resId]]);
            await this.refresh();
            this.schedulePoll();
        } catch (error) {
            this.state.starting = false;
            clearTimeout(this.slowTimer);
            throw error;
        }
    }

    retry() {
        this.state.starting = false;
        this.connect();
    }
}

registry.category("fields").add("pt_whatsapp_qr", {
    component: WhatsAppQrField,
    displayName: _t("Connexion WhatsApp (QR code)"),
    supportedTypes: ["binary"],
    fieldDependencies: [
        { name: "web_connection_state", type: "selection" },
        { name: "write_date", type: "datetime" },
    ],
});
