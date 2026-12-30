"""Textes du relevé selon le ton choisi à l'impression."""
from odoo.tools import formatLang

TONES = [
    ("statement", "Relevé simple (informatif)"),
    ("courteous", "Rappel courtois"),
    ("firm", "Relance ferme"),
    ("formal_notice", "Mise en demeure"),
    ("level", "Texte du niveau de relance du client"),
]
DEFAULT_TONE = "courteous"

# Titre du document et couleurs de l'étiquette pour chaque ton
TONE_STYLE = {
    "statement": {"title": "Relevé de compte", "badge": "Relevé", "color": "#2563eb", "soft": "#dbeafe"},
    "courteous": {"title": "Rappel de paiement", "badge": "Rappel courtois", "color": "#0f9f8c", "soft": "#ccfbf1"},
    "firm": {"title": "Relance de paiement", "badge": "Relance", "color": "#d97706", "soft": "#fef3c7"},
    "formal_notice": {"title": "Mise en demeure de payer", "badge": "Mise en demeure", "color": "#dc2626",
                      "soft": "#fee2e2"},
    "level": {"title": "Relance de paiement", "badge": "Niveau de relance", "color": "#7c3aed", "soft": "#ede9fe"},
}


def tone_label(tone):
    return dict(TONES).get(tone, "")


def statement_letter(env, partner, groups, tone, payment_days, level_text=""):
    """Paragraphes du courrier, adaptés au ton choisi et aux montants échus du relevé."""
    overdue = [group for group in groups if group["total_overdue"] > 0]
    amounts = " et ".join(formatLang(env, group["total_overdue"], currency_obj=group["currency"])
                          for group in overdue)
    delay = f"{payment_days} jour{'s' if payment_days > 1 else ''}"
    company = env.company.name

    if tone == "level":
        paragraphs = [p.strip() for p in (level_text or "").split("\n\n") if p.strip()]
        return paragraphs or statement_letter(env, partner, groups, "courteous", payment_days)
    if tone == "statement" or not overdue:
        return [
            "Veuillez trouver ci-dessous le relevé de votre compte à ce jour.",
            "Nous restons à votre disposition pour toute question concernant ces montants.",
        ]
    if tone == "courteous":
        return [
            "Sauf erreur ou omission de notre part, les factures détaillées ci-dessous restent à régler, "
            f"pour un montant échu de {amounts}.",
            "Il s'agit sans doute d'un simple oubli : nous vous remercions de bien vouloir procéder à leur "
            "règlement dans les meilleurs délais.",
            "Si votre paiement a été effectué entre-temps, merci de ne pas tenir compte de ce rappel.",
        ]
    if tone == "firm":
        return [
            "Malgré nos précédents rappels, nous constatons que votre compte présente toujours un solde "
            f"échu de {amounts}.",
            f"Nous vous demandons de bien vouloir régulariser cette situation sous {delay} à compter de la "
            "réception de ce courrier.",
            "En cas de difficulté, nous vous invitons à contacter notre service comptable afin de convenir "
            "ensemble d'un échéancier de paiement.",
        ]
    return [
        f"Malgré nos différentes relances restées sans effet, la somme de {amounts} demeure impayée à ce jour.",
        f"Par la présente, nous vous mettons en demeure de régler l'intégralité de cette somme sous {delay} "
        "à compter de la réception de ce courrier.",
        f"À défaut de règlement dans ce délai, {company} se réserve le droit d'engager, sans autre préavis, "
        "toute procédure de recouvrement, les frais en résultant restant à votre charge.",
    ]
