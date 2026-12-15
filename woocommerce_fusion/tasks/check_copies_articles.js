// Les deux boutons Dupliquer utilisent frappe.model.copy_doc, y compris si le formulaire est rechargé.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const js = fs.readFileSync(__dirname + "/../public/js/stock/item.js", "utf8");
const frappe = {
	ui: { form: { on() {} } },
	model: { copy_doc(doc, amendement, parent, champ) {
		assert.equal(this, frappe.model);
		return { ...doc, name: "new-item", __islocal: 1, champ };
	} },
};
const charger = () => vm.runInNewContext(js, { frappe, window: {} });
charger();
const copier = frappe.model.copy_doc;
charger();
assert.equal(frappe.model.copy_doc, copier);
const source = { doctype: "Item", name: "ARTICLE", custom_seo_title: "Titre", image: "/files/photo.jpg" };
const copie = JSON.parse(JSON.stringify(frappe.model.copy_doc(source)));
assert.equal(copie.__wcf_copie_de, source.name);
assert.equal(copie.custom_generate_seo, 1);
assert.equal(copie.image, source.image);
for (const champ of ["custom_seo_title", "custom_seo_slug", "custom_seo_meta_description",
	"custom_seo_keywords", "custom_web_short_description", "custom_web_long_description"]) {
	assert.equal(copie[champ], "");
}
assert.equal(source.custom_seo_title, "Titre");
for (const args of [[{ ...source, doctype: "Customer" }], [source, true],
	[{ ...source, __islocal: 1 }], [source, false, {}, "enfants"]]) {
	const autre = frappe.model.copy_doc(...args);
	assert.equal(autre.__wcf_copie_de, undefined);
	assert.equal(autre.custom_seo_title, "Titre");
	assert.equal(autre.champ, args[3]);
}
console.log("Dupliquer, rechargement et autres documents OK");
