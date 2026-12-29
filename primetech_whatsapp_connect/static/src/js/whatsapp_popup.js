/** @odoo-module **/

import { Component, onMounted, onPatched, onWillUnmount, useState, useRef } from "@odoo/owl";
import { _t } from "@web/core/l10n/translation";
import { registry } from "@web/core/registry";
import { user } from "@web/core/user";
import { useService } from "@web/core/utils/hooks";
import { useFileViewer } from "@web/core/file_viewer/file_viewer_hook";
import { playIncomingSound, whatsappDisplayMixin, busSubscribe } from "./whatsapp_common";
import { voiceRecordingMixin } from "./whatsapp_voice";
import { useEmojiPicker } from "@web/core/emoji_picker/emoji_picker";

// Nombre maximal de bulles de contact affichées à droite.
const MAX_BUBBLES = 6;

/**
 * Bulles WhatsApp flottantes : quand un message arrive hors de l'écran « Conversations », un son
 * est joué et la photo du contact apparaît à droite avec un badge. Un clic ouvre une petite fenêtre
 * de discussion à côté de la bulle (le badge disparaît), pour répondre sans quitter son travail.
 */
export class WhatsAppChatPopup extends Component {
    static template = "primetech_whatsapp_connect.WhatsAppChatPopup";

    setup() {
        this.orm = useService("orm");
        this.actionService = useService("action");
        this.notification = useService("notification");
        this.busService = useService("bus_service");
        this.fileViewer = useFileViewer();
        this.threadRef = useRef("thread");
        this.inputRef = useRef("input");
        this.emojiRef = useRef("emoji");
        this.emojiPicker = useEmojiPicker(this.emojiRef, { onSelect: (emoji) => this.insertEmoji(emoji) },
            { position: "top-start" });
        this.scrollPending = false;
        this.state = useState({
            bubbles: [],
            window: null, // { conversation, messages, loading, composer, sending }
            recording: null,
        });
        // Droit WhatsApp vérifié à la réception (abonnement immédiat pour ne manquer aucun message).
        this.enabledPromise = user.hasGroup("primetech_whatsapp_connect.group_primetech_whatsapp_user");
        this.onInboxOpen = () => {
            this.state.bubbles = [];
            this.closeWindow();
        };
        onMounted(() => {
            window.addEventListener("primetech-whatsapp-inbox-open", this.onInboxOpen);
            this.unsubscribeMessage = busSubscribe(this.busService, "primetech_whatsapp_message", (payload) =>
                this.onBusMessage(payload)
            );
            this.unsubscribeReceipt = busSubscribe(this.busService, "primetech_whatsapp_receipt", (payload) =>
                this.onBusReceipt(payload)
            );
            this.unsubscribeRead = busSubscribe(this.busService, "primetech_whatsapp_read", (payload) =>
                this.onBusRead(payload)
            );
            // Rebuild alerts after a browser refresh: bus notifications received
            // before the refresh are transient, WhatsApp unread state is not.
            this.restorePendingNotifications();
        });
        onPatched(() => {
            const thread = this.threadRef.el;
            if (this.scrollPending && thread) {
                this.scrollPending = false;
                thread.scrollTop = thread.scrollHeight;
            }
        });
        onWillUnmount(() => {
            this.stopRecording(false);
            window.removeEventListener("primetech-whatsapp-inbox-open", this.onInboxOpen);
            this.unsubscribeMessage?.();
            this.unsubscribeReceipt?.();
            this.unsubscribeRead?.();
        });
    }

    get inboxIsOpen() {
        return Boolean(document.querySelector(".o_pt_wa_inbox"));
    }

    get openId() {
        return this.state.window?.conversation.id || false;
    }

    bubbleOf(conversationId) {
        return this.state.bubbles.find((b) => b.conversation.id === conversationId);
    }

    async restorePendingNotifications() {
        if (!(await this.enabledPromise) || this.inboxIsOpen) {
            return;
        }
        const conversations = await this.orm.call(
            "primetech.whatsapp.conversation", "wa_pending_notifications", [], { limit: MAX_BUBBLES }
        );
        // Deliberately no sound here: refreshing a page restores the visual
        // alerts, but must not replay every previously received notification.
        this.state.bubbles = conversations.map((conversation) => ({
            conversation,
            unread: Math.max(conversation.unread_count || 0, conversation.marked_unread ? 1 : 0),
        }));
    }

    async onBusMessage({ conversation, message, sound_url, muted }) {
        if (!message || !(await this.enabledPromise)) {
            return;
        }
        const incoming = message.direction === "incoming";
        // Discussion en sourdine : pas de son, comme sur WhatsApp
        if (incoming && !muted) {
            playIncomingSound(this.env.services, sound_url);
        }
        const win = this.state.window;
        if (win && win.conversation.id === conversation.id) {
            win.conversation = conversation;
            if (!win.messages.some((m) => m.id === message.id)) {
                win.messages.push(message);
                this.scrollPending = true;
            }
            if (incoming) {
                this.markRead(win.conversation);
            }
            return;
        }
        if (!incoming || this.inboxIsOpen) {
            return;
        }
        // Bulle du contact en tête de pile, avec le nombre de messages non lus.
        const existing = this.bubbleOf(conversation.id);
        const unread = (existing?.unread || 0) + 1;
        this.state.bubbles = [
            { conversation, unread },
            ...this.state.bubbles.filter((b) => b.conversation.id !== conversation.id),
        ].slice(0, MAX_BUBBLES);
    }

    onBusReceipt({ conversation_id, message_id, state }) {
        const win = this.state.window;
        const message = win && win.conversation.id === conversation_id && win.messages.find((m) => m.id === message_id);
        if (message) {
            message.state = state;
        }
    }

    /** Conversation lue par un autre utilisateur du compte ou sur le téléphone : la bulle disparaît. */
    onBusRead({ conversation_id }) {
        if (this.openId === conversation_id) {
            this.state.window.conversation.unread_count = 0;
            return;
        }
        this.state.bubbles = this.state.bubbles.filter((b) => b.conversation.id !== conversation_id);
    }

    async openBubble(bubble) {
        if (this.openId === bubble.conversation.id) {
            this.closeWindow();
            return;
        }
        bubble.unread = 0;
        this.state.window = { conversation: bubble.conversation, messages: [], loading: true, composer: "", sending: false };
        const win = this.state.window;
        try {
            const result = await this.orm.call("primetech.whatsapp.conversation", "wa_messages", [bubble.conversation.id], { limit: 25 });
            win.messages = result.messages;
            this.loadPendingMedia(() => this.state.window?.messages || []);
            win.conversation = result.conversation;
            bubble.conversation = result.conversation;
            this.scrollPending = true;
        } finally {
            win.loading = false;
        }
        this.markRead(win.conversation);
    }

    closeWindow() {
        const conversationId = this.openId;
        this.stopRecording(false);
        this.state.window = null;
        if (conversationId) {
            this.state.bubbles = this.state.bubbles.filter((bubble) =>
                bubble.conversation.id !== conversationId
            );
        }
    }

    insertEmoji(emoji) {
        const win = this.state.window;
        if (!win) {
            return;
        }
        const input = this.inputRef.el;
        const start = input ? input.selectionStart : win.composer.length;
        const end = input ? input.selectionEnd : win.composer.length;
        win.composer = win.composer.slice(0, start) + emoji + win.composer.slice(end);
        requestAnimationFrame(() => {
            const field = this.inputRef.el;
            if (field) {
                field.focus();
                field.setSelectionRange(start + emoji.length, start + emoji.length);
            }
        });
        return false;
    }

    /** Message vocal enregistré au micro (voir voiceRecordingMixin). */
    async sendVoice(file) {
        const win = this.state.window;
        if (!win) {
            return;
        }
        const result = await this.orm.call("primetech.whatsapp.conversation", "wa_send", [win.conversation.id], {
            body: "", files: [file],
        });
        for (const message of result.messages) {
            if (!win.messages.some((m) => m.id === message.id)) {
                win.messages.push(message);
            }
        }
        this.scrollPending = true;
        const failed = result.messages.find((m) => m.state === "failed");
        if (failed) {
            this.notification.add(failed.error || _t("Le message vocal n'a pas pu être envoyé."), {
                title: _t("Échec de l'envoi WhatsApp"), type: "danger",
            });
        }
    }

    dismissBubble(bubble) {
        if (this.openId === bubble.conversation.id) {
            this.closeWindow();
        }
        this.state.bubbles = this.state.bubbles.filter((b) => b !== bubble);
    }

    async markRead(conversation) {
        if (conversation.unread_count) {
            conversation.unread_count = 0;
            await this.orm.call("primetech.whatsapp.conversation", "wa_mark_read", [conversation.id]);
        }
    }

    openInInbox() {
        const conversation = this.state.window.conversation;
        this.closeWindow();
        this.state.bubbles = this.state.bubbles.filter((b) => b.conversation.id !== conversation.id);
        this.actionService.doAction({
            type: "ir.actions.client",
            tag: "primetech_whatsapp_inbox",
            name: _t("Conversations WhatsApp"),
            params: { conversation_id: conversation.id, account_id: conversation.account_id },
        });
    }

    onComposerKeydown(ev) {
        if (ev.key === "Enter" && !ev.shiftKey && !ev.isComposing) {
            ev.preventDefault();
            this.send();
        }
    }

    async send() {
        const win = this.state.window;
        const body = win?.composer.trim();
        if (!body || win.sending) {
            return;
        }
        win.sending = true;
        try {
            const result = await this.orm.call("primetech.whatsapp.conversation", "wa_send", [win.conversation.id], { body });
            win.composer = "";
            for (const message of result.messages) {
                if (!win.messages.some((m) => m.id === message.id)) {
                    win.messages.push(message);
                }
            }
            this.scrollPending = true;
            const failed = result.messages.find((m) => m.state === "failed");
            if (failed) {
                this.notification.add(failed.error || _t("Le message n'a pas pu être envoyé."), {
                    title: _t("Échec de l'envoi WhatsApp"),
                    type: "danger",
                });
            }
        } finally {
            win.sending = false;
        }
    }

    messagesForViewer() {
        return this.state.window?.messages || [];
    }
}

Object.assign(WhatsAppChatPopup.prototype, whatsappDisplayMixin, voiceRecordingMixin);

registry.category("main_components").add("primetech_whatsapp_chat_popup", { Component: WhatsAppChatPopup });
