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
		_synchroniser_prix,
		enqueue_after_commit=True,
		item_code=doc.item_code,
		price_list=doc.price_list,
		job_id=f"wc_price_sync::{doc.price_list}::{doc.item_code}",
		deduplicate=True,
	)


@frappe.whitelist()
def run_item_price_sync_in_background():
	frappe.only_for("System Manager")
	# La passe complète sur les liens et leurs variantes peut dépasser une heure.
	frappe.enqueue(_synchroniser_prix, queue="long", timeout=7200)


@frappe.whitelist()
def run_item_price_sync(
	item_code: Optional[str] = None, item_price_doc: Optional[ItemPrice] = None,
	price_list: Optional[str] = None,
):
	# item_price_doc est conservé pour compatibilité d'appel mais ignoré (voir hook).
	frappe.only_for("System Manager")
	return _synchroniser_prix(item_code, price_list)


def _synchroniser_prix(item_code=None, price_list=None):
	"""Traitement interne, aussi lancé par le hook sous l'identité de l'auteur du tarif."""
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


def _alerter_une_fois(article, cle, titre, message, *, nom_lien=None):
	"""Mémoriser sous verrou sur le lien concerné, ou le premier lien pour un coût commun."""
	if not frappe.db.has_column(LIEN, ALERTES):
		return
	filtres = {"parenttype": "Item", "parentfield": "woocommerce_servers", "parent": article}
	if nom_lien:
		filtres["name"] = nom_lien
	lien = frappe.db.get_value(
		LIEN, filtres, ["name", ALERTES], order_by="name asc", as_dict=True, for_update=True,
	)
	if lien:
		empreinte = sha256(f"{article}|{cle}".encode()).hexdigest()
		connues = (lien.get(ALERTES) or "").splitlines()
		if empreinte not in connues:
			frappe.log_error(titre[:130], message, reference_doctype="Item", reference_name=article)
			frappe.db.set_value(LIEN, lien.name, ALERTES, "\n".join([*connues, empreinte]), update_modified=False)
	# Libérer aussi le verrou si une passe concurrente a déjà émis l'alerte.
	frappe.db.commit()


def signaler_lien(article, lien, serveur):
	_alerter_une_fois(
		article, f"lien|{lien}", f"WooCommerce · lien incomplet · {article}",
		f"Vérifier le lien de {article} sur {serveur} et celui de son éventuel modèle. "
		"Synchronisation impossible sans identifiant valide.", nom_lien=lien,
	)


def signaler_cout(article, decision):
	"""Une alerte par plancher arrondi, même si le coût moyen varie entre deux mouvements."""
	if not decision["bloque_garde_fou"]:
		return
	cout = decision["cout_ht"]
	base, plancher = decision["prix_liste"], decision["prix_commande"]
	_alerter_une_fois(
		article, f"plancher|{plancher:.3f}", f"WooCommerce · relèvement bloqué, coût à vérifier · {article}",
		f"Article {article}. Coût HT {cout:.3f} DT. Vente standard {base:.3f} DT. "
		f"Plancher {plancher:.3f} DT (+{(plancher / base - 1) * 100:.1f} %). "
		"Le relèvement dépasse 30 %. Le tarif de liste reste applicable. Vérifier la valorisation de cet article.",
	)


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
				self._synchroniser_remises(self.item_code)

	def _synchroniser_remises(self, code):
		from woocommerce_fusion.tasks.sync_item_discount import SynchroniseItemDiscount

		SynchroniseItemDiscount(servers=[self.wc_server], item_code=code).run()

	def get_erpnext_item_prices(self):
		self.item_price_list = preparer_prix(self.wc_server, self.item_code)

	def sync_items_with_woocommerce_products(self):
		"""Comparer au prix réel du site, y compris au retour au prix de liste après baisse du coût."""
		wc_api = None
		for ligne in self.item_price_list:
			if ligne.bloque_garde_fou:
				signaler_cout(ligne.item_code, ligne)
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
					if not self.item_code and ligne.releve:
						# À 01 h 45, retirer les anciennes offres sans attendre la passe de 03 h 15.
						self._synchroniser_remises(ligne.item_code)
			except Exception:
				frappe.log_error(
					f"WooCommerce Price Sync Error: {ligne.item_code}"[:100], frappe.get_traceback()
				)
			sleep(max(0, flt(self.wc_server.price_list_delay_per_item)))

	def _endpoint_produit(self, item_price):
		if not item_price.variant_of:
			return f"products/{item_price.woocommerce_id}"
		if not item_price.id_modele:
			signaler_lien(item_price.item_code, item_price.lien, item_price.woocommerce_server)
			return None
		return f"products/{item_price.id_modele}/variations/{item_price.woocommerce_id}"
