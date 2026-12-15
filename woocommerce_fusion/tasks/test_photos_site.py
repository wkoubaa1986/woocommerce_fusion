"""Photos WooCommerce. Frappe simulé, sélection sur tables en mémoire, aucun accès au site."""

import sqlite3
import unittest
from unittest.mock import Mock, call, patch

import frappe
import requests

from woocommerce_fusion.integrations import wp_media
from woocommerce_fusion.tasks import photos_site, sync_items


def reponse(statut, **contenu):
	rep = Mock(status_code=statut)
	rep.json.return_value = contenu
	return rep


class HorsSite(unittest.TestCase):
	def setUp(self):
		self.enterContext(patch("frappe.local.flags", frappe._dict(), create=True))
		self.f = Mock()
		for module in (wp_media, photos_site, sync_items):
			self.enterContext(patch.object(module, "frappe", self.f))
		self.f.throw.side_effect = ValueError
		self.f.get_doc.return_value = frappe._dict(
			wordpress_url="https://photos.invalid/", wordpress_user="test",
			wordpress_application_password="fictif", verify_ssl_certificates=1,
			woocommerce_server_url="https://boutique.invalid", api_consumer_key="test",
			api_consumer_secret="fictif", save=Mock(),
		)
		self.enterContext(patch("requests.sessions.Session.send", side_effect=AssertionError("HTTP interdit")))
		self.wp = self.enterContext(patch("requests.Session")).return_value
		self.wp.get.return_value = reponse(200)
		self.wc = self.enterContext(patch("woocommerce.api.request"))
		self.wc.return_value = reponse(200, id=85, images=[])
		self.envoi = self.enterContext(patch.object(wp_media, "upload_media_from_url", return_value={"id": 91}))
		self.suppression = self.enterContext(patch.object(wp_media, "delete_media_by_ids"))

	def tearDown(self):
		self.suppression.assert_not_called()
		self.f.log_error.assert_not_called()
		self.f.enqueue.assert_not_called()
		self.f.db.commit.assert_not_called()


class TestSynchronisation(HorsSite):
	def setUp(self):
		super().setUp()
		self.enterContext(patch.object(sync_items, "dedupe_item_images"))
		self.enterContext(patch.object(sync_items, "treat_left_item_images", return_value={}))
		self.enterContext(patch.object(sync_items, "suivi"))
		self.enterContext(patch.object(sync_items, "champs_de_rangement", return_value=["custom_hors_site"]))
		self.article = frappe._dict(name="A", item_code="A", reload=Mock())
		self.fichier = dict(
			name="photo", file_url="https://erp.invalid/photo.jpg", custom_wp_id="45", custom_treated_ai=1,
		)
		self.f.get_all.return_value = [self.fichier]
		self.api = Mock()
		self.api.get.return_value = reponse(200, images=[])

	def synchroniser(self, attendu):
		sync_items._upload_item_images_to_wp_and_attach(self.api, self.article, {"id": 85})
		self.api.put.assert_called_once_with("products/85", {"images": [{"id": attendu, "position": 0}]})
		self.wp.get.assert_called_once_with(
			"https://photos.invalid/wp-json/wp/v2/media/45", params={"_fields": "id"},
			timeout=wp_media.READ_TIMEOUT, allow_redirects=False,
		)
		self.wp.close.assert_called_once()

	def test_200_reutilise_le_media_avec_la_session_configuree(self):
		self.synchroniser(45)
		self.assertEqual(self.wp.auth, ("test", "fictif"))
		self.assertTrue(self.wp.verify)
		self.envoi.assert_not_called()
		self.f.db.set_value.assert_not_called()
		self.f.logger().warning.assert_not_called()

	def _remplacer(self, statut):
		self.wp.get.return_value = reponse(statut)
		historique = Mock()
		historique.attach_mock(self.f.db.set_value, "ecrire")
		historique.attach_mock(self.envoi, "envoyer")
		self.synchroniser(91)
		self.assertEqual(historique.mock_calls, [
			call.ecrire("File", "photo", "custom_wp_id", None),
			call.envoyer(self.fichier["file_url"], filename="photo.jpg", alt_text="A"),
			call.ecrire("File", "photo", "custom_wp_id", 91),
		])

	def test_404_renvoie_et_rattache_la_photo(self):
		self._remplacer(404)

	def test_410_renvoie_et_rattache_la_photo(self):
		self._remplacer(410)

	def _conserver(self):
		self.synchroniser(45)
		self.f.db.set_value.assert_not_called()
		self.envoi.assert_not_called()
		self.f.logger().warning.assert_called_once()
		self.assertNotIn("confidentiel", str(self.f.logger().warning.call_args))

	def test_timeout_mentionnant_404_ne_prouve_pas_la_disparition(self):
		self.wp.get.side_effect = requests.Timeout("confidentiel 404 not found")
		self._conserver()

	def test_401_conserve_le_media(self):
		self.wp.get.return_value = reponse(401)
		self._conserver()

	def test_503_conserve_le_media(self):
		self.wp.get.return_value = reponse(503)
		self._conserver()

	def test_hors_site_ou_en_attente_aucune_verification(self):
		self.f.get_all.return_value = [
			dict(self.fichier, custom_hors_site=1), dict(self.fichier, custom_treated_ai=0),
		]
		sync_items._upload_item_images_to_wp_and_attach(self.api, self.article, {"id": 85})
		self.wp.get.assert_not_called()
		self.api.put.assert_not_called()
		self.envoi.assert_not_called()
		self.f.db.set_value.assert_not_called()


class TestAudit(HorsSite):
	def setUp(self):
		super().setUp()
		self.pause = self.enterContext(patch.object(photos_site, "sleep"))
		self.parent = self.enterContext(patch.object(photos_site, "_id_produit_parent", return_value="10"))
		self.base = sqlite3.connect(":memory:")
		self.addCleanup(self.base.close)
		self.base.row_factory = sqlite3.Row
		self.base.executescript("""
			CREATE TABLE tabItem (name, item_code, variant_of, item_group, disabled, custom_sync_avec_woocommerce);
			CREATE TABLE `tabItem Group` (name, custom_enable_sync);
			CREATE TABLE `tabItem WooCommerce Server`
				(name, parent, parenttype, parentfield, enabled, woocommerce_server, woocommerce_id);
			CREATE TABLE `tabWooCommerce Server` (name, enable_sync);
			CREATE TABLE tabFile (name, attached_to_name, attached_to_doctype, is_folder,
				file_url, file_name, custom_treated_ai, custom_hors_site, custom_wp_id);
			INSERT INTO `tabItem Group` VALUES ('G', 1);
			INSERT INTO `tabWooCommerce Server` VALUES ('S', 1);
			INSERT INTO tabItem VALUES ('A', 'A', NULL, 'G', 0, 1);
			INSERT INTO `tabItem WooCommerce Server` VALUES ('L', 'A', 'Item', 'woocommerce_servers', 1, 'S', '85');
			INSERT INTO tabFile VALUES ('photo', 'A', 'Item', 0, '/files/a.jpg', 'a.jpg', 1, 0, '45');
		""")
		self.f.db.sql.side_effect = self.selection
		self.f.db.get_single_value.return_value = 1

	def selection(self, sql, params, as_dict):
		self.assertTrue(as_dict)
		self.assertTrue(sql.strip().startswith("SELECT"))
		return [frappe._dict(r) for r in self.base.execute(sql.replace("%s", "?"), params)]

	def tearDown(self):
		super().tearDown()
		self.f.db.set_value.assert_not_called()
		self.f.get_doc.return_value.save.assert_not_called()
		for appel in self.f.db.method_calls:
			self.assertIn(appel[0], ("sql", "get_single_value", "exists", "has_column"))
		self.envoi.assert_not_called()
		self.assertTrue(all(c[0] in ("get", "close") for c in self.wp.method_calls))
		for requete in self.wc.call_args_list:
			self.assertEqual(requete.kwargs["method"], "GET")
			self.assertFalse(requete.kwargs["allow_redirects"])

	def test_reserve_au_responsable_avant_toute_lecture(self):
		self.assertEqual(frappe.allowed_http_methods_for_whitelisted_func[sync_items.audit_photos_site], ["GET"])
		self.f.only_for.side_effect = PermissionError
		with self.assertRaises(PermissionError):
			sync_items.audit_photos_site()
		self.f.only_for.assert_called_once_with("System Manager")
		self.f.db.sql.assert_not_called()
		self.wp.get.assert_not_called()
		self.wc.assert_not_called()

	def test_deux_constats_independants_sans_ecriture(self):
		self.wp.get.return_value = reponse(404)
		bilan = sync_items.audit_photos_site()
		self.assertEqual(bilan, dict(
			medias_absents=[dict(article="A", fichier="photo", media=45, statut=404)],
			produits_sans_image=[dict(article="A", serveur="S", produit=85)],
			inverifiables=[], requetes=2, suite=None,
		))
		self.assertEqual(self.wc.call_args.kwargs["url"], "https://boutique.invalid/wp-json/wc/v3/products/85")
		self.pause.assert_called_once_with(photos_site.PAUSE)

	def test_photo_prete_sans_identifiant_verifie_le_produit(self):
		self.base.execute("UPDATE tabFile SET custom_wp_id = NULL")
		bilan = sync_items.audit_photos_site()
		self.assertEqual(len(bilan["produits_sans_image"]), 1)
		self.assertEqual(bilan["requetes"], 1)
		self.wp.get.assert_not_called()
		self.pause.assert_not_called()

	def test_repli_sur_le_code_uniquement_si_aucun_fichier_au_nom_de_l_article(self):
		self.base.execute("UPDATE tabItem SET item_code='autre'")
		self.base.execute("UPDATE tabFile SET attached_to_name='autre'")
		self.assertEqual(sync_items.audit_photos_site()["requetes"], 2)
		self.base.execute("INSERT INTO tabFile VALUES ('bis', 'A', 'Item', 0, 'b.jpg', 'b.jpg', 0, 0, NULL)")
		self.assertEqual(sync_items.audit_photos_site()["requetes"], 0)

	def test_produit_illustre_media_disparu_et_media_partage_lu_une_fois(self):
		self.base.execute("INSERT INTO tabFile VALUES ('bis', 'A', 'Item', 0, '/b.jfif', 'b.jfif', 1, NULL, 45)")
		self.wp.get.return_value = reponse(410)
		self.wc.return_value = reponse(200, id=85, images=[{"id": 32}])
		bilan = sync_items.audit_photos_site()
		self.assertEqual([m["fichier"] for m in bilan["medias_absents"]], ["bis", "photo"])
		self.assertEqual(bilan["produits_sans_image"], [])
		self.assertEqual(bilan["requetes"], 2)
		self.wp.get.assert_called_once()
		self.wc.assert_called_once()

	def test_produit_sans_image_une_seule_fois_pour_plusieurs_photos(self):
		self.base.execute("INSERT INTO tabFile VALUES ('bis', 'A', 'Item', 0, '/b.jpg', 'b.jpg', 1, 0, 46)")
		bilan = sync_items.audit_photos_site()
		self.assertEqual(len(bilan["produits_sans_image"]), 1)
		self.assertEqual(bilan["requetes"], 3)
		self.assertEqual(self.pause.call_args_list, [call(photos_site.PAUSE)] * 2)

	def test_seulement_les_articles_synchronises_et_les_photos_pretes(self):
		for champ in (
			"tabItem SET disabled=1", "tabItem SET custom_sync_avec_woocommerce=0",
			"`tabItem Group` SET custom_enable_sync=0", "`tabWooCommerce Server` SET enable_sync=0",
			"`tabItem WooCommerce Server` SET enabled=0", "`tabItem WooCommerce Server` SET woocommerce_id=' '",
			"tabFile SET is_folder=1", "tabFile SET custom_treated_ai=0", "tabFile SET custom_hors_site=1",
			"tabFile SET file_url=' '", "tabFile SET file_name='manuel.pdf'", "tabFile SET attached_to_doctype='Lead'",
		):
			with self.subTest(champ=champ):
				self.base.execute(f"UPDATE {champ}")
				self.assertEqual(sync_items.audit_photos_site()["requetes"], 0)
				self.base.rollback()
		self.wp.get.assert_not_called()
		self.wc.assert_not_called()

	def test_variante_image_principale_et_galerie_complementaire(self):
		self.base.execute("UPDATE tabItem SET variant_of='Modele'")
		for image, galerie, attendu in ((None, "", 1), ({"id": 1}, "", 0), (None, "2,3", 0)):
			with self.subTest(image=image, galerie=galerie):
				self.wc.return_value = reponse(200, id=85, image=image, meta_data=[dict(key="wpcvi_images", value=galerie)])
				bilan = sync_items.audit_photos_site()
				self.parent.assert_called_with("Modele", "S")
				self.assertTrue(self.wc.call_args.kwargs["url"].endswith("/products/10/variations/85"))
				self.assertEqual(len(bilan["produits_sans_image"]), attendu)
				self.assertEqual(bilan["inverifiables"], [])

	def test_pas_de_faux_positif_sur_erreurs_ou_reponse_incomplete(self):
		for wp, wc in (
			(requests.Timeout("confidentiel"), reponse(404)),
			(reponse(401), requests.Timeout("confidentiel")),
			(reponse(503), reponse(200, id=85)),
			(reponse(302), reponse(200, id=9, images=[])),
		):
			with self.subTest(wp=wp, wc=wc):
				self.wp.get.side_effect = [wp]
				self.wc.side_effect = [wc]
				bilan = sync_items.audit_photos_site()
				self.assertEqual(len(bilan["inverifiables"]), 2)
				self.assertNotIn("confidentiel", str(bilan))
				self.assertEqual(bilan["medias_absents"], [])
				self.assertEqual(bilan["produits_sans_image"], [])

	def test_echec_configuration_wordpress_ne_cree_pas_de_journal_en_base(self):
		self.f.db.exists.side_effect = RuntimeError("confidentiel")
		bilan = sync_items.audit_photos_site()
		self.assertEqual(len(bilan["inverifiables"]), 1)
		self.assertNotIn("confidentiel", str(bilan))
		self.wp.get.assert_not_called()

	def test_limites_controlees_avant_lecture(self):
		for debut, limite in ((-1, 1), (0, 0), (0, 21)):
			with self.assertRaises(ValueError):
				sync_items.audit_photos_site(debut=debut, limite=limite)
		self.f.db.sql.assert_not_called()

	def test_lot_complet_quarante_requetes_au_plus_et_reprise(self):
		for i in range(1, 21):
			nom = f"B{i:02}"
			self.base.execute("INSERT INTO tabItem VALUES (?, ?, NULL, 'G', 0, 1)", (nom, nom))
			self.base.execute(
				"INSERT INTO `tabItem WooCommerce Server` VALUES (?, ?, 'Item', 'woocommerce_servers', 1, 'S', ?)",
				(nom, nom, str(85 + i)),
			)
			self.base.execute("INSERT INTO tabFile VALUES (?, ?, 'Item', 0, 'p.jpg', 'p.jpg', 1, 0, ?)", (nom, nom, 45 + i))
		self.wc.side_effect = [reponse(200, id=85 + i, images=[]) for i in range(21)]
		bilan = sync_items.audit_photos_site()
		self.assertEqual((bilan["requetes"], bilan["suite"]), (40, 20))
		self.assertEqual((self.wp.get.call_count, self.wc.call_count, self.pause.call_count), (20, 20, 39))
		self.assertEqual(len(bilan["produits_sans_image"]), 20)
		suite = sync_items.audit_photos_site(debut=bilan["suite"])
		self.assertEqual(suite["produits_sans_image"], [dict(article="B20", serveur="S", produit=105)])
		self.assertIsNone(suite["suite"])

	def test_pagination_meme_en_cours_de_galerie(self):
		self.base.execute("INSERT INTO tabFile VALUES ('bis', 'A', 'Item', 0, 'b.jpg', 'b.jpg', 1, 0, 46)")
		self.wp.get.return_value = reponse(404)
		lot = sync_items.audit_photos_site(limite="1")
		self.assertEqual(lot["suite"], 1)
		self.assertEqual(lot["requetes"], 2)
		suite = sync_items.audit_photos_site(debut=lot["suite"], limite=1)
		self.assertIsNone(suite["suite"])
		self.assertEqual([m["media"] for m in lot["medias_absents"] + suite["medias_absents"]], [46, 45])

	def test_arret_apres_un_lot_lent(self):
		self.base.execute("INSERT INTO tabFile VALUES ('bis', 'A', 'Item', 0, 'b.jpg', 'b.jpg', 1, 0, 46)")
		with patch.object(photos_site, "monotonic", side_effect=[0, photos_site.DUREE_LOT]):
			bilan = sync_items.audit_photos_site()
		self.assertEqual(bilan["suite"], 1)
		self.assertEqual(bilan["requetes"], 2)
