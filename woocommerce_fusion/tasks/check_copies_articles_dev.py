"""Recette sans trace, exclusivement sur le DEV, sans WooCommerce ni IA.

Depuis frappe-bench/sites
../env/bin/python ../apps/woocommerce_fusion/woocommerce_fusion/tasks/check_copies_articles_dev.py
"""

from contextlib import ExitStack
from uuid import uuid4
from unittest.mock import patch

import frappe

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
	original.reload()
	copie = frappe.copy_doc(original, ignore_no_copy=False)
	verifier(not copie.woocommerce_servers, "La table WooCommerce devrait être no_copy.")
	copie.set("__wcf_copie_de", original.name)  # même signal que les deux commandes du Desk
	copie.item_code = prefixe + "-B"
	copie.item_name = "Copie de recette"
	copie.image = original.image
	copie.update(dict.fromkeys(TEXTES, "ancien texte"))
	copie.custom_generate_seo = 0
	copie.insert()
	copie.reload()
	verifier(all(not copie.get(champ) for champ in TEXTES) and copie.custom_generate_seo, "Textes ou case SEO.")
	jointe, = fichiers(copie.name)
	verifier(jointe.name != photo.name and jointe.attached_to_field == "image", "La copie doit avoir son File.")
	verifier(jointe.file_url == copie.image == original.image, "Photo différente.")
	verifier(jointe.custom_treated_ai and not jointe.custom_wp_id, "État de retouche ou ID WordPress hérité.")

	copie.set("woocommerce_servers", [{"woocommerce_server": serveur, "enabled": 1}])
	copie.save()  # ID vide permis
	copie.reload()
	copie.woocommerce_servers[0].woocommerce_id = produit
	try:
		copie.save()
	except frappe.ValidationError as exc:
		verifier(original.name in str(exc), "Le refus doit nommer l’article détenteur.")
		frappe.clear_messages()
	else:
		raise AssertionError("ID déjà pris accepté.")
	verifier(fichiers(original.name) == avant, "La fiche File d’origine a changé.")
	verifier(fichiers(copie.name) == [jointe], "Fiche File supplémentaire ou modifiée.")
	original.reload()
	verifier(original.custom_seo_title == "texte-source", "Le texte de l’original a changé.")
	print("Copie, six textes, SEO, photo indépendante, ID vide et refus de l’ID partagé OK.")

	lignes = separer()
	verifier([r["produit"] for r in lignes] == [p[0] for p in PAIRES], "Périmètre de l’aperçu.")
	for ligne in lignes:
		print(ligne["produit"], ligne["etat"], ligne.get("erreur", ""))
	verifier(all(r["etat"] == "à séparer" and not r["sync_active"] for r in lignes), "État des paires à vérifier.")


def main():
	prefixe = "WCF60-" + uuid4().hex[:10]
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
