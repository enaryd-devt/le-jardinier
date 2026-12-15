from markupsafe import Markup

from odoo import _, fields, models
from odoo.exceptions import UserError


class AccountPayment(models.Model):
    _inherit = "account.payment"

    def _compute_payment_receipt_title(self):
        super()._compute_payment_receipt_title()
        if self.env.context.get("partner_balance_receipt"):
            self.payment_receipt_title = _("Reçu de solde partenaire")

    pos_customer_cash_payment = fields.Boolean(
        string="Paiement client en espèces depuis le POS", copy=False, readonly=True
    )
    pos_loan_repayment_ids = fields.Many2many(
        "account.payment", "primetech_pos_loan_repayment_rel",
        "loan_payment_id", "repayment_payment_id",
        string="Remboursements du prêt", copy=False, readonly=True,
    )
    pos_loan_payment_ids = fields.Many2many(
        "account.payment", "primetech_pos_loan_repayment_rel",
        "repayment_payment_id", "loan_payment_id",
        string="Prêts remboursés", copy=False, readonly=True,
    )
    pos_credit_invoice_ids = fields.Many2many(
        "account.move", "primetech_pos_credit_payment_invoice_rel",
        "payment_id", "move_id", string="Factures à crédit réglées",
        copy=False, readonly=True,
    )
    pos_opening_debt_line_ids = fields.Many2many(
        "account.move.line", "primetech_pos_opening_debt_payment_line_rel",
        "payment_id", "move_line_id", string="Dettes d'ouverture réglées au POS",
        copy=False, readonly=True,
    )
    pos_settlement_type = fields.Selection(
        [
            ("loan", "Prêt partenaire"),
            ("loan_repayment", "Remboursement prêt"),
            ("credit_sale", "Règlement vente à crédit"),
            ("opening_debt", "Règlement dette d'ouverture"),
            ("deposit", "Dépôt partenaire"),
            ("deposit_withdrawal", "Retrait de dépôt"),
            ("vendor_bill", "Règlement facture fournisseur"),
            ("supplier_advance", "Avance fournisseur"),
            ("vendor_refund", "Remboursement fournisseur"),
            ("supplier_advance_refund", "Retour avance fournisseur"),
        ], string="Nature du paiement POS", copy=False, readonly=True,
    )
    pos_deposit_use_ids = fields.Many2many(
        "account.payment", "primetech_pos_deposit_use_rel",
        "deposit_payment_id", "use_payment_id",
        string="Utilisations du dépôt", copy=False, readonly=True,
    )
    pos_deposit_payment_ids = fields.Many2many(
        "account.payment", "primetech_pos_deposit_use_rel",
        "use_payment_id", "deposit_payment_id",
        string="Dépôts utilisés", copy=False, readonly=True,
    )
    pos_supplier_bill_ids = fields.Many2many(
        "account.move", "primetech_pos_supplier_payment_bill_rel",
        "payment_id", "move_id", string="Supplier bills settled",
        copy=False, readonly=True,
    )
    pos_balance_before = fields.Monetary(
        string="Solde avant paiement", currency_field="currency_id", copy=False, readonly=True
    )
    pos_balance_after = fields.Monetary(
        string="Solde après paiement", currency_field="currency_id", copy=False, readonly=True
    )
    pos_balance_before_direction = fields.Selection(
        [
            ("partner_owes", "Le partenaire nous doit"),
            ("customer_owes", "Customer owes company"),
            ("company_owes", "Company owes partner"),
            ("supplier_owes", "Supplier owes company"),
            ("settled", "Settled"),
        ],
        string="Balance situation before payment",
        copy=False,
        readonly=True,
    )
    pos_balance_after_direction = fields.Selection(
        [
            ("partner_owes", "Le partenaire nous doit"),
            ("customer_owes", "Customer owes company"),
            ("company_owes", "Company owes partner"),
            ("supplier_owes", "Supplier owes company"),
            ("settled", "Settled"),
        ],
        string="Balance situation after payment",
        copy=False,
        readonly=True,
    )
    receipt_balance_snapshot_before = fields.Monetary(
        string="Receipt balance before", currency_field="currency_id", copy=False, readonly=True
    )
    receipt_balance_snapshot_after = fields.Monetary(
        string="Receipt balance at date", currency_field="currency_id", copy=False, readonly=True
    )
    receipt_balance_snapshot_before_label = fields.Char(copy=False, readonly=True)
    receipt_balance_snapshot_after_label = fields.Char(copy=False, readonly=True)
    receipt_balance_snapshot_date = fields.Datetime(copy=False, readonly=True)

    def _pos_balance_direction_label(self, direction):
        """Return the receipt wording of an unsigned accounting balance."""
        self.ensure_one()
        return {
            "partner_owes": _("Le partenaire nous doit"),
            "customer_owes": _("Client nous doit"),
            "company_owes": _("Nous devons au partenaire"),
            "supplier_owes": _("Fournisseur nous doit"),
            "settled": _("Solde réglé"),
        }.get(direction, "")

    def _get_partner_receipt_balance_values(self):
        """Return unsigned before/after balances for the A4 payment receipt."""
        self.ensure_one()
        if not self.partner_id or self.partner_type not in ("customer", "supplier"):
            return {"before_amount": 0.0, "after_amount": 0.0, "before_label": "", "after_label": ""}
        if self.receipt_balance_snapshot_date and not self.env.context.get("partner_balance_receipt"):
            return {
                "before_amount": self.receipt_balance_snapshot_before,
                "after_amount": self.receipt_balance_snapshot_after,
                "before_label": self.receipt_balance_snapshot_before_label,
                "after_label": self.receipt_balance_snapshot_after_label,
            }
        lines = self.env["account.move.line"].search([
            ("partner_id", "child_of", self.partner_id.commercial_partner_id.id),
            ("company_id", "=", self.company_id.id),
            ("parent_state", "=", "posted"),
            ("reconciled", "=", False),
            ("account_id.account_type", "in", ("asset_receivable", "liability_payable")),
        ])
        after_signed = sum(lines.mapped("amount_residual"))
        payment_line = self.move_id.line_ids.filtered(
            lambda line: line.account_id.account_type in ("asset_receivable", "liability_payable")
            and line.partner_id.commercial_partner_id == self.partner_id.commercial_partner_id
        )[:1]
        before_signed = after_signed - (payment_line.balance if payment_line else 0.0)

        def label(value):
            if not value:
                return _("Solde réglé")
            return _("Le partenaire nous doit") if value > 0 else _("Nous devons au partenaire")

        values = {
            "before_amount": abs(before_signed),
            "after_amount": abs(after_signed),
            "before_label": label(before_signed),
            "after_label": label(after_signed),
        }
        # A receipt is legal evidence: retain the balance shown at its first
        # printing date instead of recalculating it on later reprints.
        if self.id and not self.env.context.get("partner_balance_receipt"):
            self.sudo().write({
                "receipt_balance_snapshot_before": values["before_amount"],
                "receipt_balance_snapshot_after": values["after_amount"],
                "receipt_balance_snapshot_before_label": values["before_label"],
                "receipt_balance_snapshot_after_label": values["after_label"],
                "receipt_balance_snapshot_date": fields.Datetime.now(),
            })
        return values


    # ------------------------------------------------------------------
    # Correction of a POS payment by a manager
    # ------------------------------------------------------------------
    pos_reset_pending = fields.Boolean(
        string="Correction POS en cours", copy=False, readonly=True,
        help="Paiement POS remis en brouillon par un responsable : sa revalidation refait les "
             "rapprochements et le mouvement de caisse de la session.")
    pos_reset_reason = fields.Text(string="Motif de la correction", copy=False, readonly=True)
    pos_reset_user_id = fields.Many2one("res.users", string="Remis en brouillon par", copy=False, readonly=True)
    pos_reset_date = fields.Datetime(string="Remis en brouillon le", copy=False, readonly=True)
    pos_reset_locked_amount = fields.Monetary(
        string="Montant imposé", currency_field="currency_id", copy=False, readonly=True,
        help="Ancien verrou des sessions clôturées, conservé pour compatibilité : le montant est désormais "
             "corrigeable et l'écart avec les espèces comptées est enregistré en écart de caisse.")
    pos_reset_count = fields.Integer(string="Corrections", copy=False, readonly=True)
    pos_can_reset = fields.Boolean(compute="_compute_pos_can_reset")

    def _compute_pos_can_reset(self):
        manager = self._pos_user_is_reset_manager()
        for payment in self:
            payment.pos_can_reset = bool(
                manager and payment.pos_customer_cash_payment and payment.state in ("in_process", "paid")
            )

    def _pos_user_is_reset_manager(self):
        user = self.env.user
        return self.env.su or user.has_group("point_of_sale.group_pos_manager") or user.has_group(
            "account.group_account_manager")

    def _pos_statement_lines(self):
        return self.env["account.bank.statement.line"].search([("pos_customer_cash_payment_id", "in", self.ids)])

    def action_draft(self):
        if not self.env.context.get("pos_payment_reset") and self.filtered("pos_customer_cash_payment"):
            raise UserError(_(
                "Un paiement effectué au point de vente se remet en brouillon avec le bouton "
                "« Corriger (remettre en brouillon) », réservé aux responsables : le mouvement de caisse "
                "de la session est corrigé en même temps."
            ))
        return super().action_draft()

    def action_cancel(self):
        blocked = self.filtered(lambda p: p.pos_customer_cash_payment and p._pos_statement_lines())
        if blocked:
            raise UserError(_(
                "Le paiement %s a un mouvement d'espèces dans une session de caisse clôturée : les espèces "
                "ont été comptées. Corrigez-le (partenaire, libellé) puis revalidez-le au lieu de l'annuler.",
                ", ".join(blocked.mapped("name")),
            ))
        self.filtered("pos_reset_pending").write({"pos_reset_pending": False})
        return super().action_cancel()

    def _pos_reset_to_draft(self, reason):
        """Unpost POS payments so that a manager can correct them."""
        if not self._pos_user_is_reset_manager():
            raise UserError(_(
                "Seul un responsable du point de vente ou de la comptabilité peut corriger un paiement POS."))
        if not (reason or "").strip():
            raise UserError(_("Indiquez le motif de la correction."))
        for payment in self:
            if not payment.pos_customer_cash_payment or payment.state not in ("in_process", "paid"):
                raise UserError(_("Seul un paiement POS validé peut être remis en brouillon."))
            session = payment.pos_session_id
            statement_lines = payment._pos_statement_lines()
            settlement_labels = dict(payment._fields["pos_settlement_type"].selection)
            before = "%s %s, %s, %s" % (
                payment.amount, payment.currency_id.symbol or "", payment.partner_id.display_name,
                settlement_labels.get(payment.pos_settlement_type, ""))
            # Unposting the payment also removes its reconciliations (invoices,
            # loans, deposits, opening debts and the cash suspense line).
            payment.with_context(pos_payment_reset=True).action_draft()
            session_closed = not session or session.state == "closed"
            if not session_closed:
                # Open session: the cash line is recreated with the corrected
                # amount when the payment is posted again.
                statement_lines.unlink()
            settlement = payment.pos_settlement_type
            if settlement == "deposit" and payment.pos_credit_invoice_ids:
                # The remainder of an invoice settlement had become a deposit.
                settlement = "credit_sale"
            values = {
                "pos_reset_pending": True,
                "pos_reset_reason": reason,
                "pos_reset_user_id": self.env.uid,
                "pos_reset_date": fields.Datetime.now(),
                "pos_reset_locked_amount": 0.0,
                "pos_reset_count": payment.pos_reset_count + 1,
                "pos_settlement_type": settlement,
                "pos_credit_invoice_ids": [(5, 0, 0)],
                "pos_loan_payment_ids": [(5, 0, 0)],
                "pos_supplier_bill_ids": [(5, 0, 0)],
                "pos_deposit_payment_ids": [(5, 0, 0)],
            }
            if settlement != "opening_debt":
                values["pos_opening_debt_line_ids"] = [(5, 0, 0)]
            payment.write(values)
            note = (_("Session clôturée : le mouvement de caisse prendra le montant corrigé et un écart de "
                      "caisse compensera la différence avec les espèces comptées.") if session_closed
                    else _("Le mouvement de caisse de la session sera recréé à la revalidation."))
            payment.message_post(body=Markup("<b>%s</b><br/>%s : %s<br/>%s : %s<br/>%s") % (
                _("Paiement POS remis en brouillon pour correction"),
                _("Motif"), reason, _("Avant correction"), before, note))
        return True

    def action_post(self):
        pending = self.filtered("pos_reset_pending")
        for payment in pending:
            statement_line = payment._pos_statement_lines()[:1]
            if statement_line and (statement_line.amount > 0) != (payment.payment_type == "inbound"):
                raise UserError(_(
                    "La session %(session)s est clôturée : le paiement %(payment)s doit rester une "
                    "%(direction)s de caisse.",
                    session=payment.pos_session_id.name, payment=payment.name,
                    direction=_("entrée") if statement_line.amount > 0 else _("sortie"),
                ))
            session = payment.pos_session_id
            if session and payment.journal_id != session.cash_journal_id:
                raise UserError(_(
                    "Le paiement %s doit rester dans le journal de caisse de sa session.", payment.name))
            if payment.journal_id.suspense_account_id:
                payment.force_outstanding_account_id = payment.journal_id.suspense_account_id
        result = super().action_post()
        for payment in pending:
            session = payment.pos_session_id
            if session:
                session._pos_apply_payment_settlement(payment, payment.pos_opening_debt_line_ids.ids)
                label = " - ".join(part for part in (session.name, payment.name, payment.memo) if part)
                session._set_payment_label(payment, label)
                if session.state == "closed":
                    session._pos_update_closed_cash_line(payment, label)
                session._pos_link_cash_statement_line(payment, label)
                after, after_direction = session._pos_partner_global_balance(payment.partner_id)
                payment.write({
                    "pos_balance_after": after,
                    "pos_balance_after_direction": after_direction,
                    "receipt_balance_snapshot_date": False,
                })
            payment.write({"pos_reset_pending": False, "pos_reset_locked_amount": 0.0})
            payment.message_post(body=_(
                "Paiement POS corrigé et revalidé : rapprochements et mouvement de caisse mis à jour."))
        return result

    def action_pos_open_reset_wizard(self):
        self.ensure_one()
        return {
            "type": "ir.actions.act_window",
            "name": _("Corriger un paiement POS"),
            "res_model": "pos.payment.reset.wizard",
            "view_mode": "form",
            "target": "new",
            "context": {"default_payment_id": self.id},
        }


class AccountBankStatementLine(models.Model):
    _inherit = "account.bank.statement.line"

    pos_customer_cash_payment_id = fields.Many2one(
        "account.payment", string="Paiement partenaire POS", copy=False, readonly=True
    )
