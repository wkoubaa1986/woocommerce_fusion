"""Les commandes « non reçues » qui n'ont jamais pu partir sur le site (23/12/2026).

Le statut « Not Received » (colis livré puis entièrement retourné, v3.11.6 du 04/12/2026) existait sur la commande
ERPNext et sur le site (« non-recu »), mais pas dans la liste des statuts du document « WooCommerce Order » :
chaque envoi échouait à l'enregistrement (« Status cannot be "non-recu" »). Le filet de nuit ne reprend que les
commandes changées depuis deux jours ; WEB1-008777 (07/12) et WEB1-008810 (21/12) sont restées avec leur ancien
statut sur le site.

Chaque commande « Not Received » repasse par la synchronisation habituelle, en file, après la migration : le statut
ne part que s'il diffère de celui du site. Synchro éteinte (le dev) = rien.
"""

import frappe


def commandes_a_renvoyer() -> list:
	serveurs = [s.name for s in frappe.get_all("WooCommerce Server", filters={"enable_sync": 1})]
	if not serveurs:
		return []
	return frappe.get_all("Sales Order", pluck="name", order_by="name", filters={
		"woocommerce_server": ["in", serveurs], "woocommerce_id": ["is", "set"], "docstatus": 1,
		"woocommerce_status": "Not Received",
	})


def execute():
	noms = commandes_a_renvoyer()
	for nom in noms:
		frappe.enqueue("woocommerce_fusion.tasks.sync_sales_orders.run_sales_order_sync", queue="long",
		               sales_order_name=nom, job_id=f"wc_so_statut::{nom}", deduplicate=True, enqueue_after_commit=True)
	print(f"[commandes non reçues] {len(noms)} commande(s) renvoyée(s) vers le site : {', '.join(noms) or 'aucune'}.")
