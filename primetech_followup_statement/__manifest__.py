{
    "name": "PrimeTech - Relevé de relance",
    "summary": "Relevé client moderne, ton de la relance choisi à l'impression",
    "version": "18.0.1.1.0",
    "category": "Accounting",
    "author": "PrimeTech Services",
    "website": "https://primetechafrik.com",
    "license": "LGPL-3",
    "depends": ["om_account_followup"],
    "data": [
        "security/ir.model.access.csv",
        "views/res_partner_views.xml",
        "views/followup_send_views.xml",
        "wizard/statement_print_wizard_views.xml",
        "report/statement_templates.xml",
    ],
    "installable": True,
    "application": False,
}
