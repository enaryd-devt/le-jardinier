import re
from datetime import date

from odoo import api, models

from .statement_letter import DEFAULT_TONE, TONE_STYLE, statement_letter, tone_label

# Résumé du contenu d'une facture dans la colonne « Référence » du relevé
SUMMARY_MAX_CHARS = 70
SUMMARY_MAX_ITEMS = 2

# Périodes écrites dans les lignes ou la référence : « 27/01/2026 au 26/02/2026 », « 2026-01-27 au 2026-02-26 »,
# « 27/01/2026 - 26/02/2026 », « 27/01/2026 → 26/02/2026 »
_DATE = r"(\d{1,2}/\d{1,2}/\d{4}|\d{4}-\d{2}-\d{2})"
PERIOD_RE = re.compile(_DATE + r"\s*(?:au|à|->|→|-|–)\s*" + _DATE, re.IGNORECASE)


def _parse_date(text):
    try:
        if "-" in text:
            year, month, day = (int(part) for part in text.split("-"))
        else:
            day, month, year = (int(part) for part in text.split("/"))
        return date(year, month, day)
    except ValueError:
        return None


def invoice_period(move):
    """Période couverte par la facture (début, fin) lue dans ses lignes ou sa référence, sinon None.
    Avec plusieurs périodes, la plus large (du premier début à la dernière fin)."""
    texts = [line.name or "" for line in move.invoice_line_ids] + [move.ref or ""]
    starts, ends = [], []
    for text in texts:
        for start, end in PERIOD_RE.findall(text):
            start, end = _parse_date(start), _parse_date(end)
            if start and end and start <= end:
                starts.append(start)
                ends.append(end)
    if not starts:
        return None
    return min(starts), max(ends)


def invoice_summary(move):
    """Aperçu court d'une facture : « Formation Odoo ; Hébergement (+2 autres) · du 01/01/2026 au 31/01/2026 »."""
    if not move or not move.is_invoice(include_receipts=True):
        return ""
    period = invoice_period(move)
    period_text = f" · du {period[0].strftime('%d/%m/%Y')} au {period[1].strftime('%d/%m/%Y')}" if period else ""
    names = []
    for line in move.invoice_line_ids.filtered(lambda l: l.display_type == "product"):
        text = (line.name or line.product_id.display_name or "").strip().splitlines()
        text = re.sub(r"^\[[^\]]*\]\s*", "", text[0].strip()) if text else ""
        if text and text not in names:
            names.append(text)
    if not names:
        return period_text[3:]
    summary = " ; ".join(names[:SUMMARY_MAX_ITEMS])
    # La période est toujours affichée en entier : on raccourcit les articles pour lui laisser la place.
    max_chars = SUMMARY_MAX_CHARS - (len(period_text) // 2 if period_text else 0)
    if len(summary) > max_chars:
        summary = summary[:max_chars - 1].rstrip(" ;,") + "…"
    if len(names) > SUMMARY_MAX_ITEMS:
        others = len(names) - SUMMARY_MAX_ITEMS
        summary += f" (+{others} autre{'s' if others > 1 else ''})"
    return summary + period_text


# Libellés des 5 tranches d'ancienneté du module de relance, dans le même ordre
AGEING_LABELS = ["Non échu", "1 à 30 jours", "31 à 60 jours", "61 à 90 jours", "Plus de 90 jours"]


class ReportCustomerStatement(models.AbstractModel):
    _inherit = "report.om_account_followup.report_customer_statement"

    @api.model
    def _get_report_values(self, docids, data=None):
        """Ajoute le ton choisi à l'impression ; sans choix (envoi automatique), le ton est courtois."""
        data = data or {}
        # Impression depuis l'assistant : les clients arrivent dans « data » et non dans l'adresse du PDF
        docids = docids or data.get("partner_ids") or self.env.context.get("active_ids")
        values = super()._get_report_values(docids, data=data)
        tone = data.get("tone") or DEFAULT_TONE
        payment_days = int(data.get("payment_days") or 8)
        statement = values["statement"]
        level_text = values["level_text"]
        env = self.env

        def letter(partner):
            return statement_letter(env, partner, statement(partner), tone, payment_days, level_text(partner))

        def oldest_delay(partner):
            days = [line["days_overdue"] for group in statement(partner) for line in group["lines"]
                    if line["overdue"] and line["residual"] > 0 and not line["disputed"]]
            return max(days) if days else 0

        values.update({
            "tone": tone,
            "tone_label": tone_label(tone),
            "tone_style": TONE_STYLE.get(tone, TONE_STYLE[DEFAULT_TONE]),
            "payment_days": payment_days,
            "letter": letter,
            "oldest_delay": oldest_delay,
            "ageing_labels": AGEING_LABELS,
            "invoice_summary": lambda item: invoice_summary(item.get("move")) or item.get("ref") or "",
            # Pour la mise en page : articles et période séparés (la période sur sa propre petite ligne)
            "summary_parts": lambda item: (invoice_summary(item.get("move")) or item.get("ref") or "").split(" · du ", 1),
        })
        return values
