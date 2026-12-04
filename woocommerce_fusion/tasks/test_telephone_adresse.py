"""Téléphone posé sur l'Adresse d'une commande du site : jamais une cause de commande perdue (04/12/2026).

Tests purs (le journal des erreurs est simulé) : `python -m unittest woocommerce_fusion.tasks.test_telephone_adresse`
dans le contexte du site.
"""
import unittest
from unittest.mock import patch

from woocommerce_fusion.tasks.sync_sales_orders import telephone_adresse

JOURNAL = "woocommerce_fusion.tasks.sync_sales_orders.frappe.log_error"


class TestTelephoneAdresse(unittest.TestCase):
	def test_numero_tunisien_normalise(self):
		self.assertEqual(telephone_adresse("+216 46 540 446"), "46540446")

	def test_plusieurs_numeros_le_premier(self):
		self.assertEqual(telephone_adresse("46 540 446 / 20 410 118"), "46540446")

	def test_numero_etranger_valide_garde_tel_quel(self):
		with patch(JOURNAL) as journal:
			self.assertEqual(telephone_adresse("+33 6 12 34 56 78"), "+33 6 12 34 56 78")
		journal.assert_not_called()

	def test_numero_illisible_adresse_sans_telephone(self):
		# Commande 8789 du 03/12/2026 : 69 « 7 » — refusée par le validateur, la commande ne se créait plus.
		with patch(JOURNAL) as journal:
			self.assertEqual(telephone_adresse("7" * 69), "")
		journal.assert_called_once()

	def test_texte_au_lieu_du_numero(self):
		with patch(JOURNAL) as journal:
			self.assertEqual(telephone_adresse("voir e-mail"), "")
		journal.assert_called_once()

	def test_vide(self):
		with patch(JOURNAL) as journal:
			self.assertEqual(telephone_adresse(None), "")
			self.assertEqual(telephone_adresse("  "), "")
		journal.assert_not_called()


if __name__ == "__main__":
	unittest.main()
