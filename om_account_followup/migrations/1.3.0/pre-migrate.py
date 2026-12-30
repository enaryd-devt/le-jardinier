def migrate(cr, version):
    """ The multi-company rules of 1.0.x were loaded as noupdate: let the upgrade bring their new domain. """
    if not version:
        return
    cr.execute("""
        UPDATE ir_model_data
           SET noupdate = FALSE
         WHERE module = 'om_account_followup'
           AND model = 'ir.rule'
    """)
