/** @odoo-module **/

import { markup } from "@odoo/owl";
import { _t } from "@web/core/l10n/translation";
import { FileModel } from "@web/core/file_viewer/file_model";

const AVATAR_COLORS = ["#25d366", "#128c7e", "#34b7f1", "#7c4dff", "#ff7043", "#ec407a", "#26a69a", "#5c6bc0"];
const SOUND_BASE = "/mail/static/src/audio/new-message";

export function parseUtc(value) {
    return value ? luxon.DateTime.fromSQL(value, { zone: "utc" }).setZone("local") : null;
}

let audioContext = null;

/**
 * Son court façon WhatsApp (deux notes « pop » montantes), généré sans fichier.
 * @returns {boolean} true si le son a pu être joué
 */
function playWhatsAppTone() {
    const Context = window.AudioContext || window.webkitAudioContext;
    if (!Context) {
        return false;
    }
    audioContext = audioContext || new Context();
    if (audioContext.state === "suspended") {
        audioContext.resume();
    }
    const start = audioContext.currentTime + 0.02;
    for (const [offset, frequency] of [[0, 880], [0.11, 1320]]) {
        const oscillator = audioContext.createOscillator();
        const gain = audioContext.createGain();
        oscillator.type = "sine";
        oscillator.frequency.setValueAtTime(frequency, start + offset);
        gain.gain.setValueAtTime(0.0001, start + offset);
        gain.gain.exponentialRampToValueAtTime(0.35, start + offset + 0.012);
        gain.gain.exponentialRampToValueAtTime(0.0001, start + offset + 0.16);
        oscillator.connect(gain).connect(audioContext.destination);
        oscillator.start(start + offset);
        oscillator.stop(start + offset + 0.18);
    }
    return true;
}

// Le navigateur n'autorise le son qu'après une interaction : on débloque au premier clic.
window.addEventListener("pointerdown", () => {
    const Context = window.AudioContext || window.webkitAudioContext;
    if (Context) {
        audioContext = audioContext || new Context();
        audioContext.resume?.();
    }
}, { once: true, capture: true });

/**
 * Son de nouveau message (son du compte ou ton WhatsApp), joué une seule fois même avec plusieurs onglets ouverts.
 * @param {Object} [services] services Odoo (mail.sound_effects, multi_tab)
 */
export async function playIncomingSound(services = {}, customUrl = false) {
    try {
        if (services.multi_tab?.isOnMainTab && !(await services.multi_tab.isOnMainTab())) {
            return;
        }
        if (customUrl) {
            // Son choisi dans la configuration du compte WhatsApp.
            const audio = new Audio(customUrl);
            audio.volume = 0.8;
            await audio.play();
            return;
        }
        if (playWhatsAppTone()) {
            return;
        }
    } catch {
        // son personnalisé illisible : ton WhatsApp, sinon son de Discuss
        try {
            if (playWhatsAppTone()) {
                return;
            }
        } catch {
            // Web Audio indisponible
        }
    }
    try {
        const audio = new Audio();
        audio.src = audio.canPlayType("audio/ogg; codecs=vorbis") ? `${SOUND_BASE}.ogg` : `${SOUND_BASE}.mp3`;
        audio.volume = 0.6;
        audio.play().catch(() => {});
    } catch {
        // pas de son disponible
    }
}

function baseMimetype(mimetype) {
    return String(mimetype || "").split(";")[0].trim().toLowerCase();
}

/**
 * Méthodes d'affichage partagées par l'écran des conversations et la fenêtre de discussion
 * (templates primetech_whatsapp_connect.WhatsAppAvatar et WhatsAppBubble).
 * Le composant doit fournir `this.fileViewer` (useFileViewer) et `this.messagesForViewer()`.
 */
export const whatsappDisplayMixin = {
    /** Clic sur un message cité : l'écran des conversations y amène (sans effet dans la petite fenêtre). */
    onQuoteClick(message) {
        if (message.reply?.id && typeof this.jumpToMessage === "function") {
            this.jumpToMessage(message.reply.id);
        }
    },

    /** Clic sur les réactions : l'écran des conversations permet de retirer la sienne. */
    onReactionsClick(message) {
        if (typeof this.toggleReactionBar === "function") {
            this.toggleReactionBar(message);
        }
    },

    isHighlighted(message) {
        return Boolean(this.state?.highlightId) && this.state.highlightId === message.id;
    },

    reactionCount(message) {
        return (message.reactions || []).reduce((total, reaction) => total + reaction.count, 0);
    },

    reactionTitle(message) {
        return (message.reactions || []).map((reaction) => `${reaction.emoji} ${reaction.names.join(", ")}`).join("\n");
    },

    initials(name) {
        const words = String(name || "?").replace(/[^\p{L}\p{N} ]/gu, " ").trim().split(/\s+/);
        return ((words[0]?.[0] || "?") + (words[1]?.[0] || "")).toUpperCase();
    },

    avatarColor(conversation) {
        const key = String(conversation.jid || conversation.phone || conversation.id);
        let hash = 0;
        for (const char of key) {
            hash = (hash * 31 + char.charCodeAt(0)) >>> 0;
        }
        return AVATAR_COLORS[hash % AVATAR_COLORS.length];
    },

    avatarUrl(conversation) {
        return `/web/image/primetech.whatsapp.conversation/${conversation.id}/avatar_128?unique=${encodeURIComponent(conversation.avatar_unique || "")}`;
    },

    /**
     * Texte d'un message comme WhatsApp : liens cliquables, *gras*, _italique_, ~barré~, ```code```
     * et mentions @numéro remplacées par le nom du participant.
     */
    formatBody(message) {
        const mentions = message.extra?.mentions || {};
        const names = this.mentionNames ? this.mentionNames(message) : {};
        const escape = (value) => String(value || "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
        const format = (part) => escape(part)
            .replace(/```([^`]+)```/g, "<code>$1</code>")
            .replace(/(^|[\s(])\*([^*\n]+)\*(?=$|[\s).,!?:;])/g, "$1<strong>$2</strong>")
            .replace(/(^|[\s(])_([^_\n]+)_(?=$|[\s).,!?:;])/g, "$1<em>$2</em>")
            .replace(/(^|[\s(])~([^~\n]+)~(?=$|[\s).,!?:;])/g, "$1<s>$2</s>")
            .replace(/@(\d{5,})/g, (match, number) => {
                const name = mentions[number] || names[number];
                if (!(number in mentions) && !name) {
                    return match;
                }
                return `<span class="o_pt_wa_mention">@${escape(name || "+" + number)}</span>`;
            });
        const pattern = /\b((?:https?:\/\/|www\.)[^\s<]+[^\s<.,;:!?)\]'"])/gi;
        const text = String(message.body || "");
        let html = "";
        let last = 0;
        for (const match of text.matchAll(pattern)) {
            html += format(text.slice(last, match.index));
            const url = match[0];
            const href = url.startsWith("www.") ? `https://${url}` : url;
            html += `<a href="${escape(href)}" target="_blank" rel="noopener noreferrer">${escape(url)}</a>`;
            last = match.index + url.length;
        }
        html += format(text.slice(last));
        return markup(html);
    },

    mapUrl(location) {
        return location.url || `https://www.openstreetmap.org/?mlat=${location.lat}&mlon=${location.lng}#map=16/${location.lat}/${location.lng}`;
    },

    coords(location) {
        return `${Number(location.lat).toFixed(5)}, ${Number(location.lng).toFixed(5)}`;
    },

    hostOf(url) {
        try {
            return new URL(url).hostname.replace(/^www\./, "");
        } catch {
            return url;
        }
    },

    pollPercent(poll, option) {
        return poll.total ? Math.round((option.count / poll.total) * 100) : 0;
    },

    /** Vote sur un sondage (écran des conversations uniquement). */
    onPollVote(message, option) {
        if (typeof this.votePoll === "function") {
            this.votePoll(message, option);
        }
    },

    onPollDetails(message) {
        if (typeof this.showPollVotes === "function") {
            this.showPollVotes(message);
        }
    },

    onContactCard(card, action) {
        if (typeof this.contactCardAction === "function") {
            this.contactCardAction(card, action);
        }
    },

    /** Texte du message avec les liens cliquables (ouverts dans un nouvel onglet). */
    linkify(text) {
        const escaped = String(text || "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
        const linked = escaped.replace(/\b((?:https?:\/\/|www\.)[^\s<]+[^\s<.,;:!?)\]'"])/gi, (url) => {
            const href = url.startsWith("www.") ? `https://${url}` : url;
            return `<a href="${href}" target="_blank" rel="noopener noreferrer">${url}</a>`;
        });
        return markup(linked);
    },

    /**
     * Fichiers manquants des messages affichés (anciennes conversations) : téléchargés en arrière-plan
     * par lots de 3, puis la bulle se met à jour. Si le téléphone doit d'abord renvoyer l'historique,
     * on réessaie quelques secondes plus tard. `getMessages` renvoie la liste affichée.
     */
    async loadPendingMedia(getMessages, attempt = 0) {
        this.mediaInFlight = this.mediaInFlight || new Set();
        const pending = getMessages().filter((m) => m.media_pending && !m.attachment && !this.mediaInFlight.has(m.id));
        if (!pending.length) {
            return;
        }
        pending.forEach((m) => this.mediaInFlight.add(m.id));
        let stillPending = false;
        try {
            for (let index = 0; index < pending.length; index += 3) {
                const ids = pending.slice(index, index + 3).map((m) => m.id);
                const updates = await this.orm.call("primetech.whatsapp.message", "wa_fetch_media", [ids], {}, { silent: true });
                for (const update of updates) {
                    const shown = getMessages().find((m) => m.id === update.id);
                    if (shown) {
                        Object.assign(shown, update);
                    }
                    stillPending ||= update.media_pending;
                }
            }
        } catch {
            stillPending = false; // connecteur indisponible : la tâche planifiée prendra le relais
        } finally {
            pending.forEach((m) => this.mediaInFlight.delete(m.id));
        }
        if (stillPending && attempt < 3) {
            setTimeout(() => this.loadPendingMedia(getMessages, attempt + 1), 8000);
        }
    },

    voiceLength(seconds) {
        const total = Math.max(0, Math.round(seconds || 0));
        return `${Math.floor(total / 60)}:${String(total % 60).padStart(2, "0")}`;
    },

    messageTime(message) {
        return parseUtc(message.date)?.toFormat("HH:mm") || "";
    },

    plannedLabel(message) {
        const date = parseUtc(message.scheduled_at);
        return date ? _t("Planifié · %s", date.toFormat("dd/MM HH:mm")) : "";
    },

    mediaKind(message) {
        const mimetype = baseMimetype(message.attachment?.mimetype);
        if (!message.attachment) {
            return "";
        }
        if (mimetype.startsWith("image/") && !mimetype.includes("svg")) {
            return "image";
        }
        if (mimetype.startsWith("audio/") || message.type === "audio") {
            return "audio";
        }
        if (mimetype.startsWith("video/")) {
            return "video";
        }
        return "file";
    },

    contentUrl(attachment, download = false) {
        return `/web/content/${attachment.id}${download ? "?download=true" : ""}`;
    },

    fileModel(attachment) {
        return Object.assign(new FileModel(), {
            id: attachment.id,
            name: attachment.name,
            mimetype: baseMimetype(attachment.mimetype),
            type: "binary",
        });
    },

    /** Ouvre le média dans la visionneuse d'Odoo (avec navigation entre les médias de la discussion). */
    openMedia(message) {
        const files = this.messagesForViewer()
            .filter((m) => m.attachment)
            .map((m) => ({ message: m, file: this.fileModel(m.attachment) }));
        const current = files.find((entry) => entry.message.id === message.id);
        if (!current || !current.file.isViewable) {
            window.location.href = this.contentUrl(message.attachment, true);
            return;
        }
        this.fileViewer.open(current.file, files.map((entry) => entry.file));
    },

    stateLabel(message) {
        return {
            draft: _t("En attente"),
            scheduled: _t("Planifié"),
            sent: _t("Envoyé"),
            delivered: _t("Distribué"),
            read: _t("Lu"),
            failed: message.error || _t("Non envoyé"),
        }[message.state] || "";
    },
};

/**
 * Abonnement au bus d'Odoo 18, dont subscribe() ne renvoie pas de fonction de désabonnement
 * (contrairement à Odoo 20) : renvoie la fonction qui retire l'abonnement.
 */
export function busSubscribe(busService, notificationType, callback) {
    busService.subscribe(notificationType, callback);
    return () => busService.unsubscribe(notificationType, callback);
}
