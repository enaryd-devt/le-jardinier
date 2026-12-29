"""Noms illisibles : les discussions et auteurs dont le nom WhatsApp ne contient que des caractères
sans glyphe (logo Apple U+F8FF, caractères de remplissage…) s'affichaient en case barrée.
Les noms sont recalculés ; à défaut de nom lisible, le numéro est affiché."""
from odoo import SUPERUSER_ID, api

from odoo.addons.primetech_whatsapp_connect.models.whatsapp_conversation import FILLER_CHARACTERS, clean_display_name
import unicodedata


def strip_invisible(text):
    return "".join(char for char in text if ord(char) not in FILLER_CHARACTERS
                   and unicodedata.category(char) not in ("Cf", "Co", "Cn", "Cs"))


def migrate(cr, version):
    if not version:
        return
    env = api.Environment(cr, SUPERUSER_ID, {})
    conversations = env["primetech.whatsapp.conversation"].with_context(active_test=False).search([])
    for conversation in conversations:
        name = (clean_display_name(conversation.partner_id.display_name)
                or clean_display_name(conversation.whatsapp_name) or conversation.phone)
        if name != conversation.name:
            cr.execute("UPDATE primetech_whatsapp_conversation SET name = %s WHERE id = %s", (name, conversation.id))
    cr.execute("SELECT DISTINCT author_name FROM primetech_whatsapp_message WHERE author_name IS NOT NULL")
    for (author,) in cr.fetchall():
        clean = clean_display_name(author)
        if clean != author:
            cr.execute("UPDATE primetech_whatsapp_message SET author_name = %s WHERE author_name = %s", (clean or None, author))
    cr.execute("SELECT id, last_message_preview FROM primetech_whatsapp_conversation WHERE last_message_preview IS NOT NULL")
    for conversation_id, preview in cr.fetchall():
        clean = strip_invisible(preview)
        if clean.lstrip().startswith(": "):
            clean = clean.lstrip()[2:]
        if clean != preview:
            cr.execute("UPDATE primetech_whatsapp_conversation SET last_message_preview = %s WHERE id = %s", (clean, conversation_id))
