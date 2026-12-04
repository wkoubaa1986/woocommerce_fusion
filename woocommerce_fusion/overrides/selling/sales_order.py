import json

import frappe
from erpnext.selling.doctype.sales_order.sales_order import SalesOrder
from frappe import _
from frappe.model.naming import get_default_naming_series, make_autoname
from frappe.utils import flt

from woocommerce_fusion.tasks.sync_sales_orders import run_sales_order_sync
from woocommerce_fusion.woocommerce.woocommerce_api import (
	generate_woocommerce_record_name_from_domain_and_id,
)


class CustomSalesOrder(SalesOrder):
	"""
	This class extends ERPNext's Sales Order doctype to override the autoname method
	This allows us to name the Sales Order conditionally.

	We also add logic to set the WooCommerce Status field on validate.
	"""

	def autoname(self):
		"""
		If this is a WooCommerce-linked order, use the naming series defined in "WooCommerce Server"
		or default to WEB[WooCommerce Order ID], e.g. WEB012142.
		Else, name it normally.
		"""
		if self.woocommerce_id and self.woocommerce_server:
			wc_server = frappe.get_cached_doc("WooCommerce Server", self.woocommerce_server)
			if wc_server.sales_order_series:
				self.name = make_autoname(key=wc_server.sales_order_series)
			else:
				# Get idx of site
				wc_servers = frappe.get_all("WooCommerce Server", fields=["name", "creation"])
				sorted_list = sorted(wc_servers, key=lambda server: server.creation)
				idx = next(
					(index for (index, d) in enumerate(sorted_list) if d["name"] == self.woocommerce_server), None
				)
				self.name = "WEB{}-{:06}".format(
					idx + 1, int(self.woocommerce_id)
				)  # Format with leading zeros to make it 6 digits
		else:
			naming_series = get_default_naming_series("Sales Order")
			self.name = make_autoname(key=naming_series)

	def on_trash(self):
		"""
		Block deletion of WooCommerce-linked Sales Orders that are still in Draft (docstatus=0).
		Users must submit then cancel the order so the cancellation is synced back to WooCommerce.
		Cancelled orders (docstatus=2) are allowed to be deleted.
		"""
		if self.woocommerce_id and self.woocommerce_server and self.docstatus == 0:
			frappe.throw(
				_(
					"La commande {0} est liée à la commande WooCommerce #{1} et ne peut pas être supprimée directement. "
					"Veuillez valider la commande puis l'annuler afin que le statut soit correctement synchronisé avec WooCommerce."
				).format(self.name, self.woocommerce_id),
				title=_("Suppression bloquée"),
			)

	def on_change(self):
		"""
		This is called when a document's values has been changed (including db_set).
		"""
		# If Sales Order Status Sync is enabled, update the WooCommerce status of the Sales Order
		if self.woocommerce_id and self.woocommerce_server:
			wc_server = frappe.get_cached_doc("WooCommerce Server", self.woocommerce_server)
			if wc_server.enable_so_status_sync:
				statut = woocommerce_status_voulu(self, wc_server)
				if statut:
					if self.woocommerce_status != statut:
						frappe.db.set_value("Sales Order", self.name, "woocommerce_status", statut)
						# APRÈS le commit (04/12/2026) : lancé avant, le job lisait la commande d'avant (statut
						# Processing, comme le site) et ne renvoyait rien ; 65 commandes livrées dans ERPNext
						# restaient « processing » sur le site.
						frappe.enqueue(run_sales_order_sync, queue="long", sales_order_name=self.name,
						               enqueue_after_commit=True, job_id=f"wc_so_statut::{self.name}",
						               deduplicate=True)


def woocommerce_status_voulu(doc, wc_server):
	"""Statut WooCommerce voulu pour la commande : celui de la table du serveur pour son statut ERPNext.

	Exception (04/12/2026) : une commande FERMÉE sans rien de livré. « Closed » n'est pas dans la table : le site la
	gardait « terminée », comptée comme vendue (8103, 8450, 8457, 8486 : livrées, refusées, retournées en entier,
	jamais payées). Retournée → « Not Received » (statut « non reçu » du site, sa décision) ; fermée sans avoir été
	livrée → « Cancelled ». Fermée en partie livrée : inchangée."""
	if doc.status == "Closed" and not flt(doc.per_delivered):
		return "Not Received" if retournee(doc.name) else "Cancelled"
	row = next((r for r in wc_server.sales_order_status_map if r.erpnext_sales_order_status == doc.status), None)
	return row.woocommerce_sales_order_status if row else None


def retournee(sales_order: str) -> bool:
	"""Un bon de livraison de RETOUR validé existe pour la commande (le returned_qty de ses lignes reste à 0)."""
	return bool(frappe.db.sql(
		"""select 1 from `tabDelivery Note Item` i join `tabDelivery Note` dn on dn.name = i.parent
		where i.against_sales_order = %s and dn.docstatus = 1 and dn.is_return = 1 limit 1""",
		sales_order,
	))


@frappe.whitelist()
def get_woocommerce_order_shipment_trackings(doc):
	"""
	Fetches shipment tracking details from a WooCommerce order.
	"""
	doc = frappe._dict(json.loads(doc))
	if doc.woocommerce_server and doc.woocommerce_id:
		wc_order = get_woocommerce_order(doc.woocommerce_server, doc.woocommerce_id)
		if wc_order.shipment_trackings:
			return json.loads(wc_order.shipment_trackings)

	return []


@frappe.whitelist()
def update_woocommerce_order_shipment_trackings(doc, shipment_trackings):
	"""
	Updates the shipment tracking details of a specific WooCommerce order.
	"""
	doc = frappe._dict(json.loads(doc))
	if doc.woocommerce_server and doc.woocommerce_id:
		wc_order = get_woocommerce_order(doc.woocommerce_server, doc.woocommerce_id)
	wc_order.shipment_trackings = shipment_trackings
	wc_order.save()
	return wc_order.shipment_trackings


def get_woocommerce_order(woocommerce_server, woocommerce_id):
	"""
	Retrieves a specific WooCommerce order based on its site and ID.
	"""
	# First verify if the WooCommerce site exits, and it sync is enabled
	wc_order_name = generate_woocommerce_record_name_from_domain_and_id(
		woocommerce_server, woocommerce_id
	)
	wc_server = frappe.get_cached_doc("WooCommerce Server", woocommerce_server)

	if not wc_server:
		frappe.throw(
			_(
				"This Sales Order is linked to WooCommerce site '{0}', but this site can not be found in 'WooCommerce Servers'"
			).format(woocommerce_server)
		)

	if not wc_server.enable_sync:
		frappe.throw(
			_(
				"This Sales Order is linked to WooCommerce site '{0}', but Synchronisation for this site is disabled in 'WooCommerce Server'"
			).format(woocommerce_server)
		)

	wc_order = frappe.get_doc({"doctype": "WooCommerce Order", "name": wc_order_name})
	wc_order.load_from_db()
	return wc_order
