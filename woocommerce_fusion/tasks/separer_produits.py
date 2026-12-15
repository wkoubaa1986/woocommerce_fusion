"""Séparation manuelle des trois produits WooCommerce partagés avant le 26/08/2026."""

from contextlib import nullcontext
from html import unescape

import frappe
from frappe.utils import cint
from frappe.utils.synchronization import filelock

from woocommerce_fusion.tasks import copies_articles as copies
from woocommerce_fusion.tasks.produit_desactive import _id_produit_parent
from woocommerce_fusion.tasks.sync_items import ERPNextItemToSync, SynchroniseItem

PAIRES = (
	("7483", "BRS-BQ-15-12", "BRS-BQ-20-15"),
	("2096", "Mo-E-0.55kw", "Mo-E-0.75kw"),
	("1368", "JT-PF-OsD-PM", "JT-32/3mm"),
)


class Arret(Exception):
	"""Motif affichable, sans réponse HTTP ni données d’authentification."""


def _lien(article, serveur=None, produit=None):
	liens = [
		l for l in article.woocommerce_servers
		if cint(l.enabled) and (serveur is None or l.woocommerce_server == serveur)
		and (produit is None or copies.identifiant(l.woocommerce_id) == produit)
	]
	if len(liens) != 1:
		raise Arret(f"Lien actif absent ou ambigu pour {article.name}.")
	return liens[0]


def _verifier_article(article):
	if cint(article.disabled) or not cint(article.custom_sync_avec_woocommerce):
		raise Arret(f"Article désactivé ou synchronisation décochée pour {article.name}.")
	if not cint(frappe.db.get_value("Item Group", article.item_group, "custom_enable_sync")):
		raise Arret(f"Synchronisation désactivée pour le groupe de {article.name}.")


def _verifier_site(api, article, serveur, produit):
	chemin = f"products/{produit}"
	if article.variant_of:
		parent = _id_produit_parent(article.variant_of, serveur)
		if not parent:
			raise Arret("Lien du modèle introuvable.")
		chemin = f"products/{parent}/variations/{produit}"
	reponse = api.get(chemin)
	if reponse.status_code != 200:
		raise Arret(f"Lecture du produit {produit} impossible (HTTP {reponse.status_code}).")
	fiche = reponse.json()
	if str(fiche.get("id")) != produit or unescape(fiche.get("sku") or "").strip() != article.item_code:
		raise Arret(f"Le site ne confirme pas le SKU de {article.name} sur le produit {produit}.")
	return fiche


def _synchroniser(article, lien):
	# Le bouton habituel lance tous les serveurs. Seul celui de la paire est concerné ici.
	sync = SynchroniseItem(item=ERPNextItemToSync(article, lien.idx), strict=True)
	sync.run()
	return sync.get_wc_api(lien.woocommerce_server)


def _traiter(ligne, appliquer):
	produit, a, b = ligne["produit"], ligne["original"], ligne["copie"]
	original = frappe.get_doc("Item", a)
	copie = frappe.get_doc("Item", b)
	lien = _lien(original, produit=produit)
	serveur = lien.woocommerce_server
	autre = _lien(copie, serveur)
	actuel = copies.identifiant(autre.woocommerce_id)
	ligne.update(
		id_copie_avant=actuel,
		photo=bool(copie.image or original.image),
		sync_active=bool(cint(frappe.db.get_value("WooCommerce Server", serveur, "enable_sync"))),
	)
	if not actuel.isdigit():
		raise Arret("Lien de la copie vide ou invalide. Vérifier son SKU sur le site avant toute reprise.")
	if set(copies.proprietaires(serveur, produit)) != ({a, b} if actuel == produit else {a}):
		raise Arret("Les articles liés à ce produit ont changé.")
	if actuel != produit:
		# Une relance ne doit jamais vider un identifiant nouvellement attribué.
		ligne.update(etat="déjà séparés", id_copie=actuel)
		return
	_verifier_article(original)
	_verifier_article(copie)
	if not appliquer:
		ligne["etat"] = "à séparer"
		return
	if not ligne["sync_active"]:
		raise Arret("Synchronisation du serveur désactivée.")

	ligne["etape"] = "synchronisation de l’original"
	jeton = copies._paire_en_cours.set((serveur, produit, a, b))
	try:
		api = _synchroniser(original, lien)
	finally:
		copies._paire_en_cours.reset(jeton)
	ligne["etape"] = "vérification du SKU de l’original"
	_verifier_site(api, original, serveur, produit)

	# La synchro fait ses propres commits. Recontrôler les deux liens et
	# l’article après les appels réseau, avant de détacher la copie.
	ligne["etape"] = "préparation de la copie"
	ancienne_version = copie.modified
	copie = frappe.get_doc("Item", b, for_update=True)
	autre = _lien(copie, serveur, produit)
	if copie.modified != ancienne_version or set(copies.proprietaires(serveur, produit, verrouiller=True)) != {a, b}:
		raise Arret("La paire a changé pendant la synchronisation.")
	_verifier_article(copie)
	autre.woocommerce_id = None
	autre.woocommerce_last_sync_hash = None
	copies.vider_textes(copie)
	copie.image = copie.image or original.image
	photo = copies.photo_propre(copie, a)
	copie.save()
	autre = _lien(copie, serveur)
	if autre.woocommerce_id:
		raise Arret("Le lien de la copie n’est pas vide après enregistrement.")

	ligne["etape"] = "synchronisation de la copie"
	api = _synchroniser(copie, autre)
	copie.reload()
	nouveau = copies.identifiant(_lien(copie, serveur).woocommerce_id)
	if not nouveau.isdigit() or nouveau == produit:
		raise Arret("La copie n’a pas reçu son propre identifiant.")
	ligne.update(id_copie=nouveau, etape="vérification de la copie")
	fiche = _verifier_site(api, copie, serveur, nouveau)
	if photo and not cint(photo.get("custom_hors_site")):
		# La retouche détache la photo brute et remplace l’image principale de la copie.
		fichier = photo.name if cint(photo.custom_treated_ai) else {
			"attached_to_doctype": "Item", "attached_to_name": copie.name, "attached_to_field": "image",
			"file_url": copie.image, "custom_treated_ai": 1,
		}
		media = frappe.db.get_value("File", fichier, "custom_wp_id")
		images = fiche.get("images") or [fiche.get("image") or {}]
		if not media or not any(str(image.get("id")) == str(media) for image in images):
			raise Arret("Le site ne confirme pas la photo de la copie.")
	ligne.update(etat="séparés", etape="terminé")


@frappe.whitelist(methods=["POST"])
def separer(appliquer: int | str = 0) -> list[dict]:
	"""Aperçu local par défaut. Seul appliquer=1 permet les synchronisations."""
	frappe.only_for("System Manager")
	if str(appliquer) not in ("0", "1"):
		frappe.throw("Choisir 0 pour l’aperçu ou 1 pour appliquer.")
	agir = str(appliquer) == "1"
	resultats = []
	with filelock("wcf-separer-produits", timeout=0) if agir else nullcontext():
		for produit, original, copie in PAIRES:
			ligne = dict(produit=produit, original=original, copie=copie, etape="contrôle des liens")
			resultats.append(ligne)
			try:
				_traiter(ligne, agir)
				if agir:
					frappe.db.commit()
			except Exception as exc:
				if agir:
					frappe.db.rollback()
				motif = str(exc) if isinstance(exc, Arret) else f"Échec du traitement ({type(exc).__name__})."
				ligne.update(etat="erreur", erreur=motif)
				if agir:
					break
	return resultats
