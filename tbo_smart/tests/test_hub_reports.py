from unittest.mock import MagicMock, patch

import erpnext
import frappe
from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, get_first_day, get_last_day, getdate

from tbo_smart.api import hub_reports as hub
from tbo_smart.test_utils import (
	call_in_company,
	make_approved_leave_record,
	make_attendance,
	make_company,
	make_company_bank_account,
	make_hub_proposal_record,
	make_lead,
	make_leave_type,
	make_proposal_invoice,
	make_quotation,
	make_salary_slip_record,
	make_staff,
	make_user,
)

HUB = "reports.integration@tbosmart.test"
HR_MANAGER = "reports.hrmanager@tbosmart.test"
HR_USER = "reports.hruser@tbosmart.test"
WORKER = "reports.worker@tbosmart.test"
SELLER = "reports.seller@tbosmart.test"
PROJECTS_HEAD = "reports.projects@tbosmart.test"
ADMIN = "reports.admin@tbosmart.test"
HUB_PROJECT = "PROJ-REPORTS-TEST"


class TestHubReports(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.set_user("Administrator")
		make_user(HUB, ["System Manager", "Hub Integration"])
		make_user(ADMIN, ["System Manager"])
		# without the Employee User Permission ERPNext gives a linked user, which would leave HR
		# only their own record
		make_staff(HR_MANAGER, ["HR Manager"], create_user_permission=0)
		make_staff(HR_USER, ["HR User"], create_user_permission=0)
		make_staff(SELLER, ["Sales User"])
		make_staff(PROJECTS_HEAD, ["Projects Manager"])
		cls.worker = make_staff(WORKER)
		cls.start = get_first_day(getdate())
		cls.end = get_last_day(getdate())
		cls.leave_type = make_leave_type()
		make_approved_leave_record(
			cls.worker,
			cls.leave_type,
			cls.start,
			add_days(cls.start, 1),
			2,
			description="Family function",
		)
		make_attendance(cls.worker, str(add_days(cls.start, 2)))
		make_attendance(cls.worker, str(add_days(cls.start, 3)), "Absent")
		make_salary_slip_record(cls.worker, str(cls.start), net_pay=30000)
		cls.quotation = make_quotation(rate=50000).name
		cls.proposal = make_hub_proposal_record(HUB_PROJECT, cls.quotation)
		cls.overdue_invoice = make_proposal_invoice(cls.proposal, rate=20000, due_in=-5).name
		frappe.db.commit()  # nosemgrep

	def setUp(self):
		frappe.set_user(HUB)

	def tearDown(self):
		frappe.set_user("Administrator")

	def hr(self, acting_user: str) -> dict:
		return hub.get_hr_data(
			str(self.start), str(self.end), [WORKER], [HUB_PROJECT], acting_user=acting_user
		)

	def test_an_hr_manager_gets_the_month_with_salaries_and_reasons(self):
		data = self.hr(HR_MANAGER)
		self.assertEqual(data["access"], {"leave_reasons": True, "salaries": True})
		self.assertEqual([row["employee"] for row in data["employees"]], [self.worker])
		self.assertEqual(data["employees"][0]["user"], WORKER)
		leave = data["leaves"][0]
		self.assertEqual((leave["user"], leave["days"]), (WORKER, 2))
		self.assertEqual(leave["reason"], "Family function")
		days = data["attendance"][self.worker]
		self.assertEqual((days["present"], days["absent"]), (1, 1))
		self.assertEqual(data["salaries"], {WORKER: 30000})
		project = data["projects"][HUB_PROJECT]
		self.assertEqual((project["quotation"], project["amount"]), (self.quotation, 50000))
		self.assertEqual(project["billing_type"], "Fixed")
		self.assertTrue(0 < data["working_days"] <= 31)
		self.assertEqual(frappe.session.user, HUB)

	def test_an_hr_user_sees_reasons_but_no_salaries(self):
		data = self.hr(HR_USER)
		self.assertEqual(data["access"], {"leave_reasons": True, "salaries": False})
		self.assertIsNone(data["salaries"])
		self.assertEqual(data["leaves"][0]["reason"], "Family function")

	def test_an_hr_user_sees_only_the_employees_the_site_lets_them(self):
		frappe.set_user("Administrator")
		own = frappe.db.get_value("Employee", {"user_id": HR_USER})
		limit = frappe.get_doc(
			{"doctype": "User Permission", "user": HR_USER, "allow": "Employee", "for_value": own}
		).insert(ignore_permissions=True)
		frappe.set_user(HUB)
		try:
			data = self.hr(HR_USER)
		finally:
			frappe.set_user("Administrator")
			limit.delete(ignore_permissions=True)
			frappe.set_user(HUB)
		self.assertEqual(data["employees"], [])
		self.assertEqual(data["leaves"], [])
		self.assertEqual([row["employee"] for row in self.hr(HR_USER)["employees"]], [self.worker])

	def test_a_call_for_one_company_names_its_employees_only(self):
		frappe.set_user("Administrator")
		home = frappe.db.get_value("Employee", self.worker, "company")
		other = make_company("TBO Reports Other Co", "TROC", default_currency="SAR", country="Saudi Arabia")
		frappe.set_user(HUB)
		period = (str(self.start), str(self.end))

		def data(company):
			return call_in_company(company, hub.get_hr_data, *period, acting_user=HR_MANAGER)

		self.assertIn(self.worker, [row["employee"] for row in data(home)["employees"]])
		elsewhere = data(other)
		self.assertEqual(elsewhere["employees"], [])
		self.assertEqual((elsewhere["leaves"], elsewhere["attendance"]), ([], {}))
		self.assertEqual(elsewhere["currency"], "SAR")
		self.assertIn(self.worker, [row["employee"] for row in data(None)["employees"]])

	def test_a_salesperson_gets_no_hr_data(self):
		with self.assertRaises(frappe.PermissionError):
			self.hr(SELLER)

	def test_a_period_backwards_is_refused(self):
		with self.assertRaises(frappe.ValidationError):
			hub.get_hr_data(str(self.end), str(self.start), acting_user=HR_MANAGER)

	def test_a_leave_running_past_the_month_counts_its_days_inside(self):
		leave = frappe._dict(
			from_date=add_days(self.end, -1),
			to_date=add_days(self.end, 3),
			total_leave_days=5,
			half_day=0,
			half_day_date=None,
		)
		self.assertEqual(hub.days_inside(leave, self.start, self.end), 2)

	def test_a_system_manager_gets_the_finance_month(self):
		data = hub.get_finance_report(str(self.start), str(self.end), acting_user=ADMIN)
		self.assertTrue(data["company"])
		self.assertTrue(data["access"]["salaries"])
		for key in ("collected", "outstanding", "payroll", "net_cash_flow", "closing_balance"):
			self.assertIn(key, data["summary"])
		self.assertEqual(
			data["summary"]["payroll"], sum(row["gross"] for row in data["payroll"]["by_department"])
		)
		self.assertIsInstance(data["payroll"]["rows"], list)
		self.assertEqual(
			set(data["cash_flow"]), {"inflow", "outflow", "net", "opening", "closing", "by_account"}
		)

	def test_a_call_for_one_company_gets_its_finance_month(self):
		frappe.set_user("Administrator")
		home = frappe.db.get_value("Sales Invoice", self.overdue_invoice, "company")
		other = make_company("TBO Reports Other Co", "TROC", default_currency="SAR", country="Saudi Arabia")
		frappe.set_user(HUB)
		period = (str(self.start), str(self.end))

		def data(company):
			return call_in_company(company, hub.get_finance_report, *period, acting_user=ADMIN)

		own = data(home)
		self.assertEqual(own["company"], home)
		self.assertIn(self.overdue_invoice, [row["name"] for row in own["invoices"]])
		elsewhere = data(other)
		self.assertEqual((elsewhere["company"], elsewhere["currency"]), (other, "SAR"))
		self.assertEqual((elsewhere["invoices"], elsewhere["quotations"]), ([], []))

	def test_finance_rows_carry_the_clients_name(self):
		customer = frappe.db.get_value("Quotation", self.quotation, "party_name")
		rows = [{"customer": customer}, {"customer": "CRM-LEAD-NOT-A-CUSTOMER"}, {"customer": None}]
		hub.with_names(rows, "Customer", "customer", "customer_name")
		self.assertEqual(rows[0]["customer_name"], frappe.db.get_value("Customer", customer, "customer_name"))
		# a party the site can't name keeps its ID
		self.assertEqual(rows[1]["customer_name"], "CRM-LEAD-NOT-A-CUSTOMER")
		self.assertIsNone(rows[2]["customer_name"])
		# a quotation to a lead keeps the name it carries (the lead's organisation)
		lead_row = [{"customer": "LD2611698", "customer_name": "Hilite Business Park"}]
		hub.with_names(lead_row, "Customer", "customer", "customer_name")
		self.assertEqual(lead_row[0]["customer_name"], "Hilite Business Park")
		data = hub.get_finance_report(str(self.start), str(self.end), acting_user=ADMIN)
		for row in data["receivables"] + data["invoices"]:
			self.assertIn("customer_name", row)

	def test_a_past_period_shows_what_was_owed_at_its_end(self):
		frappe.set_user("Administrator")
		# its own proposal: the class's project has one invoice in the other tests
		proposal = make_hub_proposal_record("PROJ-REPORTS-PAID", make_quotation(rate=7000).name)
		invoice = make_proposal_invoice(proposal, rate=7000, due_in=-5)
		yesterday = add_days(getdate(), -1)
		to_today = (str(add_days(yesterday, -20)), str(getdate()))
		frappe.set_user(HUB)
		unpaid = hub.get_finance_report(*to_today, acting_user=ADMIN)
		frappe.set_user("Administrator")
		bank = frappe.db.get_value("Bank Account", make_company_bank_account(), "account")
		payment = get_payment_entry("Sales Invoice", invoice.name, bank_account=bank)
		payment.reference_no = frappe.generate_hash(length=8)
		payment.reference_date = getdate()
		payment.insert(ignore_permissions=True)
		payment.submit()
		frappe.set_user(HUB)
		# paid today: a period that ended yesterday still has it owing, in full and due then
		before = hub.get_finance_report(str(add_days(yesterday, -20)), str(yesterday), acting_user=ADMIN)
		owed = {row["invoice"]: row["amount"] for row in before["forecast"]}
		self.assertEqual(owed.get(invoice.name), invoice.base_grand_total)
		# the period running to today has it paid
		now = hub.get_finance_report(*to_today, acting_user=ADMIN)
		self.assertNotIn(invoice.name, {row["invoice"] for row in now["forecast"]})
		self.assertAlmostEqual(
			now["summary"]["outstanding"], unpaid["summary"]["outstanding"] - invoice.base_grand_total
		)

	def test_expected_collections_are_the_invoices_due_in_the_period(self):
		data = hub.get_finance_report(str(self.start), str(self.end), acting_user=ADMIN)
		for row in data["forecast"]:
			self.assertTrue(self.start <= getdate(row["due_date"]) <= self.end)
		self.assertEqual(
			data["summary"]["expected_collections"], sum(row["amount"] for row in data["forecast"])
		)

	def test_budgets_are_read_as_erpnext_16_keeps_them(self):
		"""One account a Budget, over its own dates; its table has no fiscal_year to ask for."""
		month = hub.FinanceMonth("Any Company", getdate("2026-12-01"), getdate("2026-12-31"), False)

		def budget(account, amount, start, end):
			return frappe._dict(
				account=account,
				budget_amount=amount,
				budget_start_date=getdate(start),
				budget_end_date=getdate(end),
			)

		rows = [
			budget("Rent", 120000, "2026-04-01", "2027-03-31"),
			budget("Rent", 24000, "2026-04-01", "2028-03-31"),
			budget("Travel", 6000, "2026-04-01", "2027-03-31"),
		]
		meta = MagicMock()
		meta.has_field.return_value = True
		with patch("frappe.get_meta", return_value=meta), patch("frappe.get_all", return_value=rows):
			self.assertEqual(month.monthly_budgets(), {"Rent": 11000, "Travel": 500})

	def test_hr_alone_gets_no_finance_report(self):
		with self.assertRaises(frappe.PermissionError):
			hub.get_finance_report(str(self.start), str(self.end), acting_user=HR_USER)

	def test_a_projects_manager_gets_each_projects_payments(self):
		data = hub.get_project_finance([HUB_PROJECT], acting_user=PROJECTS_HEAD)
		project = data["projects"][HUB_PROJECT]
		self.assertEqual((project["amount"], project["quotation"]), (50000, self.quotation))
		self.assertEqual(project["invoiced"], 20000)
		self.assertEqual((project["outstanding"], project["overdue"]), (20000, 20000))
		self.assertEqual(project["received"], 0)
		self.assertEqual([row["name"] for row in project["invoices"]], [self.overdue_invoice])
		self.assertEqual(project["next_due"], str(add_days(getdate(), -5)))
		self.assertEqual(frappe.session.user, HUB)

	def test_a_salesperson_gets_no_project_payments(self):
		with self.assertRaises(frappe.PermissionError):
			hub.get_project_finance([HUB_PROJECT], acting_user=SELLER)


class TestFinanceDirector(FrappeTestCase):
	"""The Finance Director report's rows (§2.37b): the books by month, department and account,
	the quotations with their lead's department, what is owed per invoice and bill, the
	month's expense entries, and cash without transfers between own accounts."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.set_user("Administrator")
		make_user(HUB, ["System Manager", "Hub Integration"])
		make_user(ADMIN, ["System Manager"])
		make_staff(HR_USER, ["HR User"], create_user_permission=0)
		# the overdue invoice is dated three days back, so early in a month it is in the last one
		cls.start = get_first_day(add_days(getdate(), -3))
		cls.end = get_last_day(getdate())
		# a quotation to the test customer, who came from an ERP lead
		quotation = make_quotation(rate=40000)
		lead = make_lead(ADMIN, "Director Lead", tbo_lead_type="ERP / Software")
		frappe.db.set_value("Customer", quotation.party_name, "lead_name", lead)
		quotation.submit()
		cls.quotation = quotation.name
		proposal = make_hub_proposal_record("PROJ-DIRECTOR-TEST", make_quotation(rate=9000).name)
		cls.invoice = make_proposal_invoice(proposal, rate=9000, due_in=-3)
		# the test site's invoices may be in another company than its default
		cls.company = cls.invoice.company
		cls.bank = frappe.db.get_value("Bank Account", make_company_bank_account(cls.company), "account")
		cls.cash = frappe.db.get_value(
			"Account", {"company": cls.company, "account_type": "Cash", "is_group": 0}, "name"
		)
		cls.expense_account = frappe.db.get_value(
			"Account", {"company": cls.company, "root_type": "Expense", "is_group": 0}, "name"
		)
		cls.cost_center = frappe.get_cached_value("Company", cls.company, "cost_center")
		# rent paid from the bank, and money moved from the bank to petty cash
		cls.rent = cls.journal(
			[
				{
					"account": cls.expense_account,
					"debit_in_account_currency": 2500,
					"cost_center": cls.cost_center,
				},
				{"account": cls.bank, "credit_in_account_currency": 2500},
			],
			"Office rent",
		)
		cls.transfer = cls.journal(
			[
				{"account": cls.cash, "debit_in_account_currency": 700},
				{"account": cls.bank, "credit_in_account_currency": 700},
			],
			"To petty cash",
		)

	@classmethod
	def journal(cls, accounts: list, remark: str) -> str:
		entry = frappe.get_doc(
			{
				"doctype": "Journal Entry",
				"company": cls.company,
				"posting_date": getdate(),
				"user_remark": remark,
				"accounts": accounts,
			}
		)
		entry.insert(ignore_permissions=True)
		entry.submit()
		return entry.name

	def setUp(self):
		frappe.set_user(HUB)

	def tearDown(self):
		frappe.set_user("Administrator")

	def report(self, **kwargs) -> dict:
		return call_in_company(
			self.company,
			hub.get_finance_director_report,
			str(self.start),
			str(self.end),
			acting_user=ADMIN,
			**kwargs,
		)

	def test_revenue_and_expense_come_from_the_books(self):
		data = self.report()
		income = {
			row["account"]: row["amount"] for row in data["period_ledger"] if row["root_type"] == "Income"
		}
		invoice_income = frappe.get_all(
			"GL Entry",
			filters={"voucher_no": self.invoice.name, "is_cancelled": 0, "credit": (">", 0)},
			fields=["account", "credit"],
		)
		for row in invoice_income:
			if frappe.db.get_value("Account", row.account, "root_type") == "Income":
				self.assertGreaterEqual(income[row.account], row.credit)
		expense = [row for row in data["period_ledger"] if row["account"] == self.expense_account]
		self.assertTrue(expense and expense[0]["amount"] >= 2500)
		self.assertEqual(expense[0]["cost_center"], self.cost_center)
		# the year by month, with the accounts' names and the cost centers to place them
		month = self.end.strftime("%Y-%m")
		self.assertTrue(any(row["month"] == month for row in data["ledger"]))
		self.assertIn(self.expense_account, {a.name for a in data["accounts"]})
		self.assertIn(self.cost_center, {c.name for c in data["cost_centers"]})
		self.assertLessEqual(getdate(data["year_start"]), self.start)

	def test_invoice_income_carries_the_invoices_cost_center_customer_and_lead(self):
		data = self.report()
		lead = frappe.db.get_value("Customer", self.invoice.customer, "lead_name")
		income = [
			row
			for row in data["period_ledger"]
			if row["root_type"] == "Income" and row.get("customer") == self.invoice.customer
		]
		self.assertTrue(income)
		for row in income:
			self.assertEqual(row["lead"], lead)
			self.assertIn("invoice_cost_center", row)
		self.assertIn(self.invoice.cost_center, {row["invoice_cost_center"] for row in income})
		# the year's ledger carries them too; expense lines don't
		self.assertTrue(any(row.get("customer") == self.invoice.customer for row in data["ledger"]))
		expense = [row for row in data["period_ledger"] if row["account"] == self.expense_account]
		self.assertNotIn("customer", expense[0])
		[invoice] = [r for r in data["invoices"] if r["name"] == self.invoice.name]
		self.assertEqual(invoice["lead"], lead)
		self.assertEqual(
			invoice["item_cost_centers"], sorted({i.cost_center for i in self.invoice.items if i.cost_center})
		)

	def test_a_quotation_carries_its_leads_department_before_tax(self):
		data = self.report()
		[row] = [q for q in data["quotations"] if q["name"] == self.quotation]
		self.assertEqual(row["lead_type"], "ERP / Software")
		self.assertEqual(row["amount"], frappe.db.get_value("Quotation", self.quotation, "base_net_total"))
		self.assertTrue(row["customer_name"])

	def test_what_clients_owe_is_per_invoice_with_its_due_date(self):
		data = self.report()
		[row] = [r for r in data["receivables"] if r["invoice"] == self.invoice.name]
		self.assertEqual(row["outstanding"], self.invoice.base_grand_total)
		self.assertEqual(getdate(row["due_date"]), getdate(self.invoice.due_date))
		[invoice] = [r for r in data["invoices"] if r["name"] == self.invoice.name]
		self.assertEqual(invoice["net"], self.invoice.base_net_total)
		self.assertEqual(invoice["total"], self.invoice.base_grand_total)

	def test_an_expense_paid_from_the_bank_is_paid(self):
		data = self.report()
		[row] = [e for e in data["expense_entries"] if e["voucher_no"] == self.rent]
		self.assertEqual(
			(row["voucher_type"], row["amount"], row["payment"]), ("Journal Entry", 2500, "Paid")
		)
		self.assertEqual(row["remarks"], "Office rent")

	def test_moving_money_between_own_accounts_is_neither_in_nor_out(self):
		from tbo_smart.api.finance.director import FinanceDirector

		director = FinanceDirector(self.company, self.start, self.end, False)
		transfers = director.transfers()
		self.assertGreaterEqual(transfers[self.cash]["in"], 700)
		self.assertGreaterEqual(transfers[self.bank]["out"], 700)
		moved_in = sum(t["in"] for t in transfers.values())
		moved_out = sum(t["out"] for t in transfers.values())
		with_transfers = hub.FinanceMonth.cash_flow(director)
		without = self.report()["cash_flow"]
		self.assertAlmostEqual(with_transfers["inflow"] - without["inflow"], moved_in)
		self.assertAlmostEqual(with_transfers["outflow"] - without["outflow"], moved_out)
		self.assertAlmostEqual(without["closing"], with_transfers["closing"])

	def test_a_salary_booked_per_person_is_added_up_without_salary_access(self):
		from tbo_smart.api.finance.director import FinanceDirector

		frappe.set_user("Administrator")
		abbr = frappe.get_cached_value("Company", self.company, "abbr")
		salaries = f"TBO Director Salaries - {abbr}"
		if not frappe.db.exists("Account", salaries):
			frappe.get_doc(
				{
					"doctype": "Account",
					"account_name": "TBO Director Salaries",
					"company": self.company,
					"parent_account": frappe.db.get_value("Account", self.expense_account, "parent_account"),
					"root_type": "Expense",
					"report_type": "Profit and Loss",
				}
			).insert(ignore_permissions=True)
		if not frappe.db.exists("Salary Component", "TBO Director Basic"):
			frappe.get_doc(
				{
					"doctype": "Salary Component",
					"salary_component": "TBO Director Basic",
					"salary_component_abbr": "TDB",
					"type": "Earning",
					"accounts": [{"company": self.company, "account": salaries}],
				}
			).insert(ignore_permissions=True)
		for name, amount in (("Salary for Ann", 30000), ("Salary for Ben", 20000)):
			self.journal(
				[
					{
						"account": salaries,
						"debit_in_account_currency": amount,
						"cost_center": self.cost_center,
					},
					{"account": self.bank, "credit_in_account_currency": amount},
				],
				name,
			)

		def lines(see_salaries):
			director = FinanceDirector(self.company, self.start, self.end, see_salaries)
			return [row for row in director.expense_entries() if row["account"] == salaries]

		self.assertEqual(sorted(row["remarks"] for row in lines(True)), ["Salary for Ann", "Salary for Ben"])
		[together] = lines(False)
		self.assertEqual((together["amount"], together["grouped"]), (50000, 2))
		self.assertEqual(
			(together["voucher_no"], together["remarks"], together["party_name"]), (None, "", None)
		)
		# the rent is not a salary: it stays as booked
		director = FinanceDirector(self.company, self.start, self.end, False)
		self.assertTrue(any(row["voucher_no"] == self.rent for row in director.expense_entries()))

	def test_the_period_before_is_asked_without_the_year(self):
		data = self.report(series=0)
		self.assertEqual(data["ledger"], [])
		self.assertTrue(all(getdate(q["date"]) >= self.start for q in data["quotations"]))

	def test_hr_alone_gets_no_director_report(self):
		with self.assertRaises(frappe.PermissionError):
			hub.get_finance_director_report(str(self.start), str(self.end), acting_user=HR_USER)
