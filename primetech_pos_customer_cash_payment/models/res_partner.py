from odoo import _, fields, models


class ResPartner(models.Model):
    _inherit = "res.partner"

    pos_partner_balance_amount = fields.Monetary(
        string="Solde partenaire",
        compute="_compute_pos_partner_balance",
    )
    pos_partner_balance_direction = fields.Char(
        string="Situation",
        compute="_compute_pos_partner_balance",
    )
    pos_partner_balance_direction_code = fields.Selection(
        [
            ("partner_owes", "Le partenaire nous doit"),
            ("company_owes", "Nous devons au partenaire"),
            ("settled", "Solde réglé"),
        ],
        compute="_compute_pos_partner_balance",
    )
    pos_partner_balance_amount_display = fields.Char(
        compute="_compute_pos_partner_balance",
    )

    def _get_pos_partner_balance(self):
        """Return the unsigned global customer/supplier balance."""
        self.ensure_one()
        commercial_partner = self.commercial_partner_id
        lines = self.env["account.move.line"].search([
            ("partner_id", "child_of", commercial_partner.id),
            ("company_id", "=", self.env.company.id),
            ("parent_state", "=", "posted"),
            ("reconciled", "=", False),
            ("account_id.account_type", "in", ("asset_receivable", "liability_payable")),
        ])
        signed_balance = sum(lines.mapped("amount_residual"))
        if not signed_balance:
            direction, direction_code = _("Solde réglé"), "settled"
        elif signed_balance > 0:
            direction, direction_code = _("Le partenaire nous doit"), "partner_owes"
        else:
            direction, direction_code = _("Nous devons au partenaire"), "company_owes"
        return abs(signed_balance), direction, direction_code

    def _compute_pos_partner_balance(self):
        for partner in self:
            (
                partner.pos_partner_balance_amount,
                partner.pos_partner_balance_direction,
                partner.pos_partner_balance_direction_code,
            ) = partner._get_pos_partner_balance()
            partner.pos_partner_balance_amount_display = "{:,.0f}".format(
                partner.pos_partner_balance_amount
            ).replace(",", " ")

    pos_payment_count = fields.Integer(string="Paiements", compute="_compute_pos_payment_count")

    def _pos_payment_domain(self):
        self.ensure_one()
        return [
            ("partner_id", "child_of", self.commercial_partner_id.id),
            ("company_id", "in", self.env.companies.ids),
        ]

    def _compute_pos_payment_count(self):
        for partner in self:
            partner.pos_payment_count = (
                self.env["account.payment"].search_count(partner._pos_payment_domain()) if partner.id else 0
            )

    def _pos_balance_line_domain(self):
        self.ensure_one()
        # Same lines as _get_pos_partner_balance: their residuals add up to the balance.
        return [
            ("partner_id", "child_of", self.commercial_partner_id.id),
            ("company_id", "=", self.env.company.id),
            ("parent_state", "=", "posted"),
            ("reconciled", "=", False),
            ("account_id.account_type", "in", ("asset_receivable", "liability_payable")),
        ]

    def action_open_pos_balance_lines(self):
        """Open the open journal items that make up the partner balance."""
        self.ensure_one()
        return {
            "type": "ir.actions.act_window",
            "name": _("Écritures du solde : %s", self.commercial_partner_id.display_name),
            "res_model": "account.move.line",
            "view_mode": "list,form",
            "views": [
                (self.env.ref("primetech_pos_customer_cash_payment.view_move_line_partner_balance_list").id, "list"),
                (False, "form"),
            ],
            "domain": self._pos_balance_line_domain(),
            "context": {"group_by": ["account_id"], "create": False, "edit": False},
        }

    def action_open_partner_payments(self):
        """All incoming and outgoing payments of the partner, grouped."""
        self.ensure_one()
        return {
            "type": "ir.actions.act_window",
            "name": _("Paiements : %s", self.commercial_partner_id.display_name),
            "res_model": "account.payment",
            "view_mode": "list,form",
            "domain": self._pos_payment_domain(),
            "context": {
                "group_by": ["payment_type", "partner_type"],
                "default_partner_id": self.commercial_partner_id.id,
                "create": False,
            },
        }
