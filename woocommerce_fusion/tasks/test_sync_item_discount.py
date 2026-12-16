"""Synchronisation des promotions sur doublures exclusivement, sans base ni requête réseau."""

import unittest
from unittest.mock import Mock, patch

import frappe

from customization_app import marge_minimale as M
from woocommerce_fusion import hooks
from woocommerce_fusion.tasks import sync_item_discount as D
from woocommerce_fusion.tasks import sync_item_prices as P

REGLES = [dict(min_qty=q, pct=p, regle=str(q)) for q, p in ((10, 5), (30, 10), (70, 15))]
PROMO = dict(min_qty=1, montant=1, valid_from="2026-12-01", valid_upto="2026-12-31")


class TestRemises(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("frappe.local.flags", frappe._dict(), create=True))
        self.enterContext(patch("requests.sessions.Session.send", side_effect=AssertionError("HTTP interdit")))
        self.serveur = frappe._dict(name="site", price_list="Pro", enable_sync=1, discount_sync_delay=0)
        self.article = frappe._dict(item_code="A", lien="l1", woocommerce_id="20", variant_of="Modele", id_modele=10)
        self.articles = [self.article]
        self.f = self.enterContext(patch.object(D, "frappe"))
        self.enterContext(patch.object(P, "frappe", self.f))
        self.f.flags = frappe._dict()
        self.f.get_doc.return_value = self.serveur
        self.f.db.sql.return_value = self.articles
        self.api = Mock()
        self.api.put.return_value = Mock(status_code=200)
        self.api.put.return_value.json.return_value = {"id": 20}
        self.client = self.enterContext(patch.object(D.SynchroniseItemDiscount, "get_wc_api", return_value=self.api))
        self.regles = {"A": REGLES + [PROMO]}
        self.prix = {"A": 33}
        self.enterContext(patch.object(D.tarifs, "paliers", return_value=self.regles))
        self.enterContext(patch.object(D.tarifs, "prix", return_value=self.prix))
        self.enterContext(patch.object(D.tarifs, "taux_tva", return_value={"A": 19}))
        self.calcul = M.Affichage([], dict(actif=1, taux=15, base=M.BASE_PRIX, arrondi=0.5))
        self.calcul.couts = {"A": 22.376}
        self.enterContext(patch.object(D.marge, "Affichage", return_value=self.calcul))
        self.sync = D.SynchroniseItemDiscount([self.serveur])

    def tearDown(self):
        self.api.get.assert_not_called()

    def test_apercu_sans_ecriture_ni_initialisation_http(self):
        self.f.db.has_column.return_value = False
        p, = D.preparer_remises(self.serveur)
        self.assertIn("NULL AS empreinte", self.f.db.sql.call_args.args[0])
        self.assertEqual(p["endpoint"], "products/10/variations/20")
        d = p["payload"]
        self.assertNotIn("regular_price", d)
        self.assertEqual(d["tiered_pricing_fixed_rules"], {"10": 31.35})
        self.assertEqual(d["meta_data"][0]["value"], {"10": "31.35"})
        self.assertEqual(d["sale_price"], "32.00")
        self.assertEqual(d["date_on_sale_from_gmt"], "2026-12-01T00:00:00")
        self.assertEqual(d["date_on_sale_to_gmt"], "2026-12-31T23:59:59")
        self.client.assert_not_called()
        self.f.db.set_value.assert_not_called()
        self.f.db.commit.assert_not_called()

    def test_synchronisation_avant_migration_sans_empreinte(self):
        self.f.db.has_column.return_value = False
        self.assertEqual(self.sync.run()[0]["statut"], "envoye")
        self.assertIn("NULL AS empreinte", self.f.db.sql.call_args.args[0])
        self.api.put.assert_called_once()
        self.f.db.set_value.assert_not_called()
        self.f.db.commit.assert_not_called()

    def test_chaque_empreinte_est_validee_avant_le_put_suivant(self):
        self.articles.append(frappe._dict(self.article, item_code="B", lien="l2", woocommerce_id="21"))
        self.regles["B"] = REGLES
        self.prix["B"] = 33
        journal = []

        def envoyer(endpoint, payload):
            journal.append(endpoint)
            rep = Mock(status_code=200)
            rep.json.return_value = {"id": int(endpoint.split("/")[-1])}
            return rep

        self.api.put.side_effect = envoyer
        self.f.db.set_value.side_effect = lambda dt, lien, *a, **kw: journal.append(lien)
        self.f.db.commit.side_effect = lambda: journal.append("commit")
        self.sync.run()
        self.assertEqual(journal, ["products/10/variations/20", "l1", "commit",
                                   "products/10/variations/21", "l2", "commit"])

    def test_cout_seul_change_une_seule_ecriture_puis_silence(self):
        a, = self.sync.run()
        self.article.empreinte = a["empreinte"]
        self.f.db.set_value.assert_called_once_with(D.LIEN, "l1", D.EMPREINTE, a["empreinte"], update_modified=False)
        self.calcul.couts["A"] = 22.381
        self.assertEqual(self.sync.run()[0]["statut"], "identique")
        self.f.db.commit.assert_called_once()
        self.api.put.assert_called_once()
        self.client.assert_called_once()
        self.calcul.couts["A"] = 24
        b, = self.sync.run()
        self.assertNotEqual(b["empreinte"], a["empreinte"])
        self.assertEqual(self.api.put.call_count, 2)
        d = self.api.put.call_args.args[1]
        self.assertEqual(d["sale_price"], "")
        self.assertIsNone(d["date_on_sale_to_gmt"])
        self.assertIsNone(d["date_on_sale_from_gmt"])
        self.assertEqual(d["tiered_pricing_fixed_rules"], {})
        self.assertEqual(d["meta_data"][0]["value"], {})
        self.assertNotIn("regular_price", d)
        self.article.empreinte = b["empreinte"]
        self.assertEqual(self.sync.run()[0]["statut"], "identique")
        self.calcul.couts["A"] = 20
        self.assertEqual(self.sync.run()[0]["payload"]["tiered_pricing_fixed_rules"], {"10": 31.35, "30": 29.7, "70": 28.05})

    def test_echec_http_et_faux_succes_ne_valident_pas_empreinte(self):
        self.api.put.return_value.status_code = 403
        self.assertEqual(self.sync.run()[0]["statut"], "erreur")
        self.api.put.return_value.status_code = 200
        self.api.put.return_value.json.return_value = {"id": 21}
        self.assertEqual(self.sync.run()[0]["statut"], "erreur")
        self.api.put.side_effect = TimeoutError
        self.assertEqual(self.sync.run()[0]["statut"], "erreur")
        self.f.db.set_value.assert_not_called()
        self.f.db.commit.assert_not_called()
        self.assertEqual(self.f.log_error.call_count, 3)

    def test_seuil_commun_repli_sur_remise_montrable_et_arrondi_du_site(self):
        self.regles["A"] = [dict(min_qty=10, pct=10), dict(min_qty=10, pct=5), dict(min_qty=1, pct=10)]
        d = self.sync.run()[0]["payload"]
        self.assertEqual(d["tiered_pricing_fixed_rules"], {"10": 31.35})
        self.assertEqual(d["sale_price"], "")
        # 31,324 est suffisant pour 22,373 HT (seuil 31,3222), mais 31,32 envoyé ne l'est pas.
        self.calcul.couts["A"] = 22.373
        self.regles["A"] = [dict(min_qty=1, montant=1.676)]
        self.assertEqual(self.sync.run()[0]["payload"]["sale_price"], "")

    def test_marge_inactive_ou_cout_inconnu(self):
        for actif, cout in [(0, 40), (1, 0)]:
            self.calcul.r["actif"] = actif
            self.calcul.couts["A"] = cout
            self.assertEqual(len(self.sync.run()[0]["payload"]["tiered_pricing_fixed_rules"]), 3)

    def test_base_relevee_efface_toute_offre_meme_sans_historique_ou_si_bloquee(self):
        self.serveur.price_list = "Vente standard"
        self.regles.clear()
        for cout in (24, 50):
            self.calcul.couts["A"] = cout
            p, = D.preparer_remises(self.serveur)
            self.assertEqual(p["payload"]["sale_price"], "")
            self.assertEqual(p["payload"]["tiered_pricing_fixed_rules"], {})
            self.assertNotIn("regular_price", p["payload"])
        # Même un prix fixe situé entre le seuil et le plancher arrondi ne doit pas revenir.
        self.calcul.couts["A"] = 24
        self.regles["A"] = [dict(min_qty=1, fixe=33.7), dict(min_qty=10, pct=1)]
        p, = D.preparer_remises(self.serveur)
        self.assertEqual(p["payload"]["sale_price"], "")
        self.assertEqual(p["payload"]["tiered_pricing_fixed_rules"], {})
        self.client.assert_not_called()

    def test_cartouches_variantes_liste_du_modele_et_retour_apres_baisse_du_cout(self):
        self.serveur.price_list = "Vente standard"
        self.prix.clear()
        self.prix["Modele"] = 10
        self.regles["A"] = [dict(min_qty=q, pct=p) for q, p in ((10, 10), (30, 15), (70, 20))]
        self.calcul.couts["A"] = 8
        p, = self.sync.run()
        self.assertFalse(p["payload"]["tiered_pricing_fixed_rules"])
        self.article.empreinte = p["empreinte"]
        self.calcul.couts["A"] = 4
        p, = self.sync.run()
        self.assertEqual(p["statut"], "envoye")
        self.assertEqual(p["payload"]["tiered_pricing_fixed_rules"], {"10": 9, "30": 8.5, "70": 8})

    def test_suppression_derniere_regle_et_article_jamais_gere(self):
        self.regles.clear()
        self.assertEqual(self.sync.run(), [])
        self.client.assert_not_called()
        self.article.empreinte = "avant"
        self.article.variant_of = None
        plan, = self.sync.run()
        self.assertEqual(plan["payload"]["sale_price"], "")
        self.api.put.assert_called_once_with("products/20", plan["payload"])

    def test_promotion_visible_sur_fiche_et_pas_de_tag_si_tout_est_masque(self):
        def promotion():
            return D.sync_single_item_discount(woocommerce_server="site", item_code="A")["promotion"]
        self.assertTrue(promotion())
        self.calcul.couts["A"] = 30
        self.assertFalse(promotion())

    def test_serveur_desactive_ou_parent_manquant(self):
        self.serveur.enable_discount_sync = 0
        self.assertFalse(self.sync.run())
        self.serveur.enable_discount_sync = 1
        self.article.id_modele = ""
        lien = frappe._dict(name="l1")
        self.f.db.get_value.return_value = lien
        self.f.db.set_value.side_effect = lambda dt, nom, champ, v, **kw: lien.update({champ: v})
        self.assertEqual(self.sync.run()[0]["statut"], "lien_incomplet")
        self.sync.run()
        P.signaler_lien("A", "l1", "site")
        self.f.log_error.assert_called_once()
        self.f.db.set_value.assert_called_once()
        self.assertEqual(self.f.db.get_value.call_args.args[1]["name"], "l1")
        self.assertEqual(self.f.db.commit.call_count, 3)
        self.client.assert_not_called()

    def test_passes_reservees_au_system_manager(self):
        self.f.only_for.side_effect = PermissionError
        with patch.object(D, "SynchroniseItemDiscount") as synchro:
            for methode, args in [(D.run_item_discount_sync, ()), (D.run_item_discount_sync_in_background, ()),
                                  (D.sync_discounts_for_price_list, ("site",)), (D.sync_single_item_discount, ())]:
                with self.assertRaises(PermissionError):
                    methode(*args)
                self.f.only_for.assert_called_once_with("System Manager")
                self.f.only_for.reset_mock()
            self.f.enqueue.assert_not_called()
            self.f.get_doc.assert_not_called()
            self.f.get_all.assert_not_called()
            synchro.assert_not_called()

    def test_branchements(self):
        self.assertIn(D.__name__ + ".run_item_discount_sync_in_background", hooks.scheduler_events["cron"]["15 3 * * *"])
        self.assertEqual(hooks.doc_events["Pricing Rule"]["on_update"],
                         D.__name__ + ".update_item_discount_for_woocommerce_from_hook")
        D.update_item_discount_for_woocommerce_from_hook(frappe._dict(doctype="Pricing Rule", name="R"))
        self.assertTrue(self.f.enqueue.call_args.kwargs["enqueue_after_commit"])
        self.assertEqual(self.f.enqueue.call_args.kwargs["pricing_rule_name"], "R")
        premier = self.f.enqueue.call_args.kwargs
        self.assertTrue(premier["deduplicate"])
        for nom in ("R", "R2"):
            D.update_item_discount_for_woocommerce_from_hook(frappe._dict(doctype="Pricing Rule", name=nom))
            self.assertEqual(self.f.enqueue.call_args.kwargs["job_id"] == premier["job_id"], nom == "R")

    def test_suppression_apres_commit_sans_filtre_sur_les_enfants_disparus(self):
        self.assertEqual(hooks.doc_events["Pricing Rule"]["on_trash"],
                         D.__name__ + ".update_item_discount_for_woocommerce_from_hook")
        doc = frappe._dict(doctype="Pricing Rule", name="R")
        D.update_item_discount_for_woocommerce_from_hook(doc, "on_update")
        maj = self.f.enqueue.call_args.kwargs["job_id"]
        D.update_item_discount_for_woocommerce_from_hook(doc, "on_trash")
        job = self.f.enqueue.call_args
        self.assertNotEqual(job.kwargs["job_id"], maj)
        self.assertTrue(job.kwargs["enqueue_after_commit"])
        self.assertEqual(self.f.db.sql.call_args.args[1]["regle"], "R")
        self.assertEqual(job.kwargs["liens"], ["l1"])
        self.regles.clear()
        self.article.empreinte = "ancienne offre"
        self.articles.append(frappe._dict(self.article, item_code="B", lien="l2", woocommerce_id="21"))
        with patch.object(D.SynchroniseItemDiscount, "get_wc_servers", return_value=[self.serveur]):
            job.args[0](pricing_rule_name=job.kwargs["pricing_rule_name"], liens=job.kwargs["liens"])
        self.assertIsNone(self.f.db.sql.call_args.args[1]["regle"])
        self.api.put.assert_called_once()
        self.assertEqual(self.api.put.call_args.args[1]["sale_price"], "")
        self.assertEqual(self.api.put.call_args.args[1]["tiered_pricing_fixed_rules"], {})
        self.f.only_for.assert_not_called()
