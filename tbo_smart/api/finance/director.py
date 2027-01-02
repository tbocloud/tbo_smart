"""The Finance Director report's figures for the TBO Support hub (docs/hub-leads-api.md §2.37b).

The hub's Finance report is laid out as the Finance Director's slides: the financial year till
the report date, the month against the one before, revenue and expense from the books (by
month, department and expense type), the month's quotations, invoices and expense entries, and
what clients owe and the company owes as on the report date. This sends the rows; the hub adds
them up, names the departments (from cost centers and lead departments) and the expense types
(from the expense accounts), so both can change without a release here.

Every figure is as the developer notes of the sample report define it:
- revenue: GL Entry on accounts with root type Income, credit less debit (sales tax, GST
  or VAT, is a liability, so it is never in it); expense: root type Expense, debit less credit (supplier bills,
  payroll and claims alike, not only expense claims);
- a quotation's amount is before tax (base_net_total), by transaction date; its department is
  its lead's (the quotation's own lead, or its customer's);
- what clients and suppliers owe is as on the report date (the Payment Ledger up to it), per
  invoice and bill, with its due date;
- cash and bank leave out transfers between the company's own accounts.
"""

from collections import defaultdict

import erpnext
import frappe
from frappe.query_builder.functions import DateFormat, Sum
from frappe.utils import flt, getdate

from tbo_smart.api.hub_reports import CASH_ACCOUNT_TYPES, MAX_ROWS, FinanceMonth, has, with_names

# the part of a voucher's remark shown beside it
REMARK_CHARS = 80
# vouchers that book salaries; without salary access their lines are added up
PAYROLL_VOUCHERS = ("Payroll Entry", "Salary Slip")


def fiscal_year_start(end, company: str):
	"""The first day of the financial year `end` falls in (1 April where no Fiscal Year says)."""
	try:
		from erpnext.accounts.utils import get_fiscal_year

		return getdate(get_fiscal_year(end, company=company)[1])
	except Exception:
		end = getdate(end)
		return getdate(f"{end.year if end.month >= 4 else end.year - 1}-04-01")


class FinanceDirector(FinanceMonth):
	"""The period's and the financial year's rows. `series` adds the year's ledger by month
	and its quotations; the hub asks the period before without them."""

	def __init__(self, company: str, start, end, see_salaries: bool, series: bool = True):
		super().__init__(company, start, end, see_salaries)
		self.series = series
		self.year_start = min(fiscal_year_start(end, company), start)

	def report(self) -> dict:
		quotations = self.director_quotations(self.year_start if self.series else self.start)
		invoices = self.director_invoices()
		open_invoices = self.open_invoices()
		payables = self.bills()
		with_names(quotations + invoices, "Customer", "customer", "customer_name")
		receivables = [
			{
				"invoice": row.name,
				"customer": row.customer,
				"due_date": row.due_date or row.posting_date,
				"outstanding": flt(row.outstanding_amount),
			}
			for row in open_invoices
		]
		with_names(receivables, "Customer", "customer", "customer_name")
		with_names(payables, "Supplier", "supplier", "supplier_name")
		return {
			"currency": erpnext.get_company_currency(self.company),
			"company": self.company,
			"year_start": self.year_start,
			"access": {"salaries": self.see_salaries},
			"ledger": self.ledger(self.year_start) if self.series else [],
			"period_ledger": self.ledger(self.start, by_month=False),
			"accounts": self.accounts(),
			"cost_centers": self.cost_centers(),
			"quotations": quotations,
			"invoices": invoices,
			"collected": sum(flt(row.amount) for row in self.received()),
			"expense_entries": self.expense_entries(),
			"receivables": receivables,
			"payables": payables,
			"cash_flow": self.cash_flow(),
		}

	# ----- the books -----

	def ledger(self, since, by_month: bool = True) -> list[dict]:
		"""Income and expense from `since` to the period's end, by account and cost center (and
		month): {month?, account, cost_center, amount}, income credit less debit, expense debit
		less credit, so both are positive as booked. Income from a sales invoice also carries
		the invoice's own cost center, its customer and the lead the customer came from, so the
		hub places it in the same department as the invoice when its lines name none."""
		Entry = frappe.qb.DocType("GL Entry")
		Account = frappe.qb.DocType("Account")
		Invoice = frappe.qb.DocType("Sales Invoice")
		Customer = frappe.qb.DocType("Customer")
		query = (
			frappe.qb.from_(Entry)
			.join(Account)
			.on(Account.name == Entry.account)
			.left_join(Invoice)
			.on((Entry.voucher_type == "Sales Invoice") & (Invoice.name == Entry.voucher_no))
			.left_join(Customer)
			.on(Customer.name == Invoice.customer)
			.select(
				Entry.account,
				Entry.cost_center,
				Account.root_type,
				Sum(Entry.debit - Entry.credit).as_("debit"),
				Invoice.cost_center.as_("invoice_cost_center"),
				Invoice.customer,
				Customer.lead_name.as_("lead"),
			)
			.where(
				(Entry.is_cancelled == 0)
				& (Entry.company == self.company)
				& Account.root_type.isin(("Income", "Expense"))
				& Entry.posting_date[since : self.end]
			)
			.groupby(
				Entry.account,
				Entry.cost_center,
				Account.root_type,
				Invoice.cost_center,
				Invoice.customer,
				Customer.lead_name,
			)
		)
		if by_month:
			month = DateFormat(Entry.posting_date, "%Y-%m")
			query = query.select(month.as_("month")).groupby(month)
		rows = []
		for row in query.run(as_dict=True):
			amount = flt(row.debit) if row.root_type == "Expense" else -flt(row.debit)
			if abs(amount) < 0.005:
				continue
			entry = {
				"account": row.account,
				"cost_center": row.cost_center,
				"root_type": row.root_type,
				"amount": amount,
			}
			if row.root_type == "Income" and row.customer:
				entry.update(
					{
						"invoice_cost_center": row.invoice_cost_center,
						"customer": row.customer,
						"lead": row.lead,
					}
				)
			if by_month:
				entry["month"] = row.month
			rows.append(entry)
		return rows

	def accounts(self) -> list[dict]:
		"""The company's income and expense accounts with their names and parent, so the hub
		can put each under an expense type."""
		return frappe.get_all(
			"Account",
			filters={"company": self.company, "root_type": ("in", ("Income", "Expense")), "is_group": 0},
			fields=["name", "account_name", "parent_account", "root_type", "account_type"],
			order_by="name",
		)

	def cost_centers(self) -> list[dict]:
		return frappe.get_all(
			"Cost Center",
			filters={"company": self.company},
			fields=["name", "cost_center_name", "parent_cost_center", "is_group"],
			order_by="lft",
		)

	# ----- sales -----

	def director_quotations(self, since) -> list[dict]:
		"""Submitted quotations from `since` to the period's end, before tax, each with its
		lead's department (the quotation's own lead, or the lead its customer came from)."""
		Quotation = frappe.qb.DocType("Quotation")
		rows = (
			frappe.qb.from_(Quotation)
			.select(
				Quotation.name,
				Quotation.quotation_to,
				Quotation.party_name.as_("customer"),
				Quotation.customer_name,
				Quotation.transaction_date.as_("date"),
				Quotation.base_net_total.as_("amount"),
				Quotation.status,
			)
			.where(
				(Quotation.docstatus == 1)
				& (Quotation.company == self.company)
				& Quotation.transaction_date[since : self.end]
			)
			.orderby(Quotation.transaction_date)
			.orderby(Quotation.name)
			.limit(MAX_ROWS)
		).run(as_dict=True)
		customers = [row.customer for row in rows if row.quotation_to == "Customer" and row.customer]
		came_from = (
			dict(
				frappe.get_all(
					"Customer",
					filters={"name": ("in", customers)},
					fields=["name", "lead_name"],
					as_list=True,
				)
			)
			if customers
			else {}
		)
		leads = {
			(row.customer if row.quotation_to == "Lead" else came_from.get(row.customer)) for row in rows
		} - {None, ""}
		lead_meta = frappe.get_meta("Lead")
		fields = ["name"] + [f for f in ("tbo_department", "tbo_lead_type") if lead_meta.has_field(f)]
		departments = (
			{
				lead.name: lead
				for lead in frappe.get_all("Lead", filters={"name": ("in", list(leads))}, fields=fields)
			}
			if leads and len(fields) > 1
			else {}
		)
		for row in rows:
			lead = departments.get(
				row.customer if row.quotation_to == "Lead" else came_from.get(row.customer)
			)
			row["lead_department"] = lead.get("tbo_department") if lead else None
			row["lead_type"] = lead.get("tbo_lead_type") if lead else None
			row["amount"] = flt(row.amount)
			del row["quotation_to"]
		return rows

	def director_invoices(self) -> list[dict]:
		"""The period's sales invoices: before tax, the tax, the total, what is still owed on
		each now, its due date, status, cost center (its own and its items'), and the lead its
		customer came from."""
		Invoice = frappe.qb.DocType("Sales Invoice")
		Customer = frappe.qb.DocType("Customer")
		rows = (
			frappe.qb.from_(Invoice)
			.left_join(Customer)
			.on(Customer.name == Invoice.customer)
			.select(
				Invoice.name,
				Invoice.customer,
				Invoice.customer_name,
				Invoice.posting_date,
				Invoice.due_date,
				Invoice.base_net_total.as_("net"),
				Invoice.base_grand_total.as_("total"),
				(Invoice.outstanding_amount * Invoice.conversion_rate).as_("outstanding"),
				Invoice.status,
				Invoice.cost_center,
				Customer.lead_name.as_("lead"),
			)
			.where(
				(Invoice.docstatus == 1)
				& (Invoice.is_return == 0)
				& (Invoice.company == self.company)
				& Invoice.posting_date[self.start : self.end]
			)
			.orderby(Invoice.posting_date)
			.orderby(Invoice.name)
			.limit(MAX_ROWS)
		).run(as_dict=True)
		item_cost_centers = defaultdict(list)
		if rows:
			Item = frappe.qb.DocType("Sales Invoice Item")
			for item in (
				frappe.qb.from_(Item)
				.select(Item.parent, Item.cost_center)
				.distinct()
				.where(Item.parent.isin([row.name for row in rows]) & Item.cost_center.isnotnull())
				.orderby(Item.parent)
				.orderby(Item.cost_center)
			).run(as_dict=True):
				item_cost_centers[item.parent].append(item.cost_center)
		return [
			{
				**row,
				"net": flt(row.net),
				"total": flt(row.total),
				"outstanding": flt(row.outstanding),
				"item_cost_centers": item_cost_centers.get(row.name, []),
			}
			for row in rows
		]

	# ----- what is owed -----

	def bills(self) -> list[dict]:
		"""Supplier bills posted by the period's end and still unpaid then, one row a bill, with
		its posting and due dates."""
		Invoice = frappe.qb.DocType("Purchase Invoice")
		return [
			{
				"supplier": row.supplier,
				"invoice": row.name,
				"bill_no": row.bill_no,
				"posting_date": row.posting_date,
				"due_date": row.due_date or row.posting_date,
				"outstanding": flt(row.outstanding_amount),
			}
			for row in self.owed_at_end(
				Invoice,
				"Purchase Invoice",
				(Invoice.supplier, Invoice.name, Invoice.bill_no, Invoice.posting_date, Invoice.due_date),
				Invoice.is_return == 0,
			)
		]

	# ----- the month's expenses -----

	def expense_entries(self) -> list[dict]:
		"""Every expense booked in the period, one row a voucher and expense account: {date,
		voucher_type, voucher_no, account, cost_center, party, party_name, remarks, amount,
		payment}; salary lines added up without salary access (`salaries_together`). `payment` is Paid, Unpaid or Overdue: a supplier bill by what is still owed on
		it now, an expense claim by its status, any other voucher Paid when it moved money out
		of a bank or cash account, else Unpaid (booked to a payable)."""
		Entry = frappe.qb.DocType("GL Entry")
		Account = frappe.qb.DocType("Account")
		rows = (
			frappe.qb.from_(Entry)
			.join(Account)
			.on(Account.name == Entry.account)
			.select(
				Entry.posting_date.as_("date"),
				Entry.voucher_type,
				Entry.voucher_no,
				Entry.account,
				Entry.cost_center,
				Sum(Entry.debit - Entry.credit).as_("amount"),
			)
			.where(
				(Entry.is_cancelled == 0)
				& (Entry.company == self.company)
				& (Account.root_type == "Expense")
				& Entry.posting_date[self.start : self.end]
			)
			.groupby(
				Entry.posting_date, Entry.voucher_type, Entry.voucher_no, Entry.account, Entry.cost_center
			)
			.orderby(Entry.posting_date)
			.orderby(Entry.voucher_no)
			.limit(MAX_ROWS)
		).run(as_dict=True)
		rows = [row for row in rows if abs(flt(row.amount)) >= 0.005]
		by_type = defaultdict(set)
		for row in rows:
			by_type[row.voucher_type].add(row.voucher_no)
		details = self.voucher_details(by_type)
		paid_out = self.paid_from_cash(by_type)
		today = getdate()
		for row in rows:
			info = details.get((row.voucher_type, row.voucher_no), {})
			row["amount"] = flt(row.amount)
			row["party"] = info.get("party")
			row["party_name"] = info.get("party_name")
			row["remarks"] = (info.get("remarks") or "")[:REMARK_CHARS]
			if "outstanding" in info:
				owed = flt(info["outstanding"]) > 0.005
				late = owed and info.get("due_date") and getdate(info["due_date"]) < today
				row["payment"] = "Overdue" if late else ("Unpaid" if owed else "Paid")
			elif "status" in info:
				row["payment"] = "Paid" if info["status"] == "Paid" else "Unpaid"
			else:
				row["payment"] = "Paid" if (row.voucher_type, row.voucher_no) in paid_out else "Unpaid"
		return rows if self.see_salaries else self.salaries_together(rows)

	def salaries_together(self, rows: list) -> list:
		"""`rows` with salary lines added up per account and cost center, for a viewer who may
		not see salaries: a salary booked per person (a journal to an employee, a run for one
		person) would show whose it is and how much. The totals stay as booked. A salary line
		is one on a payroll voucher or on a salary component's expense account."""
		salary_accounts = self.salary_accounts()
		kept, together = [], {}
		for row in rows:
			if row.voucher_type not in PAYROLL_VOUCHERS and row.account not in salary_accounts:
				kept.append(row)
				continue
			line = together.setdefault(
				(row.account, row.cost_center),
				frappe._dict(
					date=row.date,
					voucher_type=row.voucher_type,
					voucher_no=None,
					account=row.account,
					cost_center=row.cost_center,
					party=None,
					party_name=None,
					remarks="",
					amount=0.0,
					payment="Paid",
					grouped=0,
				),
			)
			line.date = max(line.date, row.date)
			line.amount += row.amount
			line.grouped += 1
			if row.voucher_type != line.voucher_type:
				line.voucher_type = "Payroll Entry"
			if row.payment != "Paid":
				line.payment = "Unpaid"
		return sorted(kept + list(together.values()), key=lambda row: (row.date, row.voucher_no or ""))

	def salary_accounts(self) -> set:
		"""The company's expense accounts its salary components book to."""
		if not has("Salary Component Account"):
			return set()
		return set(
			frappe.get_all(
				"Salary Component Account",
				filters={"company": self.company, "account": ("is", "set")},
				pluck="account",
			)
		)

	def voucher_details(self, by_type: dict) -> dict:
		"""{(voucher_type, name): {party, party_name, remarks, outstanding?, due_date?, status?}}."""
		details = {}
		if by_type.get("Purchase Invoice"):
			for row in frappe.get_all(
				"Purchase Invoice",
				filters={"name": ("in", list(by_type["Purchase Invoice"]))},
				fields=[
					"name",
					"supplier",
					"supplier_name",
					"remarks",
					"outstanding_amount",
					"conversion_rate",
					"due_date",
				],
			):
				details[("Purchase Invoice", row.name)] = {
					"party": row.supplier,
					"party_name": row.supplier_name,
					"remarks": row.remarks if row.remarks not in ("No Remarks", None) else "",
					"outstanding": flt(row.outstanding_amount) * flt(row.conversion_rate or 1),
					"due_date": row.due_date,
				}
		if by_type.get("Expense Claim") and has("Expense Claim"):
			for row in frappe.get_all(
				"Expense Claim",
				filters={"name": ("in", list(by_type["Expense Claim"]))},
				fields=["name", "employee", "employee_name", "remark", "status"],
			):
				details[("Expense Claim", row.name)] = {
					"party": row.employee,
					"party_name": row.employee_name,
					"remarks": row.remark or "",
					"status": row.status,
				}
		if by_type.get("Journal Entry"):
			for row in frappe.get_all(
				"Journal Entry",
				filters={"name": ("in", list(by_type["Journal Entry"]))},
				fields=["name", "title", "user_remark"],
			):
				details[("Journal Entry", row.name)] = {
					"party_name": row.title,
					"remarks": row.user_remark or "",
				}
		if by_type.get("Payment Entry"):
			for row in frappe.get_all(
				"Payment Entry",
				filters={"name": ("in", list(by_type["Payment Entry"]))},
				fields=["name", "party", "party_name", "remarks"],
			):
				details[("Payment Entry", row.name)] = {
					"party": row.party,
					"party_name": row.party_name,
					"remarks": row.remarks or "",
				}
		return details

	def paid_from_cash(self, by_type: dict) -> set:
		"""The vouchers among `by_type` that credit a bank or cash account: paid as booked."""
		vouchers = [name for kind, names in by_type.items() for name in names if kind != "Purchase Invoice"]
		if not vouchers:
			return set()
		Entry = frappe.qb.DocType("GL Entry")
		return {
			(row.voucher_type, row.voucher_no)
			for row in (
				frappe.qb.from_(Entry)
				.select(Entry.voucher_type, Entry.voucher_no)
				.where(
					(Entry.is_cancelled == 0)
					& Entry.voucher_no.isin(vouchers)
					& Entry.account.isin(self.cash_accounts() or [""])
					& (Entry.credit > 0)
				)
				.distinct()
			).run(as_dict=True)
		}

	# ----- cash -----

	def cash_accounts(self) -> list[str]:
		if not hasattr(self, "_cash_accounts"):
			self._cash_accounts = frappe.get_all(
				"Account",
				filters={"company": self.company, "account_type": ("in", CASH_ACCOUNT_TYPES), "is_group": 0},
				pluck="name",
			)
		return self._cash_accounts

	def cash_flow(self) -> dict:
		"""As the Finance report's, but money moved between the company's own bank and cash
		accounts is neither in nor out: each account's opening and closing stay as booked."""
		flow = super().cash_flow()
		transfers = self.transfers()
		flow["inflow"] = flt(flow["inflow"]) - sum(moved["in"] for moved in transfers.values())
		flow["outflow"] = flt(flow["outflow"]) - sum(moved["out"] for moved in transfers.values())
		flow["net"] = flow["inflow"] - flow["outflow"]
		return flow

	def transfers(self) -> dict:
		"""{account: {in, out}} of the period's vouchers that touch only bank and cash accounts."""
		accounts = self.cash_accounts()
		if not accounts:
			return {}
		Entry = frappe.qb.DocType("GL Entry")
		lines = (
			frappe.qb.from_(Entry)
			.select(Entry.voucher_no, Entry.account, Entry.debit, Entry.credit)
			.where(
				(Entry.is_cancelled == 0)
				& (Entry.company == self.company)
				& Entry.posting_date[self.start : self.end]
				& Entry.voucher_no.isin(
					frappe.qb.from_(Entry)
					.select(Entry.voucher_no)
					.where(
						(Entry.is_cancelled == 0)
						& (Entry.company == self.company)
						& Entry.account.isin(accounts)
						& Entry.posting_date[self.start : self.end]
					)
				)
			)
		).run(as_dict=True)
		by_voucher = defaultdict(list)
		for line in lines:
			by_voucher[line.voucher_no].append(line)
		cash = set(accounts)
		moved = defaultdict(lambda: {"in": 0.0, "out": 0.0})
		for voucher_lines in by_voucher.values():
			if all(line.account in cash for line in voucher_lines):
				for line in voucher_lines:
					moved[line.account]["in"] += flt(line.debit)
					moved[line.account]["out"] += flt(line.credit)
		return dict(moved)
