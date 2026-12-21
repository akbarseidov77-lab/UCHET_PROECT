(() => {
	"use strict";
	const get = (key) => document.getElementById("dashboard-" + key);
	const filters = get("filters");
	if (window.matchMedia("(max-width: 820px)").matches) get("menu").open = false;
	const productForm = get("product-filters");
	const titles = { sales: "Продажи после скидок", returns: "Возвраты", net_revenue: "Чистая выручка",
		net_cost: "Себестоимость", margin: "Валовая прибыль", expenses: "Операционные расходы",
		stock_losses: "Складские потери", management_profit: "Управленческая прибыль",
		after_tax: "Прибыль после внесённых налогов", sales_count: "Количество продаж",
		average_check: "Средний чек", margin_percent: "Валовая маржинальность" };
	const documents = { "Sales Invoice": "Продажа", "Purchase Invoice": "Счёт поставщика",
		"Purchase Receipt": "Поступление", "Payment Entry": "Платёж", "Journal Entry": "Проводка",
		"Stock Entry": "Складская операция", "Stock Reconciliation": "Инвентаризация" };
	const modes = { cash: "Наличные", supplier: "Расчёты с поставщиками", customer: "Расчёты с покупателями",
		expense: "Оплата расходов", contribution: "Вложения", withdrawal: "Изъятия", transfer: "Переводы",
		acquiring: "Эквайринг", other: "Прочие платежи" };
	const rowKeys = ["sold_qty", "returned_qty", "net_qty", "net_revenue", "net_cost", "margin", "margin_percent"];
	const rowLabels = ["Продано", "Возвращено", "Чистое количество", "Выручка", "Себестоимость", "Валовая прибыль", "Маржа, %"];
	let state, settings, appliedFilters, stockSnapshot;
	let panel = "overview";
	let revision = 0;
	let dialogRevision = 0;

	function element(tag, content, className) {
		const result = document.createElement(tag);
		if (content !== undefined) result.textContent = content;
		if (className) result.className = className;
		return result;
	}
	const fmt = (value) => value === undefined || value === null ? "—" :
		new Intl.NumberFormat("ru-RU", { maximumFractionDigits: 2 }).format(value);
	const dayLabel = (value) => value ? new Intl.DateTimeFormat("ru-RU", { timeZone: "UTC" })
		.format(new Date(value.slice(0, 10) + "T12:00:00Z")) : "—";
	const stamp = (value) => new Intl.DateTimeFormat("ru-RU", { timeZone: "Europe/Moscow",
		dateStyle: "short", timeStyle: "short" }).format(new Date(value));

	function valueLabel(key, value) {
		if (value === null || value === undefined) return "—";
		if (key === "sales_count") return fmt(value);
		if (key === "margin_percent") return fmt(value) + " %";
		return fmt(value) + " " + (state.currency === "RUB" ? "₽" : state.currency);
	}
	function action(label, run, className) {
		const button = element("button", label, className);
		button.type = "button";
		button.onclick = () => Promise.resolve(run()).catch((error) => status(error.message));
		return button;
	}
	function table(headers, rows) {
		const box = element("div", undefined, "owner-table");
		if (!rows.length) { box.append(element("p", "Записей за выбранный период нет.")); return box; }
		const result = element("table");
		const head = result.createTHead().insertRow();
		for (const header of headers) {
			const th = element("th");
			th.scope = "col";
			th.append(header);
			head.append(th);
		}
		const body = result.createTBody();
		for (const row of rows) {
			const line = body.insertRow();
			for (const value of row) line.insertCell().append(value ?? "—");
		}
		box.append(result);
		return box;
	}
	function status(value) { get("status").textContent = value; }
	function url(method, values) {
		return "/api/method/retail_management." + method + "?" + new URLSearchParams(values);
	}
	async function api(method, values) {
		const result = await fetch(url(method, values), { cache: "no-store" });
		const data = await result.json();
		if (!result.ok) throw Error(data.message?.error?.message || "Не удалось получить данные. Проверьте доступ и повторите запрос.");
		return data.message;
	}
	function fill(select, values, selected) {
		select.replaceChildren(...values.map(([key, label]) => {
			const option = element("option", label);
			option.value = key;
			return option;
		}));
		select.value = selected;
	}
	function base() { return Object.fromEntries(Object.entries(Object.fromEntries(new FormData(filters))).filter(([k]) => k !== "preset")); }
	function product() { return Object.fromEntries(new FormData(productForm)); }
	function exportLink(id, report, overrides = {}) {
		const link = get("export-" + id);
		const fields = { ...appliedFilters, ...product(), ...overrides, report };
		link.href = url("dashboard.export", fields);
		if (document.querySelector('.owner-dashboard[data-excel="1"]') && report !== "employees") {
			if (report === "finance" || report === "stores") {
				for (const key of ["category", "model", "sku", "size", "color", "query"]) fields[key] = "";
			}
			let excel = get("xlsx-" + id);
			if (!excel) {
				excel = element("a", "Скачать XLSX");
				excel.id = "dashboard-xlsx-" + id;
				link.after(excel);
			}
			excel.href = url("excel_export.export", fields);
		}
	}
	function setPeriod() {
		const preset = filters.elements.preset.value;
		if (preset === "custom") return;
		const end = new Date(settings.today + "T12:00:00Z");
		const start = new Date(end);
		if (preset === "yesterday") { end.setUTCDate(end.getUTCDate() - 1); start.setTime(end.getTime()); }
		if (preset === "seven") start.setUTCDate(start.getUTCDate() - 6);
		if (preset === "week") start.setUTCDate(start.getUTCDate() - (start.getUTCDay() + 6) % 7);
		if (preset === "month" || preset === "previous") start.setUTCDate(1);
		if (preset === "previous") { end.setUTCDate(0); start.setUTCMonth(start.getUTCMonth() - 1); }
		if (preset === "quarter") start.setUTCMonth(Math.floor(start.getUTCMonth() / 3) * 3, 1);
		if (preset === "year") start.setUTCMonth(0, 1);
		filters.elements.from_date.value = start.toISOString().slice(0, 10);
		filters.elements.to_date.value = end.toISOString().slice(0, 10);
		get("grain").value = (end - start) / 86400000 > 135 ? "month" : (end - start) / 86400000 > 45 ? "week" : "day";
	}
	async function setOptions(company) {
		settings = await api("dashboard.options", { company });
		fill(filters.elements.company, settings.companies.map((name) => [name, name]), settings.company);
		fill(filters.elements.store, [["", "Все точки"], ...settings.stores.map((row) =>
			[row.name, row.store_name + (row.active ? "" : " · закрыта")])], "");
		document.querySelector('[data-panel="employees"]').hidden = !settings.employee_report;
		if (!settings.employee_report && panel === "employees") showPanel("overview");
	}
	function showPanel(name) {
		panel = name;
		for (const button of document.querySelectorAll("[data-panel]")) {
			const active = button.dataset.panel === name;
			button.setAttribute("aria-pressed", String(active));
			get(button.dataset.panel).hidden = !active;
		}
		if (state && name === "overview") chart();
	}
	async function refresh() {
		const version = ++revision;
		const current = base();
		state = null;
		stockSnapshot = null;
		for (const name of ["product-rows", "stock-summary", "age-rows", "employee-rows", "money-rows"]) {
			get(name).replaceChildren();
		}
		dialogRevision++;
		if (get("dialog").open) get("dialog").close();
		status("Обновление данных…");
		for (const name of ["overview", "products", "inventory", "money", "employees"]) get(name).hidden = true;
		const data = await api("dashboard.overview", { ...current, grain: get("grain").value });
		if (version !== revision) return;
		state = data;
		appliedFilters = current;
		status("Данные на " + stamp(data.as_of) + " мск · " + data.currency +
			(data.repost_pending ? " · Идёт пересчёт себестоимости" : "") +
			(data.totals.unknown_cost ? " · Часть исторической себестоимости неизвестна" : ""));
		showPanel(panel);
		renderOverview();
		await loadPanel(version);
	}
	function chart() {
		const canvas = get("chart");
		const key = get("metric").value;
		const rows = state.trend;
		const width = canvas.clientWidth;
		if (!width) return;
		const height = 220;
		const dpi = window.devicePixelRatio || 1;
		canvas.width = width * dpi;
		canvas.height = height * dpi;
		const ctx = canvas.getContext("2d");
		ctx.scale(dpi, dpi);
		const values = rows.map((row) => row[key]);
		const data = values.filter((value) => value !== null);
		if (!data.length) { ctx.fillText("Данных для расчёта нет", 10, 24); return; }
		const lo = Math.min(0, ...data);
		const hi = Math.max(0, ...data);
		const left = width < 430 ? 60 : 86;
		const plot = Math.max(10, width - left - 14);
		const y = (value) => 12 + 173 * (1 - (value - lo) / (hi - lo || 1));
		ctx.font = "11px system-ui";
		ctx.fillStyle = "#42566a";
		for (const tick of new Set([lo, 0, hi])) {
			ctx.strokeStyle = tick === 0 ? "#74899b" : "#d6e0e8";
			ctx.beginPath(); ctx.moveTo(left, y(tick)); ctx.lineTo(width - 8, y(tick)); ctx.stroke();
			ctx.fillText(fmt(tick), 1, y(tick) + 4, left - 6);
		}
		const step = plot / Math.max(rows.length, 1);
		values.forEach((value, index) => {
			if (value === null) return;
			ctx.fillStyle = value < 0 ? "#b9584e" : "#247c73";
			ctx.fillRect(left + step * index + 1, Math.min(y(value), y(0)), Math.max(1, step - 2), Math.max(1, Math.abs(y(value) - y(0))));
		});
		ctx.fillStyle = "#42566a";
		const indices = new Set([0, Math.floor((rows.length - 1) / 2), rows.length - 1]);
		for (const index of indices) if (rows[index]) {
			ctx.fillText(dayLabel(rows[index].date), Math.min(width - 68, left + step * index), 211);
		}
		canvas.setAttribute("aria-label", titles[key] + " по интервалам");
	}
	function renderTrend() {
		const key = get("metric").value;
		const compare = state.previous.comparison[key];
		get("comparison").textContent = "Сравнение с " + dayLabel(state.previous.from_date) + " по " +
			dayLabel(state.previous.to_date) + " · изменение " + valueLabel(key, compare.change) +
			(compare.percent === null ? "" : " (" + fmt(compare.percent) + " %)");
		get("trend").replaceChildren(table(["Начало интервала", titles[key]],
			state.trend.map((r) => [dayLabel(r.date), valueLabel(key, r[key])])));
		chart();
	}
	function docName(row) {
		if (row.operation && !row.is_return) return "Историческая продажа";
		if (row.is_return) return row.doctype === "Purchase Receipt" ? "Возврат поставщику" : "Возврат покупателя";
		if (row.purpose === "Material Transfer") return "Перемещение";
		if (row.purpose === "Material Issue") return "Списание";
		return documents[row.doctype] || row.doctype;
	}
	const storeLabel = (name) => settings.stores.find((row) => row.name === name)?.store_name ||
		({ __common__: "Общие расходы", __unassigned__: "Без распределения" })[name] || "—";
	function renderOverview(sort = "net_revenue") {
		const kpis = [];
		for (const [key, label] of Object.entries(titles)) {
			const button = action(label, () => showDetails(key === "expenses" ? "expenses" : key === "stock_losses" ?
				"stock_losses" : ["management_profit", "after_tax"].includes(key) ? "all" : "sales", label),
			"owner-kpi " + (["net_revenue", "management_profit"].includes(key) ? "primary " : "") +
				(Number(state.totals[key]) < 0 ? "neg" : ""));
			button.append(element("strong", valueLabel(key, state.totals[key])));
			kpis.push(button);
		}
		get("kpis").replaceChildren(...kpis);
		renderTrend();
		exportLink("finance", "finance"); exportLink("stores", "stores");
		const keys = ["net_revenue", "net_cost", "margin", "expenses", "stock_losses", "management_profit",
			"sales_count", "average_check", "margin_percent"];
		const locations = [...state.stores].sort((a, b) => Number(b[sort]) - Number(a[sort]));
		if (state.common) locations.push({ label: "Общие расходы", ...state.common }, { label: "Без распределения", ...state.unassigned });
		get("stores").replaceChildren(table(["Точка", ...keys.map((key) => action(titles[key], () => renderOverview(key))), "Текущий запас"],
			locations.map((row) => [row.name ? action(row.label, () => {
				filters.elements.store.value = row.name; return refresh();
			}) : row.label, ...keys.map((key) => fmt(row[key])), fmt(stockSnapshot?.stores[row.name]?.cost_value)])));
		get("activity").replaceChildren(table(["Дата", "Операция", "Документ", "Точка", "Автор", "Сумма"],
			state.activity.map((row) => [dayLabel(row.date), docName(row), action(row.name, () => showDoc(row, false)),
				storeLabel(row.store), row.author, fmt(row.amount)])));
		get("alerts").replaceChildren(...(state.alerts.length ? state.alerts.map((row) => {
			const link = element("a", row.label + " · " + fmt(row.count), "owner-alert");
			link.href = row.route;
			if (row.route === "#debts") link.onclick = (e) => { e.preventDefault(); showPanel("money"); renderMoney(); };
			if (row.route === "#inventory") link.onclick = (e) => { e.preventDefault(); showPanel("inventory"); loadPanel(revision).catch((error) => status(error.message)); };
			const line = element("p"); line.append(link); return line;
		}) : [element("p", "Активных уведомлений по текущей сводке нет.")]));
		if (stockSnapshot) renderStockAlerts(stockSnapshot);
	}
	function composition() {
		const keys = ["net_cost", "expenses", "stock_losses", "management_profit"];
		const max = Math.max(1, ...keys.map((key) => Math.abs(state.totals[key])));
		const result = element("div", undefined, "owner-composition");
		for (const key of keys) {
			const value = Number(state.totals[key]);
			const row = element("div", undefined, "owner-composition-row");
			const axis = element("div", undefined, "owner-axis");
			const bar = element("span", undefined, value < 0 ? "negative" : "positive");
			const width = 50 * Math.abs(value) / max;
			bar.style.width = width + "%";
			bar.style.left = (value < 0 ? 50 - width : 50) + "%";
			axis.append(bar);
			row.append(element("span", titles[key]), axis, element("strong", valueLabel(key, value)));
			result.append(row);
		}
		return result;
	}
	function renderMoney() {
		const proj = get("money-rows");
		proj.replaceChildren(element("h3", "Структура выручки и расходов"), composition(),
			element("h3", "Движение денег"),
			table(["Счёт", "Начало", "Приход", "Выбытие", "Конец"],
				[{ account: "Итого", ...state.cash.totals }, ...state.cash.accounts].map((x) =>
					[x.account, ...["opening", "inflow", "outflow", "closing"].map((k) => fmt(x[k]))])),
			action("Документы движения денег", () => showDetails("cash", "Движение денежных средств")),
			element("h3", "Оплаты в документах продаж"),
			table(["Способ оплаты", "Сумма"], state.cash.tenders.map((row) => [tenderLabel(row.mode_of_payment), fmt(row.amount)])),
			element("h3", "Фактические денежные движения"),
			table(["Способ или операция", "Направление", "Деньги"], state.cash.modes.map((x) =>
				[modes[x.label] || tenderLabel(x.label), x.direction === "in" ? "Поступление" : "Выбытие", fmt(x.amount)])),
			table(["Категория расхода или счёт", "Сумма"], state.expenses.map((x) => [x.label, fmt(x.amount)])),
			element("h3", "Закупки и поставщики"),
			element("p", "Поступлений " + fmt(state.purchases.receipts) + " · Вещей " + fmt(state.purchases.qty) +
				" · Возвраты " + valueLabel("returns", state.purchases.returns) + " · Оплаты " +
				valueLabel("sales", state.purchases.payments)),
			table(["Поставщик", "Стоимость закупок за вычетом возвратов"], state.purchases.suppliers.map((x) => [x.name, fmt(x.amount)])),
			table(["Поступление", "Поставщик", "Дата", "Сумма"], state.purchases.documents.map((x) =>
				[action(x.name, () => showDoc({ doctype: "Purchase Receipt", name: x.name }, false)), x.supplier, dayLabel(x.posting_date), fmt(x.amount)])),
			element("h3", "Текущая задолженность"),
			element("p", "Остатки ERPNext на " + stamp(state.as_of) + " мск. Фильтры периода относятся к финансовому обороту."),
			table(["Обязательство", "Валюта", "Состояние", "Сумма"], state.debt_totals.map((row) =>
				[row.label, row.currency, row.overdue ? "Просрочено" : "Текущий остаток", fmt(row.amount)])),
			action("Документы задолженности", () => showDetails("debts", "Текущая задолженность")));
		for (const row of state.historical_debts) {
			const link = element("a", row.label);
			link.href = "/desk/query-report/" + encodeURIComponent(row.report) + "?" + new URLSearchParams({
				company: appliedFilters.company, report_date: appliedFilters.to_date,
			});
			const line = element("p");
			line.append(link);
			proj.append(line);
		}
	}
	function pages(target, page, more, callback) {
		const box = element("div", undefined, "owner-pages");
		if (page > 1) box.append(action("Назад", () => callback(page - 1)));
		box.append(element("span", "Страница " + page));
		if (more) box.append(action("Далее", () => callback(page + 1)));
		target.replaceChildren(box);
	}
	async function loadProducts(version, page = 1, inventory = false) {
		const values = { ...appliedFilters, ...product(), ...(inventory ? { group: "name" } : {}), page };
		const data = await api("dashboard.products", values);
		if (version !== revision || panel !== (inventory ? "inventory" : "products")) return;
		const stock = data.stock;
		if (inventory) {
			exportLink("inventory", "inventory", { group: "name" });
			get("stock-summary").replaceChildren(element("p", "Срез на " + stamp(data.as_of) + " мск"),
				table(["Вещей", "SKU в наличии", "Стоимость запасов", "Розничная оценка", "Карантин"],
					[[fmt(stock.qty), fmt(stock.sku), fmt(stock.cost_value), fmt(stock.retail_value), fmt(state.quarantine.cost)]]),
				table(["Точка", "Количество", "Учётная стоимость", "Розничная оценка", "Ниже минимума"],
					Object.entries(stock.stores).map(([store, x]) =>
						[storeLabel(store), fmt(x.qty), fmt(x.cost_value), fmt(x.retail_value), fmt(x.low)])),
				element("p", "Нулевой остаток " + fmt(stock.zero) + " · Ниже минимума " + fmt(stock.low) +
					" · Без цены " + fmt(stock.unpriced) + " · Без штрихкода " + fmt(stock.no_barcode) +
					" · С остатком и без продаж " + fmt(stock.not_sold)),
				element("p", "Оборачиваемость " + fmt(state.turnover.value) + " · Стоимость на начало " +
					fmt(state.turnover.opening) + " · Стоимость на конец " + fmt(state.turnover.closing)),
				table(["Артикул", "Товар", "Продано", "Остаток", "Доступно", "Учётная стоимость", "Розничная цена"],
					data.rows.map((row) => [row.name, row.label, fmt(row.sold_qty), fmt(row.qty), fmt(row.available), fmt(row.cost_value), fmt(row.price)])));
			const nav = element("div");
			pages(nav, page, data.next, (next) => loadProducts(version, next, true));
			get("stock-summary").append(nav);
			return;
		}
		exportLink("products", "products");
		get("reconciliation").textContent = data.reconciliation ? "Строка сверки · Выручка " +
			fmt(data.reconciliation.net_revenue) + " · Себестоимость " + fmt(data.reconciliation.net_cost) : "Товарные фильтры применены";
		get("product-rows").replaceChildren(table(["Группа", ...rowLabels, "Доля, %", "Остаток", "Учётная стоимость", "Цена"],
			data.rows.map((row) => {
				const title = element("div");
				if (row.image && /^\/files\/[^?#]+$/.test(row.image)) {
					const img = element("img"); img.src = row.image; img.alt = ""; img.loading = "lazy"; title.append(img);
				}
				title.append(action([row.label, row.size, row.color].filter(Boolean).join(" · "), () => {
					const group = productForm.elements.group.value;
					if (group === "item_group" || group === "variant_of") {
						productForm.elements[group === "item_group" ? "category" : "model"].value = row.name;
						productForm.elements.group.value = group === "item_group" ? "variant_of" : "name";
						return loadProducts(version);
					}
					if (group === "size" || group === "color") {
						productForm.elements[group].value = row.filter_value || row.name; productForm.elements.group.value = "name";
						return loadProducts(version);
					}
					location.href = "/retail-catalog?sku=" + encodeURIComponent(row.name);
				}));
				return [title, ...rowKeys.map((key) => fmt(row[key])), fmt(row.share), fmt(row.qty), fmt(row.cost_value), fmt(row.price)];
			})));
		pages(get("product-pages"), page, data.next, (next) => loadProducts(version, next));
	}
	async function loadAge(version, page = 1) {
		const { group, sort, direction, ...itemFilters } = product();
		const data = await api("dashboard.ageing", { ...appliedFilters, ...itemFilters, page });
		if (version !== revision || panel !== "inventory") return;
		const bands = ["0–30", "31–60", "61–90", "91–180", "181+", "unknown"];
		const byBand = bands.map((band) => [band === "unknown" ? "Неизвестно" : band,
			fmt(data.summary?.[band]?.qty), fmt(data.summary?.[band]?.value)]);
		get("age-rows").replaceChildren(table(["Возраст имеющихся запасов, дней", "Количество", "Складская стоимость"], byBand),
			table(["Артикул", "Склад", ...bands.slice(0, -1), "Возраст неизвестен"],
				data.rows.map((x) => [x.name, x.store_name, ...bands.map((band) =>
					fmt(x.bands[band].qty) + " шт. / " + fmt(x.bands[band].value))])));
		pages(get("age-pages"), page, data.next, (next) => loadAge(version, next));
	}
	async function loadEmployees(version, page = 1) {
		const data = await api("dashboard.employees", { ...appliedFilters, page });
		if (version !== revision || panel !== "employees") return;
		exportLink("employees", "employees");
		get("employee-rows").replaceChildren(table(["Продавец", "Продаж", "Вещей", "Выручка", "Средний чек", "Скидки", "Возвраты", "Закрытые смены"],
			data.rows.map((x) => [x.label, ...["sales_count", "sold_qty", "sales", "average_check", "discounts", "returns", "shift_count"].map((k) => fmt(x[k]))])),
			table(["Возврат", "Исходный продавец", "Оформил", "Сумма"], data.refunds.rows.map((x) =>
				[action(x.name, () => showDoc({ doctype: "Sales Invoice", name: x.name }, false)), x.seller, x.actor, fmt(x.amount)])));
		pages(get("employee-pages"), page, data.next || data.refunds.next, (next) => loadEmployees(version, next));
	}
	async function loadPanel(version) {
		if (panel === "products") await loadProducts(version);
		if (panel === "inventory") await Promise.all([loadProducts(version, 1, true), loadAge(version)]);
		if (panel === "employees") await loadEmployees(version);
		if (panel === "money") renderMoney();
		if (panel === "overview") await loadStockAlerts(version);
	}
	async function loadStockAlerts(version) {
		const data = await api("dashboard.stock_alerts", appliedFilters);
		if (version !== revision || panel !== "overview") return;
		stockSnapshot = data;
		renderOverview();
	}
	function renderStockAlerts(data) {
		const alerts = get("alerts");
		alerts.querySelector(".owner-stock-alerts")?.remove();
		const group = element("div", undefined, "owner-stock-alerts");
		for (const row of data.rows) {
			const line = element("p");
			line.append(action(row.label + " · " + fmt(row.count), () => {
				showPanel("inventory"); return loadPanel(revision);
			}, "owner-kpi"));
			group.append(line);
		}
		alerts.append(group);
	}
	function openDialog(title) {
		get("dialog-title").textContent = title;
		get("dialog-content").replaceChildren(element("p", "Загрузка…"));
		if (!get("dialog").open) get("dialog").showModal();
		return ++dialogRevision;
	}
	async function showDetails(report, label, page = 1) {
		const counter = openDialog(label);
		const data = await api("dashboard.details", { ...appliedFilters, report, page });
		if (counter !== dialogRevision) return;
		const body = get("dialog-content");
		const header = element("p", report === "debts" ? "Текущие остатки на " + stamp(state.as_of) + " мск" :
			dayLabel(appliedFilters.from_date) + " — " + dayLabel(appliedFilters.to_date));
		if (report === "sales") {
			const link = element("a", "Скачать продажи CSV");
			link.href = url("dashboard.export", { ...appliedFilters, ...product(), report });
			header.append(" · ", link);
		}
		body.replaceChildren(header, table(["Документ", "Дата", report === "debts" ? "Обязательство" : "Точка", "Сумма"],
			data.rows.map((x) => [action(x.name, () => showDoc(x, true)), dayLabel(x.date || x.posting_date),
				x.kind || storeLabel(x.store), fmt(x.amount ?? x.expenses ?? x.stock_losses ?? x.taxes ?? x.sales ?? -(x.returns || 0))])));
		const nav = element("div"); body.append(nav);
		pages(nav, page, data.next, (next) => showDetails(report, label, next));
	}
	async function showDoc(row) {
		if (row.operation) {
			location.href = "/retail-cashier?mode=history&operation=" + encodeURIComponent(row.operation);
			return;
		}
		const counter = openDialog(docName(row) + " " + row.name);
		const data = await api("finance_operations.detail", { company: appliedFilters.company, doctype: row.doctype, name: row.name });
		if (counter !== dialogRevision) return;
		get("dialog-content").replaceChildren(element("p", [dayLabel(data.date), data.author, data.basis].filter(Boolean).join(" · ")),
			table(["Счёт", "Центр затрат", "Дебет", "Кредит"], data.accounts.map((x) =>
				[x.account, x.cost_center, fmt(x.debit), fmt(x.credit)])));
		if (data.native) {
			const link = element("a", "Открыть документ в ERPNext");
			link.href = "/desk/" + encodeURIComponent(row.doctype.toLowerCase().replaceAll(" ", "-")) + "/" + encodeURIComponent(row.name);
			get("dialog-content").append(link);
		}
	}
	const handle = (error) => status(error.message);
	filters.onsubmit = (event) => { event.preventDefault(); refresh().catch(handle); };
	filters.elements.company.onchange = (event) => setOptions(event.target.value).then(refresh).catch(handle);
	filters.elements.store.onchange = () => refresh().catch(handle);
	filters.elements.preset.onchange = () => { setPeriod(); refresh().catch(handle); };
	for (const key of ["from_date", "to_date"]) filters.elements[key].onchange = () => { filters.elements.preset.value = "custom"; };
	get("grain").onchange = () => refresh().catch(handle);
	get("metric").onchange = () => { if (state) renderTrend(); };
	productForm.onsubmit = (event) => { event.preventDefault(); if (state) loadProducts(revision).catch(handle); };
	get("close").onclick = () => { dialogRevision++; get("dialog").close(); };
	for (const tab of document.querySelectorAll("[data-panel]")) tab.onclick = () => {
		if (state) { showPanel(tab.dataset.panel); loadPanel(revision).catch(handle); }
	};
	window.addEventListener("resize", () => { if (state && panel === "overview") chart(); });
	setOptions("").then(() => { setPeriod(); return refresh(); }).catch(handle);
})();
