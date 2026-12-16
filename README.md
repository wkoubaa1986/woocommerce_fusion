## WooCommerce Fusion

![CI workflow](https://github.com/dvdl16/woocommerce_fusion/actions/workflows/ci.yml/badge.svg?branch=version-15)
[![codecov](https://codecov.io/gh/dvdl16/woocommerce_fusion/graph/badge.svg?token=A5OR5QIOUX)](https://codecov.io/gh/dvdl16/woocommerce_fusion)

WooCommerce connector for ERPNext v15

This app allows you to synchronise your ERPNext site with **multiple** WooCommerce websites

### Aqua World · 3.11.13

Pour « Vente standard », la création, la modification d’un tarif et le passage de 01 h 45
utilisent le prix de base de la commande. Chaque variante garde son coût et sa TVA, y compris
si son prix de liste vient du modèle. La baisse du coût permet de revenir au prix de liste.
Les autres listes gardent leur tarif public. La synchronisation ne modifie aucun Item Price.

Au-delà de 30 % de hausse après arrondi, le site reçoit le prix de liste, y compris si le tarif
change. Le journal des erreurs signale le coût une fois par article et par plancher arrondi.
Les empreintes sont conservées sur le premier lien de l’article dans
`Item WooCommerce Server.woocommerce_price_alert_hashes`. Un lien incomplet est signalé
une fois sur le lien concerné. Chaque alerte et chaque empreinte de remise confirmée sont
validées en base immédiatement pour libérer le lien.

Une base relevée perd ses remises, même si la hausse est bloquée. Après la modification
d’un tarif ou un relèvement à 01 h 45, le contrôle des remises suit la mise à jour du prix.
La suppression d’une règle relance ce contrôle pour les liens concernés après validation
de la suppression. Le passage quotidien reste à 03 h 15. Les lancements manuels des passes
de prix et de remises sont réservés au rôle System Manager.

Pour vérifier les montants sans écriture ni appel HTTP, utiliser
`woocommerce_fusion.tasks.sync_item_prices.preparer_prix(serveur)` et
`woocommerce_fusion.tasks.sync_item_discount.preparer_remises(serveur)`. Le rapport
`customization_app.rapport_marge_affichage.rapport()` présente les prix prévus dans `site`.
Un relèvement bloqué apparaît avec le tarif de liste dans `prix_envoye`. Avant la migration
des colonnes de suivi, la synchronisation continue sans les empreintes ou alertes manquantes.

### Aqua World · 3.11.11

La synchronisation des remises utilise le réglage de marge de `customization_app`. Elle évalue
chaque promotion et chaque seuil sur le tarif TTC avant remise, y compris pour les variantes.
Le prix de base du site reste celui de la synchronisation des prix. Les paliers et la promotion
dès une unité sont envoyés ensemble. Une offre devenue insuffisante est effacée.

Le traitement se déclenche sur la fiche article, après une modification de règle et chaque nuit
à 03 h 15 (heure du site). L’empreinte `Item WooCommerce Server.woocommerce_discount_hash` est
mise à jour après confirmation du produit par WooCommerce. Les passages suivants ignorent les
résultats identiques et réessaient les échecs. Un article sans règle active et sans historique
d’envoi reste intact. Le premier passage initialise le suivi des articles ayant une règle.

Pour la recette hors envoi, `woocommerce_fusion.tasks.sync_item_discount.preparer_remises(serveur)`
prend le document du serveur et renvoie le plan de synchronisation sans appel HTTP ni écriture,
même avant la migration du champ.

### Aqua World · 3.11.10

La synchronisation vérifie chaque identifiant de média existant auprès de WordPress. Sur une réponse
404 ou 410, elle efface l’identifiant du fichier, renvoie la photo et rattache le nouveau média au produit.
Sur une réponse 200, elle réutilise le média. Si la vérification échoue pour une autre raison, elle conserve
l’identifiant et inscrit un avertissement dans le journal pour éviter un double envoi.

La fonction `woocommerce_fusion.tasks.sync_items.audit_photos_site()` est réservée au rôle **System Manager**.
Elle effectue uniquement des lectures (GET) sur les sites configurés, sans écrire en base ni lancer de
synchronisation. Elle examine les liens actifs des articles et groupes synchronisés. Une photo prête est
une image traitée dont l’envoi sur le site est autorisé.

- `medias_absents` indique l’article, le fichier et le média WordPress dont l’absence est confirmée.
- `produits_sans_image` signale les produits et variantes sans image malgré une photo prête dans ERPNext,
  même si cette photo n’a pas encore d’identifiant WordPress.
- `inverifiables` distingue les erreurs de lecture des absences confirmées.

Un lot examine jusqu’à 20 couples lien et fichier (`limite` de 1 à 20), avec au plus 40 requêtes
espacées de 250 ms. Après 40 secondes, il termine la ligne en cours. Si `suite` contient un nombre,
le passer comme `debut` à l’appel suivant, jusqu’à obtenir `null`. Un produit dont les photos couvrent
deux lots peut apparaître dans les deux bilans. Regrouper alors par article, serveur et produit.

### Aqua World · 3.11.9

Dans le Desk, les deux commandes **Dupliquer** d’un article transmettent la référence de départ
dans `__wcf_copie_de`. Le serveur vérifie le droit de lecture, vide les six textes du site et coche
**Générer SEO**. Une création ordinaire ou un import sans cette référence reste inchangé.
Une copie Python qui souhaite le même comportement utilise `frappe.copy_doc(original, ignore_no_copy=False)`
puis `copie.set("__wcf_copie_de", original.name)` avant insertion.

Si la photo principale est conservée, la copie reçoit sa propre fiche File et son propre média WordPress.
Une photo déjà traitée sur l’original est réutilisée sans nouvelle retouche. Sinon, ou si aucune fiche File
de l’original ne correspond à cette adresse, la copie attend une retouche réussie avant l’envoi de la photo.
Lors de la séparation d’une paire, une fiche File déjà attachée à la copie conserve son état de retouche.
Le choix explicite **Ne pas envoyer sur le site** reste respecté. Une photo remplacée à la saisie
suit le traitement habituel. Les noms de retouches et de compositions acceptent les codes contenant une barre oblique.

Tout nouveau lien actif est refusé si un autre article actif utilise déjà cet identifiant sur le même serveur.
Le contrôle s’applique aussi au changement de serveur ou d’identifiant et à la réactivation du lien ou de l’article.
Les articles qui partageaient déjà un produit restent modifiables tant que leur lien reste inchangé.
Un identifiant vide demande la création d’un produit. La fonction manuelle
`woocommerce_fusion.tasks.separer_produits.separer` est réservée à Administrator et System Manager.
Son aperçu par défaut vérifie localement les paires des produits 7483, 2096 et 1368.
Avec `appliquer=1`, elle synchronise l’original, relit son SKU sur le site, prépare et synchronise la copie,
puis vérifie son produit et sa photo. Ce mode utilise les services réels du connecteur et exige
l’accord du propriétaire. Il s’arrête à la première erreur. Les actions déjà réalisées sur le site
et les étapes déjà validées en base subsistent. Contrôler le compte rendu avant une reprise.
Une paire déjà séparée est ignorée. Si le lien est vide, vérifier le SKU sur le site avant toute nouvelle création.

La recette locale se lance depuis `frappe-bench/sites` avec
`../env/bin/python ../apps/woocommerce_fusion/woocommerce_fusion/tasks/check_copies_articles_dev.py`.
Elle bloque les appels HTTP et teste les états de retouche, la modification d’une paire temporaire et le refus
des nouveaux liens en conflit. Elle lit l’aperçu des trois paires du DEV puis annule la transaction.

### Features

- [Sales Order Synchronisation](https://woocommerce-fusion-docs.finfoot.tech/features/sales-order)
- [Item Synchronisation](https://woocommerce-fusion-docs.finfoot.tech/features/items)
- [Sync Item Stock Levels](https://woocommerce-fusion-docs.finfoot.tech/features/item-stock-levels)
- [Sync Item Prices](https://woocommerce-fusion-docs.finfoot.tech/features/item-prices)
- [Integration with WooCommerce Plugins](https://woocommerce-fusion-docs.finfoot.tech/features/woocommerce-plugins)

### User documentation

User documentation is hosted at [woocommerce-fusion-docs.finfoot.tech](https://woocommerce-fusion-docs.finfoot.tech)

### Manual Installation

1. [Install bench](https://github.com/frappe/bench).
2. [Install ERPNext](https://github.com/frappe/erpnext#installation).
3. Once ERPNext is installed, add the woocommerce_fusion app to your bench by running

	```sh
	$ bench get-app https://github.com/dvdl16/woocommerce_fusion
	```
4. After that, you can install the woocommerce_fusion app on the required site by running
	```sh
	$ bench --site sitename install-app woocommerce_fusion
	```


### Tests

To run unit and integration tests:

```shell
bench --site test_site run-tests --app woocommerce_fusion --coverage
```

#### InstaWP Requirement
For integration tests, we use InstaWP to spin up temporary Wordpress websites.

*TBD - steps to create a new site and template*

### Development

We use [pre-commit](https://pre-commit.com/) for linting. First time setup may be required:
```shell
# Install pre-commit
pip install pre-commit

# Install the git hook scripts
pre-commit install

#(optional) Run against all the files
pre-commit run --all-files
```

We use [Semgrep](https://semgrep.dev/docs/getting-started/) rules specific to [Frappe Framework](https://github.com/frappe/frappe)
```shell
# Install semgrep
python3 -m pip install semgrep

# Clone the rules repository
git clone --depth 1 https://github.com/frappe/semgrep-rules.git frappe-semgrep-rules

# Run semgrep specifying rules folder as config 
semgrep --config=/workspace/development/frappe-semgrep-rules/rules apps/woocommerce_fusion
```

If you use VS Code, you can specify the `.flake8` config file in your `settings.json` file:
```shell
"python.linting.flake8Args": ["--config=frappe-bench-v15/apps/woocommerce_fusion/.flake8_strict"]
```


The documentation has been generated using [mdBook](https://rust-lang.github.io/mdBook/guide/creating.html)

Make sure you have [mdbook](https://rust-lang.github.io/mdBook/guide/installation.html) installed/downloaded. To modify and test locally:
```shell
cd docs
mdbook serve --open
```

### License

GNU GPL V3

The code is licensed as GNU General Public License (v3) and the copyright is owned by Finfoot Tech (Pty) Ltd and Contributors.
