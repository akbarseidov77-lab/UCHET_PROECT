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

	function node(tag, text, attrs = {}) {
		const el = document.createElement(tag);
		if (text !== null) el.textContent = text;
		for (const [key, value] of Object.entries(attrs)) el.setAttribute(key, value);
		return el;
	}
	function task(action) {
		pending = pending.then(async () => {
			notice.hidden = true;
			try { await action(); } catch (error) { showError(error); }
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
		quantity.value = selected.get(row.name)?.copies ?? Math.max(1, row.default_copies ?? 1);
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
			button($("kind").value === "price" ? "Напечатать ценник" : "Напечатать этикетку", () =>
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
					row.owner, row.receipt, row.kind === "price" ? "Ценник" : "Этикетка", row.template_name, row.copies])));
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
		pageControls();
	}
	async function preview(job) {
		const company = setup.company;
		const result = await request("labels.details", { company, job });
		const url = "/api/method/retail_management.labels.pdf?" + new URLSearchParams({ company, job });
		const content = node("div", null);
		content.append(node("p", "Тираж " + result.copies + " экз." + (result.receipt ? " · " + result.receipt : "")));
		if (result.rows.some((row) => row.price === null)) content.append(node("p",
			"Для некоторых товаров отсутствует действующая розничная цена."));
		content.append(table(["Артикул", "Штрихкод", "Цена на момент формирования", "Тираж", "Повторная печать"],
			result.rows.map((row) => [row.sku, row.code, money(row.price, result.currency), row.copies,
				button("Повторить одну", async () => {
					const repeat = await request("labels.repeat_one", { company, job, sku: row.sku }, true, true);
					await preview(repeat.job);
				})])));
		content.append(node("p", "Первый лист задания"),
			node("img", null, { class: "labels-proof", alt: "Первый лист задания печати",
				src: "/api/method/retail_management.labels.preview?" + new URLSearchParams({ company, job }) }));
		const link = node("a", "Открыть PDF для печати", { href: url, target: "_blank", rel: "noopener" });
		show("Предварительный просмотр", content, [link]);
	}
	async function prepare(items) {
		if (items.some((row) => !Number.isInteger(row.copies) || row.copies <= 0)) {
			throw new Error("Укажите целый положительный тираж.");
		}
		const receipt = filter.elements.receipt.value.trim();
		const result = await request("labels.prepare", { ...context(), receipt, items, settings: styleValue(),
			kind: $("kind").value }, true, true);
		await preview(result.job);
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
		if (!selected.size) throw new Error("Выберите позиции и тираж.");
		return prepare([...selected.values()]);
	});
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
