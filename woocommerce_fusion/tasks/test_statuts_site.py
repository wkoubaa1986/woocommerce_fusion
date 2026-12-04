"""Statuts renvoyés au site (04/12/2026) : comparaison des dates en GMT, annulation d'une commande du site sans
commande ERPNext, filet de nuit, commande supprimée avant son job.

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


if __name__ == "__main__":
	unittest.main()
