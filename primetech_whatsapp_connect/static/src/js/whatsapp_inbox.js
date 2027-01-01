/** @odoo-module **/

import { Component, onMounted, onPatched, onWillStart, onWillUnmount, useState, useRef } from "@odoo/owl";
import { _t } from "@web/core/l10n/translation";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";
import { standardActionServiceProps } from "@web/webclient/actions/action_service";
import { useFileViewer } from "@web/core/file_viewer/file_viewer_hook";
import { parseUtc, whatsappDisplayMixin, busSubscribe } from "./whatsapp_common";
import { voiceRecordingMixin, blobToBase64 } from "./whatsapp_voice";
import { useEmojiPicker } from "@web/core/emoji_picker/emoji_picker";
import { ConfirmationDialog } from "@web/core/confirmation_dialog/confirmation_dialog";

// Taille maximale d'un fichier joint depuis l'interface (WhatsApp accepte jusqu'à 100 Mo,
// mais le connecteur transmet les fichiers en une seule requête).
const MAX_FILE_SIZE = 25 * 1024 * 1024;
// Délai au-delà duquel les discussions sont resynchronisées à l'ouverture.
const SYNC_DELAY_MS = 5 * 60 * 1000;
// Réactions rapides, comme dans WhatsApp Web.
const QUICK_REACTIONS = ["👍", "❤️", "😂", "😮", "😢", "🙏"];
// « en train d'écrire » : renvoyé toutes les 4 s pendant la saisie, effacé après 6 s sans nouvelle.
const TYPING_RESEND_MS = 4000;
const TYPING_EXPIRE_MS = 6000;
// Messages éphémères proposés par WhatsApp.
const EPHEMERAL_CHOICES = [
    { seconds: 0, label: _t("Désactivés") },
    { seconds: 86400, label: _t("24 heures") },
    { seconds: 7 * 86400, label: _t("7 jours") },
    { seconds: 90 * 86400, label: _t("90 jours") },
];
// Couleurs des étiquettes WhatsApp Business (même ordre que l'application).
const LABEL_COLORS = [
    "#ff9485", "#64c4ff", "#ffd429", "#dfaef0", "#99b6c1", "#55ccb3", "#ff9dff", "#d3a91d", "#6d7cce", "#d7e752",
    "#00d0e2", "#ffc5c7", "#93ceac", "#f74848", "#00a0f2", "#83e422", "#ffaf04", "#b5ebff", "#9ba6ff", "#9368cf",
];
// Fonds des statuts texte.
const STATUS_COLORS = ["#128C7E", "#54656F", "#7E90A3", "#C1A03F", "#8294CA", "#A62C71", "#E26B50", "#243640"];
// Durée d'affichage d'une photo ou d'un texte de statut.
const STATUS_DURATION_MS = 6000;
// Taille maximale d'un statut photo/vidéo envoyé depuis Odoo.
const MAX_STATUS_SIZE = 16 * 1024 * 1024;

/**
 * Interface de discussion WhatsApp (menu WhatsApp > Conversations), sur le modèle de Discuss :
 * liste des conversations du compte connecté à gauche, fil de messages et saisie à droite.
 */
export class WhatsAppInbox extends Component {
    static template = "primetech_whatsapp_connect.WhatsAppInbox";
    static props = { ...standardActionServiceProps };

    setup() {
        this.orm = useService("orm");
        this.actionService = useService("action");
        this.notification = useService("notification");
        this.dialog = useService("dialog");
        this.quickReactions = QUICK_REACTIONS;
        this.ephemeralChoices = EPHEMERAL_CHOICES;
        this.labelColors = LABEL_COLORS;
        this.statusColors = STATUS_COLORS;
        this.groupMembers = {};
        // Chargements de liste : seule la dernière réponse s'applique (changement de compte, recherche…).
        this.inboxToken = 0;
        this.syncingAccounts = new Set();
        this.mentionPicks = {};
        this.statusTimer = null;
        this.lastTypingSent = 0;
        this.typingTimer = null;
        this.busService = useService("bus_service");
        this.fileViewer = useFileViewer();
        this.threadRef = useRef("thread");
        this.sidebarRef = useRef("sidebar");
        this.composerRef = useRef("composer");
        this.fileRef = useRef("file");
        this.emojiRef = useRef("emoji");
        this.stickerFileRef = useRef("stickerFile");
        this.chatSearchRef = useRef("chatSearch");
        this.mediaRef = useRef("media");
        this.statusFileRef = useRef("statusFile");
        // Sélecteur d'emoji d'Odoo : reste ouvert pour en insérer plusieurs (comme WhatsApp).
        this.emojiPicker = useEmojiPicker(this.emojiRef, { onSelect: (emoji) => this.insertEmoji(emoji) },
            { position: "top-start" });
        this.searchTimer = null;
        this.scrollToBottom = false;
        this.state = useState({
            accounts: [],
            accountId: false,
            conversations: [],
            conversationsHasMore: false,
            loadingOlderConversations: false,
            activeId: false,
            messages: [],
            hasMore: false,
            historyPending: false,
            loadingMessages: false,
            loadingOlder: false,
            search: "",
            composer: "",
            files: [],
            sending: false,
            recording: null,
            stickers: { open: false, loading: false, list: [], sending: false },
            showSchedule: false,
            menuOpen: false,
            theme: this.loadTheme(),
            scheduleAt: "",
            syncing: false,
            showNew: false,
            showArchived: false,
            archivedCount: 0,
            newPhone: "",
            // Gestes de WhatsApp Web
            filter: "all",
            replyTo: false,
            editing: false,
            menuFor: false,
            reactionFor: false,
            highlightId: false,
            presence: {},
            chatSearch: { open: false, query: "", results: [], loading: false },
            forward: { open: false, messageIds: [], query: "", selected: [], sending: false },
            info: false,
            starred: { open: false, loading: false, list: [] },
            now: Date.now(),
            // Lots 2 et 3 : contenu partagé, infos, groupes, statuts, étiquettes
            sideMenu: false,
            // Sélection de discussions (marquer comme lu en une fois).
            selectMode: false,
            selectedIds: [],
            markingRead: false,
            menuSection: false,
            attachMenu: false,
            labels: [],
            mention: { open: false, query: "", start: 0, index: 0 },
            poll: { open: false, name: "", options: ["", ""], multiple: false, sending: false },
            pollVotes: false,
            contactPick: { open: false, query: "", results: [], selected: [], sending: false },
            location: { open: false, lat: "", lng: "", name: "", address: "", locating: false, sending: false },
            profile: {
                open: false, loading: false, data: false, tab: false, media: [], memberMenu: false, newMember: "", presenceInfo: false,
                editSubject: false, subject: "", editDescription: false, description: "",
            },
            newGroup: { open: false, subject: "", query: "", selected: [], sending: false },
            labelManager: { open: false, id: false, name: "", color: 0 },
            statuses: {
                open: false, loading: false, data: { mine: [], contacts: [] }, viewer: false, reply: "", paused: false,
                compose: { open: false, text: "", background: STATUS_COLORS[0], file: false, preview: "", sending: false },
            },
            statusUnseen: false,
        });
        const params = this.props.action.params || {};
        const context = this.props.action.context || {};
        this.initialConversationId = params.conversation_id || context.active_id || false;
        this.initialAccountId = params.account_id || false;

        onWillStart(async () => {
            await this.loadInbox(this.initialAccountId);
            this.loadLabels();
            if (this.initialConversationId) {
                await this.openConversation(this.initialConversationId);
            }
        });
        onMounted(() => {
            this.unsubscribeMessage = busSubscribe(this.busService, "primetech_whatsapp_message", (payload) =>
                this.onBusMessage(payload)
            );
            this.unsubscribeRefresh = busSubscribe(this.busService, "primetech_whatsapp_refresh", (payload) =>
                this.onBusRefresh(payload)
            );
            this.unsubscribeStatus = busSubscribe(this.busService, "primetech_whatsapp_status", () => this.loadInbox());
            this.unsubscribeRead = busSubscribe(this.busService, "primetech_whatsapp_read", ({ conversation_id }) => {
                const conversation = this.state.conversations.find((c) => c.id === conversation_id);
                if (conversation) {
                    conversation.unread_count = 0;
                    conversation.marked_unread = false;
                }
            });
            this.unsubscribeReceipt = busSubscribe(this.busService, "primetech_whatsapp_receipt", (payload) =>
                this.onBusReceipt(payload)
            );
            this.unsubscribeUpdate = busSubscribe(this.busService, "primetech_whatsapp_update", (payload) =>
                this.onBusUpdate(payload)
            );
            this.unsubscribePresence = busSubscribe(this.busService, "primetech_whatsapp_presence", (payload) =>
                this.onBusPresence(payload)
            );
            this.unsubscribeConversation = busSubscribe(this.busService, "primetech_whatsapp_conversation", ({ account_id, conversation }) => {
                if (account_id === this.state.accountId) {
                    this.replaceConversation(conversation);
                }
            });
            this.unsubscribeLabels = busSubscribe(this.busService, "primetech_whatsapp_labels", ({ account_id }) => {
                if (account_id === this.state.accountId) {
                    this.loadLabels();
                }
            });
            this.unsubscribeStatuses = busSubscribe(this.busService, "primetech_whatsapp_status_update", ({ account_id }) => {
                if (account_id !== this.state.accountId) {
                    return;
                }
                if (this.state.statuses.open && !this.state.statuses.viewer) {
                    this.loadStatuses();
                } else {
                    this.state.statusUnseen = true;
                }
            });
            // Ferme les menus d'un message au clic ailleurs ; horloge pour « écrit… » qui expire.
            this.closeMenus = () => {
                this.state.menuFor = false;
                this.state.reactionFor = false;
                this.state.attachMenu = false;
                this.state.sideMenu = false;
                this.state.profile.memberMenu = false;
            };
            document.addEventListener("click", this.closeMenus);
            this.clock = setInterval(() => (this.state.now = Date.now()), 3000);
            // Après une période d'inactivité (onglet en arrière-plan, mise en veille, connexion temps réel
            // coupée), la liste et la discussion ouverte sont rechargées au retour et chaque minute.
            this.onVisibility = () => {
                if (document.visibilityState === "visible") {
                    this.refreshVisible();
                }
            };
            document.addEventListener("visibilitychange", this.onVisibility);
            window.addEventListener("focus", this.onVisibility);
            this.refreshTimer = setInterval(() => {
                if (document.visibilityState === "visible") {
                    this.refreshVisible();
                }
            }, 60 * 1000);
            // Les bulles flottantes et la petite fenêtre disparaissent à l'ouverture de l'écran.
            window.dispatchEvent(new CustomEvent("primetech-whatsapp-inbox-open"));
            this.syncIfStale();
            this.applyScroll();
        });
        onPatched(() => this.applyScroll());
        onWillUnmount(() => {
            this.stopRecording(false);
            this.unsubscribeMessage?.();
            this.unsubscribeRefresh?.();
            this.unsubscribeStatus?.();
            this.unsubscribeRead?.();
            this.unsubscribeReceipt?.();
            this.unsubscribeUpdate?.();
            this.unsubscribePresence?.();
            this.unsubscribeConversation?.();
            this.unsubscribeLabels?.();
            this.unsubscribeStatuses?.();
            clearTimeout(this.statusTimer);
            document.removeEventListener("click", this.closeMenus);
            clearInterval(this.clock);
            clearInterval(this.refreshTimer);
            document.removeEventListener("visibilitychange", this.onVisibility);
            window.removeEventListener("focus", this.onVisibility);
            clearTimeout(this.typingTimer);
            clearTimeout(this.chatSearchTimer);
            clearTimeout(this.searchTimer);
        });
    }

    // ------------------------------------------------------------------
    // Données
    // ------------------------------------------------------------------

    get account() {
        return this.state.accounts.find((account) => account.id === this.state.accountId);
    }

    get isConnected() {
        return this.account?.state === "connected";
    }

    get activeConversation() {
        return this.state.conversations.find((conversation) => conversation.id === this.state.activeId);
    }

    applyInbox(result) {
        this.state.accounts = result.accounts;
        this.state.accountId = result.account_id;
        this.state.conversations = result.conversations;
        this.state.conversationsHasMore = Boolean(result.has_more);
        this.state.loadingOlderConversations = false;
        this.state.archivedCount = result.archived_count || 0;
    }

    async loadInbox(accountId = this.state.accountId) {
        const token = ++this.inboxToken;
        const result = await this.orm.call("primetech.whatsapp.conversation", "wa_inbox", [], {
            account_id: accountId || false,
            search: this.state.search,
            archived: this.state.showArchived,
            filter_by: this.state.filter,
        });
        // Une demande plus récente (autre compte, autre filtre) a été faite entre-temps : on l'ignore.
        if (token !== this.inboxToken) {
            return;
        }
        this.applyInbox(result);
    }

    async loadOlderConversations() {
        if (!this.state.conversationsHasMore || this.state.loadingOlderConversations) {
            return;
        }
        this.state.loadingOlderConversations = true;
        const token = this.inboxToken;
        try {
            const result = await this.orm.call("primetech.whatsapp.conversation", "wa_inbox", [], {
                account_id: this.state.accountId || false,
                search: this.state.search,
                archived: this.state.showArchived,
                filter_by: this.state.filter,
                offset: this.state.conversations.length,
            });
            if (token !== this.inboxToken) {
                return;
            }
            const known = new Set(this.state.conversations.map((conversation) => conversation.id));
            this.state.conversations = [...this.state.conversations,
                ...result.conversations.filter((conversation) => !known.has(conversation.id))];
            this.state.conversationsHasMore = Boolean(result.has_more);
        } finally {
            this.state.loadingOlderConversations = false;
        }
    }

    onSidebarScroll(ev) {
        const { scrollTop, clientHeight, scrollHeight } = ev.target;
        if (scrollHeight - scrollTop - clientHeight < 120) {
            this.loadOlderConversations();
        }
    }

    async syncIfStale() {
        const account = this.account;
        if (!account || account.state !== "connected") {
            return;
        }
        const lastSync = parseUtc(account.last_sync_at);
        if (!lastSync || Date.now() - lastSync.toMillis() > SYNC_DELAY_MS || !this.state.conversations.length) {
            await this.sync(false);
        }
    }

    async sync(notify = true) {
        const accountId = this.state.accountId;
        if (!accountId || this.syncingAccounts.has(accountId)) {
            return;
        }
        this.syncingAccounts.add(accountId);
        this.state.syncing = true;
        try {
            const result = await this.orm.call("primetech.whatsapp.conversation", "wa_sync", [accountId]);
            // Compte changé pendant la synchronisation : ne pas réafficher la liste de l'ancien compte.
            if (this.state.accountId !== accountId) {
                return;
            }
            if (this.state.search || this.state.showArchived || this.state.filter !== "all") {
                await this.loadInbox();
            } else {
                ++this.inboxToken;
                this.applyInbox(result);
            }
            if (notify) {
                this.notification.add(_t("Conversations WhatsApp synchronisées."), { type: "success" });
            }
        } catch (error) {
            if (notify) {
                throw error;
            }
        } finally {
            this.syncingAccounts.delete(accountId);
            this.state.syncing = this.syncingAccounts.has(this.state.accountId);
        }
    }

    // ------------------------------------------------------------------
    // Marquer plusieurs discussions comme lues
    // ------------------------------------------------------------------

    get unreadConversationCount() {
        return this.state.conversations.filter((c) => c.unread_count || c.marked_unread).length;
    }

    toggleSelectMode() {
        this.state.sideMenu = false;
        this.state.selectMode = !this.state.selectMode;
        this.state.selectedIds = [];
    }

    toggleSelected(conversationId) {
        const ids = this.state.selectedIds;
        const index = ids.indexOf(conversationId);
        if (index === -1) {
            ids.push(conversationId);
        } else {
            ids.splice(index, 1);
        }
    }

    selectAll() {
        const ids = this.state.conversations.map((c) => c.id);
        this.state.selectedIds = this.state.selectedIds.length === ids.length ? [] : ids;
    }

    onConversationClick(conversation) {
        if (this.state.selectMode) {
            this.toggleSelected(conversation.id);
        } else {
            this.openConversation(conversation.id);
        }
    }

    /** Sans liste : toutes les discussions non lues du compte, y compris celles pas encore chargées. */
    async markConversationsRead(conversationIds = false) {
        if (this.state.markingRead || !this.state.accountId) {
            return;
        }
        this.state.sideMenu = false;
        this.state.markingRead = true;
        try {
            const count = await this.orm.call("primetech.whatsapp.conversation", "wa_mark_all_read",
                [this.state.accountId], { conversation_ids: conversationIds });
            const ids = conversationIds && new Set(conversationIds);
            for (const conversation of this.state.conversations) {
                if (!ids || ids.has(conversation.id)) {
                    conversation.unread_count = 0;
                    conversation.marked_unread = false;
                }
            }
            this.state.selectMode = false;
            this.state.selectedIds = [];
            this.notification.add(count ? `${count} discussion(s) marquée(s) comme lue(s).` : "Aucune discussion non lue.",
                { type: count ? "success" : "info" });
        } finally {
            this.state.markingRead = false;
        }
    }

    async changeAccount(ev) {
        this.state.selectMode = false;
        this.state.selectedIds = [];
        const accountId = parseInt(ev.target.value);
        // Le compte choisi devient actif tout de suite : les nouveaux messages et les réponses
        // en cours de l'ancien compte ne remplacent plus la liste affichée.
        this.state.accountId = accountId;
        this.state.activeId = false;
        this.state.messages = [];
        this.state.historyPending = false;
        this.state.profile.open = false;
        this.state.conversations = [];
        this.state.syncing = this.syncingAccounts.has(accountId);
        if (this.state.filter.startsWith("label:")) {
            this.state.filter = "all";
        }
        await this.loadInbox(accountId);
        this.loadLabels();
        this.syncIfStale();
    }

    onSearchInput(ev) {
        this.state.search = ev.target.value;
        clearTimeout(this.searchTimer);
        this.searchTimer = setTimeout(() => this.loadInbox(), 250);
    }

    async openConversation(conversationId) {
        if (this.state.activeId && this.state.activeId !== conversationId) {
            this.sendTyping("paused");
        }
        this.state.activeId = conversationId;
        this.state.stickers.open = false;
        this.state.replyTo = false;
        this.state.editing = false;
        this.state.highlightId = false;
        this.state.chatSearch = { open: false, query: "", results: [], loading: false };
        this.state.mention.open = false;
        this.state.attachMenu = false;
        this.mentionPicks = {};
        if (this.state.profile.open) {
            this.state.profile.tab = false;
            this.loadProfile(conversationId);
        }
        this.state.loadingMessages = true;
        this.state.messages = [];
        this.state.files = [];
        try {
            const result = await this.orm.call("primetech.whatsapp.conversation", "wa_messages", [conversationId]);
            if (this.state.activeId !== conversationId) {
                return;
            }
            this.state.messages = result.messages;
            this.state.hasMore = result.has_more;
            this.state.historyPending = Boolean(result.history_pending);
            // Mise à jour sur place : seule l'arrivée ou l'envoi d'un message réordonne la liste.
            this.replaceConversation(result.conversation);
            this.scrollToBottom = true;
        } finally {
            this.state.loadingMessages = false;
        }
        this.loadPendingMedia(() => this.state.messages);
        this.markRead(conversationId);
        // Présence du contact (en ligne, écrit…) : WhatsApp ne l'envoie qu'après abonnement.
        this.orm.call("primetech.whatsapp.conversation", "wa_presence", [conversationId], { subscribe: true }, { silent: true }).catch(() => {});
        setTimeout(() => this.composerRef.el?.focus(), 50);
    }

    async loadOlder() {
        if (this.state.loadingOlder || this.state.historyPending || !this.state.messages.length) {
            return;
        }
        this.state.loadingOlder = true;
        const thread = this.threadRef.el;
        const previousHeight = thread?.scrollHeight || 0;
        try {
            const result = await this.orm.call("primetech.whatsapp.conversation", "wa_messages", [this.state.activeId], {
                before_id: this.state.messages[0].id,
            });
            const known = new Set(this.state.messages.map((message) => message.id));
            const older = result.messages.filter((message) => !known.has(message.id));
            this.state.messages = [...older, ...this.state.messages];
            this.state.hasMore = result.has_more;
            this.state.historyPending = Boolean(result.history_pending);
            this.loadPendingMedia(() => this.state.messages);
            requestAnimationFrame(() => {
                if (thread && older.length) {
                    thread.scrollTop = thread.scrollHeight - previousHeight;
                }
            });
        } finally {
            this.state.loadingOlder = false;
        }
    }

    onThreadScroll(ev) {
        if (ev.target.scrollTop < 60) {
            this.loadOlder();
        }
    }

    async markRead(conversationId) {
        const conversation = this.state.conversations.find((c) => c.id === conversationId);
        if (conversation?.unread_count || conversation?.marked_unread) {
            conversation.unread_count = 0;
            conversation.marked_unread = false;
            await this.orm.call("primetech.whatsapp.conversation", "wa_mark_read", [conversationId]);
        }
    }

    replaceConversation(conversation) {
        const index = this.state.conversations.findIndex((c) => c.id === conversation.id);
        if (index === -1) {
            this.upsertConversation(conversation);
        } else {
            this.state.conversations.splice(index, 1, conversation);
        }
    }

    upsertConversation(conversation) {
        if (Boolean(conversation.archived) !== this.state.showArchived && !this.state.search) {
            // Discussion d'une autre liste (archivées / principales) : on retire seulement l'ancienne ligne.
            this.state.conversations = this.state.conversations.filter((c) => c.id !== conversation.id);
            return;
        }
        const list = this.state.conversations.filter((c) => c.id !== conversation.id);
        list.push(conversation);
        // Même ordre que WhatsApp : épinglées d'abord, puis la plus récente activité.
        list.sort((a, b) =>
            (b.pin_order || 0) - (a.pin_order || 0) ||
            (b.last_message_at || "").localeCompare(a.last_message_at || "") ||
            b.id - a.id
        );
        this.state.conversations = list;
    }

    async toggleArchived() {
        this.state.showArchived = !this.state.showArchived;
        await this.loadInbox();
    }

    // ------------------------------------------------------------------
    // Envoi
    // ------------------------------------------------------------------

    onComposerKeydown(ev) {
        const mention = this.state.mention;
        if (mention.open && this.mentionResults.length) {
            if (ev.key === "ArrowDown" || ev.key === "ArrowUp") {
                ev.preventDefault();
                const count = this.mentionResults.length;
                mention.index = (mention.index + (ev.key === "ArrowDown" ? 1 : count - 1)) % count;
                return;
            }
            if (ev.key === "Enter" || ev.key === "Tab") {
                ev.preventDefault();
                this.pickMention(this.mentionResults[mention.index] || this.mentionResults[0]);
                return;
            }
            if (ev.key === "Escape") {
                ev.preventDefault();
                mention.open = false;
                return;
            }
        }
        if (ev.key === "Escape" && (this.state.replyTo || this.state.editing)) {
            ev.preventDefault();
            this.cancelReply();
            this.cancelEdit();
            return;
        }
        if (ev.key === "Enter" && !ev.shiftKey && !ev.isComposing) {
            ev.preventDefault();
            this.send();
        }
    }

    onComposerInput(ev) {
        this.state.composer = ev.target.value;
        this.onTyping();
        this.detectMention(ev.target);
        ev.target.style.height = "auto";
        ev.target.style.height = Math.min(ev.target.scrollHeight, 160) + "px";
    }

    openFilePicker() {
        this.fileRef.el?.click();
    }

    async onFilesSelected(ev) {
        for (const file of ev.target.files) {
            if (file.size > MAX_FILE_SIZE) {
                this.notification.add(_t("%s dépasse la taille maximale de 25 Mo.", file.name), { type: "warning" });
                continue;
            }
            const data = await new Promise((resolve, reject) => {
                const reader = new FileReader();
                reader.onload = () => resolve(String(reader.result).split(",")[1] || "");
                reader.onerror = reject;
                reader.readAsDataURL(file);
            });
            this.state.files.push({ name: file.name, mimetype: file.type || "application/octet-stream", data, size: file.size });
        }
        ev.target.value = "";
        this.composerRef.el?.focus();
    }

    removeFile(index) {
        this.state.files.splice(index, 1);
    }

    async send() {
        if (this.state.editing) {
            return this.saveEdit();
        }
        const body = this.state.composer.trim();
        const conversationId = this.state.activeId;
        const scheduledAt = this.scheduledAtUtc();
        if (this.state.showSchedule && !scheduledAt) {
            this.notification.add(_t("Choisissez une date d'envoi dans le futur."), { type: "warning" });
            return;
        }
        if ((!body && !this.state.files.length) || this.state.sending || !conversationId) {
            return;
        }
        this.state.sending = true;
        const files = this.state.files.map(({ name, mimetype, data }) => ({ name, mimetype, data }));
        try {
            const { text, mentions } = this.applyMentions(body);
            const result = await this.orm.call("primetech.whatsapp.conversation", "wa_send", [conversationId], {
                body: text,
                files,
                scheduled_at: scheduledAt,
                reply_to_id: this.state.replyTo?.id || false,
                mentions,
            });
            this.mentionPicks = {};
            this.state.replyTo = false;
            this.sendTyping("paused");
            this.state.showSchedule = false;
            this.state.scheduleAt = "";
            if (scheduledAt) {
                this.notification.add(_t("Message planifié."), { type: "success" });
            }
            this.state.composer = "";
            this.state.files = [];
            const textarea = this.composerRef.el;
            if (textarea) {
                textarea.value = "";
                textarea.style.height = "auto";
            }
            if (this.state.activeId === conversationId) {
                this.appendMessages(result.messages);
            }
            if (scheduledAt) {
                this.replaceConversation(result.conversation);
            } else {
                this.upsertConversation(result.conversation);
            }
            const failed = result.messages.find((message) => message.state === "failed");
            if (failed) {
                this.notification.add(failed.error || _t("Le message n'a pas pu être envoyé."), {
                    title: _t("Échec de l'envoi WhatsApp"),
                    type: "danger",
                });
            }
        } finally {
            this.state.sending = false;
            this.composerRef.el?.focus();
        }
    }

    /** Affiche le résultat d'un envoi (vocal, autocollant) dans le fil de la conversation. */
    handleSendResult(result, conversationId, fallbackError) {
        if (this.state.activeId === conversationId) {
            this.appendMessages(result.messages);
        }
        this.upsertConversation(result.conversation);
        const failed = result.messages.find((message) => message.state === "failed");
        if (failed) {
            this.notification.add(failed.error || fallbackError, { title: _t("Échec de l'envoi WhatsApp"), type: "danger" });
        }
    }

    /** Message vocal enregistré au micro (voir voiceRecordingMixin). */
    async sendVoice(file) {
        const conversationId = this.state.activeId;
        if (!conversationId) {
            return;
        }
        const result = await this.orm.call("primetech.whatsapp.conversation", "wa_send", [conversationId], {
            body: "", files: [file],
        });
        this.handleSendResult(result, conversationId, _t("Le message vocal n'a pas pu être envoyé."));
    }

    // ------------------------------------------------------------------ emoji et autocollants

    insertEmoji(emoji) {
        const textarea = this.composerRef.el;
        const value = this.state.composer;
        const start = textarea ? textarea.selectionStart : value.length;
        const end = textarea ? textarea.selectionEnd : value.length;
        this.state.composer = value.slice(0, start) + emoji + value.slice(end);
        requestAnimationFrame(() => {
            const input = this.composerRef.el;
            if (input) {
                input.focus();
                input.setSelectionRange(start + emoji.length, start + emoji.length);
            }
        });
        return false;
    }

    async toggleStickers() {
        const stickers = this.state.stickers;
        stickers.open = !stickers.open;
        if (stickers.open && this.state.activeId) {
            stickers.loading = true;
            try {
                stickers.list = await this.orm.call("primetech.whatsapp.conversation", "wa_stickers", [this.state.activeId]);
            } finally {
                stickers.loading = false;
            }
        }
    }

    async sendSticker(sticker) {
        const conversationId = this.state.activeId;
        if (!conversationId || this.state.stickers.sending) {
            return;
        }
        this.state.stickers.sending = true;
        try {
            const result = await this.orm.call("primetech.whatsapp.conversation", "wa_send_sticker", [conversationId, sticker.id]);
            this.state.stickers.open = false;
            this.handleSendResult(result, conversationId, _t("L'autocollant n'a pas pu être envoyé."));
        } finally {
            this.state.stickers.sending = false;
        }
    }

    pickStickerImage() {
        this.stickerFileRef.el?.click();
    }

    /** Image choisie sur l'ordinateur, envoyée comme autocollant (le connecteur la convertit). */
    async onStickerImage(ev) {
        const file = ev.target.files?.[0];
        ev.target.value = "";
        const conversationId = this.state.activeId;
        if (!file || !conversationId) {
            return;
        }
        if (!file.type.startsWith("image/") || file.size > MAX_FILE_SIZE) {
            this.notification.add(_t("Choisissez une image de moins de 25 Mo."), { type: "warning" });
            return;
        }
        this.state.stickers.sending = true;
        try {
            const result = await this.orm.call("primetech.whatsapp.conversation", "wa_send", [conversationId], {
                body: "", files: [{ name: file.name, mimetype: file.type, data: await blobToBase64(file), sticker: true }],
            });
            this.state.stickers.open = false;
            this.handleSendResult(result, conversationId, _t("L'autocollant n'a pas pu être envoyé."));
        } finally {
            this.state.stickers.sending = false;
        }
    }

    loadTheme() {
        try {
            return window.localStorage.getItem("primetech_whatsapp_theme") || "classic";
        } catch {
            return "classic";
        }
    }

    /** Sous-menu déroulant du menu de la discussion (un seul ouvert à la fois). */
    toggleMenuSection(section) {
        this.state.menuSection = this.state.menuSection === section ? false : section;
    }

    ephemeralLabel(conversation) {
        const choice = EPHEMERAL_CHOICES.find((item) => item.seconds === (conversation.ephemeral || 0));
        return choice ? choice.label : "";
    }

    toggleMenu(ev) {
        ev?.stopPropagation();
        this.state.menuSection = false;
        this.state.menuOpen = !this.state.menuOpen;
        if (this.state.menuOpen) {
            const close = () => {
                this.state.menuOpen = false;
                document.removeEventListener("click", close);
            };
            setTimeout(() => document.addEventListener("click", close), 0);
        }
    }

    setTheme(theme) {
        this.state.theme = theme;
        try {
            window.localStorage.setItem("primetech_whatsapp_theme", theme);
        } catch {
            // préférence non mémorisée (navigation privée)
        }
    }

    /** Télécharge la discussion au format texte de WhatsApp. */
    async exportConversation() {
        const result = await this.orm.call("primetech.whatsapp.conversation", "wa_export", [this.state.activeId]);
        const blob = new Blob([result.content], { type: "text/plain;charset=utf-8" });
        const link = document.createElement("a");
        link.href = URL.createObjectURL(blob);
        link.download = result.filename;
        document.body.appendChild(link);
        link.click();
        link.remove();
        setTimeout(() => URL.revokeObjectURL(link.href), 1000);
    }

    toggleSchedule() {
        this.state.showSchedule = !this.state.showSchedule;
        if (this.state.showSchedule && !this.state.scheduleAt) {
            this.state.scheduleAt = luxon.DateTime.local().plus({ hours: 1 }).startOf("hour").toFormat("yyyy-MM-dd'T'HH:mm");
        }
    }

    get minScheduleAt() {
        return luxon.DateTime.local().plus({ minutes: 1 }).toFormat("yyyy-MM-dd'T'HH:mm");
    }

    /** Date choisie convertie en UTC pour le serveur, ou false si absente / passée. */
    scheduledAtUtc() {
        if (!this.state.showSchedule || !this.state.scheduleAt) {
            return false;
        }
        const local = luxon.DateTime.fromISO(this.state.scheduleAt);
        if (!local.isValid || local <= luxon.DateTime.local()) {
            return false;
        }
        return local.toUTC().toFormat("yyyy-MM-dd HH:mm:ss");
    }

    appendMessages(messages) {
        const known = new Set(this.state.messages.map((message) => message.id));
        const fresh = messages.filter((message) => !known.has(message.id));
        if (fresh.length) {
            this.state.messages = [...this.state.messages, ...fresh];
            this.scrollToBottom = true;
        }
    }

    // ------------------------------------------------------------------
    // Nouvelle discussion
    // ------------------------------------------------------------------

    toggleNew() {
        this.state.showNew = !this.state.showNew;
        this.state.newPhone = "";
    }

    async startConversation(ev) {
        ev?.preventDefault();
        const conversation = await this.orm.call("primetech.whatsapp.conversation", "wa_new_conversation", [
            this.state.accountId,
            this.state.newPhone,
        ]);
        this.state.showNew = false;
        this.state.newPhone = "";
        this.upsertConversation(conversation);
        await this.openConversation(conversation.id);
    }

    // ------------------------------------------------------------------
    // Temps réel
    // ------------------------------------------------------------------

    onBusMessage({ account_id, conversation, message }) {
        if (account_id !== this.state.accountId) {
            return;
        }
        const isActive = conversation.id === this.state.activeId;
        if (isActive && message) {
            this.appendMessages([message]);
            if (message.direction === "incoming" && document.visibilityState === "visible") {
                conversation.unread_count = 0;
                this.orm.call("primetech.whatsapp.conversation", "wa_mark_read", [conversation.id]);
            }
        }
        this.upsertConversation(conversation);
    }

    /** Message modifié en direct : réaction, modification, suppression, étoile, masquage. */
    onBusUpdate({ account_id, conversation_id, message_id, message, removed, preview }) {
        if (account_id !== this.state.accountId) {
            return;
        }
        const conversation = this.state.conversations.find((c) => c.id === conversation_id);
        if (conversation && preview !== undefined) {
            conversation.preview = preview;
        }
        if (conversation_id !== this.state.activeId) {
            return;
        }
        if (removed) {
            this.state.messages = this.state.messages.filter((m) => m.id !== message_id);
            return;
        }
        const shown = this.state.messages.find((m) => m.id === message_id);
        if (shown && message) {
            Object.assign(shown, message);
        }
    }

    /** Présence d'un contact : en ligne, écrit…, enregistre un vocal…, vu à… */
    onBusPresence({ account_id, conversation_id, state, last_seen, participant, presence }) {
        if (account_id !== this.state.accountId) {
            return;
        }
        this.state.presence[conversation_id] = { state, last_seen, participant, at: Date.now() };
        if (presence) {
            const conversation = this.state.conversations.find((c) => c.id === conversation_id);
            if (conversation) {
                conversation.presence = presence;
            }
            const info = this.state.profile.presenceInfo;
            if (info && this.state.profile.open && this.state.activeId === conversation_id) {
                const wasOnline = info.presence.online;
                info.presence = presence;
                if (wasOnline !== presence.online) {
                    this.loadPresenceInfo(conversation_id);
                }
            }
        }
    }

    // ------------------------------------------------------------------
    // Suivi de présence
    // ------------------------------------------------------------------

    async loadPresenceInfo(conversationId) {
        const info = await this.orm.call("primetech.whatsapp.conversation", "wa_presence_history", [conversationId], {}, { silent: true });
        if (this.state.activeId === conversationId) {
            this.state.profile.presenceInfo = info;
        }
    }

    async togglePresenceTracking(track) {
        const conversationId = this.state.activeId;
        this.state.profile.presenceInfo = await this.orm.call("primetech.whatsapp.conversation", "wa_presence_track", [conversationId], { track });
        const conversation = this.activeConversation;
        if (conversation) {
            conversation.presence = this.state.profile.presenceInfo.presence;
        }
    }

    async enableAccountPresence() {
        await this.orm.call("primetech.whatsapp.conversation", "wa_presence_enable_account", [this.state.accountId], { enabled: true });
        this.notification.add(_t("Suivi de présence activé pour ce compte."), { type: "success" });
        await this.loadPresenceInfo(this.state.activeId);
    }

    parseUtcDate(value) {
        return parseUtc(value);
    }

    shortTime(value) {
        const date = parseUtc(value);
        return date ? date.toFormat("HH:mm") : "";
    }

    /** « vu(e) aujourd'hui à 14:05 », « vu(e) hier à … », « vu(e) le 12/12/2026 à … ». */
    seenLabel(seen) {
        if (!seen) {
            return "";
        }
        const today = luxon.DateTime.local().startOf("day");
        if (seen >= today) {
            return _t("vu(e) aujourd'hui à %s", seen.toFormat("HH:mm"));
        }
        if (seen >= today.minus({ days: 1 })) {
            return _t("vu(e) hier à %s", seen.toFormat("HH:mm"));
        }
        return _t("vu(e) le %s", seen.toFormat("dd/MM/yyyy à HH:mm"));
    }

    formatMinutes(minutes) {
        const value = Math.round(minutes || 0);
        if (value < 1) {
            return _t("< 1 min");
        }
        return value < 60 ? `${value} min` : `${Math.floor(value / 60)} h ${String(value % 60).padStart(2, "0")}`;
    }

    sessionLabel(session) {
        const start = parseUtc(session.start);
        const end = session.end ? parseUtc(session.end) : null;
        const day = start.hasSame(luxon.DateTime.local(), "day") ? _t("Aujourd'hui") : start.toFormat("dd/MM");
        return `${day} ${start.toFormat("HH:mm")} → ${end ? end.toFormat("HH:mm") : "…"}`;
    }

    get presence() {
        return this.state.presence[this.state.activeId];
    }

    get isTyping() {
        const presence = this.presence;
        return Boolean(presence && ["composing", "recording"].includes(presence.state)
            && this.state.now - presence.at < TYPING_EXPIRE_MS + 3000);
    }

    get presenceLabel() {
        const presence = this.presence;
        const conversation = this.activeConversation;
        if (!presence) {
            return this.storedPresenceLabel(conversation);
        }
        if (this.isTyping) {
            const who = conversation?.is_group && presence.participant ? `${presence.participant.split("@")[0]} ` : "";
            return presence.state === "recording" ? _t("%senregistre un message vocal…", who) : _t("%sécrit…", who);
        }
        if (conversation?.is_group) {
            return "";
        }
        if (presence.state === "available") {
            return _t("en ligne");
        }
        if (presence.last_seen) {
            return this.seenLabel(luxon.DateTime.fromSeconds(presence.last_seen));
        }
        return this.storedPresenceLabel(conversation);
    }

    /** Dernière présence enregistrée (suivi de présence), quand WhatsApp n'a rien envoyé en direct. */
    storedPresenceLabel(conversation) {
        const stored = conversation?.presence;
        if (!stored || conversation.is_group) {
            return "";
        }
        if (stored.online) {
            return _t("en ligne");
        }
        return stored.last_seen ? this.seenLabel(parseUtc(stored.last_seen)) : "";
    }

    /** « en train d'écrire » envoyé au contact pendant la saisie, « a arrêté » ensuite. */
    onTyping() {
        if (!this.state.activeId || !this.isConnected) {
            return;
        }
        const now = Date.now();
        if (now - this.lastTypingSent > TYPING_RESEND_MS && this.state.composer.trim()) {
            this.lastTypingSent = now;
            this.sendTyping("composing");
        }
        clearTimeout(this.typingTimer);
        this.typingTimer = setTimeout(() => this.sendTyping("paused"), TYPING_EXPIRE_MS);
    }

    sendTyping(state) {
        const conversationId = this.state.activeId;
        if (!conversationId || !this.isConnected) {
            return;
        }
        if (state === "paused") {
            if (!this.lastTypingSent) {
                return;
            }
            this.lastTypingSent = 0;
            clearTimeout(this.typingTimer);
        }
        this.orm.call("primetech.whatsapp.conversation", "wa_presence", [conversationId], { state }, { silent: true }).catch(() => {});
    }

    onBusReceipt({ conversation_id, message_id, state }) {
        if (conversation_id !== this.state.activeId) {
            return;
        }
        const message = this.state.messages.find((m) => m.id === message_id);
        if (message) {
            message.state = state;
        }
    }

    /** Recharge la liste et les nouveaux messages de la discussion ouverte (sans perdre la saisie). */
    async refreshVisible() {
        if (this.refreshing || !this.state.accountId || this.state.loadingMessages) {
            return;
        }
        this.refreshing = true;
        try {
            // Pas de rechargement si des discussions plus anciennes ont été chargées (on perdrait la position).
            if (!this.state.search && !this.state.loadingOlderConversations && this.state.conversations.length <= 50) {
                await this.loadInbox();
            }
            const conversationId = this.state.activeId;
            if (conversationId) {
                const result = await this.orm.call("primetech.whatsapp.conversation", "wa_messages", [conversationId], {}, { silent: true });
                if (this.state.activeId === conversationId) {
                    this.appendMessages(result.messages);
                }
            }
        } catch {
            // hors ligne : nouvel essai à la prochaine minute
        } finally {
            this.refreshing = false;
        }
    }

    async onBusRefresh({ account_id }) {
        if (account_id !== this.state.accountId) {
            return;
        }
        await this.loadInbox();
        if (this.state.activeId) {
            const result = await this.orm.call("primetech.whatsapp.conversation", "wa_messages", [this.state.activeId]);
            this.appendMessages(result.messages);
            const thread = this.threadRef.el;
            if (this.state.historyPending && thread?.scrollTop < 60) {
                this.state.historyPending = false;
                this.loadOlder();
            }
        }
    }

    applyScroll() {
        if (!this.scrollToBottom) {
            return;
        }
        const thread = this.threadRef.el;
        if (thread) {
            this.scrollToBottom = false;
            thread.scrollTop = thread.scrollHeight;
        }
    }

    // ------------------------------------------------------------------
    // Gestes sur les messages (comme WhatsApp Web)
    // ------------------------------------------------------------------

    toggleMessageMenu(message) {
        this.state.reactionFor = false;
        this.state.menuFor = this.state.menuFor === message.id ? false : message.id;
    }

    toggleReactionBar(message) {
        if (message.revoked || !this.isConnected) {
            return;
        }
        this.state.menuFor = false;
        this.state.reactionFor = this.state.reactionFor === message.id ? false : message.id;
    }

    myReaction(message) {
        return (message.reactions || []).find((reaction) => reaction.mine)?.emoji || "";
    }

    async react(message, emoji) {
        this.state.reactionFor = false;
        const updated = await this.orm.call("primetech.whatsapp.message", "wa_react", [message.id, emoji]);
        Object.assign(message, updated);
    }

    replyPreview(message) {
        if (message.body) {
            return message.body;
        }
        if (message.is_voice) {
            return _t("🎤 Message vocal");
        }
        return message.attachment?.name || _t("Média");
    }

    startReply(message) {
        this.state.menuFor = false;
        this.state.editing = false;
        this.state.replyTo = message;
        this.composerRef.el?.focus();
    }

    cancelReply() {
        this.state.replyTo = false;
    }

    startEdit(message) {
        this.state.menuFor = false;
        this.state.replyTo = false;
        this.state.editing = message;
        this.state.composer = message.body || "";
        requestAnimationFrame(() => this.composerRef.el?.focus());
    }

    cancelEdit() {
        if (this.state.editing) {
            this.state.editing = false;
            this.state.composer = "";
        }
    }

    async saveEdit() {
        const message = this.state.editing;
        const body = this.state.composer.trim();
        if (!message || !body || this.state.sending) {
            return;
        }
        if (body === (message.body || "").trim()) {
            this.cancelEdit();
            return;
        }
        this.state.sending = true;
        try {
            const updated = await this.orm.call("primetech.whatsapp.message", "wa_edit", [message.id, body]);
            Object.assign(message, updated);
            this.state.editing = false;
            this.state.composer = "";
        } finally {
            this.state.sending = false;
        }
    }

    async copyMessage(message) {
        this.state.menuFor = false;
        try {
            await navigator.clipboard.writeText(message.body || "");
            this.notification.add(_t("Message copié."), { type: "success" });
        } catch {
            this.notification.add(_t("Copie impossible dans ce navigateur."), { type: "warning" });
        }
    }

    async toggleStar(message) {
        this.state.menuFor = false;
        const [updated] = await this.orm.call("primetech.whatsapp.message", "wa_star", [[message.id]], { star: !message.starred });
        Object.assign(message, updated);
    }

    async showInfo(message) {
        this.state.menuFor = false;
        this.state.info = await this.orm.call("primetech.whatsapp.message", "wa_info", [message.id]);
    }

    infoDate(value) {
        const date = parseUtc(value);
        return date ? date.toFormat("dd/MM/yyyy HH:mm") : "—";
    }

    deleteForMe(message) {
        this.state.menuFor = false;
        this.dialog.add(ConfirmationDialog, {
            title: _t("Supprimer le message ?"),
            body: _t("Le message sera supprimé de cette discussion dans Odoo. Il reste visible chez le contact."),
            confirmLabel: _t("Supprimer pour moi"),
            confirmClass: "btn-danger",
            cancelLabel: _t("Annuler"),
            confirm: async () => {
                await this.orm.call("primetech.whatsapp.message", "wa_delete_for_me", [[message.id]]);
                this.state.messages = this.state.messages.filter((m) => m.id !== message.id);
            },
            cancel: () => {},
        });
    }

    revoke(message) {
        this.state.menuFor = false;
        this.dialog.add(ConfirmationDialog, {
            title: _t("Supprimer pour tout le monde ?"),
            body: _t("Le message sera remplacé par « Ce message a été supprimé » chez tous les participants."),
            confirmLabel: _t("Supprimer pour tout le monde"),
            confirmClass: "btn-danger",
            cancelLabel: _t("Annuler"),
            confirm: async () => {
                const updated = await this.orm.call("primetech.whatsapp.message", "wa_revoke", [message.id]);
                Object.assign(message, updated);
            },
            cancel: () => {},
        });
    }

    // ------------------------------------------------------------------ transférer

    openForward(messageIds) {
        this.state.menuFor = false;
        this.state.forward = { open: true, messageIds, query: "", selected: [], sending: false };
    }

    closeForward() {
        this.state.forward.open = false;
    }

    get forwardTargets() {
        const query = (this.state.forward.query || "").toLowerCase();
        return this.state.conversations.filter((c) =>
            !query || (c.name || "").toLowerCase().includes(query) || (c.phone || "").includes(query));
    }

    toggleForwardTarget(conversationId) {
        const selected = this.state.forward.selected;
        const index = selected.indexOf(conversationId);
        if (index === -1) {
            selected.push(conversationId);
        } else {
            selected.splice(index, 1);
        }
    }

    async forward() {
        const forward = this.state.forward;
        if (!forward.selected.length || forward.sending) {
            return;
        }
        forward.sending = true;
        try {
            const results = await this.orm.call("primetech.whatsapp.message", "wa_forward", [forward.messageIds, forward.selected]);
            for (const result of results) {
                this.upsertConversation(result.conversation);
                if (result.conversation.id === this.state.activeId) {
                    this.appendMessages(result.messages);
                }
            }
            const failed = results.flatMap((result) => result.messages).filter((message) => message.state === "failed");
            this.notification.add(failed.length ? (failed[0].error || _t("Transfert incomplet.")) : _t("Message transféré."),
                { type: failed.length ? "warning" : "success" });
            forward.open = false;
        } finally {
            forward.sending = false;
        }
    }

    // ------------------------------------------------------------------ recherche, messages importants, aller à un message

    toggleChatSearch() {
        this.state.menuOpen = false;
        const search = this.state.chatSearch;
        search.open = !search.open;
        search.query = "";
        search.results = [];
        if (search.open) {
            setTimeout(() => this.chatSearchRef.el?.focus(), 50);
        }
    }

    onChatSearchInput(ev) {
        const search = this.state.chatSearch;
        search.query = ev.target.value;
        clearTimeout(this.chatSearchTimer);
        if (search.query.trim().length < 2) {
            search.results = [];
            return;
        }
        this.chatSearchTimer = setTimeout(async () => {
            search.loading = true;
            try {
                search.results = await this.orm.call("primetech.whatsapp.conversation", "wa_search_messages",
                    [this.state.activeId, search.query]);
            } finally {
                search.loading = false;
            }
        }, 300);
    }

    /** Fait défiler jusqu'au message (en chargeant l'historique si besoin) et le met en évidence. */
    async jumpToMessage(messageId) {
        if (!messageId || !this.state.activeId) {
            return;
        }
        if (!this.state.messages.some((m) => m.id === messageId)) {
            const result = await this.orm.call("primetech.whatsapp.conversation", "wa_messages_around", [this.state.activeId, messageId]);
            this.state.messages = result.messages;
            this.state.hasMore = result.has_more;
        }
        this.state.highlightId = messageId;
        requestAnimationFrame(() => {
            const bubble = this.threadRef.el?.querySelector(`[data-message-id="${messageId}"]`);
            bubble?.scrollIntoView({ block: "center", behavior: "smooth" });
        });
        setTimeout(() => {
            if (this.state.highlightId === messageId) {
                this.state.highlightId = false;
            }
        }, 2500);
    }

    async openStarred(conversationId = false) {
        this.state.menuOpen = false;
        const starred = this.state.starred;
        starred.open = true;
        starred.loading = true;
        try {
            starred.list = await this.orm.call("primetech.whatsapp.conversation", "wa_starred", [this.state.accountId], {
                conversation_id: conversationId || false,
            });
        } finally {
            starred.loading = false;
        }
    }

    async openStarredMessage(item) {
        this.state.starred.open = false;
        if (item.conversation_id !== this.state.activeId) {
            await this.openConversation(item.conversation_id);
        }
        await this.jumpToMessage(item.id);
    }

    // ------------------------------------------------------------------ actions sur la discussion

    async setFilter(filter) {
        this.state.filter = filter;
        await this.loadInbox();
    }

    async chatAction(action, duration = false) {
        this.state.menuOpen = false;
        const conversationId = this.state.activeId;
        const conversation = await this.orm.call("primetech.whatsapp.conversation", "wa_chat_action", [conversationId, action], {
            duration,
        });
        if (action === "archive" || action === "unarchive") {
            this.state.activeId = false;
            await this.loadInbox();
            return;
        }
        this.upsertConversation(conversation);
        if (action === "mark_unread") {
            this.state.activeId = false;
        }
    }

    // ------------------------------------------------------------------
    // Navigation
    // ------------------------------------------------------------------

    // ------------------------------------------------------------------
    // Mentions @ dans les groupes
    // ------------------------------------------------------------------

    async loadGroupMembers(conversationId) {
        if (this.groupMembers[conversationId]) {
            return this.groupMembers[conversationId];
        }
        this.groupMembers[conversationId] = [];
        try {
            const profile = await this.orm.call("primetech.whatsapp.conversation", "wa_profile", [conversationId], {}, { silent: true });
            this.groupMembers[conversationId] = (profile.participants || []).filter((member) => !member.me);
        } catch {
            delete this.groupMembers[conversationId];
        }
        return this.groupMembers[conversationId] || [];
    }

    detectMention(textarea) {
        const conversation = this.activeConversation;
        const mention = this.state.mention;
        if (!conversation?.is_group) {
            mention.open = false;
            return;
        }
        const before = textarea.value.slice(0, textarea.selectionStart);
        const match = before.match(/(^|\s)@([^\s@]{0,30})$/);
        if (!match) {
            mention.open = false;
            return;
        }
        mention.query = match[2].toLowerCase();
        mention.start = before.length - match[2].length - 1;
        mention.index = 0;
        mention.open = true;
        this.loadGroupMembers(conversation.id).then(() => (this.state.now = Date.now()));
    }

    get mentionResults() {
        const members = this.groupMembers[this.state.activeId] || [];
        const query = this.state.mention.query;
        return members
            .filter((member) => !query || (member.name || "").toLowerCase().includes(query) || (member.phone || "").includes(query))
            .slice(0, 8);
    }

    pickMention(member) {
        const textarea = this.composerRef.el;
        const mention = this.state.mention;
        const value = this.state.composer;
        const end = textarea ? textarea.selectionStart : value.length;
        const label = (member.name || member.phone || "").replace(/\s+/g, " ").trim();
        const inserted = `@${label} `;
        this.state.composer = value.slice(0, mention.start) + inserted + value.slice(end);
        this.mentionPicks[label] = member;
        mention.open = false;
        requestAnimationFrame(() => {
            if (textarea) {
                textarea.value = this.state.composer;
                const caret = mention.start + inserted.length;
                textarea.setSelectionRange(caret, caret);
                textarea.focus();
            }
        });
    }

    /** Remplace « @Nom » par « @numéro » (format WhatsApp) et liste les participants mentionnés. */
    applyMentions(body) {
        let text = body;
        const mentions = [];
        for (const [label, member] of Object.entries(this.mentionPicks)) {
            if (!text.includes(`@${label}`)) {
                continue;
            }
            const number = member.jid.split("@")[0];
            text = text.split(`@${label}`).join(`@${number}`);
            mentions.push(member.jid);
        }
        return { text, mentions };
    }

    /** Noms des participants connus pour afficher les mentions reçues. */
    mentionNames(message) {
        const names = {};
        for (const member of this.groupMembers[message.conversation_id] || []) {
            names[member.jid.split("@")[0]] = member.name;
        }
        return names;
    }

    // ------------------------------------------------------------------
    // Joindre : document, photos, contact, sondage, position
    // ------------------------------------------------------------------

    attachAction(kind) {
        this.state.attachMenu = false;
        if (kind === "file") {
            this.openFilePicker();
        } else if (kind === "media") {
            this.mediaRef.el?.click();
        } else if (kind === "poll") {
            Object.assign(this.state.poll, { open: true, name: "", options: ["", ""], multiple: false, sending: false });
        } else if (kind === "contact") {
            Object.assign(this.state.contactPick, { open: true, query: "", results: [], selected: [], sending: false });
            this.searchContacts("");
        } else if (kind === "location") {
            Object.assign(this.state.location, { open: true, lat: "", lng: "", name: "", address: "", locating: false, sending: false });
        }
    }

    setPollOption(index, value) {
        const options = this.state.poll.options;
        options[index] = value;
        // Comme WhatsApp : une nouvelle ligne apparaît dès que la dernière est remplie (12 options au maximum).
        if (index === options.length - 1 && value.trim() && options.length < 12) {
            options.push("");
        }
    }

    async sendStructured(method, args, stateKey) {
        const conversationId = this.state.activeId;
        const target = this.state[stateKey];
        target.sending = true;
        try {
            const result = await this.orm.call("primetech.whatsapp.conversation", method, [conversationId, ...args], {
                reply_to_id: this.state.replyTo?.id || false,
            });
            this.state.replyTo = false;
            target.open = false;
            this.handleSendResult(result, conversationId, _t("Le message n'a pas pu être envoyé."));
        } finally {
            target.sending = false;
        }
    }

    async sendPoll() {
        const options = this.state.poll.options.map((option) => option.trim()).filter(Boolean);
        if (!this.state.poll.name.trim() || options.length < 2) {
            this.notification.add(_t("Saisissez une question et au moins deux options."), { type: "warning" });
            return;
        }
        await this.sendStructured("wa_send_poll", [this.state.poll.name.trim(), options, this.state.poll.multiple], "poll");
    }

    async votePoll(message, option) {
        if (!this.isConnected || message.revoked) {
            return;
        }
        const poll = message.extra.poll;
        const mine = poll.options.filter((o) => o.mine).map((o) => o.name);
        let selected;
        if (mine.includes(option)) {
            selected = mine.filter((name) => name !== option);
        } else {
            selected = poll.multiple ? [...mine, option] : [option];
        }
        const updated = await this.orm.call("primetech.whatsapp.message", "wa_poll_vote", [message.id, selected]);
        Object.assign(message, updated);
    }

    showPollVotes(message) {
        this.state.pollVotes = message.extra.poll;
    }

    async searchContacts(query) {
        const picker = this.state.contactPick;
        picker.query = query;
        clearTimeout(this.contactTimer);
        this.contactTimer = setTimeout(async () => {
            const domain = [["phone", "!=", false]];
            if (query.trim()) {
                domain.push("|", ["name", "ilike", query.trim()], ["phone", "ilike", query.trim()]);
            }
            picker.results = await this.orm.searchRead("res.partner", domain, ["name", "phone"], { limit: 40, order: "name" });
        }, query ? 250 : 0);
    }

    isContactPicked(partner) {
        return this.state.contactPick.selected.some((item) => item.id === partner.id);
    }

    toggleContactPick(partner) {
        const picker = this.state.contactPick;
        picker.selected = this.isContactPicked(partner)
            ? picker.selected.filter((item) => item.id !== partner.id)
            : [...picker.selected, partner];
    }

    async sendContacts() {
        const contacts = this.state.contactPick.selected.map((partner) => ({ name: partner.name, phone: partner.phone }));
        await this.sendStructured("wa_send_contacts", [contacts], "contactPick");
    }

    locateMe() {
        const location = this.state.location;
        if (!navigator.geolocation) {
            this.notification.add(_t("La géolocalisation n'est pas disponible dans ce navigateur."), { type: "warning" });
            return;
        }
        location.locating = true;
        navigator.geolocation.getCurrentPosition(
            (position) => {
                location.lat = position.coords.latitude.toFixed(6);
                location.lng = position.coords.longitude.toFixed(6);
                location.locating = false;
            },
            (error) => {
                location.locating = false;
                this.notification.add(error.message || _t("Position indisponible."), { type: "warning" });
            },
            { enableHighAccuracy: true, timeout: 15000 }
        );
    }

    async sendLocation() {
        const { lat, lng, name, address } = this.state.location;
        await this.sendStructured("wa_send_location", [String(lat).replace(",", "."), String(lng).replace(",", "."), name, address], "location");
    }

    /** Carte de contact reçue : discuter avec ce numéro ou l'ajouter aux contacts Odoo. */
    async contactCardAction(card, action) {
        const phone = card.phones[0];
        if (action === "chat") {
            const conversation = await this.orm.call("primetech.whatsapp.conversation", "wa_open_contact", [this.state.accountId, phone], {
                name: card.name,
            });
            this.upsertConversation(conversation);
            await this.openConversation(conversation.id);
        } else {
            const partner = await this.orm.call("primetech.whatsapp.conversation", "wa_save_contact", [card.name, phone]);
            this.notification.add(_t("%s est dans vos contacts.", partner.name), { type: "success" });
        }
    }

    // ------------------------------------------------------------------
    // Infos du contact / du groupe
    // ------------------------------------------------------------------

    async openProfile() {
        this.state.menuOpen = false;
        Object.assign(this.state.profile, { open: true, tab: false, editSubject: false, editDescription: false, newMember: "" });
        await this.loadProfile(this.state.activeId);
    }

    closeProfile() {
        this.state.profile.open = false;
    }

    async loadProfile(conversationId) {
        const profile = this.state.profile;
        profile.loading = true;
        try {
            const data = await this.orm.call("primetech.whatsapp.conversation", "wa_profile", [conversationId]);
            if (this.state.activeId !== conversationId) {
                return;
            }
            profile.data = data;
            this.replaceConversation(data.conversation);
            profile.presenceInfo = false;
            if (!data.conversation.is_group) {
                this.loadPresenceInfo(conversationId);
            }
            if (data.participants) {
                this.groupMembers[conversationId] = data.participants.filter((member) => !member.me);
            }
        } finally {
            profile.loading = false;
        }
    }

    get mediaTabLabel() {
        return { media: _t("Médias"), documents: _t("Documents"), links: _t("Liens") }[this.state.profile.tab] || "";
    }

    async openMediaTab(tab) {
        const profile = this.state.profile;
        profile.tab = tab;
        profile.media = [];
        profile.media = await this.orm.call("primetech.whatsapp.conversation", "wa_media", [this.state.activeId, tab]);
    }

    /** Visionneuse sur les médias de la discussion (panneau « Médias, liens et documents »). */
    openGalleryItem(item) {
        const files = this.state.profile.media.filter((m) => m.attachment).map((m) => ({ message: m, file: this.fileModel(m.attachment) }));
        const current = files.find((entry) => entry.message.id === item.id);
        if (!current || !current.file.isViewable) {
            window.location.href = this.contentUrl(item.attachment, true);
            return;
        }
        this.fileViewer.open(current.file, files.map((entry) => entry.file));
    }

    async closeProfileAndJump(messageId) {
        this.state.profile.tab = false;
        await this.jumpToMessage(messageId);
    }

    unixToSql(seconds) {
        return luxon.DateTime.fromSeconds(Number(seconds)).toUTC().toFormat("yyyy-MM-dd HH:mm:ss");
    }

    editSubject() {
        Object.assign(this.state.profile, { editSubject: true, subject: this.state.profile.data.subject || "" });
    }

    editDescription() {
        Object.assign(this.state.profile, { editDescription: true, description: this.state.profile.data.description || "" });
    }

    async groupAction(action, value = false, participants = []) {
        const profile = this.state.profile;
        profile.memberMenu = false;
        const data = await this.orm.call("primetech.whatsapp.conversation", "wa_group_action", [this.state.activeId, action], {
            value,
            participants,
        });
        if (data && data.conversation) {
            profile.data = data;
            this.replaceConversation(data.conversation);
            this.groupMembers[this.state.activeId] = (data.participants || []).filter((member) => !member.me);
        }
        profile.editSubject = false;
        profile.editDescription = false;
        return data;
    }

    async addParticipant() {
        const phone = this.state.profile.newMember.trim();
        if (!phone) {
            return;
        }
        await this.groupAction("add", false, [phone]);
        this.state.profile.newMember = "";
    }

    removeParticipant(member) {
        this.dialog.add(ConfirmationDialog, {
            title: _t("Retirer du groupe"),
            body: _t("Retirer %s du groupe ?", member.name),
            confirmLabel: _t("Retirer"),
            confirm: () => this.groupAction("remove", false, [member.jid]),
            cancel: () => {},
        });
    }

    async messageMember(member) {
        this.state.profile.memberMenu = false;
        const conversation = await this.orm.call("primetech.whatsapp.conversation", "wa_open_contact", [this.state.accountId, member.phone], {
            name: member.name,
        });
        this.upsertConversation(conversation);
        await this.openConversation(conversation.id);
    }

    leaveGroup() {
        this.state.menuOpen = false;
        const conversation = this.activeConversation;
        this.dialog.add(ConfirmationDialog, {
            title: _t("Quitter le groupe"),
            body: _t("Quitter le groupe « %s » ? Vous ne recevrez plus ses messages.", conversation.name),
            confirmLabel: _t("Quitter"),
            confirm: async () => {
                await this.orm.call("primetech.whatsapp.conversation", "wa_group_action", [conversation.id, "leave"]);
                this.state.profile.open = false;
                this.state.activeId = false;
                await this.loadInbox();
            },
            cancel: () => {},
        });
    }

    toggleBlock() {
        const conversation = this.activeConversation;
        const blocked = Boolean(this.state.profile.data?.blocked);
        this.dialog.add(ConfirmationDialog, {
            title: blocked ? _t("Débloquer") : _t("Bloquer"),
            body: blocked
                ? _t("Débloquer %s ? Ce contact pourra de nouveau vous appeler et vous envoyer des messages.", conversation.name)
                : _t("Bloquer %s ? Ce contact ne pourra plus vous appeler ni vous envoyer de messages.", conversation.name),
            confirmLabel: blocked ? _t("Débloquer") : _t("Bloquer"),
            confirm: async () => {
                const result = await this.orm.call("primetech.whatsapp.conversation", "wa_block", [conversation.id, !blocked]);
                this.state.profile.data.blocked = result.blocked;
            },
            cancel: () => {},
        });
    }

    async copyText(text) {
        await navigator.clipboard?.writeText(text);
        this.notification.add(_t("Copié."), { type: "success" });
    }

    async setEphemeral(seconds) {
        this.state.menuOpen = false;
        const conversation = await this.orm.call("primetech.whatsapp.conversation", "wa_chat_action", [this.state.activeId, "ephemeral"], {
            duration: seconds,
        });
        this.replaceConversation(conversation);
        if (this.state.profile.open && this.state.profile.data) {
            this.state.profile.data.ephemeral = seconds;
        }
    }

    // ------------------------------------------------------------------
    // Nouveau groupe
    // ------------------------------------------------------------------

    openNewGroup() {
        this.state.sideMenu = false;
        Object.assign(this.state.newGroup, { open: true, subject: "", query: "", selected: [], sending: false });
    }

    get newGroupTargets() {
        const query = this.state.newGroup.query.trim().toLowerCase();
        return this.state.conversations.filter((c) => !c.is_group && (!query || c.name.toLowerCase().includes(query) || c.phone.includes(query)));
    }

    toggleNewGroupMember(phone) {
        const group = this.state.newGroup;
        group.selected = group.selected.includes(phone) ? group.selected.filter((p) => p !== phone) : [...group.selected, phone];
    }

    async createGroup() {
        const group = this.state.newGroup;
        group.sending = true;
        try {
            const conversation = await this.orm.call("primetech.whatsapp.conversation", "wa_create_group", [
                this.state.accountId, group.subject, group.selected,
            ]);
            group.open = false;
            this.upsertConversation(conversation);
            await this.openConversation(conversation.id);
        } finally {
            group.sending = false;
        }
    }

    // ------------------------------------------------------------------
    // Étiquettes (WhatsApp Business)
    // ------------------------------------------------------------------

    async loadLabels() {
        if (!this.state.accountId) {
            this.state.labels = [];
            return;
        }
        this.state.labels = await this.orm.call("primetech.whatsapp.label", "wa_labels", [this.state.accountId]);
    }

    hasLabel(conversation, label) {
        return (conversation.labels || []).some((item) => item.id === label.id);
    }

    async toggleLabel(label) {
        const conversation = await this.orm.call("primetech.whatsapp.conversation", "wa_label_toggle", [this.state.activeId, label.id]);
        this.replaceConversation(conversation);
        this.loadLabels();
    }

    openLabelManager() {
        this.state.sideMenu = false;
        this.state.menuOpen = false;
        Object.assign(this.state.labelManager, { open: true, id: false, name: "", color: 0 });
        this.loadLabels();
    }

    editLabel(label) {
        Object.assign(this.state.labelManager, label
            ? { id: label.id, name: label.name, color: label.color_index }
            : { id: false, name: "", color: 0 });
    }

    async saveLabel() {
        const manager = this.state.labelManager;
        await this.orm.call("primetech.whatsapp.label", "wa_label_save", [this.state.accountId], {
            label_id: manager.id || false, name: manager.name, color: manager.color,
        });
        this.editLabel(false);
        await this.loadLabels();
        await this.loadInbox();
    }

    deleteLabel(label) {
        this.dialog.add(ConfirmationDialog, {
            title: _t("Supprimer l'étiquette"),
            body: _t("Supprimer l'étiquette « %s » ? Elle sera retirée de toutes les discussions.", label.name),
            confirmLabel: _t("Supprimer"),
            confirm: async () => {
                await this.orm.call("primetech.whatsapp.label", "wa_label_delete", [label.id]);
                if (this.state.filter === `label:${label.id}`) {
                    this.state.filter = "all";
                }
                await this.loadLabels();
                await this.loadInbox();
            },
            cancel: () => {},
        });
    }

    // ------------------------------------------------------------------
    // Statuts
    // ------------------------------------------------------------------

    async openStatuses() {
        this.state.sideMenu = false;
        Object.assign(this.state.statuses, { open: true, viewer: false, reply: "" });
        this.state.statuses.compose.open = false;
        this.state.statusUnseen = false;
        await this.loadStatuses();
    }

    closeStatuses() {
        clearTimeout(this.statusTimer);
        this.state.statuses.open = false;
        this.state.statuses.viewer = false;
    }

    async loadStatuses() {
        const statuses = this.state.statuses;
        statuses.loading = true;
        try {
            statuses.data = await this.orm.call("primetech.whatsapp.status", "wa_statuses", [this.state.accountId]);
        } finally {
            statuses.loading = false;
        }
    }

    get statusViewer() {
        const viewer = this.state.statuses.viewer;
        if (!viewer) {
            return false;
        }
        const data = this.state.statuses.data;
        const group = viewer.author === "me"
            ? { author: "me", name: _t("Mon statut"), items: data.mine }
            : data.contacts.find((item) => item.author === viewer.author);
        const item = group?.items[viewer.index];
        return item ? { ...group, index: viewer.index, item } : false;
    }

    statusDuration(item) {
        return item.type === "video" ? 30000 : STATUS_DURATION_MS;
    }

    viewStatus(author, index) {
        const statuses = this.state.statuses;
        statuses.compose.open = false;
        statuses.reply = "";
        statuses.paused = false;
        statuses.viewer = { author, index };
        const viewer = this.statusViewer;
        clearTimeout(this.statusTimer);
        if (!viewer) {
            statuses.viewer = false;
            return;
        }
        if (!viewer.item.viewed) {
            viewer.item.viewed = true;
            this.orm.call("primetech.whatsapp.status", "wa_status_view", [viewer.item.id], {}, { silent: true }).catch(() => {});
            const group = statuses.data.contacts.find((g) => g.author === author);
            if (group) {
                group.unseen = Math.max((group.unseen || 0) - 1, 0);
            }
        }
        if (viewer.item.type !== "video") {
            this.statusTimer = setTimeout(() => this.nextStatus(), this.statusDuration(viewer.item));
        }
    }

    nextStatus(step = 1) {
        const viewer = this.statusViewer;
        if (!viewer) {
            return;
        }
        const index = viewer.index + step;
        if (index >= 0 && index < viewer.items.length) {
            this.viewStatus(viewer.author, index);
            return;
        }
        if (index < 0) {
            this.viewStatus(viewer.author, 0);
            return;
        }
        // Contact suivant, comme sur le téléphone.
        const contacts = this.state.statuses.data.contacts;
        const position = contacts.findIndex((group) => group.author === viewer.author);
        const next = viewer.author === "me" ? contacts[0] : contacts[position + 1];
        if (next) {
            this.viewStatus(next.author, 0);
        } else {
            clearTimeout(this.statusTimer);
            this.state.statuses.viewer = false;
        }
    }

    onStatusClick(ev) {
        if (ev.target.closest("form, video")) {
            return;
        }
        const box = ev.currentTarget.getBoundingClientRect();
        this.nextStatus(ev.clientX - box.left < box.width / 3 ? -1 : 1);
    }

    pauseStatus() {
        clearTimeout(this.statusTimer);
        this.state.statuses.paused = true;
    }

    async replyStatus() {
        const viewer = this.statusViewer;
        const body = this.state.statuses.reply.trim();
        if (!viewer || !body) {
            return;
        }
        await this.orm.call("primetech.whatsapp.status", "wa_status_reply", [viewer.item.id, body]);
        this.state.statuses.reply = "";
        this.notification.add(_t("Réponse envoyée."), { type: "success" });
        this.nextStatus();
    }

    openStatusComposer() {
        clearTimeout(this.statusTimer);
        this.state.statuses.viewer = false;
        Object.assign(this.state.statuses.compose, { open: true, text: "", background: STATUS_COLORS[0], file: false, preview: "", sending: false });
    }

    async onStatusFile(ev) {
        const file = ev.target.files[0];
        ev.target.value = "";
        if (!file) {
            return;
        }
        if (file.size > MAX_STATUS_SIZE) {
            this.notification.add(_t("Le fichier dépasse 16 Mo."), { type: "warning" });
            return;
        }
        const data = await blobToBase64(file);
        Object.assign(this.state.statuses.compose, {
            file: { name: file.name, mimetype: file.type || "image/jpeg", data },
            preview: URL.createObjectURL(file),
        });
    }

    async postStatus() {
        const compose = this.state.statuses.compose;
        compose.sending = true;
        try {
            await this.orm.call("primetech.whatsapp.status", "wa_status_post", [this.state.accountId], {
                text: compose.text, background: compose.background, file: compose.file || null,
            });
            compose.open = false;
            this.notification.add(_t("Statut publié."), { type: "success" });
            await this.loadStatuses();
        } finally {
            compose.sending = false;
        }
    }

    openPartner() {
        const conversation = this.activeConversation;
        if (conversation?.partner_id) {
            this.actionService.doAction({
                type: "ir.actions.act_window",
                res_model: "res.partner",
                res_id: conversation.partner_id,
                views: [[false, "form"]],
            });
        }
    }

    openConfiguration() {
        this.actionService.doAction("primetech_whatsapp_connect.primetech_whatsapp_account_action");
    }

    // ------------------------------------------------------------------
    // Comptes : ajout, connexion et reconnexion par l'utilisateur
    // ------------------------------------------------------------------

    /** Nouveau compte de l'utilisateur : fenêtre avec le QR code à scanner. */
    addAccount() {
        this.state.sideMenu = false;
        this.actionService.doAction({
            type: "ir.actions.act_window",
            name: _t("Nouveau compte WhatsApp"),
            res_model: "primetech.whatsapp.account",
            views: [[false, "form"]],
            target: "new",
            context: { form_view_ref: "primetech_whatsapp_connect.primetech_whatsapp_account_view_form_user" },
        }, { onClose: () => this.loadInbox() });
    }

    /** Compte déconnecté : ouvre directement la fenêtre du QR code. */
    async connectAccount() {
        const account = this.account;
        if (!account?.can_manage) {
            return;
        }
        const action = await this.orm.call("primetech.whatsapp.account", "action_open_connection", [[account.id]]);
        await this.actionService.doAction(action, { onClose: () => this.loadInbox() });
    }

    /** Nouvelle liaison avec le téléphone (nouveau QR code), quand WhatsApp ne livre plus les messages. */
    reconnectAccount() {
        const account = this.account;
        this.state.sideMenu = false;
        if (!account?.can_manage) {
            return;
        }
        this.dialog.add(ConfirmationDialog, {
            title: _t("Reconnecter %s ?", account.name),
            body: _t("La liaison actuelle avec le téléphone sera supprimée et un nouveau QR code s'affichera : scannez-le avec le téléphone de ce compte (WhatsApp › Appareils connectés). Les conversations déjà enregistrées dans Odoo sont conservées."),
            confirmLabel: _t("Reconnecter"),
            cancelLabel: _t("Annuler"),
            confirm: async () => {
                const action = await this.orm.call("primetech.whatsapp.account", "wa_reconnect", [[account.id]]);
                await this.loadInbox(account.id);
                await this.actionService.doAction(action, { onClose: () => this.loadInbox() });
            },
            cancel: () => {},
        });
    }

    // ------------------------------------------------------------------
    // Affichage
    // ------------------------------------------------------------------

    listDate(value) {
        const date = parseUtc(value);
        if (!date) {
            return "";
        }
        const today = luxon.DateTime.local().startOf("day");
        if (date >= today) {
            return date.toFormat("HH:mm");
        }
        if (date >= today.minus({ days: 1 })) {
            return _t("Hier");
        }
        if (date >= today.minus({ days: 6 })) {
            return date.toFormat("cccc");
        }
        return date.toFormat("dd/MM/yyyy");
    }

    dayLabel(message) {
        const date = parseUtc(message.date);
        if (!date) {
            return "";
        }
        const today = luxon.DateTime.local().startOf("day");
        if (date >= today) {
            return _t("Aujourd'hui");
        }
        if (date >= today.minus({ days: 1 })) {
            return _t("Hier");
        }
        return date.toFormat("cccc d LLLL yyyy");
    }

    isNewDay(index) {
        if (index === 0) {
            return true;
        }
        const current = parseUtc(this.state.messages[index].date);
        const previous = parseUtc(this.state.messages[index - 1].date);
        return !current || !previous || !current.hasSame(previous, "day");
    }

    showAuthor(index) {
        const message = this.state.messages[index];
        if (!this.activeConversation?.is_group || message.direction !== "incoming" || !message.author_name) {
            return false;
        }
        const previous = this.state.messages[index - 1];
        return this.isNewDay(index) || !previous || previous.author_name !== message.author_name || previous.direction !== "incoming";
    }

    messagesForViewer() {
        return this.state.messages;
    }

    fileSize(size) {
        if (size > 1024 * 1024) {
            return `${(size / 1024 / 1024).toFixed(1)} Mo`;
        }
        return `${Math.max(1, Math.round(size / 1024))} Ko`;
    }
}

Object.assign(WhatsAppInbox.prototype, whatsappDisplayMixin, voiceRecordingMixin);

registry.category("actions").add("primetech_whatsapp_inbox", WhatsAppInbox);
