import express from "express";
import makeWASocket, {
  DisconnectReason, downloadContentFromMessage, downloadMediaMessage, fetchLatestWaWebVersion, jidNormalizedUser, proto, useMultiFileAuthState,
  aesEncryptGCM, decryptPollVote, hmacSign,
} from "@whiskeysockets/baileys";
import P from "pino";
import QRCode from "qrcode";
import crypto from "crypto";
import fs from "fs/promises";
import path from "path";
import { readFileSync } from "fs";
import { spawn } from "child_process";
import os from "os";
import { fileURLToPath } from "url";

const app = express();
app.use(express.json({ limit: "40mb" }));
const sessions = new Map();
const baseDir = path.resolve(process.env.WA_SESSION_DIR || "./sessions");
const logger = P({ level: "silent" });

// Nombre de messages conservés par discussion dans le magasin local du connecteur.
const MAX_MESSAGES_PER_CHAT = 200;
// Messages envoyés gardés en mémoire pour répondre aux demandes de renvoi (par session).
const MAX_SENT_CACHE = 1000;
// Statuts Baileys -> états Odoo (1 en attente, 2 envoyé au serveur, 3 distribué, 4 lu, 5 écouté).
const RECEIPT_STATES = { 0: "failed", 2: "sent", 3: "delivered", 4: "read", 5: "read" };

/** Petit cache clé/valeur (interface CacheStore attendue par Baileys pour msgRetryCounterCache). */
function memoryCache() {
  const map = new Map();
  return { get: (k) => map.get(k), set: (k, v) => { map.set(k, v); }, del: (k) => { map.delete(k); }, flushAll: () => map.clear() };
}

/** Mémorise le contenu d'un message envoyé : le téléphone du destinataire peut en redemander
 * le renvoi s'il n'arrive pas à le déchiffrer (sinon il reste « En attente de ce message »). */
function rememberSent(session, msg) {
  if (!msg?.key?.id || !msg.message) return;
  session.sentCache.set(msg.key.id, msg.message);
  if (session.sentCache.size > MAX_SENT_CACHE) session.sentCache.delete(session.sentCache.keys().next().value);
}

// Taille maximale d'un média transmis à Odoo (octets).
const MAX_MEDIA_BYTES = 12 * 1024 * 1024;

// WhatsApp refuse (erreur 405 « Connection Failure », aucun QR code) les clients qui annoncent une
// version de WhatsApp Web périmée, comme celle figée dans Baileys : la version courante est relue
// régulièrement auprès de WhatsApp.
const WA_VERSION_TTL_MS = 6 * 3600 * 1000;
let waVersion = null;
let waVersionAt = 0;

async function currentWaVersion(force = false) {
  if (!force && waVersion && Date.now() - waVersionAt < WA_VERSION_TTL_MS) return waVersion;
  try {
    const { version } = await fetchLatestWaWebVersion({});
    if (version) { waVersion = version; waVersionAt = Date.now(); }
  } catch (error) {
    console.error("WhatsApp Web version lookup failed:", error.message);
  }
  return waVersion;
}

/**
 * Cookie de session Odoo lié à la base du compte. Une instance qui sert plusieurs bases (PROD + TEST)
 * ne sait pas à quelle base s'adresse un rappel sans cookie : ses routes répondent alors 404.
 * /web/login?db= est la voie standard d'Odoo pour choisir la base d'une nouvelle session.
 */
async function odooCookie(session, refresh = false) {
  if (!session.db) return undefined;
  if (session.cookie && !refresh) return session.cookie;
  session.cookie = undefined;
  try {
    const origin = new URL(session.callbackUrl).origin;
    const response = await fetch(`${origin}/web/login?db=${encodeURIComponent(session.db)}`, {
      redirect: "manual", signal: AbortSignal.timeout(10000),
    });
    session.cookie = response.headers.getSetCookie().map((c) => c.split(";")[0]).find((c) => c.startsWith("session_id="));
  } catch (error) {
    console.error(`Odoo session cookie failed for session ${session.id}:`, error.message);
  }
  return session.cookie;
}

async function notify(session, endpoint, data) {
  // Incoming payloads are idempotent in Odoo, so retrying protects every
  // account from a short Odoo restart or a busy worker without duplicating data.
  if (!session.callbackUrl || !session.secret) return false;
  const body = JSON.stringify({ session_id: session.id, secret: session.secret, ...data });
  let lastError;
  let refreshCookie = false;
  for (let attempt = 0; attempt < 3; attempt++) {
    try {
      const cookie = await odooCookie(session, refreshCookie);
      const response = await fetch(`${session.callbackUrl}${endpoint}`, {
        method: "POST", headers: { "Content-Type": "application/json", ...(cookie ? { Cookie: cookie } : {}) }, body,
        signal: AbortSignal.timeout(10000),
      });
      if (response.ok) return true;
      // Session Odoo expirée ou base non choisie : nouveau cookie au prochain essai.
      refreshCookie = response.status === 404;
      lastError = new Error(`HTTP ${response.status}`);
    } catch (error) {
      lastError = error;
    }
    if (attempt < 2) await new Promise((resolve) => setTimeout(resolve, 500 * (attempt + 1)));
  }
  console.error(`Odoo callback ${endpoint} failed for session ${session.id}:`, lastError?.message || "unknown error");
  return false;
}

/* ---------- Magasin local des discussions (persisté dans le dossier de session) ---------- */

function storePath(id) { return path.join(baseDir, id, "store.json"); }

async function loadStore(id) {
  try {
    return JSON.parse(await fs.readFile(storePath(id), "utf8"));
  } catch (_) {
    return { chats: {}, contacts: {}, messages: {}, polls: {}, labels: {} };
  }
}

function scheduleSave(session) {
  clearTimeout(session.saveTimer);
  session.saveTimer = setTimeout(() => {
    fs.writeFile(storePath(session.id), JSON.stringify(session.store)).catch(() => {});
  }, 2000);
}

const isIgnoredJid = (jid) => !jid || jid === "status@broadcast" || jid.endsWith("@newsletter") || jid.endsWith("@broadcast");

/** Horodatage Baileys (nombre ou Long protobuf) en secondes. */
const num = (value) => Number(value?.low ?? value ?? 0) || 0;

/** Identifiant de message généré par le connecteur, pour reconnaître nos propres envois. */
const newMessageId = () => "3EB0" + crypto.randomBytes(9).toString("hex").toUpperCase();

function phoneFromJid(jid) { return String(jid || "").replace(/[:@].*$/, ""); }

/** Ramène un identifiant masqué (« xxx@lid ») au numéro de téléphone quand WhatsApp le fournit,
 * pour garder une seule conversation par contact dans Odoo. */
async function toPnJid(session, jid, alt) {
  if (!jid || !jid.endsWith("@lid")) return jid;
  if (alt && alt.endsWith("@s.whatsapp.net")) return jidNormalizedUser(alt);
  try {
    const pn = await session.socket?.signalRepository?.lidMapping?.getPNForLID?.(jid);
    if (pn) return jidNormalizedUser(pn);
  } catch (_) { /* correspondance inconnue : on garde l'identifiant masqué */ }
  return jid;
}

function contactName(store, jid) {
  const contact = store.contacts[jid] || {};
  return contact.name || contact.notify || contact.verifiedName || "";
}

/**
 * Noms du carnet d'adresses du téléphone par numéro (jid @s.whatsapp.net). WhatsApp range souvent le
 * contact enregistré sous son identifiant LID : on le rattache au numéro (phoneNumber, lid).
 * Index recalculé à la demande après chaque changement de contacts (session.nameIndex = null).
 */
function nameIndex(session) {
  if (session.nameIndex) return session.nameIndex;
  const index = new Map();
  const contacts = session.store.contacts;
  for (const [id, contact] of Object.entries(contacts)) {
    if (!contact?.name) continue;
    if (id.endsWith("@s.whatsapp.net")) index.set(id, contact.name);
    if (contact.phoneNumber) {
      const pn = jidNormalizedUser(contact.phoneNumber);
      if (!index.has(pn)) index.set(pn, contact.name);
    }
  }
  for (const [id, contact] of Object.entries(contacts)) {
    // Contact connu par son numéro, dont le nom enregistré est porté par son LID.
    if (id.endsWith("@s.whatsapp.net") && !index.has(id) && contact?.lid && contacts[contact.lid]?.name) {
      index.set(id, contacts[contact.lid].name);
    }
  }
  session.nameIndex = index;
  return index;
}

/** Nom affiché par le téléphone : nom du groupe, ou nom enregistré dans le carnet (vide sinon : numéro). */
function phoneName(session, jid) {
  if (jid.endsWith("@g.us")) return session.store.chats[jid]?.name || "";
  return session.store.contacts[jid]?.name || nameIndex(session).get(jid) || "";
}

/** Nom que le contact s'est donné sur WhatsApp (« ~Nom » sur le téléphone pour un numéro non enregistré). */
function pushName(session, jid) {
  const contact = session.store.contacts[jid] || {};
  const lid = contact.lid && session.store.contacts[contact.lid];
  return contact.notify || lid?.notify || contact.verifiedName || "";
}

function upsertChat(session, jid, values = {}) {
  if (isIgnoredJid(jid)) return null;
  const chats = session.store.chats;
  const chat = chats[jid] || { jid, name: "", timestamp: 0, unread: 0 };
  Object.assign(chat, Object.fromEntries(Object.entries(values).filter(([, v]) => v !== undefined && v !== null && v !== "")));
  if (!chat.name) chat.name = contactName(session.store, jid);
  chats[jid] = chat;
  return chat;
}

function unwrap(message) {
  let content = message || {};
  // Messages éphémères, « vue unique » et modifiés sont encapsulés.
  for (let i = 0; i < 4; i++) {
    const inner = content.ephemeralMessage?.message || content.viewOnceMessage?.message
      || content.viewOnceMessageV2?.message || content.documentWithCaptionMessage?.message
      || content.editedMessage?.message;
    if (!inner) break;
    content = inner;
  }
  return content;
}

const EXTENSIONS = { "audio/ogg": "ogg", "audio/mpeg": "mp3", "audio/mp4": "m4a", "image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "video/mp4": "mp4", "application/pdf": "pdf" };
const extensionOf = (mimetype) => EXTENSIONS[String(mimetype || "").split(";")[0].trim()] || "bin";

const MEDIA_KINDS = {
  imageMessage: "image", videoMessage: "video", audioMessage: "audio",
  documentMessage: "document", stickerMessage: "sticker",
  // Vidéo ronde (« bulle vidéo ») : affichée comme une vidéo.
  ptvMessage: "video",
};

// Contenus techniques sans rien à afficher (accusés, clés, épinglage, réactions chiffrées…).
const SILENT_CONTENT = new Set([
  "messageContextInfo", "senderKeyDistributionMessage", "protocolMessage", "reactionMessage", "encReactionMessage",
  "pollUpdateMessage", "keepInChatMessage", "pinInChatMessage", "encEventResponseMessage", "secretEncryptedMessage",
  "stickerSyncRmrMessage", "messageHistoryNotice", "messageHistoryBundle", "albumMessage", "placeholderMessage",
]);

/** Texte des messages « riches » (boutons, listes, invitations, événements…) ; sinon libellé générique. */
function richText(content) {
  const text = content.buttonsResponseMessage?.selectedDisplayText || content.templateButtonReplyMessage?.selectedDisplayText
    || content.listResponseMessage?.title || content.interactiveResponseMessage?.body?.text
    || content.buttonsMessage?.contentText || content.listMessage?.description
    || content.interactiveMessage?.body?.text || content.templateMessage?.hydratedTemplate?.hydratedContentText
    || content.templateMessage?.hydratedFourRowTemplate?.hydratedContentText;
  if (text) return text;
  if (content.groupInviteMessage) return `👥 Invitation au groupe ${content.groupInviteMessage.groupName || ""}`.trim();
  if (content.eventMessage) return `📅 Événement : ${content.eventMessage.name || ""}`.trim();
  if (content.productMessage) return `🛍️ Produit : ${content.productMessage.product?.title || ""}`.trim();
  if (content.orderMessage) return "🧾 Commande";
  if (content.requestPhoneNumberMessage) return "📞 Demande de numéro de téléphone";
  if (content.callLogMesssage || content.bcallMessage) return "📞 Appel";
  const kinds = Object.keys(content).filter((key) => !SILENT_CONTENT.has(key));
  return kinds.length ? `Message non pris en charge par Odoo (${kinds.join(", ")}) : voir sur le téléphone` : "";
}

/** Texte court d'un message (aperçu d'une réponse citée ou d'une modification). */
function messageText(message) {
  const content = unwrap(message || {});
  if (content.conversation) return content.conversation;
  if (content.extendedTextMessage?.text) return content.extendedTextMessage.text;
  for (const [key, kind] of Object.entries(MEDIA_KINDS)) {
    if (content[key]) return content[key].caption || { image: "📷 Photo", video: "🎥 Vidéo", audio: "🎤 Audio", document: `📄 ${content[key].fileName || "Document"}`, sticker: "Autocollant" }[kind];
  }
  if (content.locationMessage || content.liveLocationMessage) return "📍 Position";
  if (content.contactMessage) return `👤 ${content.contactMessage.displayName || "Contact"}`;
  if (content.contactsArrayMessage) return `👤 ${content.contactsArrayMessage.displayName || "Contacts"}`;
  const poll = pollOf(content);
  if (poll) return `📊 ${poll.name || "Sondage"}`;
  return "";
}

/** Sondage (les trois versions du format WhatsApp). */
function pollOf(content) {
  return content?.pollCreationMessage || content?.pollCreationMessageV2 || content?.pollCreationMessageV3 || null;
}

/** Numéros d'une carte de contact (vCard) : identifiant WhatsApp (waid) sinon chiffres du numéro. */
function vcardPhones(vcard) {
  const phones = [];
  for (const line of String(vcard || "").split(/\r?\n/)) {
    if (!/^(item\d+\.)?TEL/i.test(line)) continue;
    const waid = line.match(/waid=(\d+)/i)?.[1];
    const digits = waid || line.slice(line.lastIndexOf(":") + 1).replace(/\D/g, "");
    if (digits && !phones.includes(digits)) phones.push(digits);
  }
  return phones;
}

function vcardName(vcard) {
  return String(vcard || "").match(/^FN[^:]*:(.*)$/im)?.[1]?.trim() || "";
}

/** Contenu structuré d'un message : position, cartes de contact, sondage, aperçu de lien, mentions. */
function messageExtra(session, content, msg) {
  const extra = {};
  const location = content.locationMessage || content.liveLocationMessage;
  if (location) {
    extra.location = {
      lat: Number(location.degreesLatitude || 0), lng: Number(location.degreesLongitude || 0),
      name: location.name || "", address: location.address || "", url: location.url || "",
      live: Boolean(content.liveLocationMessage), thumb: b64(location.jpegThumbnail),
    };
  }
  const cards = content.contactsArrayMessage?.contacts || (content.contactMessage ? [content.contactMessage] : []);
  if (cards.length) {
    extra.contacts = cards.slice(0, 20).map((card) => ({
      name: card.displayName || vcardName(card.vcard) || "Contact", phones: vcardPhones(card.vcard),
    }));
  }
  const poll = pollOf(content);
  if (poll) {
    const options = (poll.options || []).map((option) => option.optionName || "");
    extra.poll = { name: poll.name || "", options, selectable: Number(poll.selectableOptionsCount || 0), votes: {} };
    // Historique : WhatsApp fournit les votes déjà déchiffrés.
    for (const update of msg?.pollUpdates || []) {
      const voter = update.pollUpdateMessageKey?.fromMe ? "me" : (update.pollUpdateMessageKey?.participantAlt
        || update.pollUpdateMessageKey?.participant || update.pollUpdateMessageKey?.remoteJid || "");
      if (voter) extra.poll.votes[voter] = pollSelection(options, update.vote?.selectedOptions);
    }
  }
  const text = content.extendedTextMessage;
  if (text && (text.title || text.canonicalUrl || text.matchedText) && (text.title || text.description)) {
    extra.link = {
      url: text.canonicalUrl || text.matchedText || "", title: text.title || "",
      description: text.description || "", thumb: b64(text.jpegThumbnail),
    };
  }
  const holder = Object.values(content || {}).find((value) => value && typeof value === "object" && value.contextInfo);
  const mentioned = holder?.contextInfo?.mentionedJid || [];
  if (mentioned.length) {
    extra.mentions = Object.fromEntries(mentioned.map((jid) => [phoneFromJid(jid), contactName(session.store, jid) || ""]));
  }
  return extra;
}

const optionHash = (name) => crypto.createHash("sha256").update(Buffer.from(name || "")).digest("hex");

/** Options choisies d'un vote (WhatsApp transmet l'empreinte SHA-256 du libellé). */
function pollSelection(options, hashes) {
  const byHash = Object.fromEntries(options.map((name) => [optionHash(name), name]));
  return (hashes || []).map((hash) => byHash[Buffer.from(hash).toString("hex")]).filter((name) => name !== undefined);
}

/** Contexte d'un message : réponse à un autre message, message transféré. */
function messageContext(content) {
  const holder = Object.values(content || {}).find((value) => value && typeof value === "object" && value.contextInfo);
  const context = holder?.contextInfo;
  if (!context) return {};
  return {
    quoted: context.stanzaId ? {
      id: context.stanzaId,
      participant: context.participant || "",
      text: messageText(context.quotedMessage).slice(0, 300),
    } : undefined,
    forwarded: Boolean(context.isForwarded),
    // Messages éphémères : durée en secondes réglée dans la discussion.
    expiration: context.expiration === undefined || context.expiration === null ? undefined : Number(context.expiration) || 0,
  };
}

/** Convertit un message Baileys en structure simple pour Odoo (sans le média). */
function simplify(session, msg, jid = msg.key?.remoteJid, { status = false } = {}) {
  if ((isIgnoredJid(jid) && !status) || !msg.message) return null;
  const content = unwrap(msg.message);
  if (content.protocolMessage || content.reactionMessage || content.senderKeyDistributionMessage && Object.keys(content).length === 1) return null;
  let type = "text";
  let text = content.conversation || content.extendedTextMessage?.text || "";
  let media = null;
  for (const [key, kind] of Object.entries(MEDIA_KINDS)) {
    if (content[key]) {
      type = kind;
      text = content[key].caption || "";
      media = {
        mimetype: content[key].mimetype || "application/octet-stream",
        filename: content[key].fileName || `${kind}-${msg.key.id}.${extensionOf(content[key].mimetype)}`,
        size: Number(content[key].fileLength || 0),
        // Message vocal (enregistré au micro) plutôt que fichier audio.
        ptt: Boolean(kind === "audio" && content[key].ptt),
        seconds: Number(content[key].seconds || 0),
      };
      break;
    }
  }
  const extra = messageExtra(session, content, msg);
  if (!media) {
    if (extra.location) { type = "location"; text = [extra.location.name, extra.location.address].filter(Boolean).join("\n"); }
    else if (extra.contacts) { type = "contact"; text = ""; }
    else if (extra.poll) { type = "poll"; text = extra.poll.name; }
    else if (!text) {
      text = richText(content);
      if (!text) return null;
      type = "other";
    }
  }
  const isGroup = jid.endsWith("@g.us");
  const participant = msg.key.participantAlt || msg.key.participant || msg.participant || "";
  const context = messageContext(content);
  return {
    quoted: context.quoted,
    forwarded: context.forwarded || undefined,
    extra: Object.keys(extra).length ? extra : undefined,
    expiration: context.expiration,
    id: msg.key.id,
    jid,
    phone: phoneFromJid(jid),
    is_group: isGroup,
    from_me: Boolean(msg.key.fromMe),
    // État de livraison d'un message envoyé (envoyé, distribué, lu), y compris dans l'historique.
    state: msg.key.fromMe ? (RECEIPT_STATES[num(msg.status)] || "sent") : undefined,
    timestamp: num(msg.messageTimestamp) || Math.floor(Date.now() / 1000),
    type,
    text,
    media,
    author: isGroup ? participant : "",
    author_name: msg.key.fromMe ? "" : (msg.pushName || contactName(session.store, participant || jid) || ""),
    push_name: msg.pushName || "",
  };
}

/** Référence WhatsApp d'un média (clé de chiffrement, chemin…), encodée pour pouvoir le
 * télécharger plus tard, par exemple pour les anciennes conversations importées dans Odoo. */
function mediaReference(simple, msg) {
  if (!simple.media || !msg?.message) return undefined;
  try {
    return Buffer.from(proto.Message.encode(msg.message).finish()).toString("base64");
  } catch (_) {
    return undefined;
  }
}

// Ordre des états de livraison : on ne revient jamais en arrière (lu ne redevient pas distribué).
const STATE_ORDER = { failed: 0, sent: 1, delivered: 2, read: 3 };

function rememberState(session, jid, id, state) {
  const entry = (session.store.messages[jid] || []).find((m) => m.id === id);
  if (entry && (STATE_ORDER[state] || 0) > (STATE_ORDER[entry.state] || 0)) entry.state = state;
}

function storeMessage(session, simple, rawKey, msg) {
  const list = session.store.messages[simple.jid] || (session.store.messages[simple.jid] = []);
  const raw = mediaReference(simple, msg);
  const existing = list.find((m) => m.id === simple.id);
  if (existing) {
    // Historique renvoyé par le téléphone : complète la référence du média si elle manquait.
    if (raw && !existing.raw) existing.raw = raw;
    if (simple.state && (STATE_ORDER[simple.state] || 0) > (STATE_ORDER[existing.state] || 0)) existing.state = simple.state;
  } else {
    list.push({ ...simple, key: rawKey, ...(raw ? { raw } : {}) });
    list.sort((a, b) => a.timestamp - b.timestamp);
    if (list.length > MAX_MESSAGES_PER_CHAT) list.splice(0, list.length - MAX_MESSAGES_PER_CHAT);
  }
  const chat = upsertChat(session, simple.jid, {
    timestamp: Math.max(session.store.chats[simple.jid]?.timestamp || 0, simple.timestamp),
    name: simple.is_group ? undefined : (!simple.from_me ? simple.push_name : undefined),
  });
  if (chat && !simple.is_group && !chat.name && simple.push_name && !simple.from_me) chat.name = simple.push_name;
  // Le pushName reste un nom secondaire : le nom affiché est celui du carnet du téléphone (phoneName).
  if (!simple.is_group && !simple.from_me && simple.push_name) {
    const contact = session.store.contacts[simple.jid] || (session.store.contacts[simple.jid] = { id: simple.jid });
    if (contact.notify !== simple.push_name) contact.notify = simple.push_name;
  }
}

/** Télécharge un média : { media } ou { error } (trop volumineux, expiré chez WhatsApp…). */
async function downloadMedia(session, msg, simple) {
  if (!simple.media) return { error: "Pas de fichier." };
  if (simple.media.size && simple.media.size > MAX_MEDIA_BYTES) {
    return { error: `Fichier trop volumineux (${Math.round(simple.media.size / 1048576)} Mo) : consultez-le sur le téléphone.` };
  }
  try {
    // reuploadRequest : si le lien a expiré, WhatsApp demande au téléphone de renvoyer le fichier.
    const buffer = await downloadMediaMessage(msg, "buffer", {}, { logger, reuploadRequest: session.socket.updateMediaMessage });
    if (buffer.length > MAX_MEDIA_BYTES) return { error: "Fichier trop volumineux : consultez-le sur le téléphone." };
    return { media: { ...simple.media, data: buffer.toString("base64") } };
  } catch (error) {
    console.error("Media download failed:", error.message);
    return { error: "Fichier expiré chez WhatsApp : consultez-le sur le téléphone." };
  }
}

/* ---------- Autocollants du compte WhatsApp ---------- */

/**
 * Les autocollants favoris arrivent par la synchronisation du compte (app state), que Baileys ne
 * traite pas : il les journalise comme « unprocessable update ». On intercepte ce journal pour les
 * mémoriser dans le magasin de la session.
 */
function stickerSyncLogger(session) {
  return new Proxy(logger, {
    get(target, prop) {
      if (prop === "debug") {
        return (obj, msg) => { if (msg === "unprocessable update") rememberStickerAction(session, obj?.syncAction); };
      }
      // Livraison des messages en attente à la connexion : journalisée pour suivre les blocages de réception.
      if (prop === "info") {
        return (obj, msg) => {
          const text = typeof obj === "string" ? `${obj} ${msg || ""}` : String(msg || "");
          if (/offline/i.test(text)) console.log(`Baileys (session ${session.id}) : ${text}`.slice(0, 300));
        };
      }
      // Erreurs et alertes de Baileys : journalisées (résumées), sinon un message perdu ne laisse aucune trace.
      if (prop === "error" || prop === "warn") {
        return (obj, msg) => {
          if (typeof obj === "string") [obj, msg] = [{}, obj];
          if (msg === "failed to decrypt message") noteDecryptFailure(session, obj);
          const detail = [obj?.err?.message || obj?.error?.message, obj?.author, obj?.key?.id || obj?.msgId]
            .filter(Boolean).join(" ");
          console.error(`Baileys ${prop} (session ${session.id}) : ${msg || ""} ${detail}`.slice(0, 300));
        };
      }
      if (prop === "child") return () => stickerSyncLogger(session);
      const value = target[prop];
      return typeof value === "function" ? value.bind(target) : value;
    },
  });
}

/* ---------- Auto-réparation du chiffrement ---------- */

// Une session Signal désynchronisée avec un appareil (« Bad MAC ») fait échouer tous ses messages,
// par exemple tous ceux écrits sur le téléphone du compte. Baileys tente de la recréer, mais efface
// l'adresse « numéro » alors que la session utilisée est rangée sous l'identifiant masqué (LID) :
// on efface la bonne. Le message suivant de cet appareil déclenche alors une demande de renvoi
// avec nos clés, et l'appareil rouvre une session neuve. Compteurs par compte, conservés entre
// deux reconnexions.
const DECRYPT_FAILURES_BEFORE_RESET = 2;
const DECRYPT_FAILURE_WINDOW_MS = 10 * 60 * 1000;
const DECRYPT_RESET_COOLDOWN_MS = 10 * 60 * 1000;
const decryptHealth = new Map();

function decryptHealthOf(id) {
  if (!decryptHealth.has(id)) {
    decryptHealth.set(id, { failures: 0, resets: 0, lastFailure: 0, lastReset: 0, devices: new Map(), lateDeliveries: 0, lastLateDelivery: 0, lastLag: 0,
      syncMisses: 0, receiveBlocked: false, newLoginAt: 0 });
  }
  return decryptHealth.get(id);
}

// Un message « en direct » livré très en retard signale une file d'attente WhatsApp engorgée
// pour cet appareil (constaté le 29/12 : messages livrés avec 23 h de retard, puis plus rien).
const LATE_DELIVERY_S = 10 * 60;

// À chaque connexion, WhatsApp livre les messages reçus pendant l'absence puis le signale (« offline »).
// Constaté le 29/12 : quand la file d'un appareil se bloque, ce signal n'arrive plus et plus aucun
// message n'est livré, alors que la connexion reste ouverte. Après une absence de signal, une
// reconnexion de vérification ; si le signal manque encore, la réception est déclarée bloquée :
// Odoo propose alors à l'utilisateur de relier le compte de nouveau (nouveau QR code).
const OFFLINE_SYNC_TIMEOUT_MS = 90 * 1000;
const OFFLINE_SYNC_RECHECK_MS = 2 * 60 * 1000;
// Juste après le scan du QR code, la première synchronisation peut être longue : pas de constat.
const NEW_LOGIN_GRACE_MS = 10 * 60 * 1000;

// Cause du blocage (29/12) : WhatsApp livre les messages en attente PAR LOTS, un lot par demande
// « offline_batch », et retient tout le reste — messages en direct compris — jusqu'à la demande
// suivante. Baileys 7.0.0-rc14 ne demande que le premier lot : un compte qui accumule plus de 100
// éléments en attente (statuts, accusés, notifications de groupes…) ne reçoit plus jamais rien.
// Comme WhatsApp Web (et Baileys 7.3), on redemande un lot dès que le précédent est arrivé.
const OFFLINE_BATCH_SIZE = 100;
const OFFLINE_BATCH_DEBOUNCE_MS = 100;

function installOfflineCatchUp(session, socket) {
  let active = false;
  let received = 0;
  let batches = 0;
  let timer = null;
  const stop = () => { active = false; received = 0; clearTimeout(timer); };
  const request = () => {
    if (!active || session.socket !== socket) return stop();
    received = 0;
    batches += 1;
    Promise.resolve()
      .then(() => socket.sendNode({ tag: "ib", attrs: {}, content: [{ tag: "offline_batch", attrs: { count: String(OFFLINE_BATCH_SIZE) } }] }))
      .catch((error) => {
        console.error(`Session ${session.id} : demande du lot suivant impossible : ${error.message}`);
        if (active) { clearTimeout(timer); timer = setTimeout(request, 1000); }
      });
  };
  // Baileys demande lui-même le premier lot à la réception de l'annonce.
  socket.ws.on("CB:ib,,offline_preview", () => { stop(); active = true; batches = 1; });
  socket.ws.on("CB:ib,,offline", () => {
    if (batches > 1) console.log(`Session ${session.id} : messages en attente reçus en ${batches} lots`);
    stop();
  });
  socket.ws.on("frame", (frame) => {
    if (!active || frame instanceof Uint8Array || frame?.attrs?.offline === undefined) return;
    received += 1;
    clearTimeout(timer);
    timer = setTimeout(() => { if (active && received) request(); }, OFFLINE_BATCH_DEBOUNCE_MS);
  });
  socket.ws.on("close", stop);
}

function offlineSyncDone(session) {
  const health = decryptHealthOf(session.id);
  health.syncMisses = 0;
  if (health.receiveBlocked) {
    health.receiveBlocked = false;
    console.log(`Session ${session.id} : réception rétablie`);
    notify(session, "/status", { status: session.status, receive_blocked: false });
  }
}

function offlineSyncMissing(session, socket) {
  if (session.socket !== socket || session.status !== "connected") return;
  const health = decryptHealthOf(session.id);
  if (Date.now() - health.newLoginAt < NEW_LOGIN_GRACE_MS) return;
  health.syncMisses += 1;
  console.error(`Session ${session.id} : WhatsApp n'a pas terminé la livraison des messages en attente (${health.syncMisses} fois de suite)`);
  if (health.syncMisses === 1) {
    setTimeout(() => {
      if (session.socket !== socket || session.status !== "connected") return;
      console.error(`Session ${session.id} : reconnexion de vérification de la réception`);
      try { socket.end(new Error("vérification de la réception")); } catch (_) { /* déjà fermée */ }
    }, OFFLINE_SYNC_RECHECK_MS);
    return;
  }
  if (!health.receiveBlocked) {
    health.receiveBlocked = true;
    console.error(`Session ${session.id} : réception bloquée, le compte doit être relié de nouveau (nouveau QR code)`);
    notify(session, "/status", { status: "connected", receive_blocked: true });
  }
}

function noteDeliveryLag(session, simple) {
  const lag = Math.round(Date.now() / 1000) - (simple.timestamp || 0);
  if (!simple.timestamp || lag < LATE_DELIVERY_S) return;
  const health = decryptHealthOf(session.id);
  health.lateDeliveries += 1;
  health.lastLateDelivery = Date.now();
  health.lastLag = lag;
  console.error(`Session ${session.id} : message ${simple.id} livré avec ${Math.round(lag / 60)} min de retard (file WhatsApp engorgée ? rescanner le QR si cela se répète)`);
}

function noteDecryptFailure(session, context) {
  const author = context?.author;
  const reason = String(context?.err?.message || context?.err || "");
  // Groupes (skmsg) : clé d'expéditeur, redistribuée par WhatsApp. Seules les sessions
  // existantes mais désynchronisées sont concernées.
  if (!author || context?.messageType === "skmsg" || !/Bad MAC|No matching sessions/i.test(reason)) return;
  const health = decryptHealthOf(session.id);
  const now = Date.now();
  health.failures += 1;
  health.lastFailure = now;
  let device = health.devices.get(author);
  if (!device || now - device.first > DECRYPT_FAILURE_WINDOW_MS) {
    device = { first: now, count: 0, resetAt: device?.resetAt || 0 };
    health.devices.set(author, device);
  }
  device.count += 1;
  if (device.count < DECRYPT_FAILURES_BEFORE_RESET || now - device.resetAt < DECRYPT_RESET_COOLDOWN_MS) return;
  device.resetAt = now;
  device.count = 0;
  // Hors du traitement du message en cours, qui tient encore la session Signal.
  setTimeout(() => {
    resetSignalSession(session, author, reason).catch((error) => {
      console.error(`Session ${session.id} : réinitialisation du chiffrement avec ${author} impossible : ${error.message}`);
    });
  }, 1000);
}

async function resetSignalSession(session, author, reason) {
  const repository = session.socket?.signalRepository;
  if (!repository) return;
  const jid = author.endsWith("@lid") ? author : (await repository.lidMapping?.getLIDForPN?.(author)) || author;
  await repository.deleteSession([jid]);
  const health = decryptHealthOf(session.id);
  health.resets += 1;
  health.lastReset = Date.now();
  console.error(`Session ${session.id} : chiffrement désynchronisé avec ${jid} (${reason}), session réinitialisée`);
}

const b64 = (value) => (value ? Buffer.from(value).toString("base64") : "");

function rememberStickerAction(session, mutation) {
  const action = mutation?.syncAction?.value?.stickerAction;
  if (!action) return;
  const key = b64(action.fileEncSha256) || mutation.index?.[1];
  if (!key) return;
  const favorites = session.store.favoriteStickers || (session.store.favoriteStickers = {});
  if (action.isFavorite === false) {
    delete favorites[key];
  } else if (action.mediaKey && (action.directPath || action.url)) {
    favorites[key] = {
      url: action.url || "", directPath: action.directPath || "", mediaKey: b64(action.mediaKey),
      mimetype: action.mimetype || "image/webp", lottie: Boolean(action.isLottie),
      timestamp: num(mutation.syncAction.timestamp) || Date.now(),
    };
  }
  scheduleSave(session);
}

// Autocollants téléchargés par appel : la bibliothèque se complète au fil des ouvertures du panneau.
const STICKERS_PER_REQUEST = 12;
const MAX_ACCOUNT_STICKERS = 96;

/** Autocollants du compte, les plus récents d'abord : favoris puis autocollants des discussions. */
function accountStickers(session) {
  const favorites = Object.entries(session.store.favoriteStickers || {})
    .filter(([, sticker]) => !sticker.lottie)
    .sort((a, b) => b[1].timestamp - a[1].timestamp)
    .map(([key, sticker]) => ({ key, favorite: true, sticker }));
  const received = [];
  for (const list of Object.values(session.store.messages || {})) {
    for (const entry of list) {
      if (entry.type !== "sticker" || !entry.raw) continue;
      let message;
      try { message = proto.Message.decode(Buffer.from(entry.raw, "base64")); } catch (_) { continue; }
      const sticker = message.stickerMessage;
      if (!sticker?.mediaKey || sticker.isLottie) continue;
      received.push({ key: b64(sticker.fileEncSha256) || entry.id, favorite: false, entry, message, timestamp: entry.timestamp });
    }
  }
  received.sort((a, b) => b.timestamp - a.timestamp);
  const seen = new Set();
  return [...favorites, ...received].filter((item) => !seen.has(item.key) && seen.add(item.key)).slice(0, MAX_ACCOUNT_STICKERS);
}

async function downloadSticker(session, item) {
  if (item.entry) {
    const result = await downloadMedia(session, { key: item.entry.key, message: item.message }, item.entry);
    return result.media?.data || null;
  }
  const { sticker } = item;
  const stream = await downloadContentFromMessage(
    { url: sticker.url, directPath: sticker.directPath, mediaKey: Buffer.from(sticker.mediaKey, "base64") }, "sticker",
  );
  const chunks = [];
  for await (const chunk of stream) chunks.push(chunk);
  return Buffer.concat(chunks).toString("base64");
}

async function mediaPayload(session, msg, simple) {
  const result = await downloadMedia(session, msg, simple);
  // Échec : Odoo garde la description du média et réessaiera plus tard.
  return result.media || (simple.media ? { ...simple.media, data: null } : null);
}

function chatPayload(session, chat) {
  return {
    jid: chat.jid,
    phone: phoneFromJid(chat.jid),
    // Même nom que le téléphone : carnet d'adresses ou nom du groupe ; vide = Odoo affiche le numéro.
    name: phoneName(session, chat.jid),
    push_name: chat.jid.endsWith("@g.us") ? "" : pushName(session, chat.jid),
    name_synced: true,
    is_group: chat.jid.endsWith("@g.us"),
    timestamp: chat.timestamp || 0,
    pinned: chat.pinned || 0,
    archived: Boolean(chat.archived),
    unread: chat.unread || 0,
    mute_until: chat.mute || 0,
    marked_unread: Boolean(chat.markedUnread),
    ephemeral: chat.ephemeral || 0,
    labels: chat.labels || [],
  };
}

/* ---------- Session WhatsApp ---------- */

/** Une session appartient à une seule base : une copie (TEST) de la base PROD a les mêmes comptes et
 * détournerait sinon les messages. Pour changer de base, supprimer la session (Reconnecter). */
function assertSameDb(id, current, requested) {
  if (current && requested && current !== requested) {
    throw new Error(`La session WhatsApp ${id} est déjà liée à la base ${current} : refusé pour ${requested}.`);
  }
}

async function startSession(id, callbackUrl, secret, db) {
  if (sessions.has(id)) {
    const existing = sessions.get(id);
    assertSameDb(id, existing.db, db);
    const changed = (callbackUrl && callbackUrl !== existing.callbackUrl) || (secret && secret !== existing.secret)
      || (db && db !== existing.db);
    existing.callbackUrl = callbackUrl || existing.callbackUrl;
    existing.secret = secret || existing.secret;
    existing.db = db || existing.db;
    if (changed) {
      existing.cookie = undefined;
      await fs.writeFile(path.join(baseDir, id, "odoo.json"), JSON.stringify({
        callbackUrl: existing.callbackUrl, secret: existing.secret, db: existing.db,
      }), { mode: 0o600 });
    }
    return existing;
  }
  try {
    assertSameDb(id, JSON.parse(await fs.readFile(path.join(baseDir, id, "odoo.json"), "utf8")).db, db);
  } catch (error) {
    if (error.code !== "ENOENT" && !(error instanceof SyntaxError)) throw error;
  }
  await fs.mkdir(path.join(baseDir, id), { recursive: true });
  // Mémorise l'adresse de rappel d'Odoo (et sa base) pour reprendre la session au redémarrage du connecteur.
  if (callbackUrl && secret) {
    await fs.writeFile(path.join(baseDir, id, "odoo.json"), JSON.stringify({ callbackUrl, secret, db }), { mode: 0o600 });
  }
  const { state, saveCreds } = await useMultiFileAuthState(path.join(baseDir, id));
  const session = {
    id, callbackUrl, secret, db, status: "waiting_qr", qr: null, socket: null, waiters: [],
    store: await loadStore(id), saveTimer: null, sentByOdoo: new Set(), sentCache: new Map(),
  };
  const flushWaiters = () => session.waiters.splice(0).forEach((resolve) => resolve());
  const version = await currentWaVersion();
  const socket = makeWASocket({
    auth: state, printQRInTerminal: false, logger: stickerSyncLogger(session),
    ...(version ? { version } : {}),
    browser: ["PrimeTech Odoo", "Chrome", "1.0"],
    // Valeur par défaut de Baileys, rendue explicite : les messages écrits sur le téléphone
    // arrivent aussi dans messages.upsert (fromMe), à condition d'être déchiffrés.
    emitOwnEvents: true,
    // Récupère l'historique des discussions lors de l'association du téléphone.
    syncFullHistory: true,
    markOnlineOnConnect: false,
    // Each account keeps its own WebSocket alive.  Do not rely on incoming
    // messages for this: a quiet account is a normal, healthy account.
    keepAliveIntervalMs: 25_000,
    // Renvoi d'un message que le destinataire n'a pas pu déchiffrer.
    getMessage: async (key) => session.sentCache.get(key.id),
    msgRetryCounterCache: memoryCache(),
  });
  session.socket = socket; sessions.set(id, session);
  installOfflineCatchUp(session, socket);
  startWatchdog(session, socket);
  socket.ev.on("creds.update", saveCreds);

  socket.ev.on("connection.update", async ({ connection, qr, lastDisconnect, receivedPendingNotifications, isNewLogin }) => {
    if (isNewLogin) decryptHealthOf(id).newLoginAt = Date.now();
    if (receivedPendingNotifications === true) {
      clearTimeout(session.offlineSyncTimer);
      offlineSyncDone(session);
    }
    if (qr) { session.status = "waiting_qr"; session.qr = (await QRCode.toDataURL(qr)).split(",")[1]; flushWaiters(); await notify(session, "/status", { status: session.status, qr: session.qr }); }
    if (connection === "open") {
      console.log(`Session ${id} connectée`);
      session.connectedAt = session.lastActivity = session.lastIncoming = Date.now();
      clearTimeout(session.offlineSyncTimer);
      session.offlineSyncTimer = setTimeout(() => offlineSyncMissing(session, socket), OFFLINE_SYNC_TIMEOUT_MS);
      // Les abonnements de présence ne survivent pas à une reconnexion : on les refait.
      setTimeout(() => applyPresenceTracking(session).catch(() => {}), 3000);
      session.status = "connected"; session.qr = null; flushWaiters(); await notify(session, "/status", { status: session.status });
    }
    if (connection === "close") {
      clearInterval(session.watchdog);
      clearTimeout(session.offlineSyncTimer);
      const reason = lastDisconnect?.error?.output?.statusCode;
      console.error(`WhatsApp session ${id} closed (${reason}): ${lastDisconnect?.error?.message || ""}`);
      if (reason === 405) await currentWaVersion(true);
      // Baileys ferme fréquemment la première socket (notamment avec le code
      // 515) pour demander sa recréation. Dans ce cas, on relance la session
      // au lieu d'afficher prématurément « Déconnecté » dans Odoo.
      if (!session.closing && reason !== DisconnectReason.loggedOut) {
        session.status = "waiting_qr";
        await notify(session, "/status", { status: session.status, qr: session.qr });
        sessions.delete(id);
        setTimeout(() => {
          // La base doit suivre : sans elle, tous les rappels vers une instance multi-bases répondent 404.
          startSession(id, session.callbackUrl, session.secret, session.db).catch((error) => console.error("WhatsApp reconnect failed:", error));
        }, 1000);
      } else {
        session.status = "disconnected";
        session.qr = null;
        await notify(session, "/status", { status: session.status });
      }
    }
  });

  // Historique reçu lors de l'association : discussions, contacts et messages récents.
  socket.ev.on("messaging-history.set", async ({ chats = [], contacts = [], messages = [] }) => {
    const historyJids = new Set();
    for (const contact of contacts) session.store.contacts[contact.id] = { ...session.store.contacts[contact.id], ...contact };
    session.nameIndex = null;
    for (const chat of chats) {
      upsertChat(session, await toPnJid(session, chat.id, chat.pnJid), {
        name: chat.name || chat.subject,
        timestamp: num(chat.conversationTimestamp),
        pinned: num(chat.pinned),
        archived: Boolean(chat.archived),
        unread: chat.unreadCount || 0,
        ephemeral: num(chat.ephemeralExpiration) || undefined,
      });
    }
    for (const msg of messages) {
      const jid = await toPnJid(session, msg.key?.remoteJid, msg.key?.remoteJidAlt || msg.key?.senderPn);
      const simple = simplify(session, msg, jid);
      if (simple) {
        rememberPoll(session, msg, simple);
        storeMessage(session, simple, msg.key, msg);
        historyJids.add(simple.jid);
        const pages = session.historyPages || (session.historyPages = {});
        const page = pages[simple.jid] || (pages[simple.jid] = []);
        if (!page.some((entry) => entry.id === simple.id)) page.push(simple);
      }
    }
    scheduleSave(session);
    await notify(session, "/history", { chats: chats.length, messages: messages.length, jids: [...historyJids] });
  });

  socket.ev.on("contacts.upsert", (contacts) => {
    for (const contact of contacts) {
      session.store.contacts[contact.id] = { ...session.store.contacts[contact.id], ...contact };
      if (contact.phoneNumber) session.store.contacts[jidNormalizedUser(contact.phoneNumber)] = { ...session.store.contacts[contact.id] };
      if (session.store.chats[contact.id] && !session.store.chats[contact.id].name) session.store.chats[contact.id].name = contactName(session.store, contact.id);
    }
    session.nameIndex = null; // contact enregistré, renommé ou supprimé sur le téléphone
    scheduleSave(session);
  });
  socket.ev.on("contacts.update", (updates) => {
    for (const update of updates) session.store.contacts[update.id] = { ...session.store.contacts[update.id], ...update };
    session.nameIndex = null;
    scheduleSave(session);
  });
  socket.ev.on("chats.upsert", async (chats) => {
    for (const chat of chats) upsertChat(session, await toPnJid(session, chat.id, chat.pnJid), { name: chat.name || chat.subject, timestamp: num(chat.conversationTimestamp), unread: chat.unreadCount || 0, pinned: num(chat.pinned), archived: Boolean(chat.archived) });
    scheduleSave(session);
  });
  socket.ev.on("chats.update", async (updates) => {
    for (const update of updates) {
      const chat = session.store.chats[await toPnJid(session, update.id)];
      if (!chat) continue;
      if (update.unreadCount !== undefined && update.unreadCount !== null) {
        const wasUnread = (chat.unread || 0) > 0;
        chat.unread = update.unreadCount;
        // Lu sur le téléphone : Odoo retire les badges chez tous les utilisateurs.
        if (wasUnread && update.unreadCount === 0) await notify(session, "/read", { jid: chat.jid });
      }
      if (update.name) chat.name = update.name;
      // Épinglage, archivage et activité, pour reproduire l'ordre de WhatsApp.
      if ('pinned' in update) chat.pinned = num(update.pinned);
      if ('archived' in update) chat.archived = Boolean(update.archived);
      // Sourdine et « marquer comme non lu » faits sur le téléphone
      if ('muteEndTime' in update) {
        const end = num(update.muteEndTime) || 0; // millisecondes (-1 = toujours)
        chat.mute = end > 1e12 ? Math.floor(end / 1000) : end;
      }
      if ('markedAsUnread' in update) chat.markedUnread = Boolean(update.markedAsUnread);
      if ('ephemeralExpiration' in update) chat.ephemeral = num(update.ephemeralExpiration) || 0;
      if (update.conversationTimestamp) chat.timestamp = Math.max(chat.timestamp || 0, num(update.conversationTimestamp));
    }
    scheduleSave(session);
  });
  socket.ev.on("groups.update", (updates) => {
    for (const update of updates) if (update.subject) upsertChat(session, update.id, { name: update.subject });
    scheduleSave(session);
  });

  // Accusés d'envoi, de réception et de lecture des messages envoyés.
  // L'état est aussi mémorisé dans l'historique du connecteur : un message importé plus tard dans
  // Odoo (ancienne conversation) arrive avec son dernier état connu.
  const receiptUpdate = async (key, state) => {
    if (!key?.id || !state) return;
    const jid = await toPnJid(session, key.remoteJid, key.remoteJidAlt);
    rememberState(session, jid, key.id, state);
    console.log(`Accusé ${state} (session ${id}) ${jid} ${key.id}`);
    await notify(session, "/receipt", { id: key.id, jid, state });
  };
  socket.ev.on("messages.update", async (updates) => {
    for (const { key, update } of updates) {
      if (key?.id && (update?.messageStubType === proto.WebMessageInfo.StubType.REVOKE)) {
        await notify(session, "/event", { kind: "revoke", jid: await toPnJid(session, key.remoteJid, key.remoteJidAlt), id: key.id });
        continue;
      }
      const edited = update?.message?.editedMessage?.message || update?.message?.protocolMessage?.editedMessage;
      if (key?.id && edited) {
        await notify(session, "/event", { kind: "edit", jid: await toPnJid(session, key.remoteJid, key.remoteJidAlt), id: key.id, text: messageText(edited) });
        continue;
      }
      // Receipt keys supplied by WhatsApp do not consistently carry fromMe
      // (notably after a companion-device sync). Odoo still restricts the
      // update to an outgoing message of this exact account and message id.
      if (update?.status === undefined || update?.status === null) continue;
      const state = RECEIPT_STATES[update.status];
      if (state) await receiptUpdate(key, state);
    }
    scheduleSave(session);
  });
  socket.ev.on("message-receipt.update", async (receipts) => {
    for (const { key, receipt } of receipts) {
      const state = receipt?.readTimestamp || receipt?.playedTimestamp ? "read" : receipt?.receiptTimestamp ? "delivered" : null;
      if (state) await receiptUpdate(key, state);
    }
    scheduleSave(session);
  });

  // Réactions, suppressions et modifications : transmises à Odoo comme événements sur un message existant.
  const authorOf = (msg) => msg.key?.fromMe ? "me" : (msg.key?.participantAlt || msg.key?.participant || msg.key?.remoteJid || "");
  const messageEvent = async (msg, jid) => {
    const content = unwrap(msg.message || {});
    const reaction = content.reactionMessage;
    if (reaction?.key?.id) {
      await notify(session, "/event", { kind: "reaction", jid, id: reaction.key.id, emoji: reaction.text || "",
        author: authorOf(msg), author_name: msg.key.fromMe ? "" : (msg.pushName || "") });
      return true;
    }
    const pollUpdate = content.pollUpdateMessage;
    if (pollUpdate?.pollCreationMessageKey?.id) {
      await pollVoteEvent(session, msg, jid, pollUpdate);
      return true;
    }
    const protocol = content.protocolMessage;
    if (protocol?.type === proto.Message.ProtocolMessage.Type.EPHEMERAL_SETTING) {
      const seconds = Number(protocol.ephemeralExpiration || 0);
      const chat = upsertChat(session, jid, {});
      if (chat) chat.ephemeral = seconds;
      await notify(session, "/event", { kind: "ephemeral", jid, seconds, author: authorOf(msg) });
      return true;
    }
    if (protocol?.key?.id && protocol.type === proto.Message.ProtocolMessage.Type.REVOKE) {
      await notify(session, "/event", { kind: "revoke", jid, id: protocol.key.id });
      return true;
    }
    if (protocol?.key?.id && protocol.editedMessage) {
      const text = messageText(protocol.editedMessage);
      const entry = (session.store.messages[jid] || []).find((m) => m.id === protocol.key.id);
      if (entry) entry.text = text;
      await notify(session, "/event", { kind: "edit", jid, id: protocol.key.id, text });
      return true;
    }
    return Boolean(protocol);
  };
  socket.ev.on("messages.reaction", async (reactions) => {
    for (const { key, reaction } of reactions) {
      if (!key?.id) continue;
      const jid = await toPnJid(session, key.remoteJid, key.remoteJidAlt);
      const author = reaction?.key?.fromMe ? "me" : (reaction?.key?.participantAlt || reaction?.key?.participant || reaction?.key?.remoteJid || "");
      await notify(session, "/event", { kind: "reaction", jid, id: key.id, emoji: reaction?.text || "", author });
    }
  });
  // Étiquettes WhatsApp Business : création, modification et association aux discussions.
  socket.ev.on("labels.edit", async (label) => {
    if (!label?.id) return;
    session.store.labels = session.store.labels || {};
    if (label.deleted) delete session.store.labels[label.id];
    else session.store.labels[label.id] = { id: label.id, name: label.name || "", color: Number(label.color || 0), predefined: label.predefinedId || "" };
    scheduleSave(session);
    await notify(session, "/event", { kind: "label", label: { ...label, color: Number(label.color || 0) } });
  });
  socket.ev.on("labels.association", async ({ association, type }) => {
    if (!association?.chatId || association.type !== "label_jid") return;
    const jid = await toPnJid(session, association.chatId);
    const chat = upsertChat(session, jid, {});
    if (!chat) return;
    const labels = new Set(chat.labels || []);
    if (type === "add") labels.add(association.labelId); else labels.delete(association.labelId);
    chat.labels = [...labels];
    scheduleSave(session);
    await notify(session, "/event", { kind: "label_assoc", jid, label_id: association.labelId, type });
  });

  // Présence du contact : « en ligne », « écrit… », « enregistre un vocal… », dernière connexion.
  socket.ev.on("presence.update", async ({ id, presences }) => {
    const jid = await toPnJid(session, id);
    for (const [participant, presence] of Object.entries(presences || {})) {
      await notify(session, "/event", { kind: "presence", jid, participant, state: presence.lastKnownPresence || "",
        last_seen: num(presence.lastSeen) || 0 });
    }
  });

  // Messages en direct : reçus et envoyés (y compris depuis le téléphone).
  socket.ev.on("messages.upsert", async ({ messages, type }) => {
    for (const msg of messages) {
      if (msg.key?.fromMe) rememberSent(session, msg);
      if (msg.key?.remoteJid === "status@broadcast") {
        // Un statut en erreur ne doit pas faire perdre les messages suivants du même lot.
        if (type === "notify" || type === "append") {
          try { await statusEvent(session, msg); } catch (error) { console.error(`Statut ${msg.key?.id} non transmis : ${error.message}`); }
        }
        continue;
      }
      const jid = await toPnJid(session, msg.key?.remoteJid, msg.key?.remoteJidAlt || msg.key?.senderPn);
      // Journal : messages reçus en direct et messages que WhatsApp n'a pas pu déchiffrer
      // (Baileys redemande alors le message à l'expéditeur ; s'il n'arrive jamais, il manque dans Odoo).
      if ((type === "notify" || type === "append") && !msg.message && msg.messageStubType === proto.WebMessageInfo.StubType.CIPHERTEXT) {
        console.error(`Message indéchiffrable (session ${id}) ${jid} ${msg.key?.id} : ${(msg.messageStubParameters || []).join(" ")}`);
      } else if (type === "notify" && !msg.key?.fromMe) {
        console.log(`Message reçu (session ${id}) ${jid} ${msg.key?.id}`);
      }
      if (type === "notify" || type === "append") {
        try {
          if (await messageEvent(msg, jid)) continue;
        } catch (error) {
          console.error(`Événement ${msg.key?.id} non transmis : ${error.message}`);
          continue;
        }
      }
      const simple = simplify(session, msg, jid);
      if (!simple) {
        if (type === "notify" && msg.message) {
          console.log(`Message sans contenu affichable (session ${id}) ${jid} ${msg.key?.id} : ${Object.keys(unwrap(msg.message)).join(", ")}`);
        }
        continue;
      }
      session.lastIncoming = Date.now();
      if (type === "notify") noteDeliveryLag(session, simple);
      rememberPoll(session, msg, simple);
      if (simple.expiration !== undefined && session.store.chats[simple.jid]) session.store.chats[simple.jid].ephemeral = simple.expiration;
      if (simple.is_group && !session.store.chats[simple.jid]?.name) {
        try { const meta = await socket.groupMetadata(simple.jid); upsertChat(session, simple.jid, { name: meta.subject }); } catch (_) { /* groupe inaccessible */ }
      }
      storeMessage(session, simple, msg.key, msg);
      if (type !== "notify" && type !== "append") continue;
      // Message envoyé depuis Odoo : déjà enregistré par Odoo, on ne le renvoie pas.
      if (simple.from_me && session.sentByOdoo.delete(simple.id)) continue;
      if (!simple.from_me && type === "notify") session.store.chats[simple.jid].unread = (session.store.chats[simple.jid].unread || 0) + 1;
      const media = await mediaPayload(session, msg, simple);
      await notify(session, "/message", {
        phone: simple.phone, chat: chatPayload(session, session.store.chats[simple.jid]),
        message: { ...simple, media },
      });
    }
    scheduleSave(session);
  });
  return session;
}

/* ---------- Chien de garde de la connexion ---------- */

// Sans aucun événement de WhatsApp pendant ce délai, on vérifie que la connexion répond encore.
const WATCHDOG_IDLE_MS = 4 * 60 * 1000;
const WATCHDOG_PING_TIMEOUT_MS = 20 * 1000;

function startWatchdog(session, socket) {
  session.lastActivity = session.lastIncoming = session.connectedAt = Date.now();
  // Tout événement de WhatsApp prouve que la connexion vit.
  socket.ev.process(() => { session.lastActivity = Date.now(); });
  clearInterval(session.watchdog);
  session.watchdog = setInterval(async () => {
    if (session.socket !== socket || session.status !== "connected" || session.checking) return;
    const now = Date.now();
    const restart = (why) => {
      console.error(`Session ${session.id} : ${why}, reconnexion`);
      clearInterval(session.watchdog);
      try { socket.end(new Error(why)); } catch (_) { /* déjà fermée */ }
    };
    if (now - session.lastActivity < WATCHDOG_IDLE_MS) return;
    session.checking = true;
    try {
      await socket.query({
        tag: "iq", attrs: { id: socket.generateMessageTag(), to: "s.whatsapp.net", type: "get", xmlns: "w:p" },
        content: [{ tag: "ping", attrs: {} }],
      }, WATCHDOG_PING_TIMEOUT_MS);
      session.lastActivity = Date.now();
    } catch (error) {
      restart(`connexion muette (${error.message})`);
    } finally {
      session.checking = false;
    }
  }, 60 * 1000);
}

function connectedSession(id) {
  const s = sessions.get(id);
  if (!s || s.status !== "connected") throw Error("WhatsApp Web n'est pas connecté");
  return s;
}

function targetJid(body) {
  if (body.jid) return jidNormalizedUser(body.jid) || body.jid;
  return `${String(body.to).replace(/\D/g, "")}@s.whatsapp.net`;
}

/** Vérifie que le numéro possède un compte WhatsApp (sinon l'envoi « réussit » sans jamais arriver). */
async function resolveJid(session, body) {
  const jid = targetJid(body);
  if (!jid.endsWith("@s.whatsapp.net")) return jid; // groupe ou identifiant masqué : déjà connu de WhatsApp
  const [result] = await session.socket.onWhatsApp(jid);
  if (!result?.exists) {
    throw Error(`Le numéro +${phoneFromJid(jid)} n'a pas de compte WhatsApp. Vérifiez l'indicatif du pays (ex. 237 pour le Cameroun).`);
  }
  return result.jid || jid;
}

/* ---------- API utilisée par Odoo (écoute uniquement sur 127.0.0.1) ---------- */

// Empreinte des fichiers du connecteur : Odoo la compare à celle du module pour détecter
// un connecteur à mettre à jour (même calcul côté Python : sha256(server.js + package.json)).
const here = path.dirname(fileURLToPath(import.meta.url));
const BRIDGE_VERSION = crypto.createHash("sha256")
  .update(readFileSync(path.join(here, "server.js")))
  .update(readFileSync(path.join(here, "package.json")))
  .digest("hex").slice(0, 12);

app.get("/health", (req, res) => {
  res.json({ ok: true, version: BRIDGE_VERSION, node: process.version, sessions: sessions.size });
});

/** Vérifie que le connecteur joint bien Odoo à l'adresse de rappel (messages reçus, QR code…). */
app.post("/check-callback", async (req, res) => {
  try {
    const response = await fetch(req.body.url, { signal: AbortSignal.timeout(10000) });
    res.json({ ok: response.ok, status: response.status });
  } catch (error) {
    res.json({ ok: false, error: error.cause?.code || error.message });
  }
});

app.post("/sessions/start", async (req, res) => {
  try {
    const s = await startSession(req.body.session_id, req.body.callback_url, req.body.secret, req.body.db);
    if (!s.qr && s.status !== "connected") {
      await Promise.race([new Promise((resolve) => s.waiters.push(resolve)), new Promise((resolve) => setTimeout(resolve, 8000))]);
    }
    res.json({ status: s.status, qr: s.qr });
  } catch (e) { res.status(500).json({ error: e.message }); }
});
app.get("/sessions/:id", (req, res) => {
  const s = sessions.get(req.params.id);
  if (!s) return res.json({ status: "disconnected" });
  const ago = (value) => (value ? Math.round((Date.now() - value) / 1000) : null);
  const health = decryptHealthOf(s.id);
  res.json({ status: s.status, qr: s.qr, db: s.db || null, last_activity_s: ago(s.lastActivity), last_message_s: ago(s.lastIncoming), connected_s: ago(s.connectedAt),
    decrypt_failures: health.failures, decrypt_resets: health.resets, last_decrypt_failure_s: ago(health.lastFailure), last_decrypt_reset_s: ago(health.lastReset),
    late_deliveries: health.lateDeliveries, last_late_delivery_s: ago(health.lastLateDelivery), last_late_delivery_lag_s: health.lastLag || null,
    receive_blocked: health.receiveBlocked, offline_sync_misses: health.syncMisses });
});
// Diagnostic : appareils associés à un numéro selon WhatsApp (sans cache). Un compte dont l'appareil
// « Odoo » n'apparaît plus pour son propre numéro ne reçoit plus rien : il faut rescanner le QR.
app.get("/sessions/:id/devices", async (req, res) => {
  try {
    const s = connectedSession(req.params.id);
    const jid = req.query.jid ? targetJid({ jid: String(req.query.jid) }) : jidNormalizedUser(s.socket.user.id);
    const devices = await s.socket.getUSyncDevices([jid], false, false);
    res.json({ jid, me: s.socket.user, devices });
  } catch (error) {
    res.status(500).json({ error: error.message });
  }
});
app.delete("/sessions/:id", async (req, res) => {
  const session = sessions.get(req.params.id);
  if (session) {
    session.closing = true;
    clearTimeout(session.saveTimer);
    try { await session.socket?.logout?.(); } catch (_) { /* déjà déconnecté */ }
    try { session.socket?.end?.(new Error("Session closed from Odoo")); } catch (_) { /* socket already closed */ }
    sessions.delete(req.params.id);
  }
  // Nouvelle liaison à venir : les constats de l'ancienne (blocage, échecs) ne la concernent pas.
  decryptHealth.delete(req.params.id);
  await fs.rm(path.join(baseDir, req.params.id), { recursive: true, force: true });
  res.json({ status: "disconnected" });
});

// Liste des discussions du compte connecté (les plus récentes d'abord).
app.get("/sessions/:id/chats", (req, res) => {
  const s = sessions.get(req.params.id);
  if (!s) return res.json({ chats: [] });
  const limit = Math.min(Number(req.query.limit) || 300, 1000);
  const chats = Object.values(s.store.chats)
    .filter((chat) => !isIgnoredJid(chat.jid))
    .sort((a, b) => (b.timestamp || 0) - (a.timestamp || 0))
    .slice(0, limit)
    .map((chat) => chatPayload(s, chat));
  res.json({ chats });
});

// Noms affichés par le téléphone pour toutes les discussions (synchronisation des noms dans Odoo).
app.get("/sessions/:id/names", (req, res) => {
  const s = sessions.get(req.params.id);
  if (!s) return res.json({ names: [] });
  const names = Object.values(s.store.chats)
    .filter((chat) => !isIgnoredJid(chat.jid))
    .map((chat) => ({ jid: chat.jid, name: phoneName(s, chat.jid),
      push_name: chat.jid.endsWith("@g.us") ? "" : pushName(s, chat.jid) }));
  res.json({ names });
});

// Derniers messages d'une discussion (sans contenu des médias).
app.get("/sessions/:id/messages", (req, res) => {
  const s = sessions.get(req.params.id);
  if (!s) return res.json({ messages: [] });
  const limit = Math.min(Number(req.query.limit) || 50, MAX_MESSAGES_PER_CHAT);
  const list = (s.store.messages[req.query.jid] || []).slice(-limit).map(({ key, raw, ...m }) => m);
  res.json({ messages: list });
});

// Dernière page d'historique reçue pour une discussion. Elle est consommée par Odoo après la
// notification : inutile de conserver une copie complète de plusieurs années dans le connecteur.
app.get("/sessions/:id/history/messages", (req, res) => {
  const s = sessions.get(req.params.id);
  if (!s) return res.json({ messages: [] });
  const messages = (s.historyPages?.[req.query.jid] || []).splice(0);
  res.json({ messages });
});

// Délai minimal entre deux demandes d'historique au téléphone pour une même discussion (ms).
const HISTORY_REQUEST_DELAY = 60000;

/** Demande au téléphone de renvoyer l'historique récent d'une discussion (messages complets, états
 * de livraison, références des médias). La réponse arrive par « messaging-history.set ». */
async function requestHistory(s, jid) {
  const list = s.store.messages[jid] || [];
  const anchor = [...list].reverse().find((m) => m.key);
  const lastRequest = s.historyRequests?.get(jid) || 0;
  if (!anchor || typeof s.socket.fetchMessageHistory !== "function" || Date.now() - lastRequest < HISTORY_REQUEST_DELAY) {
    return false;
  }
  (s.historyRequests ||= new Map()).set(jid, Date.now());
  await s.socket.fetchMessageHistory(MAX_MESSAGES_PER_CHAT, anchor.key, anchor.timestamp);
  return true;
}

async function requestOlderHistory(s, jid) {
  const list = s.store.messages[jid] || [];
  const anchor = list.find((m) => m.key);
  const lastRequest = s.olderHistoryRequests?.get(jid) || 0;
  if (!anchor || typeof s.socket.fetchMessageHistory !== "function" || Date.now() - lastRequest < HISTORY_REQUEST_DELAY) return false;
  (s.olderHistoryRequests ||= new Map()).set(jid, Date.now());
  await s.socket.fetchMessageHistory(MAX_MESSAGES_PER_CHAT, anchor.key, anchor.timestamp);
  return true;
}

app.post("/sessions/:id/history/refresh", async (req, res) => {
  try {
    const s = connectedSession(req.params.id);
    res.json({ status: (await requestHistory(s, req.body.jid)) ? "requested" : "skipped" });
  } catch (e) { res.status(400).json({ error: e.message }); }
});

app.post("/sessions/:id/history/older", async (req, res) => {
  try {
    const s = connectedSession(req.params.id);
    res.json({ status: (await requestOlderHistory(s, req.body.jid)) ? "requested" : "unavailable" });
  } catch (e) { res.status(400).json({ error: e.message }); }
});

/**
 * Fichier d'un message déjà importé (anciennes conversations). Sans référence du média (message
 * mémorisé avant qu'elle ne soit conservée), on demande au téléphone de renvoyer l'historique de la
 * discussion : la référence arrive quelques secondes plus tard et Odoo réessaie.
 */
app.get("/sessions/:id/media", async (req, res) => {
  try {
    const s = connectedSession(req.params.id);
    const list = s.store.messages[req.query.jid] || [];
    const entry = list.find((m) => m.id === req.query.message_id);
    if (!entry || !entry.media) {
      return res.json({ status: "unknown", error: "Message absent de l'historique du connecteur : consultez-le sur le téléphone." });
    }
    if (!entry.raw) {
      await requestHistory(s, req.query.jid);
      return res.json({ status: "requested" });
    }
    const msg = { key: entry.key, message: proto.Message.decode(Buffer.from(entry.raw, "base64")) };
    const result = await downloadMedia(s, msg, entry);
    if (result.media) return res.json({ status: "ok", media: result.media });
    res.json({ status: "failed", error: result.error });
  } catch (e) { res.status(400).json({ error: e.message }); }
});

/**
 * Autocollants du compte connecté. `known` : clés déjà importées dans Odoo (séparées par des
 * virgules) ; seuls les autres sont téléchargés, au plus STICKERS_PER_REQUEST par appel.
 */
app.get("/sessions/:id/stickers", async (req, res) => {
  try {
    const s = connectedSession(req.params.id);
    const known = new Set(String(req.query.known || "").split(",").filter(Boolean));
    // Autocollants expirés chez WhatsApp : on ne retente pas à chaque ouverture du panneau.
    const failed = s.stickerFailures || (s.stickerFailures = new Set());
    const items = accountStickers(s).filter((item) => !failed.has(item.key));
    const stickers = [];
    let remaining = 0;
    for (const item of items.filter((candidate) => !known.has(candidate.key))) {
      if (stickers.length >= STICKERS_PER_REQUEST) { remaining += 1; continue; }
      const data = await downloadSticker(s, item).catch((error) => {
        console.error("Sticker download failed:", error.message);
        return null;
      });
      if (data) stickers.push({ key: item.key, favorite: item.favorite, mimetype: "image/webp", data });
      else failed.add(item.key);
    }
    res.json({ keys: items.map((item) => item.key), stickers, remaining });
  } catch (e) { res.status(400).json({ error: e.message }); }
});

// Photo de profil d'un contact ou d'un groupe (base64), null si absente ou masquée.
app.get("/sessions/:id/avatar", async (req, res) => {
  try {
    const s = connectedSession(req.params.id);
    const url = await s.socket.profilePictureUrl(req.query.jid, "image").catch(() => null);
    if (!url) return res.json({ data: null });
    const response = await fetch(url);
    if (!response.ok) return res.json({ data: null });
    res.json({ data: Buffer.from(await response.arrayBuffer()).toString("base64") });
  } catch (e) { res.status(400).json({ error: e.message }); }
});

// Marque une discussion comme lue sur WhatsApp.
/** Discussion lue dans Odoo : accusés de lecture + discussion marquée lue sur le téléphone. */
async function readChat(s, jid) {
  const keys = (s.store.messages[jid] || []).filter((m) => !m.from_me).slice(-20).map((m) => m.key).filter(Boolean);
  if (keys.length) await s.socket.readMessages(keys);
  // Les accusés de lecture ne suffisent pas à retirer la pastille du téléphone : la discussion est aussi
  // marquée lue dans l'état partagé entre appareils (comme le fait WhatsApp Web).
  const last = lastMessages(s, jid);
  if (last.length) await s.socket.chatModify({ markRead: true, lastMessages: last }, jid).catch((error) =>
    console.error(`Lecture non synchronisée avec le téléphone (${jid}) :`, error.message));
  if (s.store.chats[jid]) s.store.chats[jid].unread = 0;
  scheduleSave(s);
}

app.post("/sessions/:id/read", async (req, res) => {
  try {
    await readChat(connectedSession(req.params.id), req.body.jid);
    res.json({ ok: true });
  } catch (e) { res.status(400).json({ error: e.message }); }
});

// « Tout marquer comme lu » : réponse immédiate, les discussions sont traitées l'une après l'autre
// en arrière-plan (WhatsApp limite les rafales ; Odoo n'attend pas des dizaines d'appels).
app.post("/sessions/:id/read-many", (req, res) => {
  try {
    const s = connectedSession(req.params.id);
    const jids = [...new Set((req.body.jids || []).filter(Boolean))];
    res.json({ ok: true, count: jids.length });
    (async () => {
      for (const jid of jids) {
        await readChat(s, jid).catch((error) => console.error(`Lecture de ${jid} non transmise :`, error.message));
        await new Promise((resolve) => setTimeout(resolve, 150));
      }
      console.log(`Session ${s.id} : ${jids.length} discussion(s) marquée(s) lue(s) depuis Odoo`);
    })();
  } catch (e) { res.status(400).json({ error: e.message }); }
});

/* ---------- Audio : messages vocaux ---------- */

// Formats audio que WhatsApp lit tels quels ; un enregistrement du navigateur (WebM) est converti.
const NATIVE_AUDIO = ["audio/ogg", "audio/mpeg", "audio/mp4", "audio/aac", "audio/amr"];

/**
 * Convertit en Ogg/Opus mono (format des messages vocaux WhatsApp) avec ffmpeg ; renvoie aussi la durée.
 * Les enregistrements WebM du navigateur ont des horodatages décalés : sans « -avoid_negative_ts
 * make_zero » (recommandé par Baileys), le téléphone du destinataire refuse de lire le vocal.
 * Passage par des fichiers temporaires : l'Ogg produit est complet et correctement finalisé.
 */
async function toOggOpus(data) {
  const { data: ogg, log } = await runFfmpeg(data, "vocal.ogg", ["-vn", "-map_metadata", "-1",
    "-avoid_negative_ts", "make_zero", "-ac", "1", "-ar", "48000",
    "-c:a", "libopus", "-b:a", "48k", "-vbr", "on", "-application", "voip"]);
  const times = [...log.matchAll(/time=(\d+):(\d+):(\d+(?:\.\d+)?)/g)];
  const last = times[times.length - 1];
  const seconds = last ? Math.round(Number(last[1]) * 3600 + Number(last[2]) * 60 + Number(last[3])) : 0;
  return { data: ogg, seconds };
}

/** Exécute ffmpeg sur des fichiers temporaires : renvoie le fichier produit et le journal. */
async function runFfmpeg(data, outputName, args) {
  const dir = await fs.mkdtemp(path.join(os.tmpdir(), "pt-wa-media-"));
  const input = path.join(dir, "entree");
  const output = path.join(dir, outputName);
  try {
    await fs.writeFile(input, data);
    const log = await new Promise((resolve, reject) => {
      const child = spawn("ffmpeg", ["-hide_banner", "-y", "-i", input, ...args, output]);
      let text = "";
      child.stderr.on("data", (chunk) => { text = (text + chunk).slice(-4000); });
      child.on("error", (error) => reject(error.code === "ENOENT"
        ? new Error("ffmpeg est introuvable sur le serveur : relancez l'installation du connecteur WhatsApp.")
        : error));
      child.on("close", (code) => code === 0 ? resolve(text)
        : reject(new Error(`Conversion impossible (ffmpeg ${code}) : ${text.split("\n").slice(-3).join(" ")}`)));
    });
    return { data: await fs.readFile(output), log };
  } finally {
    await fs.rm(dir, { recursive: true, force: true }).catch(() => {});
  }
}

/** WebP animé (bloc « ANIM » de l'en-tête RIFF) : le décodeur WebP de ffmpeg ne sait pas le lire. */
function isAnimatedWebp(data) {
  return data.length > 30 && data.toString("latin1", 0, 4) === "RIFF" && data.toString("latin1", 8, 12) === "WEBP"
    && data.subarray(12, 4096).includes("ANIM");
}

/**
 * Autocollant WhatsApp : WebP 512 × 512 à fond transparent (l'image est centrée, sans déformation).
 * Un autocollant déjà en WebP (choisi parmi ceux reçus ou favoris, souvent animé) part tel quel.
 */
async function stickerContent(data, mimetype) {
  const webpSource = mimetype.split(";")[0].trim() === "image/webp";
  if (webpSource && isAnimatedWebp(data)) return { sticker: data, mimetype: "image/webp", isAnimated: true };
  try {
    const { data: webp } = await runFfmpeg(data, "autocollant.webp", [
      "-vf", "scale=512:512:force_original_aspect_ratio=decrease,format=rgba,pad=512:512:(ow-iw)/2:(oh-ih)/2:color=0x00000000",
      "-frames:v", "1", "-c:v", "libwebp", "-lossless", "0", "-q:v", "80", "-compression_level", "6",
    ]);
    return { sticker: webp, mimetype: "image/webp" };
  } catch (error) {
    if (webpSource) return { sticker: data, mimetype: "image/webp" };
    throw error;
  }
}

async function audioContent(data, mimetype, ptt) {
  const base = mimetype.split(";")[0].trim();
  if (!ptt && NATIVE_AUDIO.includes(base)) {
    return { audio: data, mimetype };
  }
  // Un vocal doit être en Ogg/Opus mono pour s'afficher comme tel (lecture, durée) chez le destinataire.
  const converted = await toOggOpus(data);
  return { audio: converted.data, mimetype: "audio/ogg; codecs=opus", ptt, ...(converted.seconds ? { seconds: converted.seconds } : {}) };
}

/** Clé WhatsApp d'un message mémorisé par le connecteur (réponse, réaction, modification, suppression). */
function storedEntry(session, jid, id) {
  return (session.store.messages[jid] || []).find((m) => m.id === id);
}

function messageKey(session, jid, ref = {}) {
  const entry = storedEntry(session, jid, ref.id);
  if (entry?.key) return entry.key;
  const key = { remoteJid: jid, id: ref.id, fromMe: Boolean(ref.from_me) };
  if (jid.endsWith("@g.us") && ref.participant) key.participant = ref.participant;
  return key;
}

/** Message cité d'une réponse : celui du connecteur, sinon reconstitué depuis Odoo (texte seulement). */
function quotedMessage(session, jid, ref) {
  if (!ref?.id) return undefined;
  const entry = storedEntry(session, jid, ref.id);
  let message = { conversation: entry?.text || ref.text || "" };
  if (entry?.raw) {
    try { message = proto.Message.decode(Buffer.from(entry.raw, "base64")); } catch (_) { /* texte seul */ }
  }
  return { key: messageKey(session, jid, ref), message };
}

/** Options d'envoi communes : réponse citée et mention « Transféré ». */
function sendOptions(session, jid, body, messageId) {
  const options = { messageId };
  const quoted = quotedMessage(session, jid, body.quoted);
  if (quoted) options.quoted = quoted;
  // Discussion à messages éphémères : le message disparaît comme les autres.
  const ephemeral = session.store.chats[jid]?.ephemeral;
  if (ephemeral > 0) options.ephemeralExpiration = ephemeral;
  return options;
}

function withForward(content, body) {
  return body.forwarded ? { ...content, contextInfo: { ...(content.contextInfo || {}), isForwarded: true, forwardingScore: 1 } } : content;
}

app.post("/sessions/:id/send/text", async (req, res) => {
  try {
    const s = connectedSession(req.params.id);
    const messageId = newMessageId();
    s.sentByOdoo.add(messageId);
    const jid = await resolveJid(s, req.body);
    const text = req.body.body || "";
    const content = { text };
    if (Array.isArray(req.body.mentions) && req.body.mentions.length) content.mentions = req.body.mentions;
    if (req.body.preview !== false) {
      const preview = await linkPreview(text);
      if (preview) content.linkPreview = preview;
    }
    const r = await s.socket.sendMessage(jid, withForward(content, req.body), sendOptions(s, jid, req.body, messageId));
    rememberSent(s, r);
    res.json({ messages: [{ id: r.key.id }], jid: r.key.remoteJid, link: content.linkPreview ? {
      url: content.linkPreview["canonical-url"], title: content.linkPreview.title,
      description: content.linkPreview.description || "", thumb: b64(content.linkPreview.jpegThumbnail),
    } : undefined });
  } catch (e) { res.status(400).json({ error: e.message }); }
});
app.post("/sessions/:id/send/media", async (req, res) => {
  try {
    const s = connectedSession(req.params.id);
    const data = Buffer.from(req.body.data, "base64");
    const mimetype = req.body.mimetype || "application/octet-stream";
    const caption = req.body.caption || "";
    let content;
    if (req.body.sticker && mimetype.startsWith("image/")) content = await stickerContent(data, mimetype);
    else if (mimetype.startsWith("image/") && !mimetype.includes("svg")) content = { image: data, mimetype, caption };
    else if (mimetype.startsWith("video/")) content = { video: data, mimetype, caption };
    else if (mimetype.startsWith("audio/")) content = await audioContent(data, mimetype, Boolean(req.body.ptt));
    else content = { document: data, mimetype, fileName: req.body.filename, caption };
    const messageId = newMessageId();
    s.sentByOdoo.add(messageId);
    const jid = await resolveJid(s, req.body);
    const r = await s.socket.sendMessage(jid, withForward(content, req.body), sendOptions(s, jid, req.body, messageId));
    rememberSent(s, r);
    res.json({ messages: [{ id: r.key.id }], jid: r.key.remoteJid });
  } catch (e) { res.status(400).json({ error: e.message }); }
});
/* ---------- Actions sur les messages et les discussions (comme WhatsApp Web) ---------- */

// Réaction emoji (texte vide = retirer la réaction).
app.post("/sessions/:id/react", async (req, res) => {
  try {
    const s = connectedSession(req.params.id);
    const key = messageKey(s, req.body.jid, req.body.message);
    await s.socket.sendMessage(req.body.jid, { react: { text: req.body.emoji || "", key } });
    res.json({ ok: true });
  } catch (e) { res.status(400).json({ error: e.message }); }
});

// Modification d'un message envoyé (WhatsApp l'accepte pendant 15 minutes).
app.post("/sessions/:id/edit", async (req, res) => {
  try {
    const s = connectedSession(req.params.id);
    const key = messageKey(s, req.body.jid, { ...req.body.message, from_me: true });
    await s.socket.sendMessage(req.body.jid, { text: req.body.text || "", edit: key });
    const entry = storedEntry(s, req.body.jid, key.id);
    if (entry) entry.text = req.body.text || "";
    scheduleSave(s);
    res.json({ ok: true });
  } catch (e) { res.status(400).json({ error: e.message }); }
});

// Suppression pour tout le monde.
app.post("/sessions/:id/delete", async (req, res) => {
  try {
    const s = connectedSession(req.params.id);
    const key = messageKey(s, req.body.jid, req.body.message);
    await s.socket.sendMessage(req.body.jid, { delete: key });
    res.json({ ok: true });
  } catch (e) { res.status(400).json({ error: e.message }); }
});

// Message important (étoile), synchronisé avec le téléphone.
app.post("/sessions/:id/star", async (req, res) => {
  try {
    const s = connectedSession(req.params.id);
    const ref = req.body.message || {};
    await s.socket.chatModify({ star: { messages: [{ id: ref.id, fromMe: Boolean(ref.from_me) }], star: Boolean(req.body.star) } }, req.body.jid);
    res.json({ ok: true });
  } catch (e) { res.status(400).json({ error: e.message }); }
});

/** Dernier message connu d'une discussion (exigé par WhatsApp pour archiver ou marquer comme non lu). */
function lastMessages(session, jid) {
  const last = [...(session.store.messages[jid] || [])].reverse().find((m) => m.key);
  return last ? [{ key: last.key, messageTimestamp: last.timestamp }] : [];
}

// Épingler, mettre en sourdine, marquer comme non lu, archiver… une discussion.
app.post("/sessions/:id/chat", async (req, res) => {
  try {
    const s = connectedSession(req.params.id);
    const jid = req.body.jid;
    const chat = upsertChat(s, jid, {}) || {};
    const action = req.body.action;
    if (action === "pin" || action === "unpin") {
      await s.socket.chatModify({ pin: action === "pin" }, jid);
      chat.pinned = action === "pin" ? Math.floor(Date.now() / 1000) : 0;
    } else if (action === "mute") {
      const until = Number(req.body.until) || 0; // secondes ; -1 = toujours
      const muteEnd = until === -1 ? -1 : until * 1000;
      await s.socket.chatModify({ mute: muteEnd }, jid);
      chat.mute = until;
    } else if (action === "unmute") {
      await s.socket.chatModify({ mute: null }, jid);
      chat.mute = 0;
    } else if (action === "mark_unread" || action === "mark_read") {
      await s.socket.chatModify({ markRead: action === "mark_read", lastMessages: lastMessages(s, jid) }, jid);
      chat.markedUnread = action === "mark_unread";
    } else if (action === "archive" || action === "unarchive") {
      await s.socket.chatModify({ archive: action === "archive", lastMessages: lastMessages(s, jid) }, jid);
      chat.archived = action === "archive";
    } else if (action === "ephemeral") {
      const seconds = Number(req.body.seconds) || 0;
      if (jid.endsWith("@g.us")) await s.socket.groupToggleEphemeral(jid, seconds);
      else await s.socket.sendMessage(jid, { disappearingMessagesInChat: seconds || false });
      chat.ephemeral = seconds;
    } else if (action === "label_add" || action === "label_remove") {
      const labelId = String(req.body.label_id || "");
      if (action === "label_add") await s.socket.addChatLabel(jid, labelId);
      else await s.socket.removeChatLabel(jid, labelId);
      const labels = new Set(chat.labels || []);
      if (action === "label_add") labels.add(labelId); else labels.delete(labelId);
      chat.labels = [...labels];
    } else {
      throw Error(`Action inconnue : ${action}`);
    }
    scheduleSave(s);
    res.json({ ok: true });
  } catch (e) { res.status(400).json({ error: e.message }); }
});

/* ---------- Suivi de présence des contacts ---------- */

// WhatsApp ne transmet « en ligne / vu à » qu'à un appareil lui-même en ligne et abonné au contact ;
// l'abonnement se perd à chaque reconnexion et expire : il est renouvelé toutes les 10 minutes.
const PRESENCE_REFRESH_MS = 10 * 60 * 1000;

async function applyPresenceTracking(session) {
  const config = session.store.presence || {};
  const socket = session.socket;
  if (!socket || session.status !== "connected") return;
  clearInterval(session.presenceTimer);
  if (!config.enabled) return;
  await socket.sendPresenceUpdate("available");
  for (const jid of config.jids || []) {
    try { await socket.presenceSubscribe(jid); } catch (_) { /* contact injoignable */ }
    await new Promise((resolve) => setTimeout(resolve, 250));
  }
  session.presenceTimer = setInterval(() => {
    if (session.socket === socket && session.status === "connected") applyPresenceTracking(session).catch(() => {});
    else clearInterval(session.presenceTimer);
  }, PRESENCE_REFRESH_MS);
}

// Configuration envoyée par Odoo : suivi activé sur le compte et liste des contacts suivis.
app.post("/sessions/:id/presence/config", async (req, res) => {
  try {
    const s = connectedSession(req.params.id);
    const wasEnabled = Boolean(s.store.presence?.enabled);
    s.store.presence = { enabled: Boolean(req.body.enabled), jids: (req.body.jids || []).filter((jid) => String(jid).includes("@")) };
    scheduleSave(s);
    if (!s.store.presence.enabled && wasEnabled) {
      clearInterval(s.presenceTimer);
      await s.socket.sendPresenceUpdate("unavailable");
    }
    await applyPresenceTracking(s);
    res.json({ ok: true, tracked: s.store.presence.jids.length });
  } catch (e) { res.status(400).json({ error: e.message }); }
});

// Présence : s'abonner à celle d'un contact, ou indiquer « en train d'écrire » / « a arrêté ».
app.post("/sessions/:id/presence", async (req, res) => {
  try {
    const s = connectedSession(req.params.id);
    const jid = req.body.jid;
    if (req.body.subscribe) await s.socket.presenceSubscribe(jid);
    else await s.socket.sendPresenceUpdate(["composing", "recording", "paused", "available"].includes(req.body.state) ? req.body.state : "paused", jid);
    res.json({ ok: true });
  } catch (e) { res.status(400).json({ error: e.message }); }
});

/* ---------- Sondages ---------- */

/** Mémorise un sondage (clé de chiffrement des votes, options) pour déchiffrer les votes reçus. */
function rememberPoll(session, msg, simple) {
  const poll = simple?.extra?.poll;
  const secret = msg?.message?.messageContextInfo?.messageSecret;
  if (!poll || !secret) return;
  const polls = session.store.polls || (session.store.polls = {});
  const existing = polls[simple.id];
  polls[simple.id] = {
    jid: simple.jid, key: msg.key, secret: b64(secret), options: poll.options,
    votes: { ...(existing?.votes || {}), ...(poll.votes || {}) }, timestamp: simple.timestamp,
  };
  const ids = Object.keys(polls);
  if (ids.length > 500) {
    ids.sort((a, b) => (polls[a].timestamp || 0) - (polls[b].timestamp || 0)).slice(0, ids.length - 500).forEach((id) => delete polls[id]);
  }
}

/** Identifiants possibles d'un auteur (numéro et identifiant masqué) : le chiffrement dépend de celui utilisé. */
function authorCandidates(session, key) {
  const me = session.socket?.user || {};
  const list = key?.fromMe ? [me.id, me.lid] : [key?.participantAlt, key?.participant, key?.remoteJidAlt, key?.remoteJid];
  return [...new Set(list.filter(Boolean).map((jid) => jidNormalizedUser(jid)))];
}

function pollVoteKey(pollEncKey, pollMsgId, creator, voter) {
  const sign = Buffer.concat([Buffer.from(pollMsgId), Buffer.from(creator), Buffer.from(voter), Buffer.from("Poll Vote"), new Uint8Array([1])]);
  return hmacSign(sign, hmacSign(pollEncKey, new Uint8Array(32), "sha256"), "sha256");
}

async function pollVoteEvent(session, msg, jid, update) {
  const pollId = update.pollCreationMessageKey.id;
  const poll = session.store.polls?.[pollId];
  if (!poll?.secret || !update.vote?.encPayload) return;
  const pollEncKey = Buffer.from(poll.secret, "base64");
  let vote = null;
  for (const creator of authorCandidates(session, poll.key)) {
    for (const voter of authorCandidates(session, msg.key)) {
      try {
        vote = decryptPollVote(update.vote, { pollEncKey, pollCreatorJid: creator, pollMsgId: pollId, voterJid: voter });
        break;
      } catch (_) { /* autre combinaison d'identifiants */ }
    }
    if (vote) break;
  }
  if (!vote) return;
  const voter = msg.key.fromMe ? "me" : (msg.key.participantAlt || msg.key.participant || msg.key.remoteJidAlt || msg.key.remoteJid || "");
  const options = pollSelection(poll.options, vote.selectedOptions);
  poll.votes = { ...(poll.votes || {}), [voter]: options };
  scheduleSave(session);
  await notify(session, "/event", { kind: "poll_vote", jid, id: pollId, voter, voter_name: msg.key.fromMe ? "" : (msg.pushName || contactName(session.store, voter)), options });
}

app.post("/sessions/:id/send/poll", async (req, res) => {
  try {
    const s = connectedSession(req.params.id);
    const values = (req.body.options || []).map((value) => String(value).trim()).filter(Boolean);
    if (!req.body.name || values.length < 2) throw Error("Un sondage demande une question et au moins deux options.");
    const messageId = newMessageId();
    s.sentByOdoo.add(messageId);
    const jid = await resolveJid(s, req.body);
    const r = await s.socket.sendMessage(jid, {
      poll: { name: String(req.body.name), values: values.slice(0, 12), selectableCount: req.body.multiple ? 0 : 1, messageSecret: crypto.randomBytes(32) },
    }, sendOptions(s, jid, req.body, messageId));
    rememberSent(s, r);
    rememberPoll(s, r, { id: r.key.id, jid, timestamp: Math.floor(Date.now() / 1000), extra: { poll: { options: values.slice(0, 12), votes: {} } } });
    scheduleSave(s);
    res.json({ messages: [{ id: r.key.id }], jid: r.key.remoteJid });
  } catch (e) { res.status(400).json({ error: e.message }); }
});

// Vote (ou retrait du vote avec une liste vide) sur un sondage.
app.post("/sessions/:id/poll/vote", async (req, res) => {
  try {
    const s = connectedSession(req.params.id);
    const ref = req.body.message || {};
    const poll = s.store.polls?.[ref.id];
    if (!poll?.secret) throw Error("Sondage inconnu du connecteur : impossible de voter depuis Odoo.");
    const jid = req.body.jid;
    const selected = (req.body.options || []).filter((name) => poll.options.includes(name));
    const creator = authorCandidates(s, poll.key)[0];
    const voter = jidNormalizedUser(s.socket.user.id);
    const payload = proto.Message.PollVoteMessage.encode({
      selectedOptions: selected.map((name) => crypto.createHash("sha256").update(Buffer.from(name)).digest()),
    }).finish();
    const encIv = crypto.randomBytes(12);
    const key = pollVoteKey(Buffer.from(poll.secret, "base64"), ref.id, creator, voter);
    const encPayload = aesEncryptGCM(payload, key, encIv, Buffer.from(`${ref.id}\u0000${voter}`));
    await s.socket.relayMessage(jid, {
      pollUpdateMessage: { pollCreationMessageKey: poll.key, vote: { encPayload, encIv }, senderTimestampMs: Date.now() },
    }, { messageId: newMessageId() });
    poll.votes = { ...(poll.votes || {}), me: selected };
    scheduleSave(s);
    res.json({ ok: true, options: selected });
  } catch (e) { res.status(400).json({ error: e.message }); }
});

/* ---------- Contacts, position ---------- */

const vcardOf = ({ name, phone }) => {
  const digits = String(phone || "").replace(/\D/g, "");
  const clean = String(name || digits).replace(/[\r\n;]/g, " ");
  return `BEGIN:VCARD\nVERSION:3.0\nFN:${clean}\nN:${clean};;;;\nTEL;type=CELL;type=VOICE;waid=${digits}:+${digits}\nEND:VCARD`;
};

app.post("/sessions/:id/send/contact", async (req, res) => {
  try {
    const s = connectedSession(req.params.id);
    const cards = (req.body.contacts || []).filter((card) => String(card.phone || "").replace(/\D/g, ""));
    if (!cards.length) throw Error("Aucun contact avec un numéro de téléphone.");
    const messageId = newMessageId();
    s.sentByOdoo.add(messageId);
    const jid = await resolveJid(s, req.body);
    const r = await s.socket.sendMessage(jid, withForward({
      contacts: { displayName: cards.length === 1 ? cards[0].name : `${cards.length} contacts`, contacts: cards.map((card) => ({ vcard: vcardOf(card) })) },
    }, req.body), sendOptions(s, jid, req.body, messageId));
    rememberSent(s, r);
    res.json({ messages: [{ id: r.key.id }], jid: r.key.remoteJid });
  } catch (e) { res.status(400).json({ error: e.message }); }
});

app.post("/sessions/:id/send/location", async (req, res) => {
  try {
    const s = connectedSession(req.params.id);
    const lat = Number(req.body.lat), lng = Number(req.body.lng);
    if (!Number.isFinite(lat) || !Number.isFinite(lng)) throw Error("Coordonnées invalides.");
    const messageId = newMessageId();
    s.sentByOdoo.add(messageId);
    const jid = await resolveJid(s, req.body);
    const r = await s.socket.sendMessage(jid, withForward({
      location: { degreesLatitude: lat, degreesLongitude: lng, name: req.body.name || "", address: req.body.address || "" },
    }, req.body), sendOptions(s, jid, req.body, messageId));
    rememberSent(s, r);
    res.json({ messages: [{ id: r.key.id }], jid: r.key.remoteJid });
  } catch (e) { res.status(400).json({ error: e.message }); }
});

/* ---------- Aperçu des liens ---------- */

const URL_PATTERN = /https?:\/\/[^\s<>"']+/i;
const htmlDecode = (value) => String(value || "").replace(/&amp;/g, "&").replace(/&quot;/g, '"').replace(/&#0?39;/g, "'")
  .replace(/&lt;/g, "<").replace(/&gt;/g, ">").replace(/&#(\d+);/g, (_, code) => String.fromCharCode(Number(code))).trim();

function metaContent(html, names) {
  for (const name of names) {
    const pattern = new RegExp(`<meta[^>]+(?:property|name)=["']${name}["'][^>]*>`, "i");
    const tag = html.match(pattern)?.[0];
    const value = tag?.match(/content=["']([^"']*)["']/i)?.[1];
    if (value) return htmlDecode(value);
  }
  return "";
}

/** Aperçu d'un lien (titre, description, vignette JPEG) comme WhatsApp Web ; jamais bloquant. */
async function linkPreview(text) {
  const url = String(text || "").match(URL_PATTERN)?.[0];
  if (!url) return undefined;
  try {
    const response = await fetch(url, { redirect: "follow", signal: AbortSignal.timeout(6000),
      headers: { "User-Agent": "Mozilla/5.0 (compatible; WhatsApp/2.23; +https://www.whatsapp.com)", "Accept-Language": "fr,en;q=0.8" } });
    if (!response.ok || !String(response.headers.get("content-type") || "").includes("html")) return undefined;
    const html = (await response.text()).slice(0, 400000);
    const title = metaContent(html, ["og:title", "twitter:title"]) || htmlDecode(html.match(/<title[^>]*>([^<]*)<\/title>/i)?.[1]);
    if (!title) return undefined;
    const preview = {
      "canonical-url": response.url || url, "matched-text": url, title: title.slice(0, 200),
      description: metaContent(html, ["og:description", "description", "twitter:description"]).slice(0, 300),
    };
    const image = metaContent(html, ["og:image", "twitter:image"]);
    if (image) {
      try {
        const imageResponse = await fetch(new URL(image, response.url || url), { signal: AbortSignal.timeout(5000) });
        const data = Buffer.from(await imageResponse.arrayBuffer());
        if (imageResponse.ok && data.length < 5 * 1024 * 1024) {
          const { data: jpeg } = await runFfmpeg(data, "apercu.jpg", ["-vf", "scale=192:-2", "-frames:v", "1", "-q:v", "5"]);
          preview.jpegThumbnail = jpeg;
        }
      } catch (_) { /* aperçu sans vignette */ }
    }
    return preview;
  } catch (_) {
    return undefined;
  }
}

/* ---------- Infos du contact et du groupe ---------- */

app.get("/sessions/:id/profile", async (req, res) => {
  try {
    const s = connectedSession(req.params.id);
    const jid = req.query.jid;
    const result = { jid };
    try { result.picture = await s.socket.profilePictureUrl(jid, "image", 8000); } catch (_) { /* pas de photo */ }
    if (jid.endsWith("@g.us")) {
      const meta = await s.socket.groupMetadata(jid);
      const me = new Set([s.socket.user?.id, s.socket.user?.lid].filter(Boolean).map((value) => jidNormalizedUser(value)));
      const participants = (meta.participants || []).map((p) => {
        const pn = p.phoneNumber || (p.id.endsWith("@s.whatsapp.net") ? p.id : "");
        return {
          id: p.id, jid: pn || p.id, phone: phoneFromJid(pn || ""), admin: p.admin || "",
          name: contactName(s.store, pn || p.id) || p.notify || p.name || "",
          me: me.has(jidNormalizedUser(p.id)) || (pn && me.has(jidNormalizedUser(pn))),
        };
      });
      const mine = participants.find((p) => p.me);
      Object.assign(result, {
        group: true, subject: meta.subject || "", description: meta.desc || "", creation: meta.creation || 0,
        owner: phoneFromJid(meta.ownerPn || meta.owner || ""), announce: Boolean(meta.announce), restrict: Boolean(meta.restrict),
        ephemeral: meta.ephemeralDuration || 0, participants, admin: Boolean(mine?.admin), member: Boolean(mine),
      });
      if (mine?.admin) {
        try { result.invite = `https://chat.whatsapp.com/${await s.socket.groupInviteCode(jid)}`; } catch (_) { /* lien indisponible */ }
      }
    } else {
      try {
        const [status] = (await s.socket.fetchStatus(jid)) || [];
        result.about = status?.status?.status || "";
        result.about_at = status?.status?.setAt ? Math.floor(new Date(status.status.setAt).getTime() / 1000) : 0;
      } catch (_) { /* infos masquées par le contact */ }
      try {
        const business = await s.socket.getBusinessProfile(jid);
        if (business) {
          result.business = { description: business.description || "", category: business.category || "", email: business.email || "",
            website: (business.website || []).join(" "), address: business.address || "" };
        }
      } catch (_) { /* compte personnel */ }
      try { result.blocked = ((await s.socket.fetchBlocklist()) || []).some((value) => jidNormalizedUser(value) === jidNormalizedUser(jid)); } catch (_) { /* inconnu */ }
    }
    result.ephemeral = result.ephemeral || s.store.chats[jid]?.ephemeral || 0;
    res.json(result);
  } catch (e) { res.status(400).json({ error: e.message }); }
});

app.post("/sessions/:id/block", async (req, res) => {
  try {
    const s = connectedSession(req.params.id);
    await s.socket.updateBlockStatus(req.body.jid, req.body.block ? "block" : "unblock");
    res.json({ ok: true });
  } catch (e) { res.status(400).json({ error: e.message }); }
});

// Administration d'un groupe : nom, description, participants, réglages, lien d'invitation, quitter.
app.post("/sessions/:id/group", async (req, res) => {
  try {
    const s = connectedSession(req.params.id);
    const { jid, action, value } = req.body;
    const participants = (req.body.participants || []).map((p) => (String(p).includes("@") ? p : `${String(p).replace(/\D/g, "")}@s.whatsapp.net`));
    let result = { ok: true };
    if (action === "subject") { await s.socket.groupUpdateSubject(jid, String(value || "")); upsertChat(s, jid, { name: String(value || "") }); }
    else if (action === "description") await s.socket.groupUpdateDescription(jid, String(value || ""));
    else if (["add", "remove", "promote", "demote"].includes(action)) {
      const changes = await s.socket.groupParticipantsUpdate(jid, participants, action);
      result.participants = (changes || []).map((change) => ({ jid: change.jid, status: String(change.status) }));
    } else if (action === "announce") await s.socket.groupSettingUpdate(jid, value ? "announcement" : "not_announcement");
    else if (action === "restrict") await s.socket.groupSettingUpdate(jid, value ? "locked" : "unlocked");
    else if (action === "invite_reset") result.invite = `https://chat.whatsapp.com/${await s.socket.groupRevokeInvite(jid)}`;
    else if (action === "leave") await s.socket.groupLeave(jid);
    else throw Error(`Action inconnue : ${action}`);
    scheduleSave(s);
    res.json(result);
  } catch (e) { res.status(400).json({ error: e.message }); }
});

app.post("/sessions/:id/group/create", async (req, res) => {
  try {
    const s = connectedSession(req.params.id);
    const participants = (req.body.participants || []).map((p) => `${String(p).replace(/\D/g, "")}@s.whatsapp.net`);
    const meta = await s.socket.groupCreate(String(req.body.subject || "Nouveau groupe"), participants);
    upsertChat(s, meta.id, { name: meta.subject, timestamp: Math.floor(Date.now() / 1000) });
    scheduleSave(s);
    res.json({ jid: meta.id, subject: meta.subject });
  } catch (e) { res.status(400).json({ error: e.message }); }
});

/* ---------- Statuts (stories 24 h) ---------- */

/** Statut publié par un contact (ou par ce compte depuis le téléphone) : transmis à Odoo avec son média. */
async function statusEvent(session, msg) {
  const keys = session.statusKeys || (session.statusKeys = new Map());
  const content = unwrap(msg.message || {});
  const author = msg.key.fromMe ? "me" : await toPnJid(session, msg.key.participant, msg.key.participantAlt);
  if (content.protocolMessage?.type === proto.Message.ProtocolMessage.Type.REVOKE && content.protocolMessage.key?.id) {
    await notify(session, "/event", { kind: "status_revoke", id: content.protocolMessage.key.id, author });
    return;
  }
  const simple = simplify(session, msg, "status@broadcast", { status: true });
  if (!simple) return;
  keys.set(simple.id, msg.key);
  if (keys.size > 1000) keys.delete(keys.keys().next().value);
  const media = await mediaPayload(session, msg, simple);
  const text = content.extendedTextMessage;
  const argb = Number(text?.backgroundArgb || 0) >>> 0;
  await notify(session, "/event", {
    kind: "status", status: {
      id: simple.id, author, author_name: msg.key.fromMe ? "" : (msg.pushName || contactName(session.store, author)),
      from_me: Boolean(msg.key.fromMe), timestamp: simple.timestamp, type: simple.type, text: simple.text, media,
      background: argb ? `#${(argb & 0xffffff).toString(16).padStart(6, "0")}` : "",
    },
  });
}

app.post("/sessions/:id/status", async (req, res) => {
  try {
    const s = connectedSession(req.params.id);
    const own = jidNormalizedUser(s.socket.user.id);
    const audience = [...new Set([own, ...(req.body.jids || []).filter((jid) => String(jid).endsWith("@s.whatsapp.net"))])];
    let content;
    const options = { statusJidList: audience, messageId: newMessageId() };
    if (req.body.data) {
      const data = Buffer.from(req.body.data, "base64");
      const mimetype = req.body.mimetype || "image/jpeg";
      content = mimetype.startsWith("video/") ? { video: data, mimetype, caption: req.body.text || "" } : { image: data, mimetype, caption: req.body.text || "" };
    } else {
      if (!req.body.text) throw Error("Le statut est vide.");
      content = { text: req.body.text };
      options.backgroundColor = req.body.background || "#128C7E";
      options.font = Number(req.body.font || 0);
    }
    const r = await s.socket.sendMessage("status@broadcast", content, options);
    res.json({ id: r.key.id, audience: audience.length });
  } catch (e) { res.status(400).json({ error: e.message }); }
});

// Statut vu : l'auteur voit ce compte dans la liste des vues (comme sur le téléphone).
app.post("/sessions/:id/status/read", async (req, res) => {
  try {
    const s = connectedSession(req.params.id);
    const key = s.statusKeys?.get(req.body.id) || { remoteJid: "status@broadcast", id: req.body.id, participant: req.body.author, fromMe: false };
    await s.socket.readMessages([key]);
    res.json({ ok: true });
  } catch (e) { res.status(400).json({ error: e.message }); }
});

/* ---------- Étiquettes (WhatsApp Business) ---------- */

app.get("/sessions/:id/labels", (req, res) => {
  const s = sessions.get(req.params.id);
  if (!s) return res.json({ labels: [], chats: {} });
  const chats = Object.fromEntries(Object.values(s.store.chats).filter((chat) => chat.labels?.length).map((chat) => [chat.jid, chat.labels]));
  res.json({ labels: Object.values(s.store.labels || {}), chats });
});

app.post("/sessions/:id/labels", async (req, res) => {
  try {
    const s = connectedSession(req.params.id);
    const labels = s.store.labels || (s.store.labels = {});
    const own = jidNormalizedUser(s.socket.user.id);
    let id = req.body.id ? String(req.body.id) : "";
    if (!id) id = String(Math.max(0, ...Object.keys(labels).map(Number).filter(Number.isFinite)) + 1);
    const deleted = req.body.action === "delete";
    await s.socket.addLabel(own, { id, name: String(req.body.name || labels[id]?.name || ""), color: Number(req.body.color ?? labels[id]?.color ?? 0), deleted });
    if (deleted) delete labels[id];
    else labels[id] = { id, name: String(req.body.name || ""), color: Number(req.body.color || 0) };
    scheduleSave(s);
    res.json({ id });
  } catch (e) { res.status(400).json({ error: e.message }); }
});

/** Au démarrage, reprend les sessions déjà associées : sans cela, les messages reçus
 * seraient perdus jusqu'au prochain envoi depuis Odoo. */
async function resumeSessions() {
  let ids = [];
  try { ids = await fs.readdir(baseDir); } catch (_) { return; }
  for (const id of ids) {
    try {
      const meta = JSON.parse(await fs.readFile(path.join(baseDir, id, "odoo.json"), "utf8"));
      await fs.access(path.join(baseDir, id, "creds.json"));
      await startSession(id, meta.callbackUrl, meta.secret, meta.db);
      console.log(`Session ${id} reprise`);
    } catch (_) { /* session jamais associée ou sans adresse de rappel */ }
  }
}

// Code de sortie que le service systemd ne relance pas (RestartPreventExitStatus) : un port déjà
// pris par le connecteur d'une autre base Odoo ne se libérera pas tout seul.
const EXIT_PORT_IN_USE = 78;

const port = process.env.PORT || 3010;
app.listen(port, "127.0.0.1", () => {
  console.log(`WhatsApp Web bridge ready on port ${port}`);
  resumeSessions().catch((error) => console.error("Reprise des sessions impossible:", error));
}).on("error", (error) => {
  if (error.code === "EADDRINUSE") {
    console.error(`Port ${port} déjà utilisé (connecteur d'une autre base Odoo ?) : choisissez un autre port dans l'assistant d'installation.`);
    process.exit(EXIT_PORT_IN_USE);
  }
  throw error;
});
