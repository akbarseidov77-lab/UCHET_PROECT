const element = (id) => document.getElementById(id);
const company = element("store-company");
const stockForm = element("store-stock-form");
const createForm = element("store-create-form");
const moveForm = element("store-transfer-form");
const closeForm = element("store-close-form");
const basket = new Map();
let directory;
let current;
let closingShift;
let pendingTransfer;

const number = new Intl.NumberFormat("ru-RU", { maximumFractionDigits: 4 });
const quantity = (value) => number.format(value ?? 0);
const options = (select, values, initial) => {
	select.replaceChildren(...values.map(([name, label]) => new Option(label, name)));
	if (values.some(([name]) => name === initial)) select.value = initial;
};
const dataOf = (form) => Object.fromEntries(new FormData(form));
const status = (active) => active ? "Работает" : "Приостановлена";

function operation(method, data, post = false) {
	return rpc("retail_management.stores." + method + (!post && data ? "?" + new URLSearchParams(data) : ""), post ? {
		method: "POST",
		headers: {
			"Content-Type": "application/json",
			"X-Frappe-CSRF-Token": document.querySelector('meta[name="csrf-token"]').content,
		},
		body: JSON.stringify(data),
	} : {});
}

function storeNotice(error) {
	const node = element("retail-notice");
	node.hidden = false;
	node.textContent = typeof error === "string" ? error : error.message;
}

function button(label, action) {
	const node = document.createElement("button");
	node.type = "button";
	node.textContent = label;
	node.addEventListener("click", () => Promise.resolve().then(action).catch(storeNotice));
	return node;
}

function cells(table, values) {
	const row = table.insertRow();
	for (const value of values) {
		const cell = row.insertCell();
		if (value instanceof Node) cell.append(value);
		else cell.textContent = value ?? "—";
	}
}

function link(label, url) {
	const node = document.createElement("a");
	node.textContent = label;
	node.href = url;
	return node;
}

function items(list, values, empty) {
	list.replaceChildren();
	for (const value of values.length ? values : [empty]) {
		const row = document.createElement("li");
		row.append(value);
		list.append(row);
	}
}

function renderList() {
	const all = directory.stores.filter((store) => store.company === company.value);
	const table = element("stores");
	const search = element("store-search").value.trim().toLocaleLowerCase("ru");
	const state = element("store-state").value;
	const selected = stockForm.elements.store.value;
	options(stockForm.elements.store, [["", "Все точки"], ...all.map((store) => [store.name, store.store_name])], selected);
	table.replaceChildren();
	for (const store of all) {
		if (state && state !== String(Number(store.active))) continue;
		if (search && ![store.store_name, store.store_code, store.address, store.warehouse]
			.join(" ").toLocaleLowerCase("ru").includes(search)) continue;
		cells(table, [button(store.store_name, () => openStore(store.name)), store.address,
			status(store.active), store.employees, store.open_shifts, store.warehouse,
			quantity(store.qty), store.creation?.slice(0, 10)]);
	}
	element("stores-empty").hidden = !!table.rows.length;
}

async function refresh() {
	directory = await operation("listing");
	options(company, directory.companies.map((name) => [name, name]), company.value);
	element("store-add").hidden = !directory.can_manage || !company.value;
	renderList();
}

async function openStore(name) {
	const detail = await operation("detail", { store: name });
	current = detail.store;
	const store = current;
	element("store-card").hidden = false;
	element("store-title").textContent = store.store_name;
	element("store-summary").textContent =
		[store.store_code, store.address, status(store.active), store.warehouse, store.cost_center].filter(Boolean).join(" · ");
	const staffLink = element("store-staff-link");
	if (staffLink) staffLink.href = "/retail-staff?" + new URLSearchParams({ outlet: store.pos_template });
	const reports = element("store-report-links");
	reports.replaceChildren(...detail.reports.flatMap((report, index) => [index ? " · " : "", link(report.label, report.url)]));
	element("store-history").hidden = true;
	const toggle = element("store-toggle");
	toggle.hidden = !directory.can_manage;
	toggle.textContent = store.active ? "Приостановить работу" : "Активировать";
	element("store-move").hidden = !store.active || !directory.stores.some(
		(other) => other.active && other.company === store.company && other.name !== store.name
	);
	items(element("store-staff"), detail.employees.map((person) =>
		person.full_name + " · " + (person.enabled ? "Активен" : "Заблокирован")), "Сотрудники не назначены.");
	const enabled = new Set(detail.employees.filter((person) => person.enabled).map((person) => person.user));
	items(element("store-shifts"), detail.shifts.map((shift) => {
		const row = document.createElement("span");
		row.textContent = `${shift.name} · ${shift.user} · ${shift.period_start_date} `;
		if (directory.can_manage && !enabled.has(shift.user)) {
			row.append(button("Закрыть смену", () => openClosing(shift)));
		}
		return row;
	}), "Открытых смен нет.");
	element("store-card").scrollIntoView({ block: "nearest" });
}

async function loadInventory() {
	const table = element("store-stock-rows");
	const totals = element("store-stock-totals");
	table.replaceChildren();
	totals.textContent = "";
	if (!company.value) return;
	const result = await operation("inventory", { ...dataOf(stockForm), company: company.value });
	const money = (value) => value == null ? "Цена не указана" : quantity(value) + " " + result.currency;
	for (const row of result.rows) {
		cells(table, [row.store_name, row.item_code, row.item_name, row.item_group, quantity(row.actual_qty),
			money(row.stock_value), money(row.selling_value)]);
	}
	const total = result.totals;
	totals.textContent = `Единиц: ${quantity(total.qty)} · Себестоимость: ${money(total.cost ?? 0)} · По рознице: ${money(total.selling ?? 0)}`
		+ (total.unpriced ? ` · Позиций без цены: ${total.unpriced}` : "");
}

async function showHistory() {
	const result = await operation("history", { store: current.name });
	const table = element("store-movements");
	table.replaceChildren();
	for (const doc of result) {
		const lines = document.createElement("ul");
		items(lines, doc.items.map((line) => `${line.source} → ${line.target} · ${line.sku} · ${quantity(line.qty)}`));
		cells(table, [doc.url ? link(doc.name, doc.url) : doc.name, doc.posting_date + " " + doc.posting_time,
			lines, ["Черновик", "Проведено", "Отменено"][doc.docstatus], doc.author]);
	}
	element("movements-empty").hidden = !!result.length;
	element("store-history").hidden = false;
}

function openClosing(shift) {
	closingShift = shift;
	const counted = element("store-counted");
	counted.replaceChildren();
	for (const mode of shift.payment_modes) {
		const label = document.createElement("label");
		label.textContent = mode;
		const input = document.createElement("input");
		input.name = mode;
		input.type = "number";
		input.min = "0";
		input.step = "0.01";
		input.required = true;
		label.append(input);
		counted.append(label);
	}
	closeForm.querySelector("[role=status]").textContent = "";
	closeForm.parentElement.showModal();
}

function renderBasket() {
	items(element("transfer-cart"), [...basket.values()].map(({ sku, actual_qty, qty }) => {
		const line = document.createElement("label");
		line.textContent = `${sku} · В наличии ${quantity(actual_qty)} `;
		const input = document.createElement("input");
		input.type = "number";
		input.min = "1";
		input.max = actual_qty;
		input.step = "1";
		input.value = qty;
		input.required = true;
		input.addEventListener("input", () => { basket.get(sku).qty = input.valueAsNumber; });
		line.append(input, button("Убрать", () => { basket.delete(sku); renderBasket(); }));
		return line;
	}), "Добавьте товары из результатов поиска.");
}

function bindForm(form, submit) {
	form.addEventListener("submit", async (event) => {
		event.preventDefault();
		const save = form.querySelector('[type="submit"]');
		const output = form.querySelector("[role=status]");
		save.disabled = true;
		output.textContent = "";
		try {
			await submit();
			form.parentElement.close();
		} catch (error) {
			output.textContent = error.message;
		} finally {
			save.disabled = false;
		}
	});
	form.querySelector("[data-close]").addEventListener("click", () => form.parentElement.close());
}

bindForm(createForm, async () => {
	const result = await operation("create", dataOf(createForm), true);
	await refresh();
	await openStore(result.store);
});

bindForm(moveForm, async () => {
	await scanTransfer.idle();
	if (!basket.size) throw new Error("Добавьте товары для перемещения.");
	const payload = { source: current.name, target: moveForm.elements.target.value,
		items: [...basket.values()].map(({ sku, qty }) => ({ sku, qty })) };
	const fingerprint = JSON.stringify(payload);
	if (pendingTransfer?.fingerprint !== fingerprint) {
		pendingTransfer = { fingerprint, key: crypto.randomUUID() };
	}
	const result = await operation("transfer", { ...payload, key: pendingTransfer.key }, true);
	pendingTransfer = null;
	storeNotice("Перемещение проведено · " + result.document);
	await refresh();
	await openStore(payload.source);
	await showHistory();
	await loadInventory();
});

bindForm(closeForm, async () => {
	const counted = Object.fromEntries(Object.entries(dataOf(closeForm)).map(([mode, amount]) => [mode, Number(amount)]));
	await operation("settle_shift", { store: current.name, shift: closingShift.name, counted }, true);
	await refresh();
	await openStore(current.name);
});

element("store-add").addEventListener("click", () => {
	createForm.reset();
	createForm.querySelector("[role=status]").textContent = "";
	options(createForm.elements.company, directory.companies.map((name) => [name, name]), company.value);
	createForm.parentElement.showModal();
});

let transferVersion = 0;
element("store-move").addEventListener("click", () => {
	moveForm.reset();
	transferVersion++;
	moveForm.querySelector("[role=status]").textContent = "";
	element("transfer-results").replaceChildren();
	basket.clear();
	renderBasket();
	moveForm.elements.source_label.value = current.store_name;
	options(moveForm.elements.target, directory.stores.filter((store) =>
		store.company === current.company && store.name !== current.name && store.active
	).map((store) => [store.name, store.store_name]));
	moveForm.parentElement.showModal();
});

element("transfer-find").addEventListener("click", async () => {
	const resultList = element("transfer-results");
	try {
		const query = element("transfer-search").value.trim();
		if (!query) throw new Error("Введите название, артикул или штрихкод.");
		const matches = await operation("search", { store: current.name, query });
		items(resultList, matches.map((item) => button(
			`${item.item_name} · ${item.item_code} · ${quantity(item.actual_qty)}`, () => {
				if (!basket.has(item.item_code)) basket.set(item.item_code, { sku: item.item_code, actual_qty: item.actual_qty, qty: 1 });
				renderBasket();
			}
		)), "Товары в наличии не найдены.");
	} catch (error) {
		items(resultList, [], error.message);
	}
});

const scanTransfer = RetailScanner.bind(element("transfer-scan"), async (code, source) => {
	const query = new URLSearchParams({ company: source.company, store: source.name, code, purpose: "transfer" });
	const product = await rpc("retail_management.barcodes.lookup?" + query);
	if (transferVersion !== source.version || current.name !== source.name || !moveForm.parentElement.open) {
		throw new Error("Перемещение изменилось. Повторите сканирование.");
	}
	const row = basket.get(product.name);
	const qty = (row?.qty || 0) + 1;
	if (qty > product.actual_qty) throw new Error("На складе отправителя недостаточно товара.");
	basket.set(product.name, { sku: product.name, actual_qty: product.actual_qty, qty });
	renderBasket();
}, {
	capture: () => ({ name: current.name, company: current.company, version: transferVersion }),
	onError: (error) => items(element("transfer-results"), [], error.message),
});
element("transfer-scan-add").onclick = scanTransfer;

element("store-toggle").addEventListener("click", async () => {
	const active = !current.active;
	if (!window.confirm(active ? "Активировать торговую точку?" : "Приостановить работу торговой точки?")) return;
	try {
		await operation("set_active", { store: current.name, active }, true);
		await refresh();
		await openStore(current.name);
	} catch (error) { storeNotice(error); }
});

element("store-card-stock").addEventListener("click", () => {
	stockForm.elements.store.value = current.name;
	loadInventory().catch(storeNotice);
	element("store-stock").scrollIntoView({ block: "start" });
});
element("store-history-btn").addEventListener("click", () => showHistory().catch(storeNotice));
stockForm.addEventListener("submit", (event) => { event.preventDefault(); loadInventory().catch(storeNotice); });
element("store-search").addEventListener("input", renderList);
element("store-state").addEventListener("change", renderList);
company.addEventListener("change", () => {
	element("store-card").hidden = true;
	current = null;
	renderList();
	loadInventory().catch(storeNotice);
});
refresh().then(loadInventory).catch(storeNotice);
