"""Synchroniser le prix public du serveur sans modifier les lignes Item Price."""

from hashlib import sha256
from time import sleep
from typing import Optional

import frappe
from erpnext.stock.doctype.item_price.item_price import ItemPrice
from frappe.utils import flt

from customization_app import marge_minimale as marge, tarifs_affichage as tarifs
from woocommerce_fusion.tasks.sync import SynchroniseWooCommerce
from woocommerce_fusion.tasks.utils import APIWithRequestLogging

LIEN = "Item WooCommerce Server"
ALERTES = "woocommerce_price_alert_hashes"


def update_item_price_for_woocommerce_item_from_hook(doc, method):
	if frappe.flags.in_test or doc.doctype != "Item Price":
		return
	# Relire le tarif public en vigueur après validation. Un tarif nominatif, futur ou
	# expiré ne doit jamais remplacer celui du serveur, ni appeler les autres listes.
	frappe.enqueue(
		"woocommerce_fusion.tasks.sync_item_prices.run_item_price_sync",
		enqueue_after_commit=True,
		item_code=doc.item_code,
		price_list=doc.price_list,
		job_id=f"wc_price_sync::{doc.price_list}::{doc.item_code}",
		deduplicate=True,
	)


@frappe.whitelist()
def run_item_price_sync_in_background():
	# La passe complète sur les liens et leurs variantes peut dépasser une heure.
	frappe.enqueue(run_item_price_sync, queue="long", timeout=7200)


@frappe.whitelist()
def run_item_price_sync(
	item_code: Optional[str] = None, item_price_doc: Optional[ItemPrice] = None,
	price_list: Optional[str] = None,
):
	# item_price_doc est conservé pour compatibilité d'appel mais ignoré (voir hook).
	SynchroniseItemPrice(item_code=item_code, price_list=price_list).run()
	return True


def preparer_prix(serveur, item_code=None):
	"""Plan en lecture seule, sans client HTTP, alerte ou écriture, même avant migration."""
	if not (serveur.enable_sync and serveur.enable_price_list_sync and serveur.price_list):
		return []
	articles = tarifs.articles_site(serveur.name, item_code)
	prix = marge.prix_site(articles, serveur.price_list)
	return [
		frappe._dict(a, **prix[a.item_code])
		for a in articles if prix[a.item_code]["prix_liste"] is not None
	]


def signaler_cout(article, decision):
	"""Une alerte par niveau de coût, même si deux jobs ou deux serveurs voient le même article."""
	if not decision["bloque_garde_fou"]:
		return
	# Même premier lien pour tous les serveurs. Relire sous verrou pour ne pas
	# doubler une alerte si la passe de nuit croise le hook du prix.
	lien = frappe.db.get_value(
		LIEN, {"parenttype": "Item", "parentfield": "woocommerce_servers", "parent": article},
		["name", ALERTES], order_by="name asc", as_dict=True, for_update=True,
	)
	if not lien:
		return
	cout = decision["cout_ht"]
	empreinte = sha256(f"{article}|{cout:.6f}".encode()).hexdigest()
	connues = (lien.get(ALERTES) or "").splitlines()
	if empreinte in connues:
		return
	base, plancher = decision["prix_liste"], decision["prix_commande"]
	frappe.log_error(
		f"WooCommerce · prix bloqué, coût à vérifier · {article}"[:130],
		f"Article {article}. Coût HT {cout:.3f} DT. Vente standard {base:.3f} DT. "
		f"Plancher {plancher:.3f} DT (+{(plancher / base - 1) * 100:.1f} %). "
		"Le relèvement dépasse 30 %. Aucun relèvement envoyé. Vérifier la valorisation de cet article.",
		reference_doctype="Item", reference_name=article,
	)
	frappe.db.set_value(LIEN, lien.name, ALERTES, "\n".join([*connues, empreinte]), update_modified=False)


class SynchroniseItemPrice(SynchroniseWooCommerce):
	def __init__(self, servers=None, item_code=None, price_list=None):
		super().__init__(servers)
		self.item_code = item_code
		self.price_list = price_list
		self.wc_server = None
		self.item_price_list = []

	def run(self):
		for server in self.servers:
			if self.price_list and self.price_list != server.price_list:
				continue
			self.wc_server = server
			self.get_erpnext_item_prices()
			self.sync_items_with_woocommerce_products()
			if self.item_code and self.item_price_list:
				# Un nouveau tarif peut invalider une promotion ou un palier avant la passe de nuit.
				from woocommerce_fusion.tasks.sync_item_discount import SynchroniseItemDiscount

				SynchroniseItemDiscount(servers=[server], item_code=self.item_code).run()

	def get_erpnext_item_prices(self):
		self.item_price_list = preparer_prix(self.wc_server, self.item_code)

	def sync_items_with_woocommerce_products(self):
		"""Comparer au prix réel du site, y compris au retour au prix de liste après baisse du coût."""
		wc_api = None
		for ligne in self.item_price_list:
			if ligne.bloque_garde_fou:
				continue
			try:
				endpoint = self._endpoint_produit(ligne)
				if not endpoint:
					continue
				if wc_api is None:
					wc_api = APIWithRequestLogging(
						url=self.wc_server.woocommerce_server_url,
						consumer_key=self.wc_server.api_consumer_key,
						consumer_secret=self.wc_server.api_consumer_secret,
						version="wc/v3", timeout=40,
					)
				response = wc_api.get(endpoint)
				if response.status_code != 200:
					raise ValueError(f"GET {endpoint} -> {response.status_code}")
				prix_woo = flt(response.json().get("regular_price") or 0)
				prix_erp = ligne.prix_envoye
				if abs(prix_woo - prix_erp) > 0.0005:
					reponse_put = wc_api.put(endpoint, data={"regular_price": str(prix_erp)})
					if reponse_put.status_code != 200:
						raise ValueError(f"PUT {endpoint} -> {reponse_put.status_code}")
			except Exception:
				frappe.log_error(
					f"WooCommerce Price Sync Error: {ligne.item_code}"[:100], frappe.get_traceback()
				)
			sleep(max(0, flt(self.wc_server.price_list_delay_per_item)))

		# Ne pas conserver les verrous des alertes pendant les appels HTTP de la passe complète.
		for ligne in self.item_price_list:
			if ligne.bloque_garde_fou:
				signaler_cout(ligne.item_code, ligne)

	def _endpoint_produit(self, item_price):
		if not item_price.variant_of:
			return f"products/{item_price.woocommerce_id}"
		if not item_price.id_modele:
			frappe.log_error(
				f"WooCommerce Price Sync Error: {item_price.item_code}"[:100],
				f"Variante {item_price.item_code} sans lien actif pour le modèle {item_price.variant_of} "
				f"sur {item_price.woocommerce_server}. Prix non synchronisé.",
			)
			return None
		return f"products/{item_price.id_modele}/variations/{item_price.woocommerce_id}"
