import logging

_logger = logging.getLogger(__name__)

# Odoo 18 : ``env`` n'est pas disponible dans le rendu des modèles de mail
PLACEHOLDERS = [
    ('{{ env.company.name }}', '{{ object.followup_company_name }}'),
    ('env.company.name', 'object.followup_company_name'),
]


def migrate(cr, version):
    """ The follow-up email templates are noupdate: name the company of the follow-up through the partner. """
    if not version:
        return
    for column in ('subject', 'body_html'):
        for old, new in PLACEHOLDERS:
            cr.execute(f"""
                UPDATE mail_template template
                   SET {column} = (
                        SELECT jsonb_object_agg(term.key, replace(term.value, %(old)s, %(new)s))
                          FROM jsonb_each_text(template.{column}) term
                       )
                  FROM ir_model_data data
                 WHERE data.model = 'mail.template'
                   AND data.module = 'om_account_followup'
                   AND data.res_id = template.id
                   AND template.{column}::text LIKE %(pattern)s
             RETURNING template.id
            """, {'old': old, 'new': new, 'pattern': f'%{old}%'})
            ids = [row[0] for row in cr.fetchall()]
            if ids:
                _logger.info("om_account_followup: %s of mail templates %s now uses %s", column, ids, new)
