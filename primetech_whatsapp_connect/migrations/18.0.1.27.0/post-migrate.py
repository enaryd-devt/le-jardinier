"""Noms des discussions alignés sur le téléphone : contact enregistré dans le carnet, nom du groupe,
sinon le numéro (et non plus le contact Odoo ni le nom choisi par le contact). Les noms exacts du
carnet arrivent ensuite du connecteur (synchronisation automatique des noms)."""
from odoo import SUPERUSER_ID, api


def migrate(cr, version):
    if not version:
        return
    env = api.Environment(cr, SUPERUSER_ID, {})
    conversations = env["primetech.whatsapp.conversation"].with_context(active_test=False).search([])
    env.add_to_compute(conversations._fields["name"], conversations)
    conversations.flush_model(["name"])
