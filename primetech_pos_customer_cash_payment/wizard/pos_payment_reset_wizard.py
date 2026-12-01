from odoo import _, api, fields, models
from odoo.exceptions import UserError, ValidationError
from odoo.tools import float_compare

# Same choices as the POS cash in/out popup.
SETTLEMENTS = {
    ("customer", "inbound"): ["credit_sale", "loan_repayment", "deposit", "opening_debt"],
    ("customer", "outbound"): ["loan", "deposit_withdrawal"],
    ("supplier", "outbound"): ["vendor_bill", "supplier_advance"],
    ("supplier", "inbound"): ["vendor_refund", "supplier_advance_refund"],
}
SUBFIELDS = {
    ("customer", "inbound"): "settlement_customer_in",
    ("customer", "outbound"): "settlement_customer_out",
    ("supplier", "outbound"): "settlement_supplier_out",
    ("supplier", "inbound"): "settlement_supplier_in",
}
SETTLEMENT_LABELS = [
    ("credit_sale", "Règlement facture / vente à crédit"),
    ("loan_repayment", "Remboursement de prêt"),
    ("deposit", "Dépôt en compte"),
    ("opening_debt", "Règlement dette d'ouverture"),
    ("loan", "Prêt au client"),
    ("deposit_withdrawal", "Retrait de dépôt"),
    ("vendor_bill", "Règlement facture fournisseur"),
    ("supplier_advance", "Avance fournisseur"),
    ("vendor_refund", "Remboursement fournisseur"),
    ("supplier_advance_refund", "Retour d'avance fournisseur"),
]


class PosPaymentResetWizard(models.TransientModel):
    _name = "pos.payment.reset.wizard"
    _description = "Correction d'un paiement POS"

    payment_id = fields.Many2one("account.payment", string="Paiement", required=True, readonly=True)
    currency_id = fields.Many2one(related="payment_id.currency_id")
    session_id = fields.Many2one(related="payment_id.pos_session_id", string="Session POS")
    session_closed = fields.Boolean(compute="_compute_session_closed")
    original_summary = fields.Char(string="Paiement actuel", compute="_compute_original_summary")

    partner_type = fields.Selection(
        [("customer", "Client"), ("supplier", "Fournisseur")], string="Compte", required=True)
    payment_type = fields.Selection(
        [("inbound", "Entrée de caisse (encaissement)"), ("outbound", "Sortie de caisse (décaissement)")],
        string="Sens", required=True)
    partner_id = fields.Many2one("res.partner", string="Partenaire", required=True)
    # One list per account/direction so that only the POS choices are offered.
    settlement_customer_in = fields.Selection(
        [item for item in SETTLEMENT_LABELS if item[0] in SETTLEMENTS[("customer", "inbound")]],
        string="Nature (encaissement client)", default="credit_sale")
    settlement_customer_out = fields.Selection(
        [item for item in SETTLEMENT_LABELS if item[0] in SETTLEMENTS[("customer", "outbound")]],
        string="Nature (décaissement client)", default="loan")
    settlement_supplier_out = fields.Selection(
        [item for item in SETTLEMENT_LABELS if item[0] in SETTLEMENTS[("supplier", "outbound")]],
        string="Nature (décaissement fournisseur)", default="vendor_bill")
    settlement_supplier_in = fields.Selection(
        [item for item in SETTLEMENT_LABELS if item[0] in SETTLEMENTS[("supplier", "inbound")]],
        string="Nature (encaissement fournisseur)", default="vendor_refund")
    settlement_type = fields.Selection(
        SETTLEMENT_LABELS, string="Nature", compute="_compute_settlement_type", store=True)
    amount = fields.Monetary(string="Montant", currency_field="currency_id", required=True)
    opening_line_ids = fields.Many2many(
        "account.move.line", string="Dettes d'ouverture à régler",
        domain="[('id', 'in', available_opening_line_ids)]")
    available_opening_line_ids = fields.Many2many(
        "account.move.line", compute="_compute_available_opening_lines")
    memo = fields.Char(string="Libellé")
    reason = fields.Text(string="Motif de la correction", required=True)

    @api.model
    def default_get(self, fields_list):
        values = super().default_get(fields_list)
        payment = self.env["account.payment"].browse(values.get("payment_id") or self.env.context.get("default_payment_id"))
        if payment:
            settlement = payment.pos_settlement_type
            if settlement == "deposit" and payment.pos_credit_invoice_ids:
                settlement = "credit_sale"
            subfield = SUBFIELDS.get((payment.partner_type, payment.payment_type))
            if subfield and settlement in SETTLEMENTS[(payment.partner_type, payment.payment_type)]:
                values[subfield] = settlement
            values.update({
                "partner_type": payment.partner_type,
                "payment_type": payment.payment_type,
                "partner_id": payment.partner_id.id,
                "amount": payment.amount,
                "memo": payment.memo,
                "opening_line_ids": [(6, 0, payment.pos_opening_debt_line_ids.ids)],
            })
        return values

    @api.depends("session_id.state")
    def _compute_session_closed(self):
        for wizard in self:
            wizard.session_closed = wizard.session_id.state == "closed"

    @api.depends("payment_id")
    def _compute_original_summary(self):
        labels = dict(SETTLEMENT_LABELS)
        for wizard in self:
            payment = wizard.payment_id
            wizard.original_summary = "%s - %s - %s %s - %s" % (
                dict(payment._fields["partner_type"].selection).get(payment.partner_type, ""),
                payment.partner_id.display_name or "",
                payment.amount, payment.currency_id.symbol or "",
                labels.get(payment.pos_settlement_type, payment.pos_settlement_type or ""),
            )

    @api.depends("partner_type", "payment_type", "settlement_customer_in", "settlement_customer_out",
                 "settlement_supplier_out", "settlement_supplier_in")
    def _compute_settlement_type(self):
        for wizard in self:
            subfield = SUBFIELDS.get((wizard.partner_type, wizard.payment_type))
            wizard.settlement_type = wizard[subfield] if subfield else False

    @api.depends("partner_id", "settlement_type", "session_id")
    def _compute_available_opening_lines(self):
        for wizard in self:
            lines = self.env["account.move.line"]
            if wizard.settlement_type == "opening_debt" and wizard.partner_id and wizard.session_id:
                lines = wizard.session_id._pos_opening_debt_lines(wizard.partner_id)
                # Debts currently settled by this payment become open again.
                lines |= wizard.payment_id.pos_opening_debt_line_ids.filtered(
                    lambda line: line.partner_id.commercial_partner_id == wizard.partner_id.commercial_partner_id)
            wizard.available_opening_line_ids = lines

    @api.onchange("partner_id", "settlement_type")
    def _onchange_opening_lines(self):
        if self.settlement_type != "opening_debt":
            self.opening_line_ids = [(5, 0, 0)]
        else:
            self.opening_line_ids = self.opening_line_ids & self.available_opening_line_ids

    def _check_choices(self):
        self.ensure_one()
        payment = self.payment_id
        if not self.settlement_type or self.settlement_type not in SETTLEMENTS.get((self.partner_type, self.payment_type), []):
            raise ValidationError(_("Cette nature de paiement ne correspond pas au compte et au sens choisis."))
        if self.amount <= 0:
            raise ValidationError(_("Le montant doit être supérieur à zéro."))
        if self.session_closed:
            rounding = payment.currency_id.rounding
            if float_compare(self.amount, payment.amount, precision_rounding=rounding) or (
                self.payment_type != payment.payment_type
            ):
                raise UserError(_(
                    "La session %s est clôturée : les espèces ont été comptées. Le montant et le sens "
                    "(entrée / sortie) ne peuvent plus changer.", self.session_id.name))
        if self.settlement_type == "opening_debt" and not self.opening_line_ids:
            raise ValidationError(_("Sélectionnez au moins une dette d'ouverture à régler."))

    def _check_balances(self):
        """Same limits as in the POS, checked once the payment is unreconciled."""
        self.ensure_one()
        session = self.session_id
        rounding = self.currency_id.rounding
        if not session:
            return
        if self.settlement_type == "loan_repayment":
            open_loan = session._pos_open_loan_amount(self.partner_id)
            if float_compare(self.amount, open_loan, precision_rounding=rounding) > 0:
                raise ValidationError(_(
                    "Le remboursement dépasse le prêt restant du client (%s). Choisissez « Dépôt en compte » "
                    "pour le surplus ou réduisez le montant.", open_loan))
        elif self.settlement_type == "deposit_withdrawal":
            available = session._pos_available_deposit_amount(self.partner_id)
            if float_compare(self.amount, available, precision_rounding=rounding) > 0:
                raise ValidationError(_("Le retrait dépasse le dépôt disponible du client (%s).", available))
        elif self.settlement_type == "opening_debt":
            total = sum(self.opening_line_ids.mapped("amount_residual"))
            if float_compare(self.amount, total, precision_rounding=rounding) > 0:
                raise ValidationError(_(
                    "Le montant dépasse les dettes d'ouverture sélectionnées (%s).", total))

    def action_confirm(self):
        self.ensure_one()
        self._check_choices()
        payment = self.payment_id
        payment._pos_reset_to_draft(self.reason)
        self._check_balances()
        session = self.session_id
        values = {
            "partner_type": self.partner_type,
            "payment_type": self.payment_type,
            "partner_id": self.partner_id.commercial_partner_id.id,
            "amount": self.amount,
            "memo": self.memo or payment.memo,
            "pos_settlement_type": self.settlement_type,
            "pos_opening_debt_line_ids": [(6, 0, self.opening_line_ids.ids)],
        }
        if session:
            values["payment_method_line_id"] = session._get_payment_method_line(
                payment.journal_id, self.payment_type).id
        payment.write(values)
        payment.action_post()
        return {
            "type": "ir.actions.act_window",
            "res_model": "account.payment",
            "res_id": payment.id,
            "view_mode": "form",
            "target": "current",
        }
