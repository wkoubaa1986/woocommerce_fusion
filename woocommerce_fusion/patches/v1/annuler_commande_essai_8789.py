"""Commande 8789 du site (02/12/2026, prénom « teset », e-mail jnjnkj@jnjnj.com, 26 DT, téléphone de 69 « 7 ») :
un essai, pas une vraie commande.

Sa création échouait sur le téléphone ; le correctif v3.11.3 la rend importable, et le rattrapage de 03:00 l'aurait
créée dans ERPNext (client compris). Décision du 04/12/2026 : la supprimer directement. Elle passe « cancelled » sur
le site, statut que ni le flux de 5 min ni le rattrapage n'importent jamais (SKIP_CREATE_STATUSES).

Ne touche qu'à cette commande, et seulement si c'est bien l'essai (prénom, e-mail, total). Synchro éteinte (le dev)
= rien. Un échec du site est journalisé sans bloquer la migration : la commande arriverait alors dans
« Commandes à traiter », d'où l'annuler la passe aussi en « cancelled » sur le site.
"""

import json

import frappe
from frappe.utils import flt

from woocommerce_fusion.tasks.sync_sales_orders import annuler_sur_le_site
from woocommerce_fusion.woocommerce.woocommerce_api import (
	generate_woocommerce_record_name_from_domain_and_id,
)

SERVEUR = "aquaworldservicing.com"
COMMANDE = 8789


def execute():
	if not frappe.db.get_value("WooCommerce Server", SERVEUR, "enable_sync"):
		print(f"[commande essai {COMMANDE}] synchro éteinte — rien.")
		return
	if frappe.db.exists("Sales Order", {"woocommerce_server": SERVEUR, "woocommerce_id": str(COMMANDE)}):
		print(f"[commande essai {COMMANDE}] déjà dans ERPNext — à supprimer par « Commandes à traiter ».")
		return
	try:
		wc_order = frappe.get_doc({
			"doctype": "WooCommerce Order",
			"name": generate_woocommerce_record_name_from_domain_and_id(SERVEUR, COMMANDE),
		})
		wc_order.load_from_db()
		if not est_la_commande_d_essai(wc_order):
			print(f"[commande essai {COMMANDE}] ce n'est pas la commande d'essai — rien.")
			return
		statut = annuler_sur_le_site(SERVEUR, COMMANDE)
		print(f"[commande essai {COMMANDE}] site : {statut or 'déjà ' + wc_order.status}.")
	except Exception:
		frappe.log_error(f"WooCommerce : commande d'essai {COMMANDE} non annulée", frappe.get_traceback())


def est_la_commande_d_essai(wc_order) -> bool:
	billing = wc_order.get("billing") or {}
	if isinstance(billing, str):
		billing = json.loads(billing or "{}")
	return (
		(billing.get("first_name") or "").strip().lower() == "teset"
		and (billing.get("email") or "").strip().lower() == "jnjnkj@jnjnj.com"
		and flt(wc_order.get("total")) == 26
	)
