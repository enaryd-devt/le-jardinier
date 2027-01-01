{
    "name": "PrimeTech WhatsApp Connect",
    "summary": "Conversations WhatsApp, documents, planification et campagnes",
    "version": "18.0.1.25.0",
    "category": "Discuss",
    "author": "PrimeTech",
    "license": "LGPL-3",
    "icon": "primetech_whatsapp_connect/static/description/icon.png",
    "images": ["static/description/icon.png"],
    "depends": ["mail", "contacts", "sale_management", "account", "stock", "base_automation"],
    # Bibliothèques Python vérifiées par Odoo avant l'activation (pip install xlsxwriter openpyxl requests).
    "external_dependencies": {"python": ["xlsxwriter", "openpyxl", "requests"]},
    "description": """
PrimeTech WhatsApp Connect
==========================

Conversations WhatsApp dans Odoo (interface type WhatsApp Web), envoi de documents, messages
planifiés, envois en masse, envois automatiques, rapports PDF/Excel et notifications en direct.

Prérequis (vérifiés par l'assistant d'installation)
---------------------------------------------------

**Modules Odoo** (installés automatiquement) : Discussion (mail), Contacts, Ventes, Facturation,
Inventaire, Règles d'automatisation (base_automation).

**Bibliothèques Python** (sinon Odoo refuse l'activation) : xlsxwriter, openpyxl, requests.

**Serveur** — le module pilote un connecteur WhatsApp Web (programme Node.js livré dans
``bridge/``) qui doit tourner en service sur le serveur Odoo. Linux et Windows sont pris en charge :

* Node.js 20 ou plus et npm (installés par l'assistant : Node.js 22) ;
* accès Internet sortant (nodejs.org / NodeSource, registre npm, serveurs WhatsApp) ;
* un port local libre (3010 par défaut, écoute sur 127.0.0.1 uniquement).

*Linux* : Debian/Ubuntu avec systemd pour l'installation automatique (curl, ffmpeg pour les
messages vocaux, Node.js, service systemd). L'assistant demande un compte administrateur du serveur ayant le droit **sudo** et son
mot de passe (utilisé une fois, jamais enregistré). Autres distributions : commande manuelle.

*Windows* : l'installation automatique demande qu'Odoo tourne avec les droits administrateur
(cas du service Windows créé par l'installeur Odoo) ; le connecteur devient un service Windows
via NSSM (livré avec Odoo), sinon une tâche planifiée au démarrage. Sinon : commande PowerShell
à lancer « en tant qu'administrateur », affichée par l'assistant.

**Configuration d'Odoo** :

* ``max_cron_threads`` >= 1 (messages planifiés et envois en masse) ;
* paramètre système ``web.base.url`` = adresse publique d'Odoo, joignable par le connecteur ;
* en mode multi-processus (``workers`` > 0), le proxy doit router ``/websocket`` vers le port
  gevent (notifications et bulles en temps réel).

**WhatsApp** : un téléphone avec WhatsApp ou WhatsApp Business pour scanner le QR code.

Installation
------------

1. Activez le module depuis **Applications** : une fenêtre d'installation s'ouvre aussitôt,
   par-dessus la liste des applications.
2. Elle liste chaque prérequis (✔ OK, ✖ à corriger avec la solution) et contient les champs à
   remplir : dossier, nom du service et port du connecteur, puis (Linux) le compte administrateur
   du serveur et son mot de passe.
3. Cliquez sur **Installer le connecteur** (ou copiez la commande d'installation manuelle affichée).
4. Quand tout est vert, cliquez sur **Connecter un numéro WhatsApp** et scannez le QR code.

L'assistant reste disponible dans **WhatsApp > Installation du connecteur** (administrateurs),
notamment pour mettre à jour le connecteur après une mise à jour du module.

Installation suivante et désinstallation
----------------------------------------

L'installation vérifie d'abord ce qui est déjà présent (Node.js, paquets, connecteur) et ne
réinstalle rien d'existant ; elle note ce qu'elle a elle-même installé.

À la désinstallation du module (Applications > Désinstaller), la fenêtre de confirmation propose
de **supprimer aussi le connecteur du serveur**, avec les champs compte/mot de passe administrateur :
service, dossier du connecteur et sessions WhatsApp, et en option Node.js — uniquement s'il a été
installé par le module. Sinon tout reste en place et sera réutilisé à la prochaine installation.
""",
    "assets": {
        "web.assets_backend": [
            "primetech_whatsapp_connect/static/src/css/whatsapp_icons.css",
            "primetech_whatsapp_connect/static/src/css/whatsapp_app_badge.css",
            "primetech_whatsapp_connect/static/src/css/whatsapp_account.css",
            "primetech_whatsapp_connect/static/src/css/whatsapp_inbox.css",
            "primetech_whatsapp_connect/static/src/js/whatsapp_chatter.js",
            "primetech_whatsapp_connect/static/src/xml/whatsapp_hub.xml",
            "primetech_whatsapp_connect/static/src/js/whatsapp_common.js",
            "primetech_whatsapp_connect/static/src/js/whatsapp_app_badge.js",
            "primetech_whatsapp_connect/static/src/xml/whatsapp_common.xml",
            "primetech_whatsapp_connect/static/src/js/whatsapp_voice.js",
            "primetech_whatsapp_connect/static/src/js/whatsapp_inbox.js",
            "primetech_whatsapp_connect/static/src/xml/whatsapp_inbox.xml",
            "primetech_whatsapp_connect/static/src/js/whatsapp_qr_field.js",
            "primetech_whatsapp_connect/static/src/xml/whatsapp_qr_field.xml",
            "primetech_whatsapp_connect/static/src/js/whatsapp_popup.js",
            "primetech_whatsapp_connect/static/src/xml/whatsapp_popup.xml",
            "primetech_whatsapp_connect/static/src/js/whatsapp_setup.js",
            "primetech_whatsapp_connect/static/src/xml/whatsapp_setup.xml",
        ],
        "web.assets_tests": [
            "primetech_whatsapp_connect/static/tests/tours/*.js",
        ],
    },
    "data": [
        "security/whatsapp_security.xml",
        "security/ir.model.access.csv",
        "security/ir_rule.xml",
        "data/ir_cron.xml",
        "data/module_icon.xml",
        "views/whatsapp_account_views.xml",
        "views/res_partner_views.xml",
        "views/whatsapp_conversation_views.xml",
        "views/whatsapp_campaign_views.xml",
        "views/whatsapp_automation_views.xml",
        "report/whatsapp_campaign_report.xml",
        "data/whatsapp_automation_migration.xml",
        "wizard/whatsapp_send_document_views.xml",
        "views/whatsapp_setup_views.xml",
        "wizard/module_uninstall_views.xml",
        "views/whatsapp_menu.xml",
    ],
    "application": True,
    "installable": True,
}
