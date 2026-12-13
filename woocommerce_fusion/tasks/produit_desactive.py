"""Un article désactivé dans ERPNext ne reste pas en vente sur le site (13/12/2026).

La synchro des articles ne traite que les articles actifs (`sync_job.start_sync`, filtre `disabled = 0`) :
désactiver un article laissait son produit PUBLIÉ sur la boutique, avec un prix et un stock figés au jour de la
désactivation (Ad-FRP-25L, Ad-43L, Ad-72L, désactivés le 23/11/2026, encore en vente le 13/12). Décocher
« Sync avec WooCommerce » supprime le produit ; désactiver l'article le met maintenant en BROUILLON :
réversible, l'historique et les commandes du site restent.

- produit (article simple ou modèle) : statut « draft » ; une variante : statut « private » de sa variation
  (la case « Activée » d'une variation dans WooCommerce) ;
- on ne touche qu'à un produit PUBLIÉ : un brouillon, un produit « en attente » ou privé posé à la main reste tel quel ;
- article RÉACTIVÉ et toujours coché pour le site : son produit en brouillon (variation privée) est republié — la
  synchro, elle, ne repose jamais le statut d'un produit existant ;
- filet de nuit (`reconcilier_articles_desactives`) : tout article désactivé dont le produit est encore publié
  (désactivé avant ce correctif, par un import, un `db.set_value`…) passe en brouillon.
"""

import frappe
from frappe.utils import cint

from woocommerce_fusion.tasks.utils import APIWithRequestLogging

STATUT_PUBLIE = "publish"
STATUT_CACHE = {"product": "draft", "variation": "private"}


def statut_vise(type_objet: str, article_desactive: bool, coche_site: bool, statut_actuel: str) -> str | None:
	"""Le statut à poser sur le site, ou None s'il n'y a rien à faire. Fonction pure.

	`type_objet` : « product » ou « variation »."""
	cache = STATUT_CACHE[type_objet]
	if article_desactive:
		return cache if statut_actuel == STATUT_PUBLIE else None
	if coche_site and statut_actuel == cache:
		return STATUT_PUBLIE
	return None


def suivre_desactivation(doc, method=None):
	"""Hook Item.on_update : la case « Désactivé » a basculé → le produit du site suit, après le commit."""
	if frappe.flags.in_test or frappe.flags.in_migrate or frappe.flags.in_install or frappe.flags.in_import:
		return
	avant = doc.get_doc_before_save()
	if avant is None or cint(avant.get("disabled")) == cint(doc.get("disabled")):
		return
	if not any(l.get("woocommerce_id") and cint(l.get("enabled")) for l in (doc.get("woocommerce_servers") or [])):
		return
	try:
		frappe.enqueue(
			"woocommerce_fusion.tasks.produit_desactive.aligner_statut_produit",
			enqueue_after_commit=True,
			item_code=doc.name,
		)
	except Exception:
		# Redis indisponible : enqueue lève AVANT le commit. L'enregistrement de l'article ne doit jamais échouer pour
		# le site ; le filet de nuit rattrapera.
		frappe.log_error("WooCommerce : statut du produit d'un article (dés)activé non envoyé", frappe.get_traceback())


def _api(serveur):
	return APIWithRequestLogging(
		url=serveur.woocommerce_server_url,
		consumer_key=serveur.api_consumer_key,
		consumer_secret=serveur.api_consumer_secret,
		version="wc/v3",
		timeout=40,
	)


def _id_produit_parent(modele: str, nom_serveur: str):
	return frappe.db.get_value(
		"Item WooCommerce Server",
		{
			"parent": modele,
			"parenttype": "Item",
			"parentfield": "woocommerce_servers",
			"woocommerce_server": nom_serveur,
			"enabled": 1,
		},
		"woocommerce_id",
	)


def aligner_statut_produit(item_code: str) -> list[dict]:
	"""Aligne le statut du produit (ou de la variation) de l'article sur chaque site où il est lié.

	Relit l'article au moment du job : c'est son état courant qui fait foi, pas celui du hook. Rend la liste de ce
	qui a été fait (pour le filet de nuit et les essais)."""
	item = frappe.get_doc("Item", item_code)
	fait = []
	for lien in item.get("woocommerce_servers") or []:
		if not lien.woocommerce_id or not cint(lien.enabled):
			continue
		serveur = frappe.get_cached_doc("WooCommerce Server", lien.woocommerce_server)
		if not serveur or not cint(serveur.enable_sync):
			continue
		if item.variant_of:
			id_parent = _id_produit_parent(item.variant_of, lien.woocommerce_server)
			if not id_parent:
				continue
			type_objet, endpoint = "variation", f"products/{id_parent}/variations/{lien.woocommerce_id}"
		else:
			type_objet, endpoint = "product", f"products/{lien.woocommerce_id}"

		api = _api(serveur)
		reponse = api.get(endpoint)
		if reponse.status_code == 404:
			continue  # supprimé sur le site : rien à cacher
		if reponse.status_code != 200:
			frappe.log_error(
				"WooCommerce : statut du produit illisible",
				f"{item_code} {endpoint} : {reponse.status_code}\n{reponse.text}"[:2000],
			)
			continue
		actuel = (reponse.json() or {}).get("status") or ""
		vise = statut_vise(type_objet, bool(cint(item.disabled)), bool(cint(item.get("custom_sync_avec_woocommerce"))), actuel)
		if not vise:
			continue
		envoi = api.put(endpoint, {"status": vise})
		if envoi.status_code != 200:
			frappe.log_error(
				"WooCommerce : statut du produit non modifié",
				f"{item_code} {endpoint} {actuel} → {vise} : {envoi.status_code}\n{envoi.text}"[:2000],
			)
			continue
		fait.append({"item_code": item_code, "endpoint": endpoint, "avant": actuel, "apres": vise})
	return fait


def articles_desactives_lies() -> list[str]:
	"""Articles désactivés qui ont encore un lien actif vers un produit du site."""
	return frappe.db.sql_list(
		"""
		SELECT DISTINCT i.name
		FROM `tabItem` i
		JOIN `tabItem WooCommerce Server` s
		  ON s.parent = i.name AND s.parenttype = 'Item' AND s.enabled = 1
		WHERE i.disabled = 1 AND IFNULL(s.woocommerce_id, '') != ''
		ORDER BY i.name
		"""
	)


def reconcilier_articles_desactives() -> list[dict]:
	"""Filet de nuit : tout produit encore publié d'un article désactivé passe en brouillon (variation : privée).

	Ne republie jamais rien : seule la réactivation d'un article, par son hook, remet un produit en ligne."""
	if frappe.db.count("WooCommerce Server", {"enable_sync": 1}) == 0:
		return []
	fait = []
	for item_code in articles_desactives_lies():
		try:
			fait.extend(aligner_statut_produit(item_code))
		except Exception:
			frappe.log_error("WooCommerce : rattrapage d'un article désactivé", f"{item_code}\n{frappe.get_traceback()}")
	if fait:
		frappe.logger("woocommerce").info(f"[articles désactivés] produits mis en brouillon : {fait}")
	return fait
