import io

import xlsxwriter

from odoo import _, fields, http
from odoo.http import request
from odoo.http import content_disposition

XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
STATE_COLORS = {
    "read": "#53BDEB", "delivered": "#25D366", "sent": "#F5B700",
    "scheduled": "#9AA4B2", "draft": "#9AA4B2", "failed": "#E02424",
}


def _xlsx_response(workbook_writer, filename):
    output = io.BytesIO()
    workbook = xlsxwriter.Workbook(output, {"in_memory": True})
    workbook_writer(workbook)
    workbook.close()
    return request.make_response(output.getvalue(), headers=[
        ("Content-Type", XLSX), ("Content-Disposition", content_disposition(filename)),
    ])


class WhatsAppReportController(http.Controller):

    @http.route("/primetech_whatsapp/contact_template.xlsx", type="http", auth="user")
    def contact_template(self):
        """Modèle Excel pour importer les destinataires d'un envoi en masse."""
        def write(workbook):
            head = workbook.add_format({"bold": True, "font_color": "#FFFFFF", "bg_color": "#128C7E", "border": 1, "valign": "vcenter"})
            text = workbook.add_format({"num_format": "@", "border": 1})
            sheet = workbook.add_worksheet("Contacts")
            for col, (title, width) in enumerate([("Nom", 28), ("Téléphone", 20), ("Société", 26), ("Email", 30)]):
                sheet.write(0, col, title, head)
                sheet.set_column(col, col, width, text)
            sheet.set_row(0, 22)
            sheet.write_row(1, 0, ["Jean Mbarga", "699410678", "Mbarga SARL", "jean@exemple.cm"], text)
            sheet.write_row(2, 0, ["Awa Nkoulou", "+237 677 11 22 33", "", ""], text)
            sheet.freeze_panes(1, 0)
            guide = workbook.add_worksheet("Mode d'emploi")
            guide.set_column(0, 0, 110)
            title = workbook.add_format({"bold": True, "font_size": 14, "font_color": "#128C7E"})
            lines = [
                "Importer des contacts dans un envoi en masse WhatsApp",
                "1. Remplissez la feuille « Contacts » : une ligne par destinataire (supprimez les deux exemples).",
                "2. « Téléphone » est obligatoire. Sans indicatif, +237 est ajouté (ex. 699410678 devient +237 699 41 06 78).",
                "3. « Nom », « Société » et « Email » sont facultatifs. Le nom sert à la variable {nom} / {prenom} du message.",
                "4. Un contact déjà présent dans Odoo (même numéro) est réutilisé ; sinon il est créé.",
                "5. Dans l'envoi en masse, cliquez sur « Importer des contacts (Excel) » et choisissez ce fichier.",
            ]
            for row, line in enumerate(lines):
                guide.write(row * 2, 0, line, title if row == 0 else None)
        return _xlsx_response(write, "modele_contacts_whatsapp.xlsx")

    @http.route("/primetech_whatsapp/campaign/<int:campaign_id>/report.xlsx", type="http", auth="user")
    def campaign_report_xlsx(self, campaign_id):
        """Rapport Excel d'un envoi en masse : synthèse et détail par destinataire."""
        campaign = request.env["primetech.whatsapp.campaign"].browse(campaign_id).exists()
        if not campaign:
            return request.not_found()
        campaign.check_access("read")
        states = dict(request.env["primetech.whatsapp.message"]._fields["state"]._description_selection(request.env))
        tz_date = lambda value: fields.Datetime.context_timestamp(campaign, value).replace(tzinfo=None) if value else ""

        def write(workbook):
            title = workbook.add_format({"bold": True, "font_size": 16, "font_color": "#128C7E"})
            label = workbook.add_format({"bold": True, "font_color": "#54656F"})
            number = workbook.add_format({"bold": True, "font_size": 13})
            percent = workbook.add_format({"num_format": "0%", "bold": True, "font_size": 13})
            head = workbook.add_format({"bold": True, "font_color": "#FFFFFF", "bg_color": "#128C7E", "border": 1})
            cell = workbook.add_format({"border": 1, "valign": "top", "text_wrap": True})
            date = workbook.add_format({"border": 1, "num_format": "dd/mm/yyyy hh:mm", "valign": "top"})

            summary = workbook.add_worksheet("Synthèse")
            summary.set_column(0, 0, 30)
            summary.set_column(1, 1, 22)
            summary.write(0, 0, _("Rapport d'envoi WhatsApp"), title)
            summary.write(1, 0, campaign.name, label)
            rows = [
                (_("Compte WhatsApp"), campaign.account_id.name),
                (_("Début des envois"), tz_date(campaign.scheduled_at)),
                (_("Fin estimée"), tz_date(campaign.planned_end_at)),
                (_("Destinataires"), len(campaign.message_ids)),
                (_("En attente"), campaign.pending_count),
                (_("Envoyés (pas encore reçus)"), campaign.not_delivered_count),
                (_("Reçus, non lus"), campaign.delivered_count - campaign.read_count),
                (_("Lus"), campaign.read_count),
                (_("Non envoyés (échec)"), campaign.failed_count),
            ]
            for offset, (name, value) in enumerate(rows, start=3):
                summary.write(offset, 0, name, label)
                if hasattr(value, "year"):
                    summary.write_datetime(offset, 1, value, date)
                else:
                    summary.write(offset, 1, value, number)
            total = len(campaign.message_ids) or 1
            summary.write(13, 0, _("Taux de réception"), label)
            summary.write(13, 1, campaign.delivered_count / total, percent)
            summary.write(14, 0, _("Taux de lecture"), label)
            summary.write(14, 1, campaign.read_count / total, percent)
            chart = workbook.add_chart({"type": "pie"})
            chart.add_series({
                "name": _("Statut des messages"),
                "categories": ["Synthèse", 7, 0, 11, 0], "values": ["Synthèse", 7, 1, 11, 1],
                "points": [{"fill": {"color": color}} for color in ("#9AA4B2", "#F5B700", "#25D366", "#53BDEB", "#E02424")],
            })
            chart.set_title({"name": _("Statut des messages")})
            summary.insert_chart("D3", chart, {"x_scale": 1.1, "y_scale": 1.1})

            detail = workbook.add_worksheet("Détail")
            columns = [(_("Destinataire"), 28), (_("Numéro"), 18), (_("Prévu le"), 18), (_("Envoyé le"), 18),
                       (_("Statut"), 16), (_("Message"), 60), (_("Erreur"), 40)]
            for col, (name, width) in enumerate(columns):
                detail.write(0, col, name, head)
                detail.set_column(col, col, width)
            for row, line in enumerate(campaign.line_ids, start=1):
                message = line.message_id
                status = workbook.add_format({"border": 1, "bold": True, "font_color": STATE_COLORS.get(message.state, "#000000")})
                detail.write(row, 0, line.partner_id.display_name, cell)
                detail.write(row, 1, "+%s" % message.conversation_id.phone if message else "", cell)
                for col, value in ((2, message.scheduled_at), (3, message.date if message.state not in ("scheduled", "draft") else False)):
                    if value:
                        detail.write_datetime(row, col, tz_date(value), date)
                    else:
                        detail.write(row, col, "", cell)
                detail.write(row, 4, states.get(message.state, ""), status)
                detail.write(row, 5, message.body or "", cell)
                detail.write(row, 6, message.error_message or "", cell)
            detail.autofilter(0, 0, max(len(campaign.line_ids), 1), len(columns) - 1)
            detail.freeze_panes(1, 0)

        return _xlsx_response(write, "rapport_%s.xlsx" % campaign.name.replace("/", "-"))
