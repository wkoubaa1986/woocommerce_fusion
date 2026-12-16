"""Synchroniser uniquement les promotions et les paliers montrables, jamais le prix de base."""

from hashlib import sha256
from math import ceil
import json
from time import sleep

import frappe
from frappe.utils import cint, flt, getdate

from customization_app import marge_minimale as marge, tarifs_affichage as tarifs
from woocommerce_fusion.tasks.sync import SynchroniseWooCommerce
from woocommerce_fusion.tasks.sync_item_prices import signaler_lien
from woocommerce_fusion.tasks.utils import APIWithRequestLogging

LIEN = "Item WooCommerce Server"
EMPREINTE = "woocommerce_discount_hash"


def update_item_discount_for_woocommerce_from_hook(doc, method=None):
    if (frappe.flags.in_test or frappe.flags.in_install or frappe.flags.in_migrate
            or frappe.flags.in_import or doc.doctype != "Pricing Rule"):
        return
    # Les lignes enfants vont disparaître. Garder les seuls liens concernés (familles
    # comprises), puis recalculer leurs offres après commit, sans relire la règle.
    suppression = method == "on_trash"
    liens = None
    if suppression:
        liens = [a.lien for a in _articles_site(None, pricing_rule_name=doc.name)]
        if not liens:
            return
    frappe.enqueue(
        _synchroniser_remises, enqueue_after_commit=True, queue="long", timeout=7200,
        pricing_rule_name=None if suppression else doc.name, liens=liens,
        job_id=f"wc_remises::{doc.name}::{'suppression' if suppression else 'maj'}", deduplicate=True,
    )


@frappe.whitelist()
def run_item_discount_sync_in_background():
    frappe.only_for("System Manager")
    frappe.enqueue(_synchroniser_remises, queue="long", timeout=7200,
                   job_id="wc_remises_nuit", deduplicate=True)


@frappe.whitelist()
def run_item_discount_sync(pricing_rule_name=None):
    frappe.only_for("System Manager")
    return _synchroniser_remises(pricing_rule_name)


def _synchroniser_remises(pricing_rule_name=None, liens=None):
    SynchroniseItemDiscount(pricing_rule_name=pricing_rule_name).run(liens=liens)
    return True


def donnees_remises(prix, paliers):
    """PURE. Un PUT réunit les deux jeux de remises. Les valeurs vides effacent l'ancienne offre."""
    montants = {}
    promotion = None
    for p in paliers:
        montant = round(marge.prix_palier(prix, p), 2)
        if not 0 < montant < prix:
            continue
        seuil = max(1, ceil(flt(p["min_qty"])))
        if seuil == 1:
            if promotion is None or montant < promotion[0]:
                promotion = (montant, p)
        else:
            montants[seuil] = min(montant, montants.get(seuil, montant))
    debut = promotion and promotion[1].get("valid_from")
    fin = promotion and promotion[1].get("valid_upto")
    fixes = {str(q): montants[q] for q in sorted(montants)}
    return {
        "sale_price": f"{promotion[0]:.2f}" if promotion else "",
        "date_on_sale_from_gmt": f"{getdate(debut).isoformat()}T00:00:00" if debut else None,
        "date_on_sale_to_gmt": f"{getdate(fin).isoformat()}T23:59:59" if fin else None,
        "tiered_pricing_type": "fixed",
        "tiered_pricing_fixed_rules": fixes,
        "tiered_pricing_percentage_rules": [],
        "meta_data": [{"key": "_fixed_price_rules",
                       "value": {q: f"{v:.2f}".rstrip("0").rstrip(".") for q, v in fixes.items()}}],
    }


def empreinte(serveur, endpoint, payload):
    """Un nouveau produit ou un autre site doit recevoir ses propres remises."""
    bloc = json.dumps([serveur, endpoint, payload], sort_keys=True, separators=(",", ":"))
    return sha256(bloc.encode()).hexdigest()


def _actif(serveur):
    option = serveur.get("enable_discount_sync")
    return bool(serveur.enable_sync and serveur.price_list and (option is None or cint(option)))


def _articles_site(serveur, item_code=None, pricing_rule_name=None):
    colonne = "l." + EMPREINTE if frappe.db.has_column(LIEN, EMPREINTE) else "NULL"
    return frappe.db.sql(f"""
        SELECT l.name AS lien, i.name AS item_code, i.item_group, i.variant_of,
               l.woocommerce_id, modele.woocommerce_id AS id_modele, {colonne} AS empreinte
        FROM `tabItem WooCommerce Server` l
        JOIN tabItem i ON i.name=l.parent
        LEFT JOIN `tabItem WooCommerce Server` modele
          ON modele.parent=i.variant_of AND modele.parenttype='Item' AND modele.parentfield='woocommerce_servers'
          AND modele.woocommerce_server=l.woocommerce_server AND modele.enabled=1
        WHERE l.parenttype='Item' AND l.parentfield='woocommerce_servers'
          AND (%(serveur)s IS NULL OR l.woocommerce_server=%(serveur)s)
          AND l.enabled=1 AND IFNULL(l.woocommerce_id,'')!=''
          AND i.disabled=0 AND i.custom_sync_avec_woocommerce=1 AND i.has_variants=0
          AND (%(article)s IS NULL OR i.name=%(article)s OR i.variant_of=%(article)s)
          AND (%(regle)s IS NULL OR EXISTS (
              SELECT 1 FROM `tabPricing Rule Item Code` c
              WHERE c.parent=%(regle)s AND c.item_code=i.name
          ) OR EXISTS (
              SELECT 1 FROM `tabPricing Rule Item Group` g
              JOIN `tabItem Group` parent ON parent.name=g.item_group
              JOIN `tabItem Group` enfant ON enfant.name=i.item_group
              WHERE g.parent=%(regle)s AND enfant.lft BETWEEN parent.lft AND parent.rgt
          ))
        ORDER BY i.name
    """, {"serveur": serveur.name if serveur is not None else None,
          "article": item_code, "regle": pricing_rule_name}, as_dict=True)


def preparer_remises(serveur, item_code=None, pricing_rule_name=None, *, apercu=True, liens=None):
    """Lecture seule. Sert aussi à la recette sans initialiser de client HTTP."""
    if not _actif(serveur):
        return []
    articles = _articles_site(serveur, item_code, pricing_rule_name)
    if liens is not None:
        selection = set(liens)
        articles = [a for a in articles if a.lien in selection]
    if not articles:
        return []
    liste = serveur.price_list
    regles = tarifs.paliers(articles, liste, site=True)
    prix = marge.prix_site(articles, liste, regles)
    resultat = []
    for a in articles:
        code = a.item_code
        d = prix[code]
        # Une base relevée perd aussi les anciennes promotions dès le premier passage.
        # Pour les autres, préserver les offres manuelles sans règle ni historique.
        if not (a.empreinte or code in regles or d["releve"]):
            continue
        identifiant = cint(a.woocommerce_id)
        if not identifiant or (a.variant_of and not cint(a.id_modele)):
            resultat.append(dict(item_code=code, lien=a.lien, statut="lien_incomplet"))
            continue
        endpoint = (f"products/{cint(a.id_modele)}/variations/{identifiant}" if a.variant_of
                    else f"products/{identifiant}")
        payload = donnees_remises(flt(d["prix_commande"]), d["paliers"])
        signature = empreinte(serveur.name, endpoint, payload)
        resultat.append(dict(item_code=code, lien=a.lien, endpoint=endpoint, payload=payload,
                             empreinte=signature, statut="identique" if signature == a.empreinte else "a_envoyer"))
    return resultat


class SynchroniseItemDiscount(SynchroniseWooCommerce):
    def __init__(self, servers=None, pricing_rule_name=None, item_code=None):
        super().__init__(servers)
        self.pricing_rule_name = pricing_rule_name
        self.item_code = item_code

    def run(self, *, liens=None):
        resultats = []
        for serveur in self.servers:
            plan = preparer_remises(serveur, self.item_code, self.pricing_rule_name, apercu=False, liens=liens)
            avec_empreinte = frappe.db.has_column(LIEN, EMPREINTE)
            api = None
            for ligne in plan:
                if ligne["statut"] == "lien_incomplet":
                    signaler_lien(ligne["item_code"], ligne["lien"], serveur.name)
                if ligne["statut"] != "a_envoyer":
                    continue
                try:
                    if api is None:
                        api = self.get_wc_api(serveur)
                    rep = api.put(ligne["endpoint"], ligne["payload"])
                    if rep.status_code != 200 or str(rep.json().get("id")) != ligne["endpoint"].split("/")[-1]:
                        raise ValueError(f"Réponse WooCommerce non confirmée (HTTP {rep.status_code})")
                except Exception:
                    # L'ancienne empreinte reste intacte, le prochain passage réessaiera.
                    ligne["statut"] = "erreur"
                    frappe.log_error("WooCommerce : remise non envoyée", ligne["item_code"] + "\n" + frappe.get_traceback())
                else:
                    if avec_empreinte:
                        frappe.db.set_value(LIEN, ligne["lien"], EMPREINTE, ligne["empreinte"], update_modified=False)
                        # Ne pas perdre les PUT déjà confirmés si la passe est interrompue.
                        frappe.db.commit()
                    ligne["statut"] = "envoye"
                delai = serveur.get("discount_sync_delay")
                sleep(0.5 if delai is None else max(0, flt(delai)))
            resultats.extend(plan)
        return resultats

    @staticmethod
    def get_wc_api(serveur):
        verify = frappe.db.get_single_value("WooCommerce Fusion Settings", "verify_ssl_certificates")
        return APIWithRequestLogging(
            url=serveur.woocommerce_server_url, consumer_key=serveur.api_consumer_key,
            consumer_secret=serveur.api_consumer_secret, version="wc/v3", timeout=40,
            verify_ssl=True if verify is None else bool(verify),
        )


@frappe.whitelist()
def sync_single_item_discount(pricing_rule_name=None, woocommerce_server=None, item_code=None):
    frappe.only_for("System Manager")
    return _sync_single_item_discount(pricing_rule_name, woocommerce_server, item_code)


def _sync_single_item_discount(pricing_rule_name=None, woocommerce_server=None, item_code=None):
    if not woocommerce_server:
        serveurs = frappe.get_all("WooCommerce Server", filters={"enable_sync": 1}, limit=1)
        if not serveurs:
            frappe.throw("Aucun serveur WooCommerce actif.")
        woocommerce_server = serveurs[0].name
    sync = SynchroniseItemDiscount(
        servers=[frappe.get_doc("WooCommerce Server", woocommerce_server)],
        pricing_rule_name=pricing_rule_name, item_code=item_code,
    )
    plan = sync.run()
    echec = any(p["statut"] in ("erreur", "lien_incomplet") for p in plan)
    promotion = any(p["statut"] in ("envoye", "identique") and (
        p["payload"]["sale_price"] or p["payload"]["tiered_pricing_fixed_rules"]) for p in plan)
    return {"status": "error" if echec else "success", "items": item_code, "promotion": promotion,
            "message": "Échec de synchronisation des remises." if echec else (
                "Remises vérifiées." if promotion else "No Discounts")}


@frappe.whitelist()
def get_pricing_rules_for_price_list(woocommerce_server: str):
    """Get pricing rules available for the server's configured price list"""
    server_doc = frappe.get_doc("WooCommerce Server", woocommerce_server)

    if not getattr(server_doc, 'price_list', None):
        return {"error": "No price list configured for this WooCommerce server"}

    # Get pricing rules for this price list
    pricing_rules = frappe.get_all(
        "Pricing Rule",
        filters={
            "disable": 0,
            "for_price_list": server_doc.price_list
        },
        fields=[
            "name",
            "title",
            "rate_or_discount",
            "discount_percentage",
            "discount_amount",
            "min_qty",
            "max_qty",
            "valid_from",
            "valid_upto"
        ],
        order_by="name"
    )

    # Check which ones have items synced to WooCommerce
    applicable_rules = []
    for rule in pricing_rules:
        # Get items for this pricing rule that are synced to this server
        synced_items = frappe.db.sql("""
            SELECT pri.item_code, iwc.woocommerce_id
            FROM `tabPricing Rule Item Code` pri
            INNER JOIN `tabItem WooCommerce Server` iwc ON iwc.parent = pri.item_code
            WHERE pri.parent = %s AND iwc.woocommerce_server = %s AND iwc.enabled = 1
        """, (rule.name, woocommerce_server), as_dict=True)

        if synced_items:
            rule["synced_items"] = synced_items
            rule["items_count"] = len(synced_items)
            applicable_rules.append(rule)

    return {
        "price_list": server_doc.price_list,
        "total_rules": len(pricing_rules),
        "applicable_rules": len(applicable_rules),
        "rules": applicable_rules
    }


@frappe.whitelist()
def sync_discounts_for_price_list(woocommerce_server: str):
    """Sync all discounts for the server's configured price list"""
    frappe.only_for("System Manager")
    server_doc = frappe.get_doc("WooCommerce Server", woocommerce_server)

    if not _actif(server_doc):
        return {"status": "error", "message": "Discount sync is disabled for this server"}

    if not getattr(server_doc, 'price_list', None):
        return {"status": "error", "message": "No price list configured for this server"}

    sync = SynchroniseItemDiscount(servers=[server_doc])
    plan = sync.run()
    echec = any(p["statut"] in ("erreur", "lien_incomplet") for p in plan)
    return {
        "status": "error" if echec else "success",
        "message": "Certaines remises restent à synchroniser." if echec else "Remises vérifiées.",
        "price_list": server_doc.price_list
    }
