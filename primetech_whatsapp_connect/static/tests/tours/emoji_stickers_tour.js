import { registry } from "@web/core/registry";

registry.category("web_tour.tours").add("primetech_whatsapp_emoji_stickers", {
    steps: () => [
        {
            content: "Ouvrir la conversation",
            trigger: ".o_pt_wa_item:contains(237690000007)",
            run: "click",
        },
        {
            content: "L'autocollant reçu s'affiche sans bulle",
            trigger: ".o_pt_wa_bubble_sticker img",
        },
        {
            content: "Ouvrir le sélecteur d'emoji",
            trigger: ".o_pt_wa_composer button[title='Emoji']",
            run: "click",
        },
        {
            content: "Choisir un emoji",
            trigger: ".o-EmojiPicker .o-Emoji",
            run: "click",
        },
        {
            content: "L'emoji est inséré dans le message : le micro laisse place au bouton Envoyer",
            trigger: ".o_pt_wa_composer_row:not(:has(.o_pt_wa_mic)) .o_pt_wa_send:enabled",
        },
        {
            content: "Ouvrir les autocollants",
            trigger: ".o_pt_wa_composer button[title='Autocollants']",
            run: "click",
        },
        {
            content: "Envoyer l'autocollant de la bibliothèque",
            trigger: ".o_pt_wa_sticker_panel .o_pt_wa_sticker_item",
            run: "click",
        },
        {
            content: "Le panneau se ferme après l'envoi",
            trigger: ".o_pt_wa_composer:not(:has(.o_pt_wa_sticker_panel))",
        },
    ],
});
