from odoo.addons.account.tests.common import AccountTestInvoicingCommon


class FollowupTestCommon(AccountTestInvoicingCommon):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # Odoo 18 envoie les notifications aussitôt (puis les supprime) : les tests lisent la file d'envoi
        cls.env = cls.env(context=dict(cls.env.context, mail_notify_force_send=False))

    @classmethod
    def init_invoice(cls, *args, post=False, **kwargs):
        """ Odoo 18 : sans condition de paiement, l'échéance d'une facture est par défaut le jour de sa
        création (la date de la facture en Odoo 20). Les tests datent les impayés par la date de facture. """
        invoice = super().init_invoice(*args, post=False, **kwargs)
        if invoice.invoice_date:
            invoice.invoice_date_due = invoice.invoice_date
        if post:
            invoice.action_post()
        return invoice
