/** @odoo-module **/

import { Chatter } from "@mail/chatter/web_portal/chatter";
import { patch } from "@web/core/utils/patch";
import { useService } from "@web/core/utils/hooks";

patch(Chatter.prototype, {
    setup() {
        super.setup(...arguments);
        this.whatsappAction = useService("action");
        this.whatsappOrm = useService("orm");
    },
    async onClickWhatsApp() {
        const thread = this.state.thread;
        if (!thread?.id) {
            return;
        }
        // Envoi rapide au partenaire du document (PDF joint et planification possibles).
        await this.whatsappAction.doAction({
            type: "ir.actions.act_window",
            name: "Envoyer un message WhatsApp",
            res_model: "primetech.whatsapp.composer",
            views: [[false, "form"]],
            target: "new",
            context: { default_res_model: thread.model, default_res_id: thread.id },
        });
    },
});
