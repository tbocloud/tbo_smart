from erpnext.selling.doctype.quotation.quotation import Quotation


class TBOQuotation(Quotation):
	"""ERPNext's Quotation, except that a proposal's one priced with no tax stays without it
	(docs/proposals.md §4.1b).

	On every save, the submit when it is sent included, ERPNext fills a quotation that has no tax
	rows from the lead's Tax Rule and from its items' tax templates."""

	def set_taxes_and_charges(self):
		# a new quotation gets its `tbo_proposal` once it is saved, so the pricing flags the choice
		if not self.get("taxes") and (self.flags.no_tax or self.get("tbo_proposal")):
			self.taxes_and_charges = None
			return
		super().set_taxes_and_charges()
