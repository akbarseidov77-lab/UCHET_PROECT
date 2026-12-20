(() => {
	const $ = (id) => document.getElementById("labels-" + id);
	const filter = $("filter");
	const style = $("style");
	const dialog = $("dialog");
	const params = new URLSearchParams(location.search);
	const selected = new Map();
	const remembered = new Map();
	let directSku = params.get("sku") || "";
	let setup, listing, page = 1, view = params.get("history") ? "history" : "items";
	let pending = Promise.resolve();
	const kinds = {label: "Линейная этикетка", price: "Ценник со штрихкодом", plain_price: "Обычный ценник",
		matrix: "Data Matrix + Code 128", marked: "Маркировка"};

	function node(tag, text, attrs = {}) {
		const el = document.createElement(tag);
		if (text !== null) el.textContent = text;
		for (const [key, value] of Object.entries(attrs)) el.setAttribute(key, value);
		return el;
	}
	function task(action) {
		pending = pending.then(async () => {
			notice.hidden = true;
			$("dialog-error").hidden = true;
			try {
				await action();
			} catch (error) {
				if (dialog.open) {
					$("dialog-error").textContent = error instanceof TypeError ? "Нет связи с сервером." : error.message;
					$("dialog-error").hidden = false;
				} else showError(error);
			}
		});
		return pending;
	}
	function button(text, action) {
		const el = node("button", text, { type: "button" });
		el.onclick = () => task(action);
		return el;
	}
	function info(text) {
		$("status").textContent = text;
	}
	function select(el, values, empty = null) {
		el.replaceChildren();
		if (empty !== null) el.append(node("option", empty, { value: "" }));
		for (const [value, title] of values) el.append(node("option", title, { value }));
	}
	function request(method, data, write = false, keyed = false) {
		let fingerprint;
		if (keyed) {
			fingerprint = method + JSON.stringify(data);
			if (!remembered.has(fingerprint)) remembered.set(fingerprint, crypto.randomUUID());
			data = { ...data, key: remembered.get(fingerprint) };
		}
		return rpc("retail_management." + method + (write ? "" : "?" + new URLSearchParams(data)), write ? {
			method: "POST", headers: { "Content-Type": "application/json",
				"X-Frappe-CSRF-Token": document.querySelector('meta[name="csrf-token"]').content },
			body: JSON.stringify(data),
		} : {}).then((result) => {
			if (fingerprint) remembered.delete(fingerprint);
			return result;
		});
	}
	function table(headers, rows) {
		const wrapper = node("div", null, { class: "staff-scroll" });
		if (!rows.length) {
			wrapper.append(node("p", "Записей нет."));
			return wrapper;
		}
		const t = node("table", null, { class: "staff-table" });
		const head = t.createTHead().insertRow();
		for (const label of headers) head.append(node("th", label, { scope: "col" }));
		const content = t.createTBody();
		for (const row of rows) {
			const tr = content.insertRow();
			for (const value of row) {
				const td = tr.insertCell();
				if (value instanceof Node) td.append(value);
				else td.textContent = value ?? "—";
			}
		}
		wrapper.append(t);
		return wrapper;
	}
	function show(title, content, actions = []) {
		$("dialog-title").textContent = title;
		$("dialog-body").replaceChildren(content);
		$("dialog-actions").replaceChildren(...actions, button("Закрыть", () => dialog.close()));
		if (!dialog.open) dialog.showModal();
	}
	function pageControls() {
		$("page").hidden = page === 1 && !listing.next;
		$("page-number").textContent = "Страница " + page;
		$("back").disabled = page <= 1;
		$("next").disabled = !listing.next;
	}
	function money(value, code = setup.currency) {
		return value === null ? "Цена не задана" : currency(value, code);
	}
	function context() {
		return { company: setup.company, store: filter.elements.store.value };
	}
	function styleValue() {
		if (!style.reportValidity()) throw new Error("Проверьте размеры и поля печати.");
		return Object.fromEntries([...style.elements].filter((el) => el.name).map((el) =>
			[el.name, el.type === "checkbox" ? el.checked : el.type === "number" ? el.valueAsNumber : el.value.trim()]));
	}
	function customFields() {
		for (const el of style.querySelectorAll("[data-custom]")) el.hidden = style.elements.template.value !== "custom";
	}
	async function options(company) {
		setup = await request("labels.options", { company });
		select(filter.elements.company, setup.companies.map((name) => [name, name]));
		filter.elements.company.value = setup.company;
		select(filter.elements.store, setup.stores.map((row) => [row.name, row.store_name]), "Все точки");
		select(filter.elements.category, setup.categories.map((name) => [name, name]), "Все категории");
		for (const [key, value] of Object.entries(setup.settings)) {
			const el = style.elements[key];
			if (el.type === "checkbox") el.checked = value;
			else el.value = value;
		}
		customFields();
		$("kind").querySelector('[value="marked"]').hidden = !setup.can_mark;
		$("artwork").hidden = !setup.can_mark;
		if (!setup.can_mark && $("kind").value === "marked") $("kind").value = "label";
	}
	function selectionInfo() {
		const defaultQty = listing.receipt_copies;
		const picked = [...selected.values()].reduce((n, row) => n + (row.copies || 0), 0);
		info((defaultQty === null || defaultQty === undefined ? "" : "По поступлению " + defaultQty + " шт. · ") +
			"Выбрано " + selected.size + " SKU · Тираж " + picked);
	}
	async function generate(selection) {
		const company = setup.company;
		const plan = await request("barcodes.plan", { company, selection }, true);
		show("Подтвердите генерацию", node("p", "Товаров " + plan.total + " · Уже имеют коды " + plan.with_codes +
			" · Требуется внутренних кодов " + plan.missing), [button("Сгенерировать", async () => {
			const done = await request("barcodes.generate", { company, selection, token: plan.token }, true, true);
			dialog.close();
			await load();
			info(done.rows.length === 1 ? "Внутренний код " + done.rows[0].code :
				"Обработано " + done.rows.length + " SKU · Новых кодов " + done.rows.filter((row) => row.created).length);
		})]);
	}
	function supplier(row) {
		const form = node("form", null, { class: "staff-fields" });
		const input = node("input", null, { type: "text", required: "", maxlength: 60, "aria-label": "Код поставщика" });
		const fmt = node("select", null, { "aria-label": "Формат кода" });
		select(fmt, ["EAN-13", "EAN-8", "UPC-A", "UPC-E", "Code 128"].map((value) => [value, value]));
		const preferred = node("input", null, { type: "checkbox" });
		const label = node("label", "Предпочтительный для печати ");
		label.append(preferred);
		form.append(input, fmt, label);
		show("Код поставщика · " + row.name, form, [button("Сохранить код", async () => {
			if (!form.reportValidity()) return;
			await request("barcodes.supplier_code", { company: setup.company, sku: row.name, code: input.value.trim(),
				format: fmt.value, preferred: preferred.checked }, true);
			dialog.close();
			await load();
		})]);
	}
	function itemRow(row) {
		const quantity = node("input", null, { type: "number", min: 1, max: setup.max_copies,
			"aria-label": "Тираж " + row.name });
		const checkbox = node("input", null, { type: "checkbox", "aria-label": "Выбрать " + row.name });
		const code = node("select", null, { "aria-label": "Код печати " + row.name });
		select(code, row.codes.filter((entry) => entry.format).map((entry) => [entry.code, entry.code]), "Предпочтительный");
		quantity.value = selected.get(row.name)?.copies ?? (row.default_copies ?? 1);
		checkbox.checked = selected.has(row.name);
		code.value = selected.get(row.name)?.code ?? "";
		const entry = () => ({ sku: row.name, copies: quantity.valueAsNumber, code: code.value });
		function update() {
			if (checkbox.checked) selected.set(row.name, entry());
			else selected.delete(row.name);
			selectionInfo();
		}
		checkbox.onchange = update;
		quantity.oninput = update;
		code.onchange = update;
		const qty = node("div", null, { class: "labels-copies" });
		qty.append(checkbox, quantity);
		const product = node("div", row.item_name);
		if (row.photo?.startsWith("/files/")) {
			product.prepend(node("img", null, { src: row.photo, alt: "Фото товара", class: "catalog-thumb" }));
		}
		const actions = node("div", null, { class: "staff-actions" });
		actions.append(button("Сгенерировать штрихкод", () => generate({ scope: "selected", skus: [row.name], value: "" })),
			button("Код поставщика", () => supplier(row)),
			button(["price", "plain_price"].includes($("kind").value) ? "Напечатать ценник" : "Напечатать этикетку", () =>
				prepare([entry()])));
		if (row.codes.length > 1) actions.append(button("Предпочесть выбранный код", async () => {
			if (!code.value) throw new Error("Выберите код печати в строке.");
			await request("barcodes.choose_code", { company: setup.company, sku: row.name, code: code.value }, true);
			await load();
		}));
		const internal = row.codes.find((entry) => entry.internal);
		return [product, row.name, [row.size, row.color].filter(Boolean).join(" / "), money(row.price),
			internal?.code, row.codes.filter((entry) => !entry.internal).map((entry) => entry.code).join(", ") || "—",
			row.preferred?.code ?? "Нет кода печати", row.received === undefined ? "—" :
				row.received + (row.returned ? " · Возврат " + row.returned : ""), code, qty, actions];
	}
	async function load() {
		if (view === "history") {
			listing = await request("labels.history", { company: setup.company, page });
			$("body").replaceChildren(table(["Сформировано", "Пользователь", "Поступление", "Вид", "Макет", "Тираж"],
				listing.rows.map((row) => [button(row.creation, () => preview(row.name)),
					row.owner, row.receipt, kinds[row.kind] || row.kind, row.template_name, row.copies])));
			info("Сформированные PDF. Факт физической печати не фиксируется.");
			$("receipt").hidden = true;
		} else {
			const requestFields = Object.fromEntries([...new FormData(filter)].map(([key, value]) => [key, value.trim()]));
			listing = await request("labels.items", { ...requestFields, sku: directSku, page });
			if (listing.store) filter.elements.store.value = listing.store;
			$("receipt").hidden = listing.receipt_copies === null;
			$("body").replaceChildren(table(["Товар", "Артикул", "Размер / цвет", "Розничная цена", "Внутренний код",
				"Коды поставщиков", "Код по умолчанию", "Поступило", "Код для печати", "Тираж", "Действия"],
			listing.rows.map(itemRow)));
			selectionInfo();
		}
		$("history").textContent = view === "history" ? "Вернуться к товарам" : "Журнал заданий";
		for (const btn of [$("prepare"), $("generate")]) btn.hidden = view === "history";
		$("bulk").hidden = view === "history" || $("kind").value === "marked";
		$("import").hidden = view === "history" || !setup.can_mark;
		pageControls();
	}
	async function preview(job, run) {
		const company = setup.company;
		const result = await request("labels.details", { company, job });
		const url = "/api/method/retail_management.labels.pdf?" + new URLSearchParams({ company, job });
		const content = node("div", null);
		content.append(node("p", "Тираж " + result.copies + " экз." + (result.receipt ? " · " + result.receipt : "")));
		if (result.rows.some((row) => row.price === null)) content.append(node("p",
			"Для некоторых товаров отсутствует действующая розничная цена."));
		if (run?.length > 1) {
			const links = node("div", null, {class: "catalog-actions"});
			run.forEach((part, index) => links.append(button("Часть " + (index + 1) + " · " + part.copies + " шт.",
				() => preview(part.job, run))));
			content.append(links);
		}
		content.append(table(["Артикул", "Линейный код", "Data Matrix или экземпляр", "Цена на момент формирования", "Тираж", "Повторная печать"],
			result.rows.map((row) => [row.sku, row.code, row.matrix || (row.unit ? row.gtin + " · " + row.serial : null), money(row.price, result.currency), row.copies,
				button("Повторить одну", async () => {
					const repeat = await request("labels.repeat_one", { company, job, sku: row.sku, ...(row.unit ? {unit: row.unit} : {}) }, true, true);
					await preview(repeat.job);
				})])));
		content.append(node("p", "Первый лист задания"),
			node("img", null, { class: "labels-proof", alt: "Первый лист задания печати",
				src: "/api/method/retail_management.labels.preview?" + new URLSearchParams({ company, job }) }));
		const link = node("a", "Открыть PDF для печати", { href: url, target: "_blank", rel: "noopener" });
		const download = node("a", "Скачать PDF", {href: url, download: "labels-" + job + ".pdf"});
		show("Предварительный просмотр", content, [link, download]);
	}
	async function prepare(items, extra = {}) {
		if ($("kind").value === "marked" && !extra.units) return markedPicker(items.length === 1 ? items[0].sku : "");
		if (items.some((row) => !Number.isInteger(row.copies) || row.copies <= 0)) {
			throw new Error("Укажите целый положительный тираж.");
		}
		const receipt = filter.elements.receipt.value.trim();
		const result = await request("labels.prepare", { ...context(), receipt, items, settings: styleValue(),
			kind: $("kind").value, ...extra }, true, true);
		await preview(result.job, result.jobs);
	}
	function field(label, input) {
		const wrapper = node("label", label + " ");
		wrapper.append(input);
		return wrapper;
	}
	function bulkPicker() {
		if (!context().store) throw new Error("Выберите торговую точку.");
		const scope = node("select", null);
		select(scope, [["stock", "Весь остаток точки"], ["model", "Варианты модели"], ["category", "Категория"]]);
		const value = node("input", null, {maxlength: 140});
		scope.onchange = () => {
			value.disabled = scope.value === "stock";
			value.value = filter.elements[scope.value]?.value || "";
		};
		if (filter.elements.model.value) scope.value = "model";
		else if (filter.elements.category.value) scope.value = "category";
		scope.onchange();
		const content = node("div", null, {class: "staff-fields"});
		content.append(field("Область", scope), field("Модель или категория", value),
			node("p", "Тираж будет рассчитан по фактическим остаткам всех товаров в отборе."));
		show("Печать по остатку", content, [button("Сформировать PDF", () =>
			prepare([], {bulk: {scope: scope.value, value: value.value.trim()}}))]);
	}
	async function markedPicker(sku) {
		const point = context();
		if (!point.store) throw new Error("Выберите торговую точку.");
		const receipt = filter.elements.receipt.value.trim();
		const picked = new Set();
		async function browse(unitPage = 1) {
			const data = await request("label_codes.units", {...point, sku, receipt, page: unitPage});
			const content = node("div", null);
			const count = node("p", "Выбрано " + picked.size + " экземпляров");
			const rows = data.rows.map(row => {
				const check = node("input", null, {type: "checkbox", "aria-label": row.sku + " " + row.serial});
				check.checked = picked.has(row.name);
				check.onchange = () => {
					if (check.checked) picked.add(row.name);
					else picked.delete(row.name);
					count.textContent = "Выбрано " + picked.size + " экземпляров";
				};
				return [check, row.sku, row.gtin, row.serial, row.receipt];
			});
			content.append(count, table(["Выбрать", "Артикул", "GTIN", "Серия", "Поступление"], rows));
			if (unitPage > 1) content.append(button("Назад", () => browse(unitPage - 1)));
			if (data.next) content.append(button("Далее", () => browse(unitPage + 1)));
			show("Экземпляры с маркировкой", content, [button("Сформировать PDF", () => prepare([], {units: [...picked]}))]);
		}
		await browse();
	}
	function fileBase64(file, maxSize) {
		if (!file || !file.size || file.size > maxSize) throw new Error("Выберите файл допустимого размера.");
		return new Promise((resolve, reject) => {
			const reader = new FileReader();
			reader.onload = () => resolve(reader.result.split(",")[1]);
			reader.onerror = () => reject(new Error("Не удалось прочитать файл."));
			reader.readAsDataURL(file);
		});
	}
	function logoDialog(kind) {
		const file = node("input", null, {type: "file", accept: "image/png,image/jpeg,image/webp"});
		const content = field("PNG, JPEG или WebP до 2 МБ", file);
		const save = async image => {
			await request("label_codes.save_logo", {company: setup.company, kind, image}, true);
			dialog.close(); info(image ? "Эмблема сохранена." : "Эмблема удалена.");
		};
		show(kind === "shop" ? "Эмблема магазина" : "Эмблема «Честный знак»", content, [
			button("Загрузить", async () => save(await fileBase64(file.files[0], 2000000))),
			button("Удалить загруженную эмблему", () => {
				if (confirm("Удалить эмблему для новых заданий?")) return save(null);
			}),
		]);
	}
	function importDialog() {
		if (!context().store) throw new Error("Выберите торговую точку для импорта.");
		const sku = node("input", null, {maxlength: 140});
		sku.value = directSku || ([...selected.keys()].length === 1 ? [...selected.keys()][0] : "");
		const book = node("input", null, {type: "file", accept: ".txt,.json"});
		const confirmation = node("input", null, {type: "checkbox"});
		const content = node("div", null, {class: "staff-fields"});
		content.append(field("Артикул экземпляров", sku), field("Файл TXT или JSON", book),
			field("Коды получены из доверенного источника и относятся к этому артикулу", confirmation),
			node("p", "TXT содержит по одному коду на строку с исходными разделителями GS. JSON содержит массив исходных строк."));
		show("Импорт полученных кодов маркировки", content, [button("Импортировать", async () => {
			const file = book.files[0];
			if (!file || file.size > 150000 || !confirmation.checked || !sku.value.trim())
				throw new Error("Укажите артикул, выберите файл и подтвердите происхождение кодов.");
			const source = await file.text();
			const raw = file.name.toLowerCase().endsWith(".json") ? JSON.parse(source) :
				source.split(/\r?\n/).filter(line => line.length);
			if (!Array.isArray(raw) || raw.some(value => typeof value !== "string" || /[^\x1d\x21-\x7e]/.test(value)))
				throw new Error("В файле нужны исходные строки GS1 с разделителями GS.");
			const result = await request("label_codes.import_units", {...context(), sku: sku.value.trim(),
				receipt: filter.elements.receipt.value.trim(), codes: raw.map(value => btoa(value)), confirmed: true}, true);
			dialog.close();
			$("kind").value = "marked";
			await load();
			info("Добавлено " + result.inserted + " · Совпало " + result.unchanged);
		})]);
	}
	filter.onsubmit = (event) => {
		event.preventDefault();
		task(async () => {
			directSku = "";
			view = "items";
			page = 1;
			selected.clear();
			await load();
		});
	};
	filter.elements.company.onchange = () => task(async () => {
		await options(filter.elements.company.value);
		selected.clear(); directSku = ""; filter.elements.receipt.value = ""; page = 1;
		await load();
	});
	style.elements.template.onchange = customFields;
	style.onsubmit = (event) => {
		event.preventDefault();
		task(async () => {
			await request("labels.save_settings", { company: setup.company, settings: styleValue() }, true);
			info("Настройки печати сохранены.");
		});
	};
	$("suffix").value = RetailScanner.suffix();
	$("suffix").onchange = () => RetailScanner.setSuffix($("suffix").value);
	$("kind").onchange = () => task(load);
	$("prepare").onclick = () => task(() => {
		if ($("kind").value === "marked") return markedPicker(selected.size === 1 ? [...selected.keys()][0] : directSku);
		if (!selected.size) throw new Error("Выберите позиции и тираж.");
		return prepare([...selected.values()]);
	});
	$("bulk").onclick = () => task(bulkPicker);
	$("import").onclick = () => task(importDialog);
	$("shop-logo").onclick = () => task(() => logoDialog("shop"));
	$("mark-logo").onclick = () => task(() => logoDialog("mark"));
	$("receipt").onclick = () => task(() => prepare([]));
	$("generate").onclick = () => task(() => {
		const box = node("div", null, { class: "staff-fields" });
		const scope = node("select", null, { "aria-label": "Область генерации" });
		select(scope, [["selected", "Отмеченные товары"], ["model", "Варианты модели"],
			["category", "Категория"], ["receipt", "Поступление"]]);
		const value = node("input", null, { type: "text", maxlength: 140, "aria-label": "Модель, категория или поступление" });
		scope.onchange = () => {
			value.value = filter.elements[scope.value]?.value ?? "";
			value.hidden = scope.value === "selected";
		};
		scope.onchange();
		box.append(scope, value);
		show("Массовая генерация", box, [button("Проверить состав",
			() => generate({ scope: scope.value, skus: scope.value === "selected" ? [...selected.keys()] : [],
				value: value.value.trim() }))]);
	});
	$("history").onclick = () => task(async () => {
		view = view === "items" ? "history" : "items"; page = 1; await load();
	});
	$("back").onclick = () => task(async () => { page--; await load(); });
	$("next").onclick = () => task(async () => { page++; await load(); });
	task(async () => {
		await options(params.get("company") || "");
		filter.elements.receipt.value = params.get("receipt") || "";
		$("kind").value = params.get("kind") === "price" ? "price" : "label";
		await load();
	});
})();
