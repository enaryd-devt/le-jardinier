import { registry } from "@web/core/registry";

registry.category("web_tour.tours").add("primetech_whatsapp_voice_ui", {
    steps: () => [
        {
            content: "Ouvrir la conversation",
            trigger: ".o_pt_wa_item:contains(237690000002)",
            run: "click",
        },
        {
            content: "Le vocal reçu s'affiche avec la pastille micro et sa durée",
            trigger: ".o_pt_wa_voice:has(.o_pt_wa_voice_icon):has(audio) .o_pt_wa_voice_time:contains(1:05)",
        },
        {
            content: "Composeur vide : le bouton micro remplace l'envoi",
            trigger: ".o_pt_wa_composer .o_pt_wa_mic",
        },
        {
            content: "Saisir du texte",
            trigger: ".o_pt_wa_composer textarea",
            run: "edit Bonjour",
        },
        {
            content: "Avec du texte, le bouton redevient « Envoyer »",
            trigger: ".o_pt_wa_composer:not(:has(.o_pt_wa_mic)) .o_pt_wa_send",
        },
    ],
});
