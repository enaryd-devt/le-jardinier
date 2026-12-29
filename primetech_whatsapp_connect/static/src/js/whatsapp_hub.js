/** @odoo-module **/

import { Component, onWillStart, useState } from "@odoo/owl";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";

class WhatsAppHub extends Component {
    static template = "primetech_whatsapp_connect.WhatsAppHub";

    setup() {
        this.orm = useService("orm");
        this.action = useService("action");
        this.state = useState({ open: false, loading: false, conversations: [] });
        onWillStart(() => this.loadConversations());
    }

    async loadConversations() {
        this.state.loading = true;
        try {
            this.state.conversations = await this.orm.searchRead(
                "primetech.whatsapp.conversation", [],
                ["name", "phone", "last_message_at", "account_id"],
                { order: "last_message_at desc", limit: 12 }
            );
        } finally {
            this.state.loading = false;
        }
    }

    async toggle() {
        this.state.open = !this.state.open;
        if (this.state.open) {
            await this.loadConversations();
        }
    }

    async openConversation(conversation) {
        await this.action.doAction({
            type: "ir.actions.act_window", name: `WhatsApp - ${conversation.name}`,
            res_model: "primetech.whatsapp.conversation", res_id: conversation.id,
            view_mode: "form", views: [[false, "form"]], target: "new",
        });
    }
}

registry.category("main_components").add("primetech_whatsapp_hub", { Component: WhatsAppHub });
