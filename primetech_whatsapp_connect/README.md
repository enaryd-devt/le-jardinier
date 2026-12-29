# PrimeTech WhatsApp Connect

Conversations WhatsApp dans Odoo (interface type WhatsApp Web), envoi de documents, messages
planifiés, envois en masse, envois automatiques, rapports PDF/Excel et notifications en direct.

## Prérequis (vérifiés par l'assistant d'installation)

**Modules Odoo** (installés automatiquement) : Discussion (mail), Contacts, Ventes, Facturation,
Inventaire, Règles d'automatisation (base_automation).

**Bibliothèques Python** (sinon Odoo refuse l'activation) : xlsxwriter, openpyxl, requests.

**Serveur** — le module pilote un connecteur WhatsApp Web (programme Node.js livré dans
`bridge/`) qui doit tourner en service sur le serveur Odoo. Linux et Windows sont pris en charge :

* Node.js 20 ou plus et npm (installés par l'assistant : Node.js 22) ;
* accès Internet sortant (nodejs.org / NodeSource, registre npm, serveurs WhatsApp) ;
* un port local libre (3010 par défaut, écoute sur 127.0.0.1 uniquement).

*Linux* : Debian/Ubuntu avec systemd pour l'installation automatique (curl, Node.js, service
systemd). L'assistant demande un compte administrateur du serveur ayant le droit **sudo** et son
mot de passe (utilisé une fois, jamais enregistré). Autres distributions : commande manuelle.

*Windows* : l'installation automatique demande qu'Odoo tourne avec les droits administrateur
(cas du service Windows créé par l'installeur Odoo) ; le connecteur devient un service Windows
via NSSM (livré avec Odoo), sinon une tâche planifiée au démarrage. Sinon : commande PowerShell
à lancer « en tant qu'administrateur », affichée par l'assistant.

**Configuration d'Odoo** :

* `max_cron_threads` >= 1 (messages planifiés et envois en masse) ;
* paramètre système `web.base.url` = adresse publique d'Odoo, joignable par le connecteur ;
* en mode multi-processus (`workers` > 0), le proxy doit router `/websocket` vers le port
  gevent (notifications et bulles en temps réel).

**WhatsApp** : un téléphone avec WhatsApp ou WhatsApp Business pour scanner le QR code.

## Installation

1. Activez le module : l'assistant **Installation de WhatsApp Connect** s'ouvre.
2. Il liste chaque prérequis (vert = OK, rouge = à corriger, avec la solution).
3. Sous Linux, saisissez le compte administrateur du serveur et son mot de passe ; cliquez sur
   **Installer le connecteur** (ou copiez la commande d'installation manuelle dans un terminal).
4. Quand tout est vert, ouvrez les comptes WhatsApp et scannez le QR code.

L'assistant reste disponible dans **WhatsApp > Installation du connecteur** (administrateurs),
notamment pour mettre à jour le connecteur après une mise à jour du module.

## Connecteur (`bridge/`)

- `server.js`, `package.json` : connecteur WhatsApp Web (Baileys), API locale sur 127.0.0.1.
- `install.sh` (Linux, root) et `install.ps1` (Windows, administrateur) : installation ou mise à jour.
- `run_privileged.py` : lanceur utilisé par l'assistant (le mot de passe n'est jamais enregistré).
