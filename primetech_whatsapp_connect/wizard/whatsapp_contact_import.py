import base64
import csv
import io
import unicodedata

from odoo import _, fields, models
from odoo.exceptions import UserError

# En-têtes acceptés (sans accents ni majuscules) pour chaque colonne du modèle.
COLUMNS = {
    "name": {"nom", "name", "nom complet", "contact"},
    "phone": {"telephone", "tel", "phone", "mobile", "whatsapp", "numero", "numero whatsapp"},
    "company": {"societe", "entreprise", "company", "organisation"},
    "email": {"email", "e-mail", "courriel", "mail"},
}


def _key(value):
    text = unicodedata.normalize("NFD", str(value or "")).encode("ascii", "ignore").decode()
    return " ".join(text.lower().replace("*", " ").replace("_", " ").split())


class WhatsAppContactImport(models.TransientModel):
    """Import de destinataires d'un envoi en masse depuis un fichier Excel (ou CSV)."""
    _name = "primetech.whatsapp.contact.import"
    _description = "Importer des contacts WhatsApp (Excel)"

    campaign_id = fields.Many2one("primetech.whatsapp.campaign", required=True, ondelete="cascade")
    file = fields.Binary(string="Fichier Excel ou CSV", required=True)
    filename = fields.Char()

    def action_download_template(self):
        return {"type": "ir.actions.act_url", "url": "/primetech_whatsapp/contact_template.xlsx", "target": "self"}

    def _read_rows(self):
        # Odoo 20 : le champ fichier renvoie un BinaryValue (octets bruts via .content).
        data = self.file.content if hasattr(self.file, "content") else base64.b64decode(self.file or b"")
        name = (self.filename or "").lower()
        if name.endswith(".csv"):
            text = data.decode("utf-8-sig", errors="replace")
            dialect = csv.Sniffer().sniff(text[:2048], delimiters=",;\t") if text.strip() else csv.excel
            return list(csv.reader(io.StringIO(text), dialect))
        try:
            import openpyxl
            workbook = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        except Exception as exc:
            raise UserError(_("Fichier illisible : utilisez le modèle Excel (.xlsx) ou un fichier CSV.")) from exc
        sheet = workbook.worksheets[0]
        return [list(row) for row in sheet.iter_rows(values_only=True)]

    def action_import(self):
        self.ensure_one()
        rows = [row for row in self._read_rows() if any(cell not in (None, "") for cell in row)]
        if not rows:
            raise UserError(_("Le fichier est vide."))
        header = [_key(cell) for cell in rows[0]]
        index = {}
        for column, aliases in COLUMNS.items():
            for position, title in enumerate(header):
                if title in aliases:
                    index[column] = position
                    break
        if "phone" not in index:
            raise UserError(_("Colonne « Téléphone » introuvable : téléchargez et utilisez le modèle Excel."))
        Partner = self.env["res.partner"]
        Conversation = self.env["primetech.whatsapp.conversation"]
        account = self.campaign_id.account_id
        created = existing = skipped = 0
        partners = Partner.browse()
        for row in rows[1:]:
            value = lambda column: str(row[index[column]]).strip() if column in index and index[column] < len(row) and row[index[column]] not in (None, "") else ""
            raw_phone = value("phone")
            if raw_phone.endswith(".0"):  # nombre saisi dans Excel
                raw_phone = raw_phone[:-2]
            phone = Conversation.international_phone(raw_phone, account=account)
            if len(phone) < 8:
                skipped += 1
                continue
            partner = Conversation._find_partner(phone)
            if partner:
                existing += 1
            else:
                company = Partner.browse()
                if value("company"):
                    # Contact rattaché à sa société (fiche société existante ou créée).
                    company = Partner.search([("is_company", "=", True), ("name", "=ilike", value("company"))], limit=1)
                    if not company:
                        company = Partner.create({"name": value("company"), "is_company": True})
                partner = Partner.create({
                    "name": value("name") or "+%s" % phone,
                    "phone": "+%s" % phone,
                    "email": value("email") or False,
                    "parent_id": company.id or False,
                })
                created += 1
            partners |= partner
        self.campaign_id.partner_ids = [(4, partner.id) for partner in partners]
        message = _("%(total)s destinataires ajoutés : %(created)s nouveaux contacts, %(existing)s déjà connus.",
                    total=len(partners), created=created, existing=existing)
        if skipped:
            message += " " + _("%s lignes ignorées (numéro manquant ou invalide).", skipped)
        self.campaign_id.message_post(body=message)
        return {
            "type": "ir.actions.client", "tag": "display_notification",
            "params": {"title": _("Import terminé"), "message": message, "type": "success",
                       "next": {"type": "ir.actions.act_window_close"}},
        }
