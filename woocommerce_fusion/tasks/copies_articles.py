"""Duplication d’un article depuis le Desk et unicité des liens actifs avec la boutique."""

from contextvars import ContextVar
from html import escape

import frappe
from frappe.utils import cint

TEXTES = (
	"custom_seo_title",
	"custom_seo_slug",
	"custom_seo_meta_description",
	"custom_seo_keywords",
	"custom_web_short_description",
	"custom_web_long_description",
)

# Pendant la séparation manuelle, borner l’exception à la paire vérifiée
# si la synchronisation réenregistre l’original sans état antérieur.
_paire_en_cours = ContextVar("wcf_paire_en_cours", default=None)


def vider_textes(doc):
	for champ in TEXTES:
		doc.set(champ, "")
	doc.custom_generate_seo = 1


def preparer_copie(doc, method=None):
	"""before_insert. Une création, même sans SEO ou avec une image partagée, reste une création."""
	source = doc.get("__wcf_copie_de")
	if not source:
		return
	if not isinstance(source, str):
		frappe.throw("Article d’origine invalide.")
	original = frappe.get_doc("Item", source)
	original.check_permission("read")
	vider_textes(doc)
	# Une image changée ou retirée pendant la saisie garde le traitement normal.
	if original.image and doc.image == original.image:
		doc.flags.wcf_photo = (original.name, original.image)


def joindre_photo(doc, method=None):
	"""after_insert, avant l’attachement automatique de Frappe dans on_update."""
	photo = doc.flags.get("wcf_photo")
	if photo and doc.image == photo[1]:
		photo_propre(doc, photo[0])


def photo_propre(doc, source):
	"""Même contenu physique, fiche File et média WordPress indépendants.

	Pour une paire ancienne, réutiliser exclusivement une pièce de la copie
	elle-même si elle porte déjà cette photo. Ne jamais déplacer celle de la source.
	"""
	if not doc.image:
		return
	filtres = {"attached_to_doctype": "Item", "file_url": doc.image, "is_folder": 0}
	propre = frappe.db.get_value("File", dict(filtres, attached_to_name=doc.name), "name")
	if propre:
		fiche = frappe.get_doc("File", propre, for_update=True)
		if fiche.attached_to_doctype != "Item" or fiche.attached_to_name != doc.name or fiche.file_url != doc.image:
			frappe.throw("La photo de la copie a changé.")
	else:
		# Liste positive : aucun identifiant WP, titre, historique de retouche
		# ou lien vers l’image d’avant ne doit accompagner la photo.
		champs = ["file_name", "file_size", "content_hash", "custom_treated_ai"]
		if frappe.get_meta("File").has_field("custom_hors_site"):
			champs.append("custom_hors_site")
		infos = frappe.db.get_value("File", dict(filtres, attached_to_name=source), champs, as_dict=True) or {}
		# Sans fiche source à cette adresse, la retouche reste à faire.
		infos["custom_treated_ai"] = cint(infos.get("custom_treated_ai"))
		fiche = frappe.get_doc({
			"doctype": "File", "file_url": doc.image, "attached_to_doctype": "Item",
			"attached_to_name": doc.name, **infos,
		})
		# Comme File.create_attachment_copy : pas de réécriture du fichier sur disque.
		fiche.flags.copy_from_existing_file = True

	fiche.attached_to_field = "image"
	fiche.custom_wp_id = None
	fiche.custom_wp_title = None
	fiche.custom_wp_alternative = (doc.item_name or doc.name)[:120]
	if propre:
		fiche.save(ignore_permissions=True)
	else:
		fiche.insert(ignore_permissions=True)
	return fiche


def identifiant(valeur):
	"""L’identifiant est stocké en Data. 0042 et 42 désignent le même produit."""
	texte = str(valeur or "").strip()
	return str(int(texte)) if texte.isascii() and texte.isdigit() else texte


def proprietaires(serveur, produit, *, verrouiller=False):
	requete = """
		SELECT l.parent
		FROM `tabItem WooCommerce Server` l
		JOIN `tabItem` i ON i.name = l.parent
		WHERE l.parenttype = 'Item' AND l.parentfield = 'woocommerce_servers'
		  AND l.enabled = 1 AND i.disabled = 0 AND l.woocommerce_server = %s
		  AND TRIM(l.woocommerce_id) != ''
		  AND TRIM(LEADING '0' FROM TRIM(l.woocommerce_id)) = %s
	"""
	return frappe.db.sql_list(requete + (" FOR UPDATE" if verrouiller else ""), (serveur, produit.lstrip("0")))


def verifier_liens(doc, method=None):
	"""validate, y compris pendant un import et à la réactivation d’un article."""
	if cint(doc.disabled):
		return
	# Une paire historique reste modifiable tant que son lien actif ne change pas.
	avant = doc.get_doc_before_save()
	existants = set()
	if avant and not cint(avant.disabled):
		existants = {
			(l.woocommerce_server, identifiant(l.woocommerce_id))
			for l in avant.get("woocommerce_servers") or [] if cint(l.enabled)
		}
	for lien in doc.get("woocommerce_servers") or []:
		serveur = lien.woocommerce_server
		produit = identifiant(lien.woocommerce_id)
		if not (cint(lien.enabled) and serveur):
			continue
		if not produit:
			lien.woocommerce_id = None
			continue
		if (serveur, produit) in existants:
			continue
		for autre in proprietaires(serveur, produit, verrouiller=True):
			if autre == doc.name:
				continue
			if avant is None and _paire_en_cours.get() == (serveur, produit, doc.name, autre):
				continue
			frappe.throw(
				f"Le produit WooCommerce {escape(produit)} de {escape(serveur)} est déjà lié à "
				f"l’article {escape(autre)}. Laissez l’identifiant vide pour créer un nouveau produit."
			)
