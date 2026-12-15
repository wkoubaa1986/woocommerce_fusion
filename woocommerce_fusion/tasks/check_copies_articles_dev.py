"""Recette sans trace, exclusivement sur le DEV, sans WooCommerce ni IA.

Depuis frappe-bench/sites
../env/bin/python ../apps/woocommerce_fusion/woocommerce_fusion/tasks/check_copies_articles_dev.py
"""

from contextlib import ExitStack
from unittest.mock import patch
from uuid import uuid4

import frappe

from woocommerce_fusion.tasks import copies_articles
from woocommerce_fusion.tasks.copies_articles import TEXTES
from woocommerce_fusion.tasks.separer_produits import PAIRES, separer


def verifier(condition, message):
	if not condition:
		raise AssertionError(message)


def fichiers(code):
	return frappe.get_all(
		"File", filters={"attached_to_doctype": "Item", "attached_to_name": code},
		fields=["name", "file_url", "attached_to_field", "custom_treated_ai", "custom_wp_id", "modified"],
	)


def dupliquer(original, code, etat_attendu):
	avant = fichiers(original.name)
	original.reload()
	copie = frappe.copy_doc(original, ignore_no_copy=False)
	verifier(not copie.woocommerce_servers, "La table WooCommerce devrait être no_copy.")
	copie.set("__wcf_copie_de", original.name)  # même signal que les deux commandes du Desk
	copie.item_code = code
	copie.item_name = "Copie de recette"
	copie.image = original.image
	copie.update(dict.fromkeys(TEXTES, "ancien texte"))
	copie.custom_generate_seo = 0
	copie.insert()
	copie.reload()
	verifier(all(not copie.get(champ) for champ in TEXTES) and copie.custom_generate_seo, "Textes ou case SEO.")
	jointe, = fichiers(copie.name)
	verifier(jointe.name not in {f.name for f in avant} and jointe.attached_to_field == "image",
		"La copie doit avoir son File.")
	verifier(jointe.file_url == copie.image == original.image, "Photo différente.")
	verifier(jointe.custom_treated_ai == etat_attendu and not jointe.custom_wp_id,
		f"État de retouche incorrect ou ID WordPress hérité pour {code}.")
	verifier(fichiers(original.name) == avant, "La fiche File d’origine a changé.")
	return copie


def verifier_refus(copie, original):
	try:
		copie.save()
	except frappe.ValidationError as exc:
		verifier(original.name in str(exc), "Le refus doit nommer l’article détenteur.")
		frappe.clear_messages()
		copie.reload()
	else:
		raise AssertionError("ID déjà pris accepté.")


def verifier_liens(original, copie, serveur, produit):
	copie.set("woocommerce_servers", [{"woocommerce_server": serveur, "enabled": 1}])
	copie.save()  # ID vide permis
	copie.reload()

	# Reconstituer une paire ancienne uniquement sur les deux témoins de cette transaction.
	frappe.db.set_value("Item WooCommerce Server", copie.woocommerce_servers[0].name, "woocommerce_id", produit)
	with patch.object(copies_articles, "proprietaires", wraps=copies_articles.proprietaires) as recherche:
		for article in (original, copie):
			article.reload()
			article.description = "Description de recette"
			article.save()
			article.reload()
			verifier(article.woocommerce_servers[0].woocommerce_id == produit, "Lien historique perdu.")
		recherche.assert_not_called()

	copie.woocommerce_servers[0].woocommerce_id = None
	copie.save()
	copie.reload()
	copie.woocommerce_servers[0].woocommerce_id = produit
	verifier_refus(copie, original)

	copie.woocommerce_servers[0].enabled = 0
	copie.woocommerce_servers[0].woocommerce_id = produit
	copie.save()
	copie.reload()
	copie.woocommerce_servers[0].enabled = 1
	verifier_refus(copie, original)

	copie.disabled = 1
	copie.woocommerce_servers[0].enabled = 1
	copie.save()
	copie.reload()
	copie.disabled = 0
	verifier_refus(copie, original)
	print("Paire historique modifiable, ID vide permis, remise de l’ID et réactivations refusées.")


def recette(prefixe):
	serveur = frappe.db.get_value("WooCommerce Server", {"enable_sync": 0}, "name")
	verifier(serveur and not frappe.db.count("WooCommerce Server", {"enable_sync": 1}), "Synchro DEV à vérifier.")
	produit = str(1000000000 + int(uuid4().hex[:7], 16))
	# L’URL fictive permet de tester les vrais File sans écrire sur disque.
	original = frappe.get_doc({
		"doctype": "Item", "item_code": prefixe + "-A", "item_name": "Témoin de duplication",
		"item_group": "Coudes", "stock_uom": "Pièce", "is_stock_item": 0,
		"taxes": [{"item_tax_template": "TVA 19% - A&S"}],
		"image": f"https://example.invalid/{prefixe}.jpg", "custom_generate_seo": 0,
		"woocommerce_servers": [{"woocommerce_server": serveur, "woocommerce_id": produit, "enabled": 1}],
		**dict.fromkeys(TEXTES, "texte-source"),
	}).insert()
	photo, = fichiers(original.name)
	frappe.db.set_value("File", photo.name, {"custom_treated_ai": 1, "custom_wp_id": 45})
	avant = fichiers(original.name)
	copie = dupliquer(original, prefixe + "-B", 1)
	jointes = fichiers(copie.name)
	verifier_liens(original, copie, serveur, produit)
	verifier(fichiers(original.name) == avant, "La fiche File d’origine a changé.")
	verifier(fichiers(copie.name) == jointes, "Fiche File supplémentaire ou modifiée.")
	original.reload()
	verifier(original.custom_seo_title == "texte-source", "Le texte de l’original a changé.")

	frappe.db.set_value("File", photo.name, "custom_treated_ai", 0)
	brute = dupliquer(original, prefixe + "-C", 0)
	frappe.db.set_value("File", photo.name, "custom_treated_ai", 1)
	# La copie a déjà son propre File, toujours en attente malgré la retouche de l’original.
	copies_articles.photo_propre(brute, original.name)
	jointe, = fichiers(brute.name)
	verifier(jointe.custom_treated_ai == 0, "État de la photo propre à la copie écrasé.")

	# Seule l’adresse change. Le File traité de l’original porte encore l’ancienne adresse.
	frappe.db.set_value("Item", original.name, "image", f"https://example.invalid/{prefixe}-sans-fiche.jpg")
	dupliquer(original, prefixe + "-D", 0)
	print("Six textes, SEO, photos traitée, brute, déjà jointe et sans File source OK.")

	lignes = separer()
	verifier([r["produit"] for r in lignes] == [p[0] for p in PAIRES], "Périmètre de l’aperçu.")
	for ligne in lignes:
		print(ligne["produit"], ligne["etat"], ligne.get("erreur", ""))
	verifier(all(r["etat"] == "à séparer" and not r["sync_active"] for r in lignes), "État des paires à vérifier.")


def main():
	prefixe = "WCF62-" + uuid4().hex[:10]
	frappe.init(site="mysite.localhost")
	try:
		verifier(frappe.local.site == "mysite.localhost" and frappe.conf.developer_mode, "DEV uniquement.")
		frappe.connect()
		with ExitStack() as pile:
			pile.enter_context(patch.object(frappe.db, "commit", side_effect=AssertionError("Commit interdit")))
			for nom in ("log_error", "enqueue", "publish_realtime", "sendmail"):
				pile.enter_context(patch.object(frappe, nom))
			http = [
				pile.enter_context(patch(methode, side_effect=AssertionError("HTTP interdit")))
				for methode in ("requests.Session.send", "httpx.Client.send", "httpx.AsyncClient.send")
			]
			try:
				recette(prefixe)
				for appel in http:
					appel.assert_not_called()
			finally:
				frappe.db.rollback()
				for dt, champ in (("Item", "name"), ("File", "attached_to_name"), ("Item WooCommerce Server", "parent")):
					verifier(not frappe.db.exists(dt, {champ: ["like", prefixe + "%"]}), f"Trace dans {dt}.")
				print("Transaction annulée. Aucune fiche de recette restante.")
	finally:
		frappe.destroy()


if __name__ == "__main__":
	main()
