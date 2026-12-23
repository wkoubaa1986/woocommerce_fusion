"""Statuts renvoyés au site (04/12/2026) : comparaison des dates en GMT, annulation d'une commande du site sans
commande ERPNext, filet de nuit, commande supprimée avant son job, commande retournée puis fermée.

Tests purs (frappe simulé) : `python -m unittest woocommerce_fusion.tasks.test_statuts_site` dans le contexte du site.
"""
import unittest
from datetime import datetime
from unittest.mock import MagicMock, patch

import frappe

from woocommerce_fusion.tasks import sync_sales_orders as S

M = "woocommerce_fusion.tasks.sync_sales_orders."


class TestDatesComparables(unittest.TestCase):
	def test_gmt_des_deux_cotes(self):
		# Site à UTC+2 (l'été) : 10:30 locale = 08:30 GMT ; ERPNext (Tunis, UTC+1) changée à 09:45 = 08:45 GMT.
		wc = frappe._dict(woocommerce_date_modified="2026-08-26T10:30:00", woocommerce_date_modified_gmt="2026-08-26T08:30:00")
		so = frappe._dict(modified=datetime(2026, 8, 26, 9, 45))
		with patch("frappe.utils.get_system_timezone", return_value="Africa/Tunis"):
			woo, erp = S._dates_comparables(wc, so)
		self.assertLess(woo, erp)  # ERPNext est la plus récente : son statut part au site

	def test_repli_sans_gmt(self):
		wc = frappe._dict(woocommerce_date_modified="2026-08-26T10:30:00")
		so = frappe._dict(modified=datetime(2026, 8, 26, 9, 45))
		woo, erp = S._dates_comparables(wc, so)
		self.assertGreater(woo, erp)


class TestAnnulerSurLeSite(unittest.TestCase):
	def _commande(self, statut):
		wc = MagicMock()
		wc.status = statut
		return wc

	def test_processing_passe_cancelled(self):
		wc = self._commande("processing")
		with patch(M + "frappe.get_cached_doc", return_value=frappe._dict(enable_sync=1)), \
				patch(M + "frappe.get_doc", return_value=wc):
			self.assertEqual(S.annuler_sur_le_site("aquaworldservicing.com", "8136"), "cancelled")
		self.assertEqual(wc.status, "cancelled")
		wc.save.assert_called_once()

	def test_livree_jamais_touchee(self):
		for statut in ("completed", "refunded", "cancelled"):
			wc = self._commande(statut)
			with patch(M + "frappe.get_cached_doc", return_value=frappe._dict(enable_sync=1)), \
					patch(M + "frappe.get_doc", return_value=wc):
				self.assertIsNone(S.annuler_sur_le_site("aquaworldservicing.com", "1"))
			wc.save.assert_not_called()

	def test_synchro_eteinte_rien(self):
		with patch(M + "frappe.get_cached_doc", return_value=frappe._dict(enable_sync=0)), \
				patch(M + "frappe.get_doc") as get_doc:
			self.assertIsNone(S.annuler_sur_le_site("aquaworldservicing.com", "1"))
		get_doc.assert_not_called()


class TestRelancerStatuts(unittest.TestCase):
	def test_une_relance_par_commande_recente(self):
		def get_all(doctype, **k):
			return [frappe._dict(name="aquaworldservicing.com")] if doctype == "WooCommerce Server" else ["WEB1-008800", "WEB1-008801"]

		with patch(M + "frappe.get_all", side_effect=get_all), patch(M + "frappe.enqueue") as enqueue:
			S.relancer_statuts_recents()
		self.assertEqual([c.kwargs["sales_order_name"] for c in enqueue.call_args_list], ["WEB1-008800", "WEB1-008801"])
		self.assertTrue(all(c.kwargs["deduplicate"] for c in enqueue.call_args_list))

	def test_aucun_serveur_actif(self):
		with patch(M + "frappe.get_all", return_value=[]), patch(M + "frappe.enqueue") as enqueue:
			S.relancer_statuts_recents()
		enqueue.assert_not_called()


class TestCommandeSupprimee(unittest.TestCase):
	def test_job_sans_commande_ne_plante_pas(self):
		with patch(M + "frappe.db.exists", return_value=False):
			self.assertEqual(S.run_sales_order_sync(sales_order_name="WEB1-008136"), (None, None))


class TestHookApresCommit(unittest.TestCase):
	def test_hook_lance_apres_le_commit(self):
		doc = MagicMock(doctype="Sales Order", woocommerce_server="aquaworldservicing.com")
		doc.name = "WEB1-008800"
		doc.flags.get.return_value = None
		with patch(M + "frappe.enqueue") as enqueue:
			S.run_sales_order_sync_from_hook(doc, "on_submit")
		self.assertTrue(enqueue.call_args.kwargs["enqueue_after_commit"])


class TestStatutVoulu(unittest.TestCase):
	SERVEUR = frappe._dict(sales_order_status_map=[
		frappe._dict(erpnext_sales_order_status="Draft", woocommerce_sales_order_status="Processing"),
		frappe._dict(erpnext_sales_order_status="To Bill", woocommerce_sales_order_status="Shipped"),
		frappe._dict(erpnext_sales_order_status="Cancelled", woocommerce_sales_order_status="Cancelled"),
	])

	def statut(self, status, per_delivered=0, retour=False):
		from woocommerce_fusion.overrides.selling.sales_order import woocommerce_status_voulu

		with patch("woocommerce_fusion.overrides.selling.sales_order.retournee", return_value=retour):
			return woocommerce_status_voulu(
				frappe._dict(name="WEB1-008103", status=status, per_delivered=per_delivered), self.SERVEUR
			)

	def test_livree_puis_retournee_puis_fermee_non_recue_sur_le_site(self):
		self.assertEqual(self.statut("Closed", 0, retour=True), "Not Received")  # WEB1-008103 : BL puis retour complet

	def test_fermee_sans_livraison_annulee_sur_le_site(self):
		self.assertEqual(self.statut("Closed", 0), "Cancelled")

	def test_non_recue_vers_le_site(self):
		from woocommerce_fusion.woocommerce.doctype.woocommerce_order.woocommerce_order import WC_ORDER_STATUS_MAPPING

		self.assertEqual(WC_ORDER_STATUS_MAPPING["Not Received"], "non-recu")
		self.assertIn("non-recu", S.SKIP_CREATE_STATUSES)  # jamais recréée depuis le site

	def test_tout_statut_envoye_est_accepte_par_le_document_du_site(self):
		"""23/12/2026 : « non-recu » manquait dans la liste de « WooCommerce Order » — chaque envoi échouait à
		l'enregistrement (« Status cannot be "non-recu" ») et la commande gardait son ancien statut sur le site."""
		import json
		import os

		from woocommerce_fusion.woocommerce.doctype.woocommerce_order import woocommerce_order as W

		with open(os.path.join(os.path.dirname(W.__file__), "woocommerce_order.json"), encoding="utf-8") as f:
			champ = next(c for c in json.load(f)["fields"] if c["fieldname"] == "status")
		acceptes = champ["options"].split("\n")
		self.assertEqual([s for s in W.WC_ORDER_STATUS_MAPPING.values() if s not in acceptes], [])

	def test_le_rattrapage_ne_prend_que_les_non_recues_des_sites_actifs(self):
		from woocommerce_fusion.patches.v1 import renvoyer_commandes_non_recues as P

		def get_all(doctype, **k):
			if doctype == "WooCommerce Server":
				return [frappe._dict(name="aquaworldservicing.com")]
			self.assertEqual(k["filters"]["woocommerce_status"], "Not Received")
			self.assertEqual(k["filters"]["docstatus"], 1)
			return ["WEB1-008777", "WEB1-008810"]

		with patch.object(P.frappe, "get_all", side_effect=get_all), patch.object(P.frappe, "enqueue") as file:
			P.execute()
		self.assertEqual([a.kwargs["sales_order_name"] for a in file.call_args_list], ["WEB1-008777", "WEB1-008810"])
		self.assertTrue(all(a.kwargs["enqueue_after_commit"] and a.kwargs["deduplicate"] for a in file.call_args_list))
		with patch.object(P.frappe, "get_all", return_value=[]), patch.object(P.frappe, "enqueue") as file:
			P.execute()                                       # synchro éteinte (le dev) : rien
		file.assert_not_called()

	def test_le_rattrapage_passe_apres_la_mise_a_jour_des_types(self):
		import os

		chemin = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "patches.txt")
		with open(chemin, encoding="utf-8") as f:
			texte = f.read()
		self.assertIn("renvoyer_commandes_non_recues", texte.split("[post_model_sync]")[1])

	def test_fermee_partiellement_livree_inchangee(self):
		self.assertIsNone(self.statut("Closed", 60))

	def test_table_du_serveur(self):
		self.assertEqual(self.statut("To Bill", 100), "Shipped")
		self.assertEqual(self.statut("Cancelled"), "Cancelled")
		self.assertIsNone(self.statut("To Deliver and Bill"))



class TestPaiementEnLigne(unittest.TestCase):
	"""ClicToPay (22/12/2026) : pas de commande ERPNext tant que le paiement par carte n'est pas confirmé."""

	def test_carte_en_attente_de_paiement_non_creee(self):
		self.assertTrue(S.a_ne_pas_creer("pending", "clictopay"))

	def test_carte_payee_creee(self):
		self.assertFalse(S.a_ne_pas_creer("processing", "clictopay"))
		self.assertFalse(S.a_ne_pas_creer("completed", "clictopay"))

	def test_paiement_a_la_livraison_inchange(self):
		# Une commande « pending » payée à la livraison (ou sans moyen connu) se crée comme avant.
		self.assertFalse(S.a_ne_pas_creer("pending", "cod"))
		self.assertFalse(S.a_ne_pas_creer("pending", None))
		self.assertFalse(S.a_ne_pas_creer("pending", ""))
		self.assertFalse(S.a_ne_pas_creer("processing", "cod"))

	def test_statuts_terminaux_toujours_ignores(self):
		for statut in ("cancelled", "trash", "failed", "refunded", "non-recu"):
			self.assertTrue(S.a_ne_pas_creer(statut, "cod"), statut)
			self.assertTrue(S.a_ne_pas_creer(statut, "clictopay"), statut)

	def test_le_flux_ne_cree_pas_la_commande_carte_en_attente(self):
		sync = S.SynchroniseSalesOrder.__new__(S.SynchroniseSalesOrder)
		sync.sales_order = None
		sync.woocommerce_order = frappe._dict(status="pending", payment_method="clictopay")
		sync.create_sales_order = MagicMock()
		sync.sync_wc_order_with_erpnext_order()
		sync.create_sales_order.assert_not_called()
		sync.woocommerce_order = frappe._dict(status="processing", payment_method="clictopay")
		sync.sync_wc_order_with_erpnext_order()
		sync.create_sales_order.assert_called_once()


if __name__ == "__main__":
	unittest.main()
