"""Trois paires historiques, faux serveur WooCommerce et faux documents en mémoire."""

import unittest
from unittest.mock import Mock, patch

from frappe import _dict

from woocommerce_fusion.tasks import copies_articles as copies
from woocommerce_fusion.tasks import separer_produits as manuel
from woocommerce_fusion.tasks import sync_items as sync
from woocommerce_fusion.tasks.test_copies_articles import Doc, article


def document(nom, produit):
	lien = Doc(idx=1, enabled=1, woocommerce_server="site", woocommerce_id=produit, woocommerce_last_sync_hash="avant")
	return article(nom, woocommerce_servers=[lien], custom_sync_avec_woocommerce=1, item_group="Groupe")


def refuser(message):
	raise ValueError(message)


class TestSeparation(unittest.TestCase):
	def setUp(self):
		self.enterContext(patch("frappe.local.flags", _dict(), create=True))
		self.f = self.enterContext(patch.object(manuel, "frappe"))
		self.enterContext(patch.object(copies, "frappe", self.f))
		self.verrou = self.enterContext(patch.object(manuel, "filelock"))
		self.f.throw.side_effect = refuser
		self.f.db.get_value.side_effect = lambda dt, *args: 90 if dt == "File" else 1
		self.docs = {nom: document(nom, produit) for produit, a, b in manuel.PAIRES for nom in (a, b)}
		self.f.get_doc.side_effect = lambda dt, nom, **kw: self.docs[nom]
		self.enterContext(patch.object(copies, "proprietaires", side_effect=self.proprietaires))
		photo = Doc(name="photo", custom_treated_ai=1)
		self.photo = self.enterContext(patch.object(copies, "photo_propre", return_value=photo))
		self.journal = []
		self.api = Mock()
		self.api.get.side_effect = self.lire
		self.synchro = self.enterContext(patch.object(manuel, "SynchroniseItem", side_effect=self.synchroniser))
		self.produit, self.a, self.b = manuel.PAIRES[0]

	def proprietaires(self, serveur, produit, **kwargs):
		return [nom for nom, doc in self.docs.items() if doc.woocommerce_servers[0].woocommerce_id == produit]

	def synchroniser(self, item, strict):
		self.assertTrue(strict)
		doc = item.item
		lien = item.item_woocommerce_server
		self.journal.append(("sync", doc.name))
		if lien.woocommerce_id:
			# La synchro des photos réenregistre l’original alors que l’ID est encore en double.
			copies.verifier_liens(doc)
		else:
			self.assertIsNone(lien.woocommerce_last_sync_hash)
			self.assertTrue(all(not doc[champ] for champ in copies.TEXTES))
			self.assertEqual(doc.custom_generate_seo, 1)
			doc.save.assert_called_once()
			self.photo.assert_called_with(doc, self.journal[-2][1])
			lien.woocommerce_id = str(10000 + len(self.journal))
			copies.verifier_liens(doc)
		instance = Mock()
		instance.get_wc_api.return_value = self.api
		return instance

	def lire(self, chemin):
		nom = self.journal[-1][1]
		produit = self.docs[nom].woocommerce_servers[0].woocommerce_id
		self.assertEqual(chemin, "products/" + produit)
		self.journal.append(("sku", nom))
		r = Mock(status_code=200)
		r.json.return_value = {"id": int(produit), "sku": nom, "images": [{"id": 90}]}
		return r

	def test_apercu_par_defaut_sur_les_trois_paires_meme_si_serveur_coupe(self):
		self.f.db.get_value.side_effect = lambda dt, *args: int(dt != "WooCommerce Server")
		resultat = manuel.separer()
		self.f.only_for.assert_called_once_with("System Manager")
		self.assertEqual([r["produit"] for r in resultat], ["7483", "2096", "1368"])
		self.assertTrue(all(r["etat"] == "à séparer" and not r["sync_active"] for r in resultat))
		self.verrou.assert_not_called()
		self.synchro.assert_not_called()
		self.photo.assert_not_called()
		self.f.db.commit.assert_not_called()
		for doc in self.docs.values():
			doc.save.assert_not_called()

	def test_acces_et_valeur_explicite(self):
		with self.assertRaises(ValueError):
			manuel.separer("oui")
		self.f.only_for.side_effect = PermissionError
		with self.assertRaises(PermissionError):
			manuel.separer()
		self.f.get_doc.assert_not_called()

	def test_application_ordre_et_relance(self):
		resultat = manuel.separer("1")
		self.assertEqual([r["etat"] for r in resultat], ["séparés"] * 3, resultat)
		self.assertEqual(self.journal, [
			(action, nom) for _, a, b in manuel.PAIRES for nom in (a, b) for action in ("sync", "sku")
		])
		self.assertEqual(self.photo.call_count, 3)
		self.assertEqual(self.f.db.commit.call_count, 3)
		self.assertTrue(all(r["id_copie"] != r["produit"] for r in resultat))
		self.assertTrue(all(self.docs[a].custom_seo_title for _, a, b in manuel.PAIRES))
		self.assertTrue(all(r["etat"] == "déjà séparés" for r in manuel.separer(1)))
		self.assertEqual(self.synchro.call_count, 6)

	def test_serveur_coupe_aucune_synchro(self):
		self.f.db.get_value.side_effect = lambda dt, *args: int(dt != "WooCommerce Server")
		r = manuel.separer(1)
		self.assertEqual(len(r), 1)
		self.assertIn("désactivée", r[0]["erreur"])
		self.synchro.assert_not_called()

	def test_refus_si_groupe_non_publie(self):
		self.f.db.get_value.side_effect = lambda dt, *args: int(dt != "Item Group")
		self.assertIn("groupe", manuel.separer(1)[0]["erreur"])
		self.synchro.assert_not_called()

	def test_id_vide_ou_autre_serveur(self):
		lien = self.docs[self.b].woocommerce_servers[0]
		lien.woocommerce_id = None
		self.assertIn("vide", manuel.separer(1)[0]["erreur"])
		lien.woocommerce_server = "autre"
		self.assertIn("absent", manuel.separer(1)[0]["erreur"])
		self.synchro.assert_not_called()

	def test_tiers_non_autorise_meme_pendant_la_synchro(self):
		def tiers(item, strict):
			self.docs["TIERS"] = document("TIERS", self.produit)
			copies.verifier_liens(item.item)

		self.synchro.side_effect = tiers
		self.assertIn("ValueError", manuel.separer(1)[0]["erreur"])
		self.assertIsNone(copies._paire_en_cours.get())
		with self.assertRaisesRegex(ValueError, self.b):
			copies.verifier_liens(self.docs[self.a])
		self.photo.assert_not_called()

	def test_separation_ne_permet_pas_de_retablir_un_lien_supprime(self):
		def remettre_lien(item, strict):
			item.item._avant = document(self.a, None)
			copies.verifier_liens(item.item)

		self.synchro.side_effect = remettre_lien
		self.assertIn("ValueError", manuel.separer(1)[0]["erreur"])
		self.assertIsNone(copies._paire_en_cours.get())
		self.photo.assert_not_called()

	def test_mauvais_sku_aucune_modification_de_la_copie(self):
		reponse = Mock(status_code=200)
		reponse.json.return_value = {"sku": self.b, "id": int(self.produit)}
		self.api.get.side_effect = [reponse]
		r = manuel.separer(1)
		self.assertEqual(len(r), 1)
		self.assertIn("SKU", r[0]["erreur"])
		self.assertEqual(self.journal, [("sync", self.a)])
		self.docs[self.b].save.assert_not_called()
		self.photo.assert_not_called()
		self.assertEqual(self.docs[self.b].woocommerce_servers[0].woocommerce_id, self.produit)

	def test_erreur_http_et_exception_sans_detail_sensible(self):
		self.api.get.side_effect = [Mock(status_code=503), RuntimeError("détail confidentiel")]
		self.assertIn("HTTP 503", manuel.separer(1)[0]["erreur"])
		self.assertNotIn("confidentiel", str(manuel.separer(1)))
		self.photo.assert_not_called()

	def test_photo_absente_sur_le_site_arrete_la_suite(self):
		self.f.db.get_value.side_effect = lambda dt, *args: 91 if dt == "File" else 1
		r = manuel.separer(1)
		self.assertEqual(len(r), 1)
		self.assertIn("photo", r[0]["erreur"])
		self.assertEqual(self.synchro.call_count, 2)

	def test_verification_du_nouveau_fichier_apres_retouche(self):
		copie = self.docs[self.b]
		self.photo.return_value = Doc(name="brute", file_url=copie.image, custom_treated_ai=0)
		copie.reload.side_effect = lambda: copie.update(image="/files/retouche.jpg")

		def valeur(dt, filtres, champ):
			if dt != "File":
				return 1
			# La retouche détache la fiche brute. Seule sa remplaçante porte le média envoyé.
			if champ == "custom_wp_id" and filtres == {
				"attached_to_doctype": "Item", "attached_to_name": self.b, "attached_to_field": "image",
				"file_url": "/files/retouche.jpg", "custom_treated_ai": 1,
			}:
				return 90

		self.f.db.get_value.side_effect = valeur
		with patch.object(manuel, "PAIRES", manuel.PAIRES[:1]):
			resultat = manuel.separer(1)
		self.assertEqual(resultat[0]["etat"], "séparés", resultat)

	def test_changement_pendant_la_synchro(self):
		def modifier(chemin):
			self.docs[self.b] = document(self.b, self.produit)
			self.docs[self.b].modified = "version plus récente"
			return self.lire(chemin)
		self.api.get.side_effect = modifier
		self.assertIn("changé", manuel.separer(1)[0]["erreur"])
		self.photo.assert_not_called()

	def test_premiere_paire_conservee_si_la_deuxieme_echoue(self):
		self.docs[manuel.PAIRES[1][1]].disabled = 1
		self.assertEqual([r["etat"] for r in manuel.separer(1)], ["séparés", "erreur"])
		self.assertEqual(self.synchro.call_count, 2)
		self.f.db.commit.assert_called_once()
		self.f.db.rollback.assert_called_once()


class TestModeStrict(unittest.TestCase):
	def setUp(self):
		self.f = self.enterContext(patch.object(sync, "frappe"))
		self.enterContext(patch.object(sync, "suivi"))
		self.f.utils.cint.side_effect = lambda v: int(v or 0)
		self.article = document("B", "85")
		self.produit = Doc(woocommerce_server="site", sku="A")
		self.cas = sync.SynchroniseItem(servers=[Mock()], item=sync.ERPNextItemToSync(self.article, 1),
			woocommerce_product=self.produit, strict=True)

	def test_sku_force_meme_sans_correspondance_configuree(self):
		self.f.get_cached_doc.return_value = Doc(item_field_map=[])
		change, produit = self.cas.set_product_fields(self.produit, self.cas.item)
		self.assertTrue(change)
		self.assertEqual(produit.sku, "B")

	def test_jamais_de_suppression_si_le_groupe_change(self):
		self.f.db.get_value.return_value = 0
		with self.assertRaisesRegex(ValueError, "désactivée"):
			self.cas.sync_wc_product_with_erpnext_item()
		self.article.save.assert_not_called()

	def test_echec_seo_ne_cree_pas_de_produit_vide(self):
		self.f.db.get_value.return_value = 1
		self.article.custom_generate_seo = 1
		with patch.object(sync, "generate_website_contenant", return_value={"ok": False}), \
				self.assertRaisesRegex(ValueError, "incomplète"):
			self.cas.sync_wc_product_with_erpnext_item()

	def test_id_persiste_meme_si_les_images_echouent(self):
		self.article.woocommerce_servers[0].woocommerce_id = None
		produit = Doc(insert=Mock(), woocommerce_id=87)
		self.f.get_doc.return_value = produit
		self.f.get_cached_doc.return_value = Doc(item_field_map=[])
		self.cas.get_wc_api = Mock()

		def echec(*args, **kwargs):
			self.assertTrue(kwargs["strict"])
			self.article.save.assert_called_once()
			self.f.db.commit.assert_called_once()
			self.assertEqual(self.article.woocommerce_servers[0].woocommerce_id, 87)
			raise ConnectionError

		with patch.object(sync, "get_item_price_rate", return_value="10"), \
				patch.object(sync, "_upload_item_images_to_wp_and_attach", side_effect=echec), \
				self.assertRaises(ConnectionError):
			self.cas.create_woocommerce_product(self.cas.item)
		produit.insert.assert_called_once()
		self.assertEqual(produit.sku, "B")

	def test_produit_inattendu_refuse_avant_envoi(self):
		self.cas.woocommerce_product = None
		self.f.get_cached_doc.return_value = Doc(enable_sync=1)
		with patch.object(sync, "get_list_of_wc_products", return_value=[Doc(woocommerce_id=99)]), \
				self.assertRaisesRegex(ValueError, "inattendu"):
			self.cas.get_corresponding_item_or_product()

	def test_erreur_lecture_galerie_interrompt_la_synchro(self):
		api = Mock()
		api.get.return_value.raise_for_status.side_effect = ConnectionError
		with patch.object(sync, "dedupe_item_images"), patch.object(sync, "treat_left_item_images", return_value={}), \
				self.assertRaises(ConnectionError):
			sync._upload_item_images_to_wp_and_attach(api, self.article, {"id": 85}, strict=True)
		api.put.assert_not_called()
