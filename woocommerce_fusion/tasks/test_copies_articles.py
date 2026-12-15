"""Photos, duplication et contrôle des liens. Sans site ni service externe."""

import unittest
from unittest.mock import Mock, patch

from frappe import _dict

from woocommerce_fusion.integrations import content_enrichment as images
from woocommerce_fusion.tasks import copies_articles as copies
from woocommerce_fusion.tasks import sync_items as sync


class Doc(_dict):
	set = dict.__setitem__

	def get_doc_before_save(self):
		return self.get("_avant")


def article(nom="COPIE", **valeurs):
	doc = Doc(name=nom, item_code=nom, item_name="Article", image="/files/photo.jpg",
		flags=_dict(), save=Mock(), reload=Mock(), check_permission=Mock())
	doc.update(dict.fromkeys(copies.TEXTES, "ancien texte"))
	return doc.update(valeurs)


class TestNoms(unittest.TestCase):
	def test_nom_sans_chemin(self):
		self.assertEqual(images.code_pour_fichier("F-T-3/4'"), "F-T-3-4'")
		self.assertEqual(images.code_pour_fichier("JT-32/3mm"), "JT-32-3mm")
		self.assertEqual(images.code_pour_fichier("A\\B/C"), "A-B-C")
		self.assertEqual(images.code_pour_fichier("Réf. 20"), "Réf. 20")
		self.assertNotRegex(images.code_pour_fichier("../a%2fb?#"), r"[/\\%?#]")
		self.assertLessEqual(len(images.code_pour_fichier("水" * 140).encode()), 180)

	def test_fichier_retouche_et_composition(self):
		it = article("F-T-3/4'")
		ancien = Doc(name="f1", is_private=0, attached_to_field="image", file_url=it.image)
		nouveau = Doc(name="f2", file_url="/files/resultat.jpg", save=Mock())
		with patch.object(images, "save_file", return_value=nouveau) as sauver, \
				patch.object(images, "frappe") as f, patch.object(images, "_detach_file_doc"), \
				patch.object(images, "_has_db_column", return_value=False):
			images._remplacer_par_retouche(it, ancien, b"photo", 1)
			self.assertEqual(sauver.call_args.kwargs["fname"], "F-T-3-4'_1.jpg")
			self.assertEqual(sauver.call_args.kwargs["dn"], "F-T-3/4'")
			f.get_all.return_value = []
			images._ajouter_image_composee(it, b"composition")
			self.assertEqual(sauver.call_args.kwargs["fname"], "F-T-3-4'_1.jpg")


class TestCopie(unittest.TestCase):
	def setUp(self):
		self.f = self.enterContext(patch.object(copies, "frappe"))
		self.original = article("SOURCE")
		self.doc = article("A/B")
		self.doc["__wcf_copie_de"] = self.original.name
		self.f.get_doc.return_value = self.original

	def test_les_six_textes_seulement(self):
		self.doc.custom_seo_weight = 12
		copies.preparer_copie(self.doc)
		self.original.check_permission.assert_called_once_with("read")
		self.assertEqual(len(copies.TEXTES), 6)
		for champ in copies.TEXTES:
			self.assertEqual(self.doc[champ], "")
			self.assertEqual(self.original[champ], "ancien texte")
		self.assertEqual(self.doc.custom_seo_weight, 12)
		self.assertEqual(self.doc.custom_generate_seo, 1)

	def test_creation_ordinaire_et_import(self):
		for titre in ("", "titre saisi"):
			doc = article(custom_seo_title=titre, custom_sync_avec_woocommerce=1, custom_generate_seo=0)
			copies.preparer_copie(doc)
			copies.joindre_photo(doc)
			self.assertEqual(doc.custom_seo_title, titre)
			self.assertEqual(doc.custom_generate_seo, 0)
		self.f.get_doc.assert_not_called()

	def test_source_interdite(self):
		self.original.check_permission.side_effect = PermissionError
		with self.assertRaises(PermissionError):
			copies.preparer_copie(self.doc)
		self.assertFalse(self.doc.flags)

	def test_photo_supprimee_ou_changee(self):
		for image in ("", "/files/autre.jpg"):
			self.doc.image = image
			copies.preparer_copie(self.doc)
			copies.joindre_photo(self.doc)
		self.f.db.get_value.assert_not_called()

	def test_paire_conserve_etat_de_sa_propre_photo(self):
		for etat in (0, 1):
			with self.subTest(etat=etat):
				fiche = Doc(name="copie", custom_wp_id=45, custom_treated_ai=etat, save=Mock(),
					attached_to_doctype="Item", attached_to_name=self.doc.name, file_url=self.doc.image)
				self.f.get_doc.return_value = fiche
				self.f.db.get_value.side_effect = [fiche.name]  # aucune lecture de la source
				copies.photo_propre(self.doc, "SOURCE")
				self.assertEqual(self.f.db.get_value.call_args.args[1]["attached_to_name"], self.doc.name)
				self.assertEqual(fiche.attached_to_field, "image")
				self.assertIsNone(fiche.custom_wp_id)
				self.assertEqual(fiche.custom_treated_ai, etat)
				fiche.save.assert_called_once()

	def _copier_photo(self, source):
		copies.preparer_copie(self.doc)
		self.f.db.get_value.side_effect = [None, source]
		fiche = Doc(name="nouveau", flags=_dict(), insert=Mock(), save=Mock())
		self.f.get_doc.side_effect = fiche.update
		copies.joindre_photo(self.doc)
		_, filtres, champs = self.f.db.get_value.call_args.args
		self.assertEqual(filtres, dict(attached_to_doctype="Item", attached_to_name="SOURCE",
			file_url=self.original.image, is_folder=0))
		self.assertIn("custom_treated_ai", champs)
		self.assertNotIn("custom_wp_id", champs)
		fiche.insert.assert_called_once()
		self.assertTrue(fiche.flags.copy_from_existing_file)
		self.assertEqual(fiche.attached_to_name, "A/B")
		self.assertEqual(fiche.file_url, self.original.image)
		self.assertIsNone(fiche.custom_wp_id)
		self.assertNotIn("custom_image_avant", fiche)
		self.original.save.assert_not_called()
		return fiche

	def test_photo_en_attente(self):
		fiche = self._copier_photo(dict(custom_treated_ai=0, custom_hors_site=1))
		self.assertEqual(fiche.custom_treated_ai, 0)
		self.assertEqual(fiche.custom_hors_site, 1)

	def test_sans_fiche_source_photo_en_attente(self):
		fiche = self._copier_photo(None)
		self.assertEqual(fiche.custom_treated_ai, 0)

	def _synchroniser_photo(self, fiche):
		# Vraies boucles de traitement et d’envoi, faux File et faux site.
		self.enterContext(patch("frappe.local.flags", _dict(), create=True))
		api = Mock()
		api.get.return_value.json.return_value = {"images": [{"id": 45}, {"id": 46}]}
		self.enterContext(patch.object(sync, "dedupe_item_images"))
		self.enterContext(patch.object(sync, "get_url", return_value="https://exemple.invalid"))
		self.enterContext(patch.object(sync, "suivi"))
		self.enterContext(patch.object(images, "suivi"))
		self.enterContext(patch.object(images, "_has_db_column", return_value=False))
		ia = self.enterContext(patch.object(images, "_get_gemini_client"))
		alt = self.enterContext(patch.object(images, "_generate_wp_alt"))
		wp = self.enterContext(patch.object(sync, "wp_media"))
		wp.upload_media_from_url.return_value = {"id": 90}
		f = self.enterContext(patch.object(sync, "frappe"))
		f.get_doc.return_value = self.doc
		f.get_all.side_effect = [[fiche], ["45"]]
		fichiers = self.enterContext(patch.object(images, "frappe"))
		fichiers.get_doc.side_effect = [self.doc, fiche]
		fichiers.get_all.return_value = [fiche]
		sync._upload_item_images_to_wp_and_attach(api, self.doc, {"id": 123})
		alt.assert_not_called()
		return api, wp, f, ia

	def test_photo_brute_jamais_envoyee_si_retouche_refusee(self):
		fiche = self._copier_photo(dict(file_name="photo.jpg", custom_treated_ai=0))
		fiche.get_content = Mock(return_value=b"brute")
		with patch.object(images, "_gemini_retoucher", return_value=(None, False, "refus")) as retoucher:
			api, wp, f, ia = self._synchroniser_photo(fiche)
		retoucher.assert_called_once_with(ia.return_value, b"brute")
		self.assertEqual(fiche.custom_treated_ai, 0)
		wp.upload_media_from_url.assert_not_called()
		f.db.set_value.assert_not_called()
		api.put.assert_not_called()

	def test_premiere_synchro_media_independant_sans_retouche(self):
		fiche = self._copier_photo(dict(file_name="photo.jpg", content_hash="hash", custom_treated_ai=1))
		self.assertEqual(fiche.content_hash, "hash")
		self.assertEqual(fiche.custom_treated_ai, 1)
		api, wp, f, ia = self._synchroniser_photo(fiche)
		ia.assert_not_called()
		self.assertEqual(fiche.custom_wp_title, "A-B_1")
		wp.upload_media_from_url.assert_called_once()
		wp.delete_media_by_ids.assert_called_once_with([46])
		wp.update_media.assert_called_once_with(90, {"title": "A-B_1", "alt_text": "Article"})
		f.db.set_value.assert_called_once_with("File", "nouveau", "custom_wp_id", 90)
		api.put.assert_called_once_with("products/123", {"images": [{"id": 90, "position": 0}]})


class TestLiens(unittest.TestCase):
	def setUp(self):
		self.f = self.enterContext(patch.object(copies, "frappe"))
		def refuser(message):
			raise ValueError(message)
		self.f.throw.side_effect = refuser
		self.lien = Doc(enabled=1, woocommerce_server="boutique", woocommerce_id=" 0042 ")
		self.doc = article(woocommerce_servers=[self.lien])

	def test_conflit_aussi_en_import(self):
		self.f.flags.in_import = True
		self.f.db.sql_list.return_value = ["COPIE", "AUTRE"]
		with self.assertRaisesRegex(ValueError, "AUTRE"):
			copies.verifier_liens(self.doc)
		requete, params = self.f.db.sql_list.call_args.args
		self.assertIn("i.disabled = 0", requete)
		self.assertIn("l.enabled = 1", requete)
		self.assertIn("l.woocommerce_server = %s", requete)
		self.assertEqual(params, ("boutique", "42"))

	def test_lui_meme_et_autre_serveur(self):
		self.f.db.sql_list.side_effect = [["COPIE"], []]
		copies.verifier_liens(self.doc)
		self.lien.woocommerce_server = "deuxieme"
		copies.verifier_liens(self.doc)
		self.f.throw.assert_not_called()

	def test_paire_historique_inchangee_sans_requete(self):
		ancien = Doc(self.lien, woocommerce_id="42")
		self.doc._avant = article(woocommerce_servers=[ancien])
		self.doc.description = "Autre description"
		self.f.db.sql_list.return_value = [self.doc.name, "AUTRE"]
		copies.verifier_liens(self.doc)
		self.f.db.sql_list.assert_not_called()

	def test_refus_avec_verrou_des_nouveaux_liens_actifs(self):
		self.f.db.sql_list.return_value = ["ORIGINAL"]
		for cas, avant in (
			("ajout", article(woocommerce_servers=[])),
			("ID remis", article(woocommerce_servers=[Doc(self.lien, woocommerce_id=None)])),
			("ID changé", article(woocommerce_servers=[Doc(self.lien, woocommerce_id="43")])),
			("serveur changé", article(woocommerce_servers=[Doc(self.lien, woocommerce_server="autre")])),
			("lien réactivé", article(woocommerce_servers=[Doc(self.lien, enabled=0)])),
			("article réactivé", article(woocommerce_servers=[self.lien], disabled=1)),
		):
			with self.subTest(cas=cas):
				self.doc._avant = avant
				self.f.db.sql_list.reset_mock()
				with self.assertRaisesRegex(ValueError, "ORIGINAL"):
					copies.verifier_liens(self.doc)
				self.f.db.sql_list.assert_called_once()
				requete, params = self.f.db.sql_list.call_args.args
				self.assertIn("FOR UPDATE", requete)
				self.assertEqual(params, ("boutique", "42"))

	def test_paire_historique_ne_masque_pas_un_autre_conflit(self):
		self.doc._avant = article(woocommerce_servers=[self.lien])
		self.doc.woocommerce_servers.append(Doc(self.lien, woocommerce_server="deuxieme"))
		self.f.db.sql_list.return_value = ["AUTRE"]
		with self.assertRaisesRegex(ValueError, "AUTRE"):
			copies.verifier_liens(self.doc)
		self.f.db.sql_list.assert_called_once()
		self.assertEqual(self.f.db.sql_list.call_args.args[1], ("deuxieme", "42"))

	def test_desactive_lien_inactif_et_id_vide(self):
		self.doc.disabled = 1
		copies.verifier_liens(self.doc)
		self.doc.disabled = 0
		self.lien.enabled = "0"
		copies.verifier_liens(self.doc)
		self.lien.enabled = 1
		for valeur in ("", "  ", None):
			self.lien.woocommerce_id = valeur
			copies.verifier_liens(self.doc)
		self.f.db.sql_list.assert_not_called()
