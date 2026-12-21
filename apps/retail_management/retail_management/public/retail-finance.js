(() => {
	"use strict";
	const get = (name) => document.getElementById("finance-" + name);
	const filters = get("filters");
	const dialog = get("dialog");
	const editor = get("dialog-form");
	const csrf = document.querySelector('meta[name="csrf-token"]').content;
	const kinds = { Operating: "Текущий расход", Tax: "Налог", Capitalizable: "Закупочные затраты",
		"Fixed Asset": "Основные средства" };
	const cashKinds = { contribution: "Вложение", withdrawal: "Изъятие", transfer: "Перевод", acquiring: "Эквайринг",
		supplier: "Поставщик", customer: "Покупатель", expense: "Оплата расхода", other: "Прочее" };
	const profitLabels = { gross: "По исходным ценам", discounts: "Скидки", sales: "После скидок",
		returns: "Возвраты", net_revenue: "Чистая выручка", net_cost: "Чистая себестоимость", margin: "Валовая прибыль",
		margin_percent: "Маржинальность, %", expenses: "Операционные расходы", stock_losses: "Складские потери",
		management_profit: "Управленческая прибыль", taxes: "Налоги", after_tax: "После внесённых налогов",
		sales_count: "Количество продаж", sold_qty: "Продано единиц", returned_qty: "Возвращено единиц",
		average_check: "Средний чек", other_income: "Прочий доход", purchases: "Поступления от поставщиков" };
	let options;
	let revision = 0;

	function node(tag, text) {
		const el = document.createElement(tag);
		if (text !== undefined) el.textContent = text;
		return el;
	}

	function format(value) {
		return value === null || value === undefined ? "—" :
			new Intl.NumberFormat("ru-RU", { maximumFractionDigits: 2 }).format(value);
	}

	function button(text, action) {
		const el = node("button", text);
		el.type = "button";
		el.onclick = async () => {
			el.disabled = true;
			get("error").textContent = "";
			try { await action(); }
			catch (error) { (dialog.open ? get("error") : get("status")).textContent = error.message; }
			finally { el.disabled = false; }
		};
		return el;
	}

	function fill(select, entries) {
		select.replaceChildren(...entries.map((entry) => {
			const [value, label] = Array.isArray(entry) ? entry : [entry, entry];
			const option = node("option", label);
			option.value = value;
			return option;
		}));
	}

	function table(headers, rows) {
		const box = node("div");
		box.className = "staff-scroll";
		if (!rows.length) {
			box.append(node("p", "Записей нет."));
			return box;
		}
		const el = node("table");
		el.className = "staff-table";
		const head = el.createTHead().insertRow();
		for (const header of headers) {
			const cell = node("th", header);
			cell.scope = "col";
			head.append(cell);
		}
		const body = el.createTBody();
		for (const row of rows) {
			const line = body.insertRow();
			for (const value of row) {
				const cell = line.insertCell();
				if (value instanceof Node) cell.append(value);
				else cell.textContent = value ?? "—";
			}
		}
		box.append(el);
		return box;
	}

	function url(method, values) {
		return "/api/method/retail_management." + method + (values ? "?" + new URLSearchParams(values) : "");
	}

	async function api(method, data, post = false) {
		const response = await fetch(url(method, post ? null : data), post ? {
			method: "POST", headers: { "Content-Type": "application/json", "X-Frappe-CSRF-Token": csrf },
			body: JSON.stringify(data),
		} : { cache: "no-store" });
		const result = await response.json();
		if (!response.ok) throw Error(result.message?.error?.message || result.message?.message ||
			"Операция недоступна. Проверьте настройки и права доступа.");
		return result.message;
	}

	function field(name, label, type, entries, value = "", required = true) {
		const wrapper = node("label", label);
		const input = node(type === "select" ? "select" : "input");
		if (type === "select") fill(input, entries);
		else {
			input.type = type;
			if (type === "number") { input.step = "0.01"; input.min = "0"; }
		}
		input.name = name;
		input.required = required;
		input.value = value;
		wrapper.append(input);
		return wrapper;
	}

	function show(title, fields, actions) {
		get("dialog-title").textContent = title;
		get("fields").replaceChildren(...fields);
		get("preview").replaceChildren();
		get("error").textContent = "";
		get("buttons").replaceChildren(...actions, button("Закрыть", () => dialog.close()));
		if (!dialog.open) dialog.showModal();
	}

	function formData() {
		const result = {};
		if (!editor.reportValidity()) throw Error("Проверьте обязательные поля.");
		for (const input of Array.from(editor.elements)) {
			if (input.name) result[input.name] = input.type === "number" ? Number(input.value) : input.value;
		}
		return result;
	}

	function confirmAction(title, action, prepare) {
		let signature;
		return [button("Предварительный просмотр", async () => {
			const data = formData();
			const summary = await prepare(data);
			get("preview").replaceChildren(summary);
			signature = JSON.stringify(data);
		}), button(title, async () => {
			const data = formData();
			if (JSON.stringify(data) !== signature) throw Error("Проверьте предварительный просмотр.");
			await action(data);
		})];
	}

	async function write(operation, data) {
		const context = { company: options.company, operation, data };
		const bytes = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(JSON.stringify(context)));
		const signature = Array.from(new Uint8Array(bytes), (byte) => byte.toString(16).padStart(2, "0")).join("");
		const cacheKey = "retail-finance-operation";
		const saved = JSON.parse(sessionStorage.getItem(cacheKey) || "null");
		const key = saved?.signature === signature ? saved.key : crypto.randomUUID();
		sessionStorage.setItem(cacheKey, JSON.stringify({ signature, key }));
		const result = await api("finance_operations.post", { ...context, key }, true);
		sessionStorage.removeItem(cacheKey);
		dialog.close();
		get("status").textContent = "Сохранено. " + (result.name || "");
		await refreshOptions(context.company);
		await loadReport();
	}

	function storePairs(emptyLabel, active = false) {
		return [["", emptyLabel], ...options.stores.filter((row) => !active || row.active)
			.map((row) => [row.name, row.store_name])];
	}

	function accountPairs(predicate = () => true) {
		return [["", "Выберите счёт"], ...options.accounts.filter(predicate).map((row) => row.name)];
	}

	function dateField(name, label, value = options.today, required = true) {
		return field(name, label, "date", null, value, required);
	}

	function preview(operation, data) {
		return api("finance_operations.preview", { company: options.company, operation, data }, true);
	}

	function expense() {
		const attachment = field("", "Вложение PDF, PNG или JPEG", "file", null, "", false);
		const fileInput = attachment.querySelector("input");
		fileInput.accept = ".pdf,.png,.jpg,.jpeg";
		const fields = [
			field("category", "Категория", "select", [["", "Выберите категорию"], ...options.categories
				.filter((x) => !x.archived).map((x) => [x.name, x.title])]),
			field("store", "Торговая точка", "select", storePairs("Общий расход бизнеса", true), "", false),
			field("supplier", "Поставщик", "select", [["", "Выберите поставщика"], ...options.supplier_options]),
			field("item", "Закупаемая услуга", "select", [["", "Выберите услугу"], ...options.service_options]),
			field("amount", "Сумма", "number"), dateField("date", "Дата расхода"),
			dateField("due_date", "Срок оплаты", "", false), field("basis", "Документ-основание и комментарий", "text"), attachment,
		];
		show("Добавить расход", fields, confirmAction("Сохранить черновик", async (data) => {
			const file = fileInput.files[0];
			if (file) {
				if (file.size > 5 * 1024 * 1024) throw Error("Размер файла превышает 5 МБ.");
				const encoded = await new Promise((resolve, reject) => {
					const reader = new FileReader();
					reader.onload = () => resolve(reader.result.split(",")[1]);
					reader.onerror = () => reject(Error("Не удалось прочитать вложение."));
					reader.readAsDataURL(file);
				});
				data.attachment = { name: file.name, content: encoded };
			}
			await write("expense", data);
		},
			async (data) => {
				const row = await preview("expense", data);
				return table(["Категория", "Сумма", "Дата", "Срок оплаты", "Центр затрат"],
					[[row.category, format(row.amount), row.date, row.due_date, row.cost_center]]);
			}));
	}

	function category(row = {}) {
		show(row.name ? "Настроить категорию" : "Добавить категорию", [
			field("title", "Название", "text", null, row.title),
			field("kind", "Классификация", "select", Object.entries(kinds), row.kind || "Operating"),
			field("account", "Счёт", "select", accountPairs(), row.account),
			field("archived", "Состояние", "select", [["0", "Действует"], ["1", "В архиве"]], String(row.archived || 0)),
		], [button("Сохранить категорию", async () => {
			const data = formData();
			await write("category", { ...data, name: row.name || "", archived: data.archived === "1" });
		})]);
	}

	function pay(row) {
		show("Зарегистрировать оплату", [
			field("amount", "Сумма платежа", "number", null, row.outstanding_amount),
			field("mode", "Способ оплаты", "select", [["", "Выберите способ"], ...options.modes.map(id => [id, tenderLabel(id)])]),
			dateField("date", "Дата платежа"), field("reference", "Номер платежа", "text", null, "", false),
		], [button("Провести оплату", () => write("pay_expense", { invoice: row.name, payment: formData() }))]);
	}

	function journal(operation) {
		const isCash = (row) => ["Cash", "Bank"].includes(row.account_type);
		const isCapital = (row) => ["Equity", "Liability"].includes(row.root_type) && row.account_type !== "Payable";
		const source = operation === "contribution" ? isCapital : operation === "acquiring" ?
			(row) => row.root_type === "Asset" && [null, "", "Current Asset"].includes(row.account_type) : isCash;
		const target = operation === "withdrawal" ? isCapital : operation === "acquiring" ?
			(row) => row.account_type === "Bank" : isCash;
		const fields = [
			field("source", "Со счёта", "select", accountPairs(source)),
			field("target", "На счёт", "select", accountPairs(target)),
			field("amount", "Сумма", "number"), dateField("date", "Дата"),
			field("store", "Торговая точка", "select", storePairs("Общая операция", true), "", false),
			field("basis", "Основание", "text"),
		];
		if (operation === "acquiring") fields.push(field("fee", "Комиссия", "number", null, 0),
			field("fee_account", "Счёт комиссии", "select", accountPairs((row) => row.root_type === "Expense"), "", false));
		show(cashKinds[operation], fields, [button("Провести операцию",
			() => write(operation, { fee: 0, fee_account: "", ...formData() }))]);
	}

	function allocate() {
		show("Распределить закупочные расходы", [
			field("receipt", "Поступление", "select", [["", "Выберите поступление"], ...options.receipts]),
			field("invoice", "Счёт закупочных затрат", "select", [["", "Выберите счёт"],
				...options.expenses.filter((row) => row.docstatus === 1 && row.retail_expense_kind === "Capitalizable"
					&& Number(row.base_grand_total) > Number(row.claimed_landed_cost_amount))
					.map((row) => [row.name, row.name + " · " + row.supplier])]),
			field("method", "Распределить", "select", [["Amount", "По стоимости"], ["Qty", "По количеству"]], "Amount"),
			field("amount", "Сумма", "number"), dateField("date", "Дата распределения"),
		], confirmAction("Провести распределение", (data) => write("landed_cost", data), async (data) => {
			const row = await preview("landed_cost", data);
			const result = node("div");
			result.append(node("p", "Доступно к распределению " + format(row.available_before)),
				table(["Товар", "До", "Доплата", "Итого"], row.lines.map((x) =>
					[x.item, format(x.current), format(x.charge), format(x.total)])));
			return result;
		}));
	}

	async function detail(doctype, name) {
		const row = await api("finance_operations.detail", { company: options.company, doctype, name });
		show("Документ " + row.name, [], []);
		const content = get("preview");
		content.append(node("p", [row.date, row.author, row.basis].filter(Boolean).join(" · ")));
		if (row.native) {
			const link = node("a", "Открыть документ в ERPNext");
			link.href = "/desk/" + encodeURIComponent(doctype.toLowerCase().replaceAll(" ", "-")) + "/" + encodeURIComponent(name);
			content.append(link);
		}
		content.append(table(["Счёт", "Центр затрат", "Дебет", "Кредит"], row.accounts.map((x) =>
			[x.account, x.cost_center, format(x.debit), format(x.credit)])));
		for (const file of row.files) {
			const link = node("a", file.file_name);
			link.href = url("finance_operations.attachment", { company: options.company, invoice: name, file: file.name });
			const paragraph = node("p");
			paragraph.append(link);
			content.append(paragraph);
		}
		if (row.payments.length) content.append(table(["Платёж", "Дата", "Сумма"], row.payments.map((x) =>
			[button(x.name, () => detail("Payment Entry", x.name)), x.posting_date, format(x.allocated_amount)])));
	}

	function storeName(name) {
		return options.stores.find((row) => row.name === name)?.store_name ||
			(name === "__common__" ? "Общие расходы" : "Без распределения");
	}

	function render(result) {
		const total = result.totals;
		get("status").textContent = [result.currency, result.repost_pending ?
			"Себестоимость пересчитывается. Итоги предварительные." : "", result.cogs_differences.length ?
			"Есть расхождения себестоимости между складским регистром и главной книгой." : "",
			total.unknown_cost ? "Часть исторических продаж без подтверждённой себестоимости. Прибыль неизвестна." : ""].filter(Boolean).join(" · ");
		get("profit-rows").replaceChildren(table(["Показатель", "Значение"],
			Object.entries(profitLabels).map(([key, label]) => [label, format(total[key])])));
		const comparison = [...result.stores];
		if (result.common) comparison.push({ label: "Общие расходы", ...result.common },
			{ label: "Без распределения", ...result.unassigned });
		get("store-rows").replaceChildren(table(["Точка", "Выручка", "Себестоимость", "Валовая прибыль", "Расходы",
			"Потери", "Прибыль", "Продаж", "Средний чек"], comparison.map((x) => [x.label, ...[
			x.net_revenue, x.net_cost, x.margin, x.expenses, x.stock_losses, x.management_profit, x.sales_count,
			x.average_check].map(format)])));
		get("stock-rows").replaceChildren(table(["Склад", "Стоимость запасов"], result.stock.map((x) =>
			[x.warehouse, format(x.value)])));
		get("income-rows").replaceChildren(table(["Дата", "Документ", "Точка", "Категория или счёт", "Сумма"],
			result.details.map((x) => [x.date, x.operation ? button(x.name, () => {
				location.href = "/retail-cashier?mode=history&operation=" + encodeURIComponent(x.operation);
			}) : button(x.name, () => detail(x.doctype, x.name)), storeName(x.store),
				x.category || x.account || (x.returns ? "Возврат" : "Продажа"),
				format(x.expenses ?? x.stock_losses ?? x.taxes ?? x.other_income ?? x.sales ?? -x.returns)])));
		const cash = result.cash;
		get("cash-rows").replaceChildren(table(["Счёт", "Начало", "Поступило", "Выбыло", "Изменение", "Конец"],
			[{ account: "Итого", ...cash.totals }, ...cash.accounts].map((x) => [x.account, ...[
				x.opening, x.inflow, x.outflow, x.change, x.closing].map(format)])),
		table(["Дата", "Операция", "Документ", "Счёт", "Способ", "Сумма"], cash.rows.map((x) =>
			[x.date, cashKinds[x.kind], button(x.name, () => detail(x.doctype, x.name)), x.account, tenderLabel(x.mode), format(x.amount)])));
		get("debt-rows").replaceChildren(table(["Документ", "Вид", "Контрагент", "Срок", "Остаток", "Валюта"],
			result.debts.map((x) => [button(x.name, () => detail(x.doctype, x.name)),
				x.doctype === "Purchase Invoice" ? "Поставщик" : x.is_return ? "К выплате покупателю" : "Покупатель",
				x.party, x.due_date ? x.due_date + (x.overdue ? " · Просрочено" : "") : null, format(x.amount), x.currency])));
	}

	async function refreshOptions(company) {
		const previous = filters.elements.store.value;
		options = await api("finance_operations.options", { company });
		fill(filters.elements.company, options.companies);
		filters.elements.company.value = options.company;
		fill(filters.elements.store, storePairs("Все точки"));
		if (options.stores.some((row) => row.name === previous)) filters.elements.store.value = previous;
		get("category-rows").replaceChildren(table(["Категория", "Классификация", "Счёт", "Состояние"],
			options.categories.map((x) => [button(x.title, () => category(x)), kinds[x.kind], x.account,
				x.archived ? "В архиве" : "Действует"])));
		get("expense-rows").replaceChildren(table(["Документ", "Дата", "Поставщик", "Сумма", "К оплате", "Действие"],
			options.expenses.map((x) => [button(x.name, () => detail("Purchase Invoice", x.name)), x.posting_date,
				x.supplier, format(x.base_grand_total), format(x.outstanding_amount),
				x.docstatus === 0 ? button("Провести черновик", () => show("Провести " + x.name, [], [
					button("Провести расход", () => write("submit_expense", { invoice: x.name }))])) :
					x.docstatus === 1 && Number(x.outstanding_amount) > 0 ? button("Зарегистрировать оплату", () => pay(x)) :
					x.docstatus === 2 ? "Отменён" : "Оплачен"])));
	}

	function period() {
		const selected = filters.elements.period.value;
		if (selected === "custom") return;
		const end = new Date(options.today + "T12:00:00Z");
		const start = new Date(end);
		if (selected === "week") start.setUTCDate(start.getUTCDate() - (start.getUTCDay() + 6) % 7);
		if (selected === "month" || selected === "previous") start.setUTCDate(1);
		if (selected === "previous") {
			end.setUTCDate(0);
			start.setUTCMonth(start.getUTCMonth() - 1);
		}
		if (selected === "year") start.setUTCMonth(0, 1);
		if (selected === "yesterday") {
			end.setUTCDate(end.getUTCDate() - 1);
			start.setTime(end.getTime());
		}
		filters.elements.from_date.value = start.toISOString().slice(0, 10);
		filters.elements.to_date.value = end.toISOString().slice(0, 10);
	}

	async function loadReport() {
		const current = ++revision;
		const data = Object.fromEntries(new FormData(filters));
		delete data.period;
		get("export").hidden = true;
		const result = await api("finance.report", data);
		if (current !== revision) return;
		render(result);
		get("export").href = url("finance.export", data);
		get("export").hidden = false;
	}

	const status = (error) => { get("status").textContent = error.message; };
	filters.onsubmit = (event) => { event.preventDefault(); loadReport().catch(status); };
	editor.onsubmit = (event) => event.preventDefault();
	filters.elements.period.onchange = period;
	for (const name of ["from_date", "to_date"]) filters.elements[name].onchange = () => filters.elements.period.value = "custom";
	filters.elements.company.onchange = async () => {
		revision++;
		get("export").hidden = true;
		try { await refreshOptions(filters.elements.company.value); await loadReport(); }
		catch (error) { status(error); }
	};
	get("add").onclick = expense;
	get("new-category").onclick = () => category();
	get("seed").onclick = () => show("Начальные категории",
		[field("expense_account", "Счёт текущих расходов", "select", accountPairs((x) => x.root_type === "Expense")),
			field("tax_account", "Счёт налоговых расходов", "select", accountPairs((x) => x.root_type === "Expense"))],
		[button("Добавить начальные категории", () => write("seed_categories", formData()))]);
	get("allocate").onclick = allocate;
	document.querySelectorAll("[data-finance-journal]").forEach((el) => {
		el.onclick = () => journal(el.dataset.financeJournal);
	});
	refreshOptions("").then(() => { period(); return loadReport(); }).catch(status);
})();
