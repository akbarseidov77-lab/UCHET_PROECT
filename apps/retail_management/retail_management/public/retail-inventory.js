(() => {
	const $ = (id) => document.getElementById("inv-" + id);
	const body = $("body");
	const filters = $("filters");
	const dialog = $("dialog");
	const keys = new Map();
	const headings = Object.fromEntries([...$("nav").querySelectorAll("button")].map(
		(item) => [item.dataset.view, item.textContent],
	));
	const bands = ["0–30", "31–60", "61–90", "91–180", "181+", "unknown"];
	const scopes = { full: "Весь склад", category: "Категория", selected: "Выбранные артикулы" };
	const number = new Intl.NumberFormat("ru-RU");
	let conf;
	let view;
	let page = 1;
	let refreshed;
	let activeCount;
	let pending = Promise.resolve();

	function node(tag, text, attrs = {}) {
		const n = document.createElement(tag);
		if (text !== null) n.textContent = text;
		for (const [attr, value] of Object.entries(attrs)) n.setAttribute(attr, value);
		return n;
	}
	function task(action) {
		pending = pending.then(async () => {
			notice.hidden = true;
			try {
				await action();
			} catch (error) {
				showError(error);
			}
		});
		return pending;
	}

	function button(label, action) {
		const el = node("button", label, { type: "button" });
		el.addEventListener("click", () => task(action));
		return el;
	}
	function table(headers, rows) {
		const wrapper = node("div", null, { class: "staff-scroll" });
		if (!rows.length) {
			wrapper.append(node("p", "Записей нет."));
			return wrapper;
		}
		const list = node("table", null, { class: "staff-table" });
		const head = list.createTHead().insertRow();
		for (const title of headers) head.append(node("th", title, { scope: "col" }));
		const content = list.createTBody();
		for (const row of rows) {
			const tr = content.insertRow();
			for (const cell of row) {
				const td = tr.insertCell();
				if (cell instanceof Node) td.append(cell);
				else td.textContent = cell ?? "—";
			}
		}
		wrapper.append(list);
		return wrapper;
	}
	function optionList(el, entries, empty) {
		el.replaceChildren();
		if (empty !== undefined) el.append(node("option", empty, { value: "" }));
		for (const [id, label] of entries) el.append(node("option", label, { value: id }));
	}
	function input(name, type = "text", value = "", attrs = {}) {
		const field = node("input", null, { name, type, ...attrs });
		field.value = value ?? "";
		return field;
	}
	function field(label, control) {
		const el = node("label", label);
		el.append(control);
		return el;
	}
	function form(action) {
		const el = node("form", null, { class: "staff-fields" });
		if (action) el.addEventListener("submit", (event) => {
			event.preventDefault();
			task(() => action(el));
		});
		return el;
	}
	function numeric(name, value = "", attrs = {}) {
		return input(name, "number", value, { min: 0, step: 1, ...attrs });
	}
	function money(value) {
		return value === null || value === undefined ? "—" : currency(value, conf.currency);
	}
	function label(store) {
		return conf.stores.find((item) => item.name === store)?.store_name ?? store;
	}
	function message(text) {
		notice.textContent = text;
		notice.hidden = false;
	}
	function params() {
		return { company: conf.company, store: $("store").value };
	}
	function get(method, query, module = "inventory_views") {
		return rpc("retail_management." + module + "." + method + "?" + new URLSearchParams(query));
	}
	function post(method, payload, module = "inventory", keyed = false) {
		if (keyed) {
			const fingerprint = method + JSON.stringify(payload);
			if (!keys.has(fingerprint)) keys.set(fingerprint, crypto.randomUUID());
			payload = { ...payload, key: keys.get(fingerprint) };
		}
		return rpc("retail_management." + module + "." + method, {
			method: "POST",
			headers: {
				"Content-Type": "application/json",
				"X-Frappe-CSRF-Token": document.querySelector('meta[name="csrf-token"]').content,
			},
			body: JSON.stringify(payload),
		});
	}
	const scan = RetailScanner.bind($("scan-code"), (code, name) => task(async () => {
		if (!activeCount || activeCount.name !== name) throw new Error("Черновик изменился. Повторите сканирование.");
		await activeCount.save({ scan: code }, true);
	}), { capture: () => activeCount?.name, onError: showError, serial: false });
	$("scan-form").onsubmit = (event) => { event.preventDefault(); scan(); };

	function confirm(title, contents, label, action) {
		$("dialog-title").textContent = title;
		$("dialog-body").replaceChildren(contents);
		$("confirm").hidden = !action;
		$("confirm").textContent = label ?? "";
		$("confirm").onclick = action ? () => task(action) : null;
		if (!dialog.open) dialog.showModal();
	}
	$("close").onclick = () => dialog.close();

	function product(row) {
		const el = node("div", row.item_name ?? row.name);
		if (row.photo?.startsWith("/files/")) {
			el.prepend(node("img", null, { class: "catalog-thumb", src: row.photo, alt: "Фото товара" }));
		}
		return el;
	}
	async function settings(company) {
		conf = await get("options", { company }, "inventory");
		optionList($("company"), conf.companies.map((name) => [name, name]));
		$("company").value = conf.company;
		optionList($("store"), conf.stores.map((item) => [item.name, item.store_name]), "Все точки");
		optionList($("category"), conf.categories.map((name) => [name, name]), "Все");
	}
	function setPage(result) {
		$("pages").hidden = page === 1 && !result.next;
		$("page").textContent = "Страница " + page;
		$("prev").disabled = page === 1;
		$("next").disabled = !result.next;
	}
	function minima() {
		const el = form(async (f) => {
			const { sku, minimum } = f.elements;
			await post("set_minimum", { ...params(), sku: sku.value.trim(),
				minimum: minimum.value === "" ? null : Number(minimum.value) }, "inventory_views");
			await change("low");
			message("Порог сохранён.");
		});
		el.append(field("Артикул", input("sku", "text", "", { required: "" })),
			field("Порог (пусто — удалить)", numeric("minimum", "", { min: 1 })),
			node("button", "Сохранить порог"));
		return el;
	}
	async function balances() {
		const query = Object.fromEntries(new FormData(filters));
		const result = await get("balances", { ...params(), ...query, page,
			availability: view === "low" ? "low" : query.availability });
		body.replaceChildren();
		if (view === "low") {
			body.append(params().store ? minima() : node("p", "Выберите точку, чтобы изменить порог по артикулу."));
		}
		if (result.summary) {
			const values = (title, data) => [title, data.qty, data.sku, money(data.cost), money(data.retail),
				data.absent, data.low, data.unpriced];
			body.append(table(["Точка", "Единиц", "SKU в наличии", "Учётная стоимость",
				"Розничная оценка", "Отсутствуют", "Ниже порога", "Без цены"],
			[values("Все точки", result.summary.business), ...Object.entries(result.summary.stores)
				.filter(([store]) => !params().store || store === params().store)
				.map(([store, data]) => values(label(store), data))]));
			if (result.summary.business.unpriced) {
				body.append(node("p", "Розничная оценка неполная. Для части товаров отсутствует цена."));
			}
		}
		body.append(table(["Товар", "Модель", "Категория", "Артикул", "Размер / цвет", "Точка",
			"Остаток", "Доступно", "Ср. учётная", "Учётная стоимость", "Розничная цена", "Розничная оценка", "Порог"],
		result.rows.map((row) => [product(row), row.variant_of, row.item_group, row.name,
			[row.size, row.color].filter(Boolean).join(" / "), row.store_name, row.actual_qty, row.available,
			money(row.average_stock_cost), money(row.stock_value), money(row.selling_rate),
			money(row.selling_value), row.minimum])));
		setPage(result);
	}
	async function voucher(type, name) {
		const data = await get("voucher", { company: conf.company, type, name });
		const content = node("div", null);
		content.append(node("p", [data.type, data.owner, data.remarks].filter(Boolean).join(" · ")),
			table(["Склад", "Артикул", "Количество", "Изменение стоимости"], data.rows.map((row) =>
				[row.warehouse, row.item_code, row.actual_qty, money(row.stock_value_difference)])));
		if (data.native) content.append(node("a", "Открыть в ERPNext", {
			href: "/app/" + data.native + "/" + encodeURIComponent(name),
		}));
		confirm(name, content);
	}
	async function movements() {
		const result = await get("movements", { ...params(), query: filters.elements.query.value.trim(), page });
		body.replaceChildren(table(["Дата и время", "Товар / артикул", "Операция", "Приход", "Расход", "После",
			"Точка", "Изменение стоимости", "Документ", "Автор"], result.rows.map((row) => [
			row.posting_datetime, row.item_name + " · " + row.item_code, row.kind, row.receipt, row.issue,
			row.qty_after_transaction, row.store_name, money(row.stock_value_difference),
			row.has_document ? button(row.voucher_no, () => voucher(row.voucher_type, row.voucher_no)) : row.voucher_no,
			row.owner])));
		setPage(result);
	}
	async function ageing() {
		const result = await get("ageing", { ...params(), query: filters.elements.query.value.trim(), page });
		const uiBands = [...bands.slice(0, -1), "Неизвестно"];
		body.replaceChildren(table(["Товар / артикул", "Точка", ...uiBands, "В системе, дней"],
			result.rows.map((row) => [row.item_name + " · " + row.name, row.store_name,
				...bands.map((band) => {
					const cell = row.bands[band];
					return cell.qty ? number.format(cell.qty) + " шт. · " + money(cell.value) : "—";
				}), row.system_days ? [...new Set(row.system_days)].join("–") :
					row.reconciled ? "—" : "Возраст по проводкам не подтверждён"])));
		setPage(result);
	}
	function picker(onPick) {
		const results = node("div", null);
		const search = form(async (f) => {
			const { rows } = await get("products", { company: conf.company, query: f.elements.query.value.trim() });
			if (!rows.length) results.replaceChildren(node("p", "Товар не найден."));
			else results.replaceChildren(...rows.map((row) => button(row.item_name + " · " + row.name,
				() => onPick(row.name))));
		});
		search.append(field("Название, артикул или штрихкод", input("query", "search", "", { required: "" })),
			node("button", "Найти товар"));
		const block = node("div", null);
		block.append(search, results);
		return block;
	}
	function selectedStore() {
		if (!params().store) {
			message("Выберите торговую точку.");
			return false;
		}
		return true;
	}
	function renderOpening() {
		const group = node("div", null);
		const formEl = form(async (f) => {
			if (!selectedStore()) return;
			const layers = [...group.children].map((row) => ({
				qty: Number(row.querySelector('[name="qty"]').value),
				rate: Number(row.querySelector('[name="rate"]').value),
				original_date: row.querySelector('[name="original"]').value,
			}));
			const data = { ...params(), sku: f.elements.sku.value.trim(), date: f.elements.date.value,
				comment: f.elements.comment.value.trim(), layers };
			const total = layers.reduce((sum, layer) => sum + layer.qty * layer.rate, 0);
			const qty = layers.reduce((sum, layer) => sum + layer.qty, 0);
			confirm("Подтвердите ввод начального остатка", node("p",
				data.sku + " · " + label(data.store) + " · " + qty + " шт. · " + money(total)),
			"Провести начальный остаток", async () => {
				const result = await post("opening", data, "inventory", true);
				dialog.close();
				message("Проведено " + result.documents.join(", ") + " · " + money(result.value));
			});
		});
		function appendLayer() {
			const line = node("div", null, { class: "staff-fields" });
			line.append(field("Количество", numeric("qty", "", { min: 1, required: "" })),
				field("Учётная цена единицы", numeric("rate", "", { min: 0.01, step: 0.01, required: "" })),
				field("Первоначальная дата, если известна", input("original", "date")),
				button("Убрать слой", () => { if (group.children.length > 1) line.remove(); }));
			group.append(line);
		}
		const sku = input("sku", "text", "", { required: "" });
		formEl.append(field("Артикул", sku), field("Дата начального среза", input("date", "date", "", { required: "" })),
			field("Основание", input("comment", "text", "", { required: "", maxlength: 500 })), group,
			button("Добавить слой", appendLayer), node("button", "Проверить начальный остаток"));
		appendLayer();
		body.replaceChildren(picker((value) => { sku.value = value; }), formEl);
	}
	function renderWriteoff() {
		const el = form(async (f) => {
			if (!selectedStore()) return;
			const data = Object.fromEntries(new FormData(f));
			data.qty = Number(data.qty);
			const payload = { ...params(), sku: data.sku, qty: data.qty };
			const preview = await post("preview_writeoff", payload);
			confirm("Подтвердите списание", node("p", data.sku + " · " + label(payload.store) + " · " +
				data.qty + " шт. · Потеря " + money(preview.value) + " · " + conf.reasons[data.reason]),
			"Провести списание", async () => {
				const result = await post("writeoff", { ...payload, reason: data.reason, reference: data.reference.trim(),
					comment: data.comment.trim(), expected_value: preview.value }, "inventory", true);
				dialog.close();
				message("Проведено " + result.documents.join(", "));
			});
		});
		const reason = node("select", null, { name: "reason" });
		optionList(reason, Object.entries(conf.reasons));
		const sku = input("sku", "text", "", { required: "" });
		el.append(field("Артикул", sku), field("Количество", numeric("qty", "", { min: 1, required: "" })),
			field("Причина", reason), field("Уникальный номер акта / основание потери", input("reference", "text", "",
				{ required: "", maxlength: 120 })), field("Комментарий", input("comment", "text", "",
				{ required: "", maxlength: 500 })), node("button", "Проверить списание"));
		body.replaceChildren(picker((value) => { sku.value = value; }), el);
	}
	async function counts() {
		const result = await get("counts", { ...params(), page });
		const create = form(async (f) => {
			if (!selectedStore()) return;
			const scope = f.elements.scope.value;
			const category = scope === "category" ? f.elements.category.value : "";
			const skus = scope === "selected" ? f.elements.skus.value.split(",").map((sku) => sku.trim())
				.filter(Boolean) : [];
			const data = await post("create_count", { ...params(), scope, category, skus }, "inventory", true);
			await countDetail(data.name);
		});
		const scope = node("select", null, { name: "scope" });
		optionList(scope, Object.entries(scopes));
		const category = node("select", null, { name: "category" });
		optionList(category, conf.categories.map((name) => [name, name]), "Выберите категорию");
		const categoryField = field("Категория", category);
		const skuField = field("Артикулы через запятую", input("skus"));
		scope.onchange = () => {
			categoryField.hidden = scope.value !== "category";
			skuField.hidden = scope.value !== "selected";
		};
		scope.onchange();
		create.append(field("Область подсчёта", scope), categoryField, skuField,
			node("button", "Начать инвентаризацию"));
		body.replaceChildren(create, table(["Номер", "Дата среза", "Точка", "Автор", "Статус", "Расхождения"],
			result.rows.map((row) => [button(row.name, () => countDetail(row.name)), row.snapshot_at, label(row.store),
				row.owner, row.state === "draft" ? "Черновик" : "Завершена", row.differences])));
		setPage(result);
	}
	async function countDetail(name) {
		const count = await get("count_detail", { company: conf.company, count: name }, "inventory");
		const draft = count.state === "draft";
		const edits = new Map();
		const data = { company: conf.company, count: name, revision: count.revision };
		const info = node("p", [name, label(count.store), "Срез " + count.snapshot_at,
			draft ? "Черновик" : "Завершена · " + count.confirmed_by + " · " + count.confirmed_at].join(" · "));
		const save = async (extra, refresh) => {
			for (const [, { actual, rate, comment }] of edits) {
				if (!actual.checkValidity() || !rate.checkValidity() || !comment.checkValidity()) {
					(actual.validity.valid ? rate : actual).reportValidity();
					return false;
				}
			}
			const rows = Object.fromEntries([...edits].map(([sku, { actual, rate, comment }]) => [sku, {
				actual: actual.value === "" ? null : Number(actual.value),
				rate: rate.value === "" ? null : Number(rate.value),
				comment: comment.value.trim(),
			}]));
			if (Object.keys(rows).length || extra.add || extra.scan) {
				const updated = await post("update_count", { ...data, rows, add: "", scan: "", ...extra });
				data.revision = updated.revision;
			}
			if (refresh) await countDetail(name);
			return true;
		};
		const actions = node("div", null, { class: "catalog-actions" });
		actions.append(button("К списку инвентаризаций", () => change("counts")));
		if (draft) {
			actions.append(button("Сохранить подсчёт", async () => {
				if (await save({}, true)) message("Подсчёт сохранён.");
			}), button("Посмотреть расхождения", async () => {
				if (!await save({}, false)) return;
				const review = await post("review", data);
				const content = node("div", null);
				const diffs = Object.entries(review.rows).filter(([, row]) => row.difference);
				const counted = Object.values(review.rows).filter((row) => row.actual !== null).length;
				content.append(node("p", "Подсчитано " + counted + " из " + Object.keys(review.rows).length +
					". Незаполненные строки пропускаются."));
				if (review.stale.length) content.append(node("p",
					"После среза были движения. Повторите подсчёт: " + review.stale.join(", ")));
				content.append(table(["Артикул", "Корректировка", "Количество", "Изменение стоимости", "Основание"],
					diffs.map(([sku, row]) => [sku, row.difference > 0 ? "Оприходовать излишки" : "Недостача",
						row.difference, money(row.value), row.comment])));
				const ready = counted && !review.stale.length &&
					diffs.every(([, row]) => row.value !== null && row.comment);
				if (!ready && !review.stale.length) content.append(node("p",
					"Для проведения укажите фактическое количество, основания и стоимость излишков."));
				confirm("Расхождения инвентаризации", content, "Подтвердить инвентаризацию", ready ? async () => {
					await post("confirm", data, "inventory", true);
					dialog.close();
					await countDetail(name);
					message("Инвентаризация завершена.");
				} : null);
			}));
		}
		body.replaceChildren(info, actions);
		$("pages").hidden = true;
		$("scan-form").hidden = !draft;
		activeCount = draft ? { name, save } : null;
		if (draft) {
			const add = form(async (f) => save({ add: f.elements.sku.value.trim() }, true));
			add.append(field("Добавить по артикулу", input("sku", "text", "", { required: "" })),
				node("button", "Добавить товар"));
			body.append(add, picker((sku) => save({ add: sku }, true)));
		}
		body.append(table(["Товар", "Артикул", "Размер / цвет", "По учёту", "Фактически",
			"Разница", "Цена излишка", "Основание", "Изменение стоимости", "Документ"],
		Object.entries(count.rows).map(([sku, row]) => {
			const display = row.item ?? {};
			const actual = draft ? numeric("actual", row.actual, { "aria-label": "Факт " + sku, max: 1000000 }) : row.actual;
			const rate = draft ? numeric("rate", row.rate, { "aria-label": "Цена излишка " + sku,
				min: 0.01, step: 0.01 }) : money(row.rate);
			const comment = draft ? input("comment", "text", row.comment, {
				"aria-label": "Основание " + sku, maxlength: 300,
			}) : row.comment;
			const diff = node("span", row.actual === null ? "—" : row.actual - row.expected);
			if (draft) {
				for (const control of [actual, rate, comment]) control.addEventListener("input", () => {
					diff.textContent = actual.value === "" ? "—" : Number(actual.value) - row.expected;
					edits.set(sku, { actual, rate, comment });
				});
			}
			return [product({ ...display, name: sku }), sku, [display.size, display.color].filter(Boolean).join(" / "),
				row.expected, actual, diff, rate, comment, money(row.value), row.document
					? button(row.document, () => voucher("Stock Entry", row.document)) : null];
		})));
	}
	async function change(next, reset = true) {
		view = next;
		activeCount = null;
		$("scan-form").hidden = true;
		if (reset) page = 1;
		$("title").textContent = headings[view];
		for (const button of $("nav").querySelectorAll("button")) {
			button.setAttribute("aria-current", button.dataset.view === view ? "page" : "false");
		}
		filters.hidden = !["balances", "movements", "ageing", "low"].includes(view);
		for (const el of filters.querySelectorAll("[data-filter]")) {
			el.hidden = !["balances", "low"].includes(view) || (view === "low" && el.querySelector("[name=availability]"));
		}
		$("pages").hidden = true;
		const actions = { balances, low: balances, movements, ageing, counts,
			opening: renderOpening, writeoff: renderWriteoff };
		refreshed = actions[view];
		await refreshed();
	}
	$("nav").onclick = (event) => {
		if (event.target.dataset.view) task(() => change(event.target.dataset.view));
	};
	filters.onsubmit = (event) => { event.preventDefault(); task(() => change(view)); };
	$("prev").onclick = () => task(async () => { page--; await refreshed(); });
	$("next").onclick = () => task(async () => { page++; await refreshed(); });
	$("company").onchange = () => task(async () => {
		await settings($("company").value);
		await change(view);
	});
	$("store").onchange = () => task(() => change(view));
	task(async () => { await settings(""); await change("balances"); });
})();
