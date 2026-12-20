const catNode = (id) => document.getElementById(id);
const catFilters = catNode("catalog-filters");
const catEditor = catNode("catalog-editor");
const catFields = catNode("catalog-editor-fields");
const catExtra = catNode("catalog-editor-extra");
const catSelected = new Set();
const catQuantities = new Intl.NumberFormat("ru-RU", { maximumFractionDigits: 4 });
let catOptions;
let catDetail;
let catPage = 1;
let catSave;
let catListingRequest = 0;

const catForm = (form) => Object.fromEntries(new FormData(form));
function catAmount(amount, code) {
	if (amount == null) return "—";
	if (!Number.isFinite(Number(amount))) return String(amount);
	return code ? currency(Number(amount), code) : catQuantities.format(amount);
}
const catValues = (values) => values.filter(Boolean).join(" · ") || "—";
const catDate = (value) => value?.slice(0, 16).replace("T", " ") || "—";

function catalogRpc(method, data, post = false, module = "catalog") {
	return rpc("retail_management." + module + "." + method + (post ? "" : "?" + new URLSearchParams(data)), post ? {
		method: "POST",
		headers: {
			"Content-Type": "application/json",
			"X-Frappe-CSRF-Token": document.querySelector('meta[name="csrf-token"]').content,
		},
		body: JSON.stringify(data),
	} : {});
}

function catButton(label, action) {
	const button = document.createElement("button");
	button.type = "button";
	button.textContent = label;
	button.addEventListener("click", () => Promise.resolve().then(action).catch(showError));
	return button;
}

function catFillSelect(select, choices, preferred = "") {
	select.replaceChildren(...choices.map(([id, label]) => new Option(label, id)));
	if (choices.some(([id]) => id === preferred)) select.value = preferred;
}

function catGroupOptions(includeArchived = false) {
	let ancestors = [];
	return catOptions.categories.flatMap((row) => {
		ancestors = ancestors.filter((ancestor) => ancestor.rgt > row.lft);
		const label = "  ".repeat(ancestors.length) + row.name + (row.retail_catalog_archived ? " (архив)" : "");
		ancestors.push(row);
		return includeArchived || !row.retail_catalog_archived ? [[row.name, label]] : [];
	});
}

async function catLoadOptions(company = catFilters.elements.company.value) {
	catOptions = await catalogRpc("options", { company });
	const chosen = catForm(catFilters);
	catFillSelect(catFilters.elements.company, catOptions.companies.map((name) => [name, name]), catOptions.company);
	catFillSelect(catFilters.elements.store, [["", "Все точки"], ...catOptions.stores.map((row) =>
		[row.name, row.store_name])], chosen.store);
	catFillSelect(catFilters.elements.price_list, catOptions.prices.map((row) => [row.name, row.name]), chosen.price_list);
	catFillSelect(catFilters.elements.category, [["", "Все категории"], ...catGroupOptions(true)], chosen.category);
	for (const [key, id] of [["size", "catalog-sizes"], ["color", "catalog-colors"]]) {
		catNode(id).replaceChildren(...catOptions.attributes[key].map((value) => new Option(value)));
	}
}

function catCells(table, values) {
	const row = table.insertRow();
	for (const value of values) {
		const cell = row.insertCell();
		if (value instanceof Node) cell.append(value);
		else cell.textContent = value ?? "—";
	}
}

function catImage(url, label) {
	if (!url) return "—";
	const view = catButton("Увеличить фотографию", () => {
		catNode("catalog-full-image").src = url;
		catNode("catalog-image-dialog").showModal();
	});
	view.setAttribute("aria-label", "Увеличить фотографию " + label);
	view.className = "catalog-photo-button";
	const image = document.createElement("img");
	image.src = url;
	image.alt = label;
	image.loading = "lazy";
	image.className = "catalog-thumb";
	view.replaceChildren(image);
	return view;
}

function catCheck(row) {
	const checkbox = document.createElement("input");
	checkbox.type = "checkbox";
	checkbox.setAttribute("aria-label", "Выбрать " + row.name);
	checkbox.checked = catSelected.has(row.name);
	checkbox.addEventListener("change", () => {
		if (checkbox.checked) catSelected.add(row.name);
		else catSelected.delete(row.name);
		catShowSelection();
	});
	return checkbox;
}

function catShowSelection() {
	catNode("catalog-bulk").hidden = catSelected.size === 0;
	catNode("catalog-selection").textContent = `Выбрано: ${catSelected.size}`;
	catNode("catalog-bulk-price").hidden = catFilters.elements.mode.value === "models";
}

function catStatus(row) {
	return row.archived ? "В архиве" : "Действует";
}

async function catList(page = 1) {
	const request = ++catListingRequest;
	const response = await catalogRpc("listing", { ...catForm(catFilters), page });
	if (request !== catListingRequest) return;
	const rows = catNode("catalog-results");
	rows.replaceChildren();
	for (const row of response.rows) {
		const cell = document.createElement("div");
		cell.className = "staff-actions";
		if (row.photo) cell.append(catImage(row.photo, row.item_name));
		cell.append(catButton(row.own_photo ? "Заменить фото" : "Добавить фото", () => pickPhoto(row.name)));
		if (row.own_photo) cell.append(catButton("Удалить фото", () => removePhoto(row.name)));
		catCells(rows, [catCheck(row), cell,
			catButton(row.item_name, () => catOpen(row.name)), row.item_group, row.name, catValues([row.size, row.color]),
			catAmount(row.price, response.currency), catQuantities.format(row.qty), catAmount(row.cost, response.currency), catStatus(row)]);
	}
	catPage = response.page;
	catNode("catalog-empty").hidden = response.rows.length > 0;
	catNode("catalog-page").textContent = "Страница " + catPage;
	catNode("catalog-prev").disabled = catPage <= 1;
	catNode("catalog-next").disabled = !response.next;
	catShowSelection();
}

function catLines(target, lines, empty) {
	target.replaceChildren();
	for (const value of lines.length ? lines : [empty]) {
		const li = document.createElement("li");
		li.textContent = value;
		target.append(li);
	}
}

async function catOpen(sku, variant_page = 1) {
	const { company, price_list } = catForm(catFilters);
	catDetail = await catalogRpc("detail", { company, price_list, sku, variant_page });
	const { item, variants, purchases, retail_history: history, currency: code } = catDetail;
	catNode("catalog-card").hidden = false;
	catNode("catalog-title").textContent = item.item_name;
	catNode("catalog-hero").replaceChildren(catImage(item.photo, item.item_name));
	catNode("catalog-summary").textContent = catValues([item.name, item.item_group, item.brand, item.retail_season,
		catStatus(item), "Создано " + catDate(item.creation), "Изменено " + catDate(item.modified)]);
	const description = new DOMParser().parseFromString(item.description || "", "text/html").body.textContent;
	catNode("catalog-description").textContent = description;
	for (const id of ["catalog-edit", "catalog-variants-add"]) catNode(id).hidden = !item.has_variants;
	for (const id of ["catalog-price", "catalog-barcode", "catalog-purchases", "catalog-repricing", "catalog-generate",
		"catalog-label-link", "catalog-price-link", "catalog-repeat-link"]) catNode(id).hidden = !!item.has_variants;
	const labelContext = { company: catFilters.elements.company.value, sku: item.name };
	for (const [id, extra] of [["catalog-label-link", {}], ["catalog-price-link", { kind: "price" }],
		["catalog-repeat-link", { history: "1" }]]) {
		catNode(id).href = "/retail-labels?" + new URLSearchParams({ ...labelContext, ...extra });
	}
	catNode("catalog-generate").disabled = item.archived;

	catNode("catalog-photo-remove").hidden = !item.own_photo;
	catNode("catalog-state").textContent = item.archived ? "Активировать" : "Архивировать";
	const rows = catNode("catalog-variant-list");
	rows.replaceChildren();
	for (const row of item.has_variants ? variants : [item]) {
		const distribution = document.createElement("ul");
		catLines(distribution, row.stock.map((cell) => cell.store + " · " + catQuantities.format(cell.qty)
			+ " · " + catAmount(cell.cost, code)), "—");
		catCells(rows, [row.name === item.name ? row.item_name : catButton(row.item_name, () => catOpen(row.name)),
			row.name, catValues([row.size, row.color]), catAmount(row.price, code), catQuantities.format(row.qty),
			distribution, catAmount(row.cost, code)]);
	}
	catNode("catalog-variant-pages").hidden = catDetail.variant_count <= 40;
	catNode("catalog-variant-page").textContent = `Страница ${catDetail.variant_page} · Всего вариантов: ${catDetail.variant_count}`;
	catNode("catalog-variant-prev").disabled = catDetail.variant_page <= 1;
	catNode("catalog-variant-next").disabled = !catDetail.variant_next;
	catNode("catalog-last-purchase").textContent = "Последняя фактическая закупочная цена · " + catAmount(purchases[0]?.unit_price, code);
	catNode("catalog-average-cost").textContent = "Средняя учётная стоимость текущего запаса за единицу · "
		+ catAmount(item.average_stock_cost, code);
	catLines(catNode("catalog-purchase-history"), purchases.map((row) =>
		catValues([row.date, row.supplier, row.store, row.document, catQuantities.format(row.qty) + " шт.",
			catAmount(row.unit_price, code) + " за шт.", catAmount(row.amount, code) + " всего"])), "Поступлений нет.");
	catLines(catNode("catalog-price-history"), history.map((row) => catValues([
		catDate(row.time), row.author_name, catAmount(row.old, code) + " → " + catAmount(row.price, code),
	])), "Переоценок нет.");
	catNode("catalog-card").scrollIntoView({ block: "start" });
}

function catField(label, name, { value = "", choices, type = "text", list, required = false } = {}) {
	const wrapper = document.createElement("label");
	wrapper.textContent = label;
	const input = document.createElement(choices ? "select" : type === "textarea" ? "textarea" : "input");
	input.name = name;
	input.setAttribute("aria-label", label);
	input.required = required;
	if (choices) catFillSelect(input, choices, value);
	else {
		if (input instanceof HTMLInputElement) input.type = type;
		input.value = value ?? "";
		input.maxLength = type === "textarea" ? 4000 : 140;
		if (type === "number") { input.min = "0.01"; input.step = "0.01"; }
		if (list) input.setAttribute("list", list);
	}
	wrapper.append(input);
	catFields.append(wrapper);
	return input;
}

function catDialog(title, setup, save) {
	catNode("catalog-dialog-title").textContent = title;
	catNode("catalog-editor-status").textContent = "";
	catFields.replaceChildren();
	catExtra.replaceChildren();
	catSave = save;
	setup();
	catNode("catalog-dialog").showModal();
}

function catModel(edit) {
	const item = edit ? catDetail.item : {};
	catDialog(edit ? "Редактировать модель" : "Добавить модель одежды", () => {
		catField("Название", "label", { value: item.item_name, required: true });
		catField("Категория", "category", { value: item.item_group, choices: catGroupOptions(), required: true });
		catField("Описание", "description", { value: new DOMParser().parseFromString(item.description || "", "text/html").body.textContent, type: "textarea" });
		catField("Бренд", "brand", { value: item.brand });
		catField("Сезон", "season", { value: item.retail_season });
		catField("Прежний артикул", "legacy_sku", { value: item.retail_legacy_sku });
	}, async (data) => {
		const { model } = await catalogRpc("model", { ...data, model: item.name || "" }, true);
		await catList(catPage);
		await catOpen(model);
	});
}

function catCategory(edit) {
	const render = () => {
		catFields.replaceChildren();
		const groups = catGroupOptions(true).filter(([id]) => catOptions.categories.find((row) => row.name === id).parent_item_group);
		const search = edit ? catField("Поиск категории", "search", { type: "search" }) : null;
		const choice = edit ? catField("Категория", "category", { choices: groups }) : null;
		const group = catOptions.categories.find((row) => row.name === choice?.value);
		const label = catField("Название", "label", { value: group?.name, required: true });
		const parent = catField("Родительская категория", "parent", { value: group?.parent_item_group,
			choices: catGroupOptions().filter(([id]) => id !== group?.name), required: true });
		const archived = edit ? catField("Состояние", "archived", { choices: [["0", "Действует"], ["1", "В архиве"]],
			value: group?.retail_catalog_archived ? "1" : "0" }) : null;
		search?.addEventListener("input", () => {
			const query = search.value.trim().toLocaleLowerCase("ru");
			catFillSelect(choice, groups.filter(([id]) => id.toLocaleLowerCase("ru").includes(query)), choice.value);
			if (choice.value) choice.dispatchEvent(new Event("change"));
		});
		choice?.addEventListener("change", () => {
			const row = catOptions.categories.find((item) => item.name === choice.value);
			label.value = row.name;
			catFillSelect(parent, catGroupOptions().filter(([id]) => id !== row.name), row.parent_item_group);
			archived.value = row.retail_catalog_archived ? "1" : "0";
		});
	};
	catDialog(edit ? "Управление категориями" : "Добавить категорию", render, async (data) => {
		if (edit && !data.category) throw new Error("Выберите категорию из результатов поиска.");
		await catalogRpc("category", { label: data.label, parent: data.parent,
			category: data.category || "", archived: data.archived === "1" }, true);
		await catLoadOptions();
		await catList();
	});
}

function catVariants() {
	const model = catDetail.item.name;
	let table;
	catDialog("Создать варианты", () => {
		table = document.createElement("table");
		table.className = "staff-table";
		catCells(table.createTHead(), ["Размер", "Цвет", "Артикул (необязательно)", ""]);
		const rows = table.createTBody();
		const add = () => {
			const size = document.createElement("input");
			size.setAttribute("list", "catalog-sizes");
			size.setAttribute("aria-label", "Размер варианта");
			size.required = true;
			const color = document.createElement("input");
			color.setAttribute("list", "catalog-colors");
			color.setAttribute("aria-label", "Цвет варианта");
			color.required = true;
			const sku = document.createElement("input");
			sku.placeholder = "Автоматически";
			sku.setAttribute("aria-label", "Артикул варианта");
			const remove = catButton("Убрать", () => {
				if (rows.rows.length > 1) remove.closest("tr").remove();
			});
			catCells(rows, [size, color, sku, remove]);
		};
		catExtra.append(table, catButton("Добавить сочетание", add));
		add();
	}, async () => {
		const rows = [...table.tBodies[0].rows].map((row) => {
			const [size, color, sku] = [...row.querySelectorAll("input")].map((input) => input.value.trim());
			return { size, color, sku };
		});
		if (!confirm(`Сохранить сочетания (${rows.length})?\n` + rows.map(
			(row) => catValues([row.size, row.color, row.sku || "автоматический артикул"])
		).join("\n"))) return false;
		await catalogRpc("variants", { model, rows }, true);
		await catList(catPage);
		await catOpen(model);
	});
}

function catPrice(skus) {
	const { company, price_list } = catForm(catFilters);
	if (!price_list) throw new Error("Для организации требуется розничный прайс-лист.");
	catDialog(`Изменить цену · ${skus.length}`, () => catField("Новая цена", "price", { type: "number", required: true }),
		async (data) => {
			if (!confirm(`Установить новую цену для ${skus.length} позиций?`)) return false;
			await catalogRpc("prices", { company, price_list, skus, price: Number(data.price) }, true);
			await catReload();
		});
}

async function catBulk(action, skus, category = "") {
	if (!confirm(`Применить действие к ${skus.length} выбранным позициям?`)) return false;
	await catalogRpc("bulk", { action, skus, category }, true);
	await catReload();
}

async function catReload() {
	catSelected.clear();
	await catList(catPage);
	if (catDetail) await catOpen(catDetail.item.name);
}

catEditor.addEventListener("submit", async (event) => {
	event.preventDefault();
	const save = catEditor.querySelector('[type=submit]');
	save.disabled = true;
	catNode("catalog-editor-status").textContent = "";
	try {
		if (await catSave(catForm(catEditor)) !== false) catNode("catalog-dialog").close();
	} catch (error) {
		catNode("catalog-editor-status").textContent = error.message;
	} finally {
		save.disabled = false;
	}
});
catNode("catalog-editor-close").onclick = () => catNode("catalog-dialog").close();
catNode("catalog-image-close").onclick = () => catNode("catalog-image-dialog").close();
catNode("catalog-add").onclick = () => catModel(false);
catNode("catalog-edit").onclick = () => catModel(true);
catNode("catalog-group-add").onclick = () => catCategory(false);
catNode("catalog-group-edit").onclick = () => catCategory(true);
catNode("catalog-variants-add").onclick = catVariants;
catNode("catalog-variant-prev").onclick = () => catOpen(catDetail.item.name, catDetail.variant_page - 1).catch(showError);
catNode("catalog-variant-next").onclick = () => catOpen(catDetail.item.name, catDetail.variant_page + 1).catch(showError);
catNode("catalog-prev").onclick = () => catList(catPage - 1).catch(showError);
catNode("catalog-next").onclick = () => catList(catPage + 1).catch(showError);
catNode("catalog-bulk-clear").onclick = () => { catSelected.clear(); catList(catPage).catch(showError); };
catNode("catalog-price").onclick = () => { try { catPrice([catDetail.item.name]); } catch (error) { showError(error); } };
catNode("catalog-bulk-price").onclick = () => { try { catPrice([...catSelected]); } catch (error) { showError(error); } };
catNode("catalog-bulk-category").onclick = () => {
	const skus = [...catSelected];
	catDialog(`Изменить категорию · ${skus.length}`, () => catField("Новая категория", "category", { choices: catGroupOptions(), required: true }),
		(data) => catBulk("category", skus, data.category));
};
catNode("catalog-bulk-archive").onclick = () => catBulk("archive", [...catSelected]).catch(showError);
catNode("catalog-bulk-activate").onclick = () => catBulk("activate", [...catSelected]).catch(showError);
catNode("catalog-state").onclick = () => catBulk(catDetail.item.archived ? "activate" : "archive", [catDetail.item.name]).catch(showError);

catNode("catalog-dictionary").onclick = () => catDialog("Размеры и цвета", () => {
	catField("Справочник", "kind", { choices: [["size", "Размеры"], ["color", "Цвета"]] });
	catField("Новое значение", "value", { required: true });
}, async (data) => {
	await catalogRpc("attribute", data, true);
	await catLoadOptions();
});

catNode("catalog-generate").onclick = async () => {
	const sku = catDetail.item.name;
	const company = catFilters.elements.company.value;
	const selection = { scope: "selected", skus: [sku], value: "" };
	try {
		const plan = await catalogRpc("plan", { company, selection }, true, "barcodes");
		const result = await catalogRpc("generate", { company, selection, token: plan.token,
			key: crypto.randomUUID() }, true, "barcodes");
		await catOpen(sku);
		notice.textContent = "Внутренний код " + result.rows[0].code;
		notice.hidden = false;
	} catch (error) {
		showError(error);
	}
};
catNode("catalog-barcode").onclick = () => {
	const sku = catDetail.item.name;
	catDialog("Штрихкоды", () => catField("Один код на строку", "codes", { type: "textarea", value: catDetail.barcodes.join("\n") }),
		async (data) => {
			await catalogRpc("barcodes", { sku, codes: data.codes.split(/\r?\n/).map((code) => code.trim()).filter(Boolean) }, true);
			await catOpen(sku);
		});
};

const catFile = catNode("catalog-photo-file");
function pickPhoto(sku) {
	catFile.dataset.sku = sku;
	catFile.click();
}
catNode("catalog-photo").onclick = () => pickPhoto(catDetail.item.name);
catFile.onchange = async () => {
	const file = catFile.files[0];
	if (!file) return;
	const sku = catFile.dataset.sku;
	const dialog = document.createElement("dialog");
	const title = document.createElement("h2");
	title.textContent = "Фото для " + sku;
	const preview = document.createElement("img");
	preview.style.width = "min(22rem, 70vw)";
	const progress = document.createElement("p");
	const ok = catButton("Сохранить фото", () => dialog.close("save"));
	const cancel = catButton("Отмена", () => dialog.close());
	dialog.append(title, preview, progress, ok, cancel);
	document.body.append(dialog);
	try {
		if (!/\.(jpe?g|png|webp)$/i.test(file.name) || !["image/jpeg","image/png","image/webp"].includes(file.type))
			throw new Error("Выберите JPG, JPEG, PNG или WebP.");
		if (file.size > 5 * 1024 * 1024) throw new Error("Допустимый размер фотографии — 5 МБ.");
		const reader = new FileReader();
		const encoded = await new Promise((resolve, reject) => {
			reader.onload = () => resolve(reader.result.split(",")[1]);
			reader.onerror = () => reject(new Error("Не удалось прочитать фотографию."));
			reader.readAsDataURL(file);
		});
		preview.src = "data:" + file.type + ";base64," + encoded;
		await preview.decode();
		dialog.showModal();
		await new Promise(resolve => dialog.addEventListener("close",resolve,{once:true}));
		if (dialog.returnValue !== "save") return;
		ok.hidden = cancel.hidden = true;
		progress.textContent = "Загружаем фото…";
		dialog.oncancel = e => e.preventDefault();
		dialog.showModal();
		await catalogRpc("photo", { sku, image: encoded }, true);
		await catReload();
	} catch (error) {
		showError(error);
	} finally {
		dialog.remove();
		catFile.value = "";
	}
};
catNode("catalog-photo-remove").onclick = () => removePhoto(catDetail.item.name);
async function removePhoto(sku) {
	if (!confirm("Удалить фотографию для " + sku + "?")) return;
	try {
		await catalogRpc("photo", { sku, image: null }, true);
		await catReload();
	} catch (error) { showError(error); }
};

catFilters.onsubmit = (event) => { event.preventDefault(); catSelected.clear(); catList().catch(showError); };
catFilters.elements.company.onchange = async () => {
	catSelected.clear();
	catDetail = null;
	catNode("catalog-card").hidden = true;
	try { await catLoadOptions(); await catList(); } catch (error) { showError(error); }
};
catFilters.elements.mode.onchange = () => { catSelected.clear(); catList().catch(showError); };
catFilters.elements.price_list.onchange = () => catReload().catch(showError);
catLoadOptions().then(() => {
	for (const id of ["catalog-add", "catalog-group-add", "catalog-group-edit", "catalog-dictionary", "catalog-apply"]) {
		catNode(id).disabled = false;
	}
	return catList();
}).catch(showError);
