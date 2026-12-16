"""Synchronisation des prix sur doublures, aucun accès au site, au réseau ou à une base."""

import unittest
from unittest.mock import Mock, patch

import frappe

from customization_app import marge_minimale as M
from woocommerce_fusion import hooks
from woocommerce_fusion.tasks import sync_item_prices as P, sync_items as I


class TestPrixSite(unittest.TestCase):
	def setUp(self):
		self.enterContext(patch("frappe.local.flags", frappe._dict(), create=True))
		self.enterContext(patch("requests.sessions.Session.send", side_effect=AssertionError("HTTP interdit")))
		self.f = self.enterContext(patch.object(P, "frappe"))
		self.f._dict = frappe._dict
		self.f.flags = frappe._dict()
		self.lien = frappe._dict(name="lien")

		def memoriser(dt, nom, champ, valeur, update_modified):
			self.assertEqual((dt, nom, champ, update_modified), (P.LIEN, "lien", P.ALERTES, False))
			self.lien[champ] = valeur

		self.f.db.get_value.return_value = self.lien
		self.f.db.set_value.side_effect = memoriser
		self.serveur = frappe._dict(name="site", price_list="Vente standard", enable_sync=1,
		                           enable_price_list_sync=1, price_list_delay_per_item=0)
		self.article = frappe._dict(item_code="P-P-400-L", woocommerce_id="20", woocommerce_server="site")
		self.articles = self.enterContext(patch.object(P.tarifs, "articles_site", return_value=[self.article]))
		self.prix = {"P-P-400-L": 375.0}
		self.lire = self.enterContext(patch.object(P.tarifs, "prix", return_value=self.prix))
		self.enterContext(patch.object(P.tarifs, "taux_tva", return_value={"P-P-400-L": 7}))
		self.calcul = M.Affichage([], dict(actif=1, taux=15, base=M.BASE_PRIX, arrondi=0.5))
		self.calcul.couts = {"P-P-400-L": 350.009}
		self.enterContext(patch.object(M, "Affichage", return_value=self.calcul))
		self.client = self.enterContext(patch.object(P, "APIWithRequestLogging"))
		self.api = self.client.return_value
		self.api.get.return_value = Mock(status_code=200)
		self.api.get.return_value.json.return_value = {"id": 20, "regular_price": "375"}
		self.api.put.return_value.status_code = 200
		self.sync = P.SynchroniseItemPrice([self.serveur])

	def tearDown(self):
		self.f.db.commit.assert_not_called()
		self.f.get_doc.assert_not_called()

	def test_apercu_sur_la_seule_liste_du_serveur(self):
		ligne, = P.preparer_prix(self.serveur)
		self.assertEqual((ligne.prix_liste, ligne.prix_commande, ligne.prix_envoye), (375, 441, 441))
		self.lire.assert_called_once_with({"P-P-400-L"}, "Vente standard")
		self.client.assert_not_called()
		self.f.db.set_value.assert_not_called()
		self.f.log_error.assert_not_called()

	def test_passe_de_nuit_retour_liste_et_prix_inchange(self):
		self.sync.run()
		self.api.put.assert_called_once_with("products/20", data={"regular_price": "441.0"})
		self.api.get.return_value.json.return_value["regular_price"] = "441"
		self.sync.run()
		self.api.put.assert_called_once()
		self.calcul.couts["P-P-400-L"] = 250
		self.sync.run()
		self.assertEqual(self.api.put.call_count, 2)
		self.api.put.assert_called_with("products/20", data={"regular_price": "375.0"})
		self.assertEqual(self.prix["P-P-400-L"], 375)
		self.f.db.set_value.assert_not_called()

	def test_variante_tarif_herite_ou_propre_cout_et_tva_de_la_variante(self):
		self.article.update(variant_of="Modele", id_modele="55")
		self.prix["Modele"] = self.prix.pop("P-P-400-L")
		self.sync.run()
		self.lire.assert_called_once_with({"P-P-400-L", "Modele"}, self.serveur.price_list)
		self.api.get.assert_called_once_with("products/55/variations/20")
		self.api.put.assert_called_once_with("products/55/variations/20", data={"regular_price": "441.0"})
		self.prix["P-P-400-L"] = 445.0
		self.sync.run()
		self.api.put.assert_called_with("products/55/variations/20", data={"regular_price": "445.0"})

	def test_cout_suspect_une_alerte_par_niveau_aucun_envoi(self):
		for cout, nombre in [(400, 1), (400, 1), (450, 2), (400, 2)]:
			self.calcul.couts["P-P-400-L"] = cout
			self.sync.run()
			self.assertEqual(self.f.log_error.call_count, nombre)
			self.assertEqual(self.f.db.set_value.call_count, nombre)
		self.assertTrue(self.f.db.get_value.call_args.kwargs["for_update"])
		titre, description = self.f.log_error.call_args.args
		self.assertIn("P-P-400-L", titre)
		self.assertIn("bloqué", titre)
		self.assertIn("450.000", description)
		self.assertIn("30 %", description)
		self.client.assert_not_called()

	def test_garde_fou_strictement_superieur_au_seuil_arrondi(self):
		self.article.item_code = "A"
		self.prix["A"] = 10
		self.calcul.couts["A"] = 9.2
		self.sync.run()
		self.api.put.assert_called_once_with("products/20", data={"regular_price": "13.0"})
		self.calcul.couts["A"] = 9.3
		self.sync.run()
		self.api.put.assert_called_once()
		self.f.log_error.assert_called_once()

	def test_creation_meme_calcul_et_liste_si_bloque(self):
		item = frappe._dict(item=self.article, item_woocommerce_server=self.article)
		with patch.object(I.frappe, "get_cached_doc", return_value=self.serveur):
			self.assertEqual(I.get_item_price_rate(item), 441)
			self.calcul.couts["P-P-400-L"] = 600
			self.assertEqual(I.get_item_price_rate(item), 375)
			self.f.log_error.assert_called_once()
			self.serveur.enable_price_list_sync = 0
			self.assertIsNone(I.get_item_price_rate(item))

	def test_hook_uniquement_serveur_concerne_et_remises_recontrolees(self):
		doc = frappe._dict(doctype="Item Price", item_code="P-P-400-L", price_list="Vente standard")
		P.update_item_price_for_woocommerce_item_from_hook(doc, "on_update")
		job = self.f.enqueue.call_args.kwargs
		self.assertTrue(job["enqueue_after_commit"])
		self.assertEqual(job["price_list"], doc.price_list)
		self.assertIn(P.__name__ + ".run_item_price_sync_in_background", hooks.scheduler_events["cron"]["45 1 * * *"])
		self.assertEqual(hooks.doc_events["Item Price"]["on_update"], P.__name__ + ".update_item_price_for_woocommerce_item_from_hook")
		autre = frappe._dict(self.serveur, name="autre", price_list="Compte Pro")
		with patch("woocommerce_fusion.tasks.sync_item_discount.SynchroniseItemDiscount") as remises:
			P.SynchroniseItemPrice([autre, self.serveur], job["item_code"], job["price_list"]).run()
			remises.assert_called_once_with(servers=[self.serveur], item_code=doc.item_code)
			remises.return_value.run.assert_called_once()
		self.articles.assert_called_once_with("site", doc.item_code)
		self.api.put.assert_called_once_with("products/20", data={"regular_price": "441.0"})
		self.assertEqual(P.preparer_prix(autre)[0].prix_envoye, 375)

	def test_serveur_desactive_ou_prix_absent_ou_lien_incomplet(self):
		self.serveur.enable_price_list_sync = 0
		self.sync.run()
		self.articles.assert_not_called()
		self.serveur.enable_price_list_sync = 1
		self.article.variant_of = "Modele"
		self.sync.run()
		self.f.log_error.assert_called_once()
		self.prix.clear()
		self.sync.run()
		self.client.assert_not_called()

	def test_echec_http_isole(self):
		self.api.get.return_value.status_code = 503
		self.sync.run()
		self.f.log_error.assert_called_once()
		self.api.put.assert_not_called()
		self.f.db.set_value.assert_not_called()
