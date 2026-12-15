"""Audit des photos envoyées à WooCommerce. Les lectures ne lancent ni synchro ni retouche."""

from functools import cache
from time import monotonic, sleep

import frappe
from woocommerce import API

from woocommerce_fusion.integrations import wp_media
from woocommerce_fusion.integrations.item_images_treatment import _is_image_url
from woocommerce_fusion.tasks.produit_desactive import _id_produit_parent

MAX_LIGNES = 20
PAUSE = 0.25
DUREE_LOT = 40


def photo_prete(fichier):
	"""Règle commune à l’envoi et à l’audit, y compris « Ne pas envoyer sur le site »."""
	url = (fichier.get("file_url") or "").strip()
	return (
		bool(url)
		and int(fichier.get("custom_treated_ai") or 0) == 1
		and int(fichier.get("custom_hors_site") or 0) != 1
		and _is_image_url(url, fichier.get("file_name"))
	)


def _lignes(debut, limite):
	# Une ligne par lien et par fichier. Même un article avec beaucoup de photos
	# ne doit pas provoquer un nombre illimité de requêtes.
	hors_site = "f.custom_hors_site" if frappe.db.has_column("File", "custom_hors_site") else "0"
	return frappe.db.sql(
		f"""
		SELECT i.name AS article, i.variant_of, l.woocommerce_server AS serveur,
		       l.woocommerce_id AS produit, f.name AS fichier, f.file_url, f.file_name,
		       f.custom_treated_ai, f.custom_wp_id, {hors_site} AS custom_hors_site
		FROM `tabItem` i
		JOIN `tabItem Group` g ON g.name = i.item_group AND g.custom_enable_sync = 1
		JOIN `tabItem WooCommerce Server` l ON l.parent = i.name
		  AND l.parenttype = 'Item' AND l.parentfield = 'woocommerce_servers' AND l.enabled = 1
		JOIN `tabWooCommerce Server` s ON s.name = l.woocommerce_server AND s.enable_sync = 1
		JOIN `tabFile` f ON f.attached_to_doctype = 'Item' AND f.is_folder = 0 AND f.custom_treated_ai = 1
		  AND f.attached_to_name = CASE WHEN i.item_code != i.name AND NOT EXISTS (
		      SELECT 1 FROM `tabFile` propre WHERE propre.attached_to_doctype = 'Item'
		        AND propre.attached_to_name = i.name AND propre.is_folder = 0
		  ) THEN i.item_code ELSE i.name END
		WHERE i.disabled = 0 AND i.custom_sync_avec_woocommerce = 1
		  AND TRIM(l.woocommerce_id) != '' AND COALESCE({hors_site}, 0) = 0
		ORDER BY i.name, l.name, f.name
		LIMIT %s OFFSET %s
		""",
		(limite + 1, debut), as_dict=True,
	)


def _client(serveur):
	# APIWithRequestLogging peut créer une tâche et une fiche de journal, même sur GET.
	doc = frappe.get_doc("WooCommerce Server", serveur)
	verifier = frappe.db.get_single_value("WooCommerce Fusion Settings", "verify_ssl_certificates")
	return API(
		url=doc.woocommerce_server_url,
		consumer_key=doc.api_consumer_key,
		consumer_secret=doc.api_consumer_secret,
		version="wc/v3", timeout=wp_media.READ_TIMEOUT, verify_ssl=verifier is None or bool(verifier),
	)


def _id(valeur):
	texte = str(valeur or "").strip()
	if texte.isascii() and texte.isdigit() and int(texte) > 0:
		return int(texte)
	return None


def _galerie_vide(fiche, produit, variante):
	"""Une réponse incomplète ne prouve pas l’absence d’images."""
	if not isinstance(fiche, dict) or _id(fiche.get("id")) != produit:
		raise ValueError
	if not variante:
		if not isinstance(fiche.get("images"), list):
			raise ValueError
		return not fiche["images"]
	if "image" not in fiche:
		raise ValueError
	if fiche["image"]:
		return False
	return not any(
		_id(valeur)
		for m in fiche.get("meta_data") or [] if m.get("key") == "wpcvi_images"
		for valeur in str(m.get("value") or "").split(",")
	)


def _verifier_media(media, lire):
	if not media:
		return None, "Identifiant média invalide"
	try:
		statut = lire(wp_media.media_status, media)
	except Exception as exc:
		return None, type(exc).__name__
	if statut == 200 or statut in wp_media.MEDIA_ABSENT:
		return statut, None
	return None, f"HTTP {statut}"


def _verifier_produit(serveur, produit, modele, client, lire):
	if not produit:
		return None, "Identifiant produit invalide"
	try:
		chemin, champs = f"products/{produit}", "id,images"
		if modele:
			parent = _id(_id_produit_parent(modele, serveur))
			if not parent:
				return None, "Lien du modèle introuvable"
			chemin, champs = f"products/{parent}/variations/{produit}", "id,image,meta_data"
		rep = lire(client(serveur).get, chemin, params={"_fields": champs}, allow_redirects=False)
		if rep.status_code != 200:
			return None, f"HTTP {rep.status_code}"
		return _galerie_vide(rep.json(), produit, modele), None
	except ValueError:
		return None, "Réponse produit invalide"
	except Exception as exc:
		return None, type(exc).__name__


def auditer(debut, limite):
	"""Les caches ne vivent que pendant le lot. Un même média peut concerner plusieurs articles."""
	debut, limite = int(debut), int(limite)
	if debut < 0 or not 1 <= limite <= MAX_LIGNES:
		frappe.throw(f"Début positif ou nul et limite de 1 à {MAX_LIGNES} attendus.")
	bilan = dict(medias_absents=[], produits_sans_image=[], inverifiables=[], requetes=0, suite=None)
	client = cache(_client)
	fin = monotonic() + DUREE_LOT

	def lire(fonction, *args, **kwargs):
		if bilan["requetes"]:
			sleep(PAUSE)
		bilan["requetes"] += 1
		return fonction(*args, **kwargs)

	def ajouter(liste, constat):
		if constat not in liste:
			liste.append(constat)

	medias, galeries = {}, {}
	for index, ligne in enumerate(_lignes(debut, limite)):
		if index == limite or (index and monotonic() >= fin):
			bilan["suite"] = debut + index
			break
		if not photo_prete(ligne):
			continue

		if ligne.custom_wp_id:
			media = _id(ligne.custom_wp_id)
			photo = dict(article=ligne.article, fichier=ligne.fichier, media=media)
			if media not in medias:
				medias[media] = _verifier_media(media, lire)
			statut, motif = medias[media]
			if motif:
				ajouter(bilan["inverifiables"], dict(photo, motif=motif))
			elif statut in wp_media.MEDIA_ABSENT:
				ajouter(bilan["medias_absents"], dict(photo, statut=statut))

		serveur, produit = ligne.serveur, _id(ligne.produit)
		article = dict(article=ligne.article, serveur=serveur, produit=produit)
		cle = (serveur, produit, ligne.variant_of)
		if cle not in galeries:
			galeries[cle] = _verifier_produit(*cle, client, lire)
		vide, motif = galeries[cle]
		if motif:
			ajouter(bilan["inverifiables"], dict(article, motif=motif))
		elif vide:
			ajouter(bilan["produits_sans_image"], article)
	return bilan
