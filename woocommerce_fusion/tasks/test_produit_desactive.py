"""Article désactivé → produit du site en brouillon (13/12/2026). Tests sans site : frappe est simulé.

Lancer : cd apps/woocommerce_fusion && ../../env/bin/python -m unittest woocommerce_fusion.tasks.test_produit_desactive -v
"""

import unittest
from unittest.mock import MagicMock, patch

from frappe import _dict

from woocommerce_fusion.tasks import produit_desactive as PD

MODULE = "woocommerce_fusion.tasks.produit_desactive"


def _reponse(code, corps=None):
	r = MagicMock()
	r.status_code = code
	r.json.return_value = corps or {}
	r.text = str(corps or "")
	return r


def _article(disabled=1, coche=1, variant_of=None, liens=None):
	return _dict(
		name="ART",
		disabled=disabled,
		custom_sync_avec_woocommerce=coche,
		variant_of=variant_of,
		woocommerce_servers=liens
		if liens is not None
		else [_dict(woocommerce_id="6985", enabled=1, woocommerce_server="site")],
	)


class TestStatutVise(unittest.TestCase):
	def test_desactive_publie_passe_en_brouillon(self):
		self.assertEqual(PD.statut_vise("product", True, True, "publish"), "draft")
		self.assertEqual(PD.statut_vise("product", True, False, "publish"), "draft")
		self.assertEqual(PD.statut_vise("variation", True, True, "publish"), "private")

	def test_desactive_deja_cache_ou_pose_a_la_main_rien(self):
		for actuel in ("draft", "pending", "private", ""):
			self.assertIsNone(PD.statut_vise("product", True, True, actuel))
		self.assertIsNone(PD.statut_vise("variation", True, True, "private"))

	def test_reactive_et_coche_republie(self):
		self.assertEqual(PD.statut_vise("product", False, True, "draft"), "publish")
		self.assertEqual(PD.statut_vise("variation", False, True, "private"), "publish")

	def test_reactive_sans_case_site_ou_autre_statut_rien(self):
		self.assertIsNone(PD.statut_vise("product", False, False, "draft"))
		self.assertIsNone(PD.statut_vise("product", False, True, "publish"))
		self.assertIsNone(PD.statut_vise("product", False, True, "pending"))
		self.assertIsNone(PD.statut_vise("product", False, True, "private"))


class _Doc(_dict):
	def get_doc_before_save(self):
		return self._avant


def _doc(avant_disabled, disabled, liens=None):
	d = _Doc(_article(disabled=disabled, liens=liens))
	d._avant = None if avant_disabled is None else _dict(disabled=avant_disabled)
	return d


class TestHook(unittest.TestCase):
	def setUp(self):
		p = patch(f"{MODULE}.frappe")
		self.frappe = p.start()
		self.addCleanup(p.stop)
		self.frappe.flags = _dict()

	def test_bascule_enfile_apres_commit(self):
		PD.suivre_desactivation(_doc(0, 1))
		self.frappe.enqueue.assert_called_once_with(
			f"{MODULE}.aligner_statut_produit", enqueue_after_commit=True, item_code="ART"
		)

	def test_reactivation_enfile_aussi(self):
		PD.suivre_desactivation(_doc(1, 0))
		self.frappe.enqueue.assert_called_once()

	def test_sans_bascule_ni_creation_rien(self):
		PD.suivre_desactivation(_doc(1, 1))
		PD.suivre_desactivation(_doc(0, 0))
		PD.suivre_desactivation(_doc(None, 1))
		self.frappe.enqueue.assert_not_called()

	def test_sans_produit_sur_le_site_rien(self):
		PD.suivre_desactivation(_doc(0, 1, liens=[]))
		PD.suivre_desactivation(_doc(0, 1, liens=[_dict(woocommerce_id="", enabled=1)]))
		PD.suivre_desactivation(_doc(0, 1, liens=[_dict(woocommerce_id="12", enabled=0)]))
		self.frappe.enqueue.assert_not_called()

	def test_migration_import_ou_test_rien(self):
		for drapeau in ("in_test", "in_migrate", "in_install", "in_import"):
			self.frappe.flags = _dict({drapeau: True})
			PD.suivre_desactivation(_doc(0, 1))
		self.frappe.enqueue.assert_not_called()

	def test_redis_absent_ne_bloque_pas_l_enregistrement(self):
		self.frappe.enqueue.side_effect = ConnectionError("redis")
		PD.suivre_desactivation(_doc(0, 1))  # ne lève pas
		self.frappe.log_error.assert_called_once()


class TestAligner(unittest.TestCase):
	def setUp(self):
		p = patch(f"{MODULE}.frappe")
		self.frappe = p.start()
		self.addCleanup(p.stop)
		self.frappe.get_cached_doc.return_value = _dict(
			enable_sync=1, woocommerce_server_url="https://x", api_consumer_key="k", api_consumer_secret="s"
		)
		pa = patch(f"{MODULE}.APIWithRequestLogging")
		self.api = pa.start().return_value
		self.addCleanup(pa.stop)
		self.api.put.return_value = _reponse(200)

	def test_produit_publie_d_un_article_desactive_passe_en_brouillon(self):
		self.frappe.get_doc.return_value = _article(disabled=1)
		self.api.get.return_value = _reponse(200, {"status": "publish"})
		fait = PD.aligner_statut_produit("ART")
		self.api.get.assert_called_once_with("products/6985")
		self.api.put.assert_called_once_with("products/6985", {"status": "draft"})
		self.assertEqual(fait, [{"item_code": "ART", "endpoint": "products/6985", "avant": "publish", "apres": "draft"}])

	def test_variante_desactivee_variation_privee(self):
		self.frappe.get_doc.return_value = _article(disabled=1, variant_of="MODELE")
		self.frappe.db.get_value.return_value = "7000"
		self.api.get.return_value = _reponse(200, {"status": "publish"})
		PD.aligner_statut_produit("ART")
		self.api.put.assert_called_once_with("products/7000/variations/6985", {"status": "private"})

	def test_variante_sans_produit_parent_rien(self):
		self.frappe.get_doc.return_value = _article(disabled=1, variant_of="MODELE")
		self.frappe.db.get_value.return_value = None
		self.assertEqual(PD.aligner_statut_produit("ART"), [])
		self.api.get.assert_not_called()

	def test_deja_en_brouillon_aucune_ecriture(self):
		self.frappe.get_doc.return_value = _article(disabled=1)
		self.api.get.return_value = _reponse(200, {"status": "draft"})
		self.assertEqual(PD.aligner_statut_produit("ART"), [])
		self.api.put.assert_not_called()

	def test_reactive_coche_republie(self):
		self.frappe.get_doc.return_value = _article(disabled=0, coche=1)
		self.api.get.return_value = _reponse(200, {"status": "draft"})
		PD.aligner_statut_produit("ART")
		self.api.put.assert_called_once_with("products/6985", {"status": "publish"})

	def test_reactive_decoche_reste_en_brouillon(self):
		self.frappe.get_doc.return_value = _article(disabled=0, coche=0)
		self.api.get.return_value = _reponse(200, {"status": "draft"})
		PD.aligner_statut_produit("ART")
		self.api.put.assert_not_called()

	def test_produit_supprime_sur_le_site_rien(self):
		self.frappe.get_doc.return_value = _article(disabled=1)
		self.api.get.return_value = _reponse(404)
		self.assertEqual(PD.aligner_statut_produit("ART"), [])
		self.api.put.assert_not_called()
		self.frappe.log_error.assert_not_called()

	def test_site_illisible_journalise_sans_ecrire(self):
		self.frappe.get_doc.return_value = _article(disabled=1)
		self.api.get.return_value = _reponse(500, {"x": 1})
		self.assertEqual(PD.aligner_statut_produit("ART"), [])
		self.api.put.assert_not_called()
		self.frappe.log_error.assert_called_once()

	def test_envoi_refuse_journalise(self):
		self.frappe.get_doc.return_value = _article(disabled=1)
		self.api.get.return_value = _reponse(200, {"status": "publish"})
		self.api.put.return_value = _reponse(401, {"code": "woocommerce_rest_cannot_edit"})
		self.assertEqual(PD.aligner_statut_produit("ART"), [])
		self.frappe.log_error.assert_called_once()

	def test_synchro_eteinte_ou_lien_inactif_aucun_appel(self):
		self.frappe.get_cached_doc.return_value = _dict(enable_sync=0)
		self.frappe.get_doc.return_value = _article(disabled=1)
		self.assertEqual(PD.aligner_statut_produit("ART"), [])
		self.frappe.get_cached_doc.return_value = _dict(enable_sync=1)
		self.frappe.get_doc.return_value = _article(
			disabled=1, liens=[_dict(woocommerce_id="6985", enabled=0, woocommerce_server="site")]
		)
		self.assertEqual(PD.aligner_statut_produit("ART"), [])
		self.api.get.assert_not_called()


class TestFiletDeNuit(unittest.TestCase):
	def setUp(self):
		p = patch(f"{MODULE}.frappe")
		self.frappe = p.start()
		self.addCleanup(p.stop)

	def test_synchro_eteinte_rien(self):
		self.frappe.db.count.return_value = 0
		with patch(f"{MODULE}.aligner_statut_produit") as aligner:
			self.assertEqual(PD.reconcilier_articles_desactives(), [])
		aligner.assert_not_called()

	def test_chaque_article_traite_une_erreur_n_arrete_pas_les_autres(self):
		self.frappe.db.count.return_value = 1
		self.frappe.db.sql_list.return_value = ["A", "B", "C"]
		retours = {"A": [{"item_code": "A"}], "B": RuntimeError("site"), "C": [{"item_code": "C"}]}

		def aligner(code):
			r = retours[code]
			if isinstance(r, Exception):
				raise r
			return r

		with patch(f"{MODULE}.aligner_statut_produit", side_effect=aligner):
			fait = PD.reconcilier_articles_desactives()
		self.assertEqual([f["item_code"] for f in fait], ["A", "C"])
		self.frappe.log_error.assert_called_once()


if __name__ == "__main__":
	unittest.main()
