/** @odoo-module **/

// Durée maximale d'un message vocal enregistré dans Odoo (au-delà, il part automatiquement).
export const MAX_VOICE_SECONDS = 5 * 60;

// Formats d'enregistrement par ordre de préférence : Ogg/Opus (Firefox) est déjà le format
// WhatsApp ; WebM/Opus (Chrome, Edge) est converti par le connecteur.
const RECORDING_TYPES = ["audio/ogg;codecs=opus", "audio/webm;codecs=opus", "audio/webm", "audio/mp4"];

/** Enregistreur de messages vocaux au micro (MediaRecorder). */
export class VoiceRecorder {
    static isSupported() {
        return Boolean(navigator.mediaDevices?.getUserMedia && window.MediaRecorder);
    }

    static mimeType() {
        return RECORDING_TYPES.find((type) => window.MediaRecorder?.isTypeSupported?.(type)) || "";
    }

    async start() {
        this.stream = await navigator.mediaDevices.getUserMedia({
            audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true },
        });
        const mimeType = VoiceRecorder.mimeType();
        this.chunks = [];
        this.recorder = new MediaRecorder(this.stream, mimeType ? { mimeType, audioBitsPerSecond: 32000 } : {});
        this.recorder.ondataavailable = (ev) => ev.data?.size && this.chunks.push(ev.data);
        this.startedAt = Date.now();
        this.recorder.start(250);
    }

    get seconds() {
        return this.startedAt ? Math.floor((Date.now() - this.startedAt) / 1000) : 0;
    }

    /** Arrête l'enregistrement : { blob, mimetype, seconds }. */
    stop() {
        return new Promise((resolve) => {
            const seconds = Math.max(1, Math.round((Date.now() - this.startedAt) / 1000));
            this.recorder.onstop = () => {
                const mimetype = (this.recorder.mimeType || VoiceRecorder.mimeType() || "audio/webm").split(";")[0];
                this.release();
                resolve({ blob: new Blob(this.chunks, { type: mimetype }), mimetype, seconds });
            };
            this.recorder.stop();
        });
    }

    cancel() {
        if (this.recorder && this.recorder.state !== "inactive") {
            this.recorder.onstop = null;
            this.recorder.stop();
        }
        this.release();
    }

    release() {
        this.stream?.getTracks().forEach((track) => track.stop());
        this.stream = null;
        this.startedAt = null;
    }
}

export function blobToBase64(blob) {
    return new Promise((resolve, reject) => {
        const reader = new FileReader();
        reader.onload = () => resolve(String(reader.result).split(",")[1] || "");
        reader.onerror = reject;
        reader.readAsDataURL(blob);
    });
}

export function formatDuration(seconds) {
    const total = Math.max(0, Math.round(seconds || 0));
    return `${Math.floor(total / 60)}:${String(total % 60).padStart(2, "0")}`;
}

/** Nom de fichier d'un vocal : vocal-AAAAMMJJ-HHMMSS.ext */
export function voiceFileName(mimetype) {
    const extension = { "audio/ogg": "ogg", "audio/webm": "webm", "audio/mp4": "m4a" }[mimetype] || "webm";
    return `vocal-${luxon.DateTime.local().toFormat("yyyyLLdd-HHmmss")}.${extension}`;
}

/**
 * Méthodes partagées par l'écran Conversations et la fenêtre de discussion : le composant fournit
 * `this.state.recording` (null ou { seconds }), `this.notification` et `this.sendVoice(file)`.
 */
export const voiceRecordingMixin = {
    get canRecordVoice() {
        return VoiceRecorder.isSupported();
    },

    async startRecording() {
        if (this.state.recording) {
            return;
        }
        this.voiceRecorder = new VoiceRecorder();
        try {
            await this.voiceRecorder.start();
        } catch (error) {
            this.voiceRecorder = null;
            const denied = error?.name === "NotAllowedError" || error?.name === "SecurityError";
            this.notification.add(
                denied ? "Autorisez l'accès au micro dans le navigateur pour enregistrer un message vocal."
                    : "Aucun micro disponible pour enregistrer un message vocal.",
                { type: "warning" });
            return;
        }
        this.state.recording = { seconds: 0 };
        this.voiceTimer = setInterval(() => {
            if (!this.state.recording) {
                return;
            }
            this.state.recording.seconds = this.voiceRecorder.seconds;
            if (this.voiceRecorder.seconds >= MAX_VOICE_SECONDS) {
                this.stopRecording(true);
            }
        }, 250);
    },

    async stopRecording(send = true) {
        clearInterval(this.voiceTimer);
        const recorder = this.voiceRecorder;
        this.voiceRecorder = null;
        if (!recorder) {
            this.state.recording = null;
            return;
        }
        if (!send) {
            recorder.cancel();
            this.state.recording = null;
            return;
        }
        this.state.recording = { seconds: recorder.seconds, sending: true };
        try {
            const { blob, mimetype, seconds } = await recorder.stop();
            if (!blob.size) {
                return;
            }
            await this.sendVoice({
                name: voiceFileName(mimetype), mimetype, data: await blobToBase64(blob), voice: true, seconds,
            });
        } finally {
            this.state.recording = null;
        }
    },

    cancelRecording() {
        this.stopRecording(false);
    },

    voiceDuration(seconds) {
        return formatDuration(seconds);
    },
};
