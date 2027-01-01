/** @odoo-module **/

import { registry } from "@web/core/registry";
import { user } from "@web/core/user";
import { busSubscribe } from "./whatsapp_common";

const APP_XMLID = "primetech_whatsapp_connect.primetech_whatsapp_menu_root";
// Événements après lesquels le nombre de discussions non lues peut avoir changé.
const EVENTS = [
    "primetech_whatsapp_message", "primetech_whatsapp_read",
    "primetech_whatsapp_refresh", "primetech_whatsapp_conversation",
];

/**
 * Pastille de l'application WhatsApp dans le menu des applications (barre latérale, menu d'accueil,
 * menu standard) : nombre de discussions non lues, retirée dès que tout est lu (dans Odoo ou sur le
 * téléphone). Accrochée par data-menu-xmlid, commun à tous ces menus : aucune dépendance au thème.
 */
export const whatsappAppBadgeService = {
    dependencies: ["orm", "bus_service"],

    async start(env, { orm, bus_service }) {
        if (!(await user.hasGroup("primetech_whatsapp_connect.group_primetech_whatsapp_user"))) {
            return;
        }
        let count = 0;
        let refreshTimer = null;
        let paintFrame = null;

        // Ne modifie le DOM que si nécessaire : l'observateur ci-dessous ne boucle pas sur ses propres changements.
        const paint = () => {
            paintFrame = null;
            const text = count > 99 ? "99+" : String(count);
            for (const item of document.querySelectorAll(`[data-menu-xmlid="${APP_XMLID}"]`)) {
                let badge = item.querySelector(":scope > .o_pt_wa_app_badge");
                if (!count) {
                    badge?.remove();
                    continue;
                }
                if (!badge) {
                    badge = document.createElement("span");
                    badge.className = "o_pt_wa_app_badge";
                    item.appendChild(badge);
                }
                if (badge.textContent !== text) {
                    badge.textContent = text;
                    badge.title = `${count} discussion(s) non lue(s)`;
                }
            }
        };
        const schedulePaint = () => {
            paintFrame ??= requestAnimationFrame(paint);
        };
        const refresh = async () => {
            try {
                count = await orm.silent.call("primetech.whatsapp.conversation", "wa_unread_total", []);
            } catch {
                return; // hors ligne ou session expirée : nouvel essai au prochain événement
            }
            schedulePaint();
        };
        const scheduleRefresh = () => {
            clearTimeout(refreshTimer);
            refreshTimer = setTimeout(refresh, 400);
        };

        for (const event of EVENTS) {
            busSubscribe(bus_service, event, scheduleRefresh);
        }
        // Les menus sont redessinés (ouverture du menu d'accueil, changement d'application) : on repeint.
        new MutationObserver(schedulePaint).observe(document.body, { childList: true, subtree: true });
        document.addEventListener("visibilitychange", () => !document.hidden && refresh());
        setInterval(refresh, 60000);
        refresh();
    },
};

registry.category("services").add("primetech_whatsapp_app_badge", whatsappAppBadgeService);
