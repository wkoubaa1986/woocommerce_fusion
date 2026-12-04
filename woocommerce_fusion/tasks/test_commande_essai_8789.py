"""Patch de la commande d'essai 8789 (04/12/2026) : annulée sur le site, seulement si c'est bien l'essai.

Tests purs (frappe simulé) : `python -m unittest woocommerce_fusion.tasks.test_commande_essai_8789` dans le
contexte du site.
"""
import json
import unittest
from unittest.mock import MagicMock, patch

import frappe

from woocommerce_fusion.patches.v1 import annuler_commande_essai_8789 as P

M = "woocommerce_fusion.patches.v1.annuler_commande_essai_8789."
ESSAI = {"first_name": "teset", "email": "jnjnkj@jnjnj.com"}


def commande(billing=ESSAI, total="26.000", statut="processing"):
	wc = MagicMock()
	data = {"billing": json.dumps(billing), "total": total}
	wc.get.side_effect = data.get
	wc.status = statut
	return wc


class TestCommandeEssai(unittest.TestCase):
	def _lancer(self, wc, synchro=1, deja_importee=None):
		with patch(M + "frappe.db.get_value", return_value=synchro), \
				patch(M + "frappe.db.exists", return_value=deja_importee), \
				patch(M + "frappe.get_doc", return_value=wc), \
				patch(M + "frappe.log_error") as journal, \
				patch(M + "annuler_sur_le_site", return_value="cancelled") as annuler:
			P.execute()
		return annuler, journal

	def test_essai_annule_sur_le_site(self):
		annuler, journal = self._lancer(commande())
		annuler.assert_called_once_with("aquaworldservicing.com", 8789)
		journal.assert_not_called()

	def test_autre_commande_jamais_touchee(self):
		for wc in (commande(billing={"first_name": "Salma", "email": "jnjnkj@jnjnj.com"}),
				commande(billing={"first_name": "teset", "email": "client@exemple.tn"}),
				commande(total="1891.000")):
			annuler, _ = self._lancer(wc)
			annuler.assert_not_called()

	def test_synchro_eteinte_rien(self):
		annuler, _ = self._lancer(commande(), synchro=0)
		annuler.assert_not_called()

	def test_deja_dans_erpnext_rien(self):
		annuler, _ = self._lancer(commande(), deja_importee="WEB1-008789")
		annuler.assert_not_called()

	def test_site_injoignable_migration_continue(self):
		wc = commande()
		wc.load_from_db.side_effect = frappe.ValidationError("timeout")
		annuler, journal = self._lancer(wc)
		annuler.assert_not_called()
		journal.assert_called_once()


if __name__ == "__main__":
	unittest.main()
