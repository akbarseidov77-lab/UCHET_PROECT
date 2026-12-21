(() => {
	const get = name => document.getElementById("history-" + name);
	const form = get("form"), dialog = get("dialog"), cart = new Map();
	const status = get("status"), dialogStatus = get("dialog-status"), retry = get("retry");
	const fields = form.elements;
	let settings, pending, busy = false;
	const txt = new Intl.NumberFormat("ru-RU", { maximumFractionDigits: 2 });
	const storageKey = "retail-historical-pending-" + get("cashier").dataset.identity;
	const types = { ledger: "А · Учётная продажа", archive: "Б · Архив", create: "Создание",
		correct: "Исправление", cancel: "Отмена", Saved: "Сохранено", Cancelled: "Отменено" };

	function node(tag, text) {
		const element = document.createElement(tag);
		if (text !== undefined) element.textContent = text;
		return element;
	}
	function report(error) {
		const message = error instanceof TypeError ? "Нет связи с сервером. Проверьте сохранение." : error.message;
		(dialog.open ? dialogStatus : status).textContent = message;
	}
	function button(label, handler) {
		const element = node("button", label);
		element.type = "button";
		element.onclick = async () => {
			element.disabled = true;
			try { await handler(); } catch (error) { report(error); }
			finally { element.disabled = false; }
		};
		return element;
	}
	async function api(method, data = {}, save = false) {
		const response = await fetch("/api/method/retail_management.historical_sales." + method +
			(save ? "" : "?" + new URLSearchParams(data)),
			save ? {method: "POST", headers: {"Content-Type": "application/json",
				"X-Frappe-CSRF-Token": document.querySelector('meta[name="csrf-token"]').content},
				body: JSON.stringify(data)} : {cache: "no-store"});
		const result = await response.json();
		if (!response.ok) throw Object.assign(new Error(result.message?.error?.message || "Операция недоступна."),
			{ status: response.status, code: result.message?.error?.code });
		return result.message;
	}
	function table(columns, rows) {
		const wrap = node("div"), result = node("table");
		wrap.className = "staff-scroll";
		result.className = "staff-table";
		const head = result.createTHead().insertRow();
		for (const text of columns) head.append(node("th", text));
		const body = result.createTBody();
		for (const values of rows) {
			const tr = body.insertRow();
			for (const value of values) {
				const td = tr.insertCell();
				if (value instanceof Node) td.append(value);
				else td.textContent = value ?? "—";
			}
		}
		wrap.append(result);
		return wrap;
	}
	function show(title, content, actions = []) {
		get("dialog-title").textContent = title;
		get("dialog-content").replaceChildren(content);
		dialogStatus.textContent = "";
		get("actions").replaceChildren(...actions, button("Закрыть", () => dialog.close()));
		if (!dialog.open) dialog.showModal();
	}
	function upper() {
		const { company, store } = fields;
		return {company: company.value, store: store.value};
	}
	function select(element, rows) {
		element.replaceChildren(...rows.map(([value, label]) => new Option(label, value)));
	}
	function money(value) {
		return value == null ? "—" : txt.format(value);
	}
	function input(label, value, setter, step, required = true) {
		const field = node("input");
		Object.assign(field, {type: "number", value: value ?? "", min: step === 1 ? 1 : 0, step, required});
		field.setAttribute("aria-label", label);
		field.onchange = () => { if (field.reportValidity()) setter(field.value === "" ? null : field.valueAsNumber); };
		return field;
	}
	function editRows(entries, archived) {
		return table(["Артикул", "Товар", "Штук", "Цена единицы", "Скидка за ед.",
			...(archived ? ["Себестоимость за ед."] : []), ""], entries.map(row => [
			row.sku, row.label, input("Количество " + row.sku, row.qty, v => row.qty = v, 1),
			input("Цена " + row.sku, row.price, v => row.price = v, ".01"),
			input("Скидка " + row.sku, row.discount, v => row.discount = v, ".01"),
			...(archived ? [input("Себестоимость " + row.sku, row.cost, v => row.cost = v, ".01", false)] : []),
			button("Удалить", () => { cart.delete(row.sku); draw(); }),
		]));
	}
	function draw() {
		get("basket").replaceChildren(editRows([...cart.values()], fields.mode.value === "archive"));
	}
	function add(row) {
		if (pending) throw new Error("Сначала проверьте предыдущую запись.");
		if (cart.has(row.name)) cart.get(row.name).qty++;
		else cart.set(row.name, {sku: row.name, label: row.item_name, qty: 1, price: null, discount: 0, cost: null});
		draw();
	}
	async function search(value, scan) {
		if (!value) return;
		const result = await api("products", {...upper(), query: value});
		if (scan && result.rows.length === 1) add(result.rows[0]);
		else get("products").replaceChildren(...(result.rows.length ?
			result.rows.map(row => button(row.item_name + " · " + row.name, () => add(row))) : [node("p", "Товары не найдены.")]));
	}
	const runSearch = RetailScanner.bind(get("query"), value => search(value, true), {onError: report});
	get("find").onclick = () => search(get("query").value.trim(), false).catch(report);
	function sendRows(rows) {
		return rows.map(({ sku, qty, price, discount, cost }) => ({
			sku, qty, price, discount, cost: fields.mode.value === "ledger" ? null : cost,
		}));
	}
	function checkInputs(root) {
		return [...root.querySelectorAll("input")].every(field => field.reportValidity());
	}
	function summary(plan) {
		const content = node("div");
		content.append(node("p", [types[plan.mode], plan.date, plan.time || "Время не указано",
			settings.stores.find(store => store.name === plan.store)?.store_name,
			plan.reference, tenderLabel(plan.payment)].filter(Boolean).join(" · ")),
			node("p", plan.mode === "ledger"
				? "Продажа спишет товар по FIFO и зарегистрирует поступление денег на фактическую дату."
				: "Продажа попадёт в управленческий архив. Остатки, деньги и кассовые смены не изменятся."),
			table(["Артикул", "Количество", "Цена", "Скидка за ед.", "Выручка", "Себестоимость"], plan.items.map(row =>
				[row.sku, row.qty, money(row.price), money(row.discount), money(row.amount), money(row.cost_total)])),
			node("p", "Итог " + money(plan.total) + " " + plan.currency),
			node("p", plan.margin === null ? "Валовая прибыль неизвестна. Есть строки без себестоимости." :
				"Валовая прибыль " + money(plan.margin) + " " + plan.currency));
		content.append(node("p", [plan.reason, plan.comment].filter(Boolean).join(" · ")));
		return content;
	}
	function setPending(value) {
		pending = value;
		if (value) sessionStorage.setItem(storageKey, JSON.stringify(value));
		else sessionStorage.removeItem(storageKey);
		retry.hidden = !value;
	}
	async function save() {
		if (!pending || busy) return;
		busy = true;
		try {
			const result = await api("save", pending, true);
			setPending(null);
			cart.clear();
			fields.reference.value = fields.comment.value = "";
			draw();
			dialog.close();
			status.textContent = "Операция " + result.name + " сохранена" + (result.invoice ? " · " + result.invoice : "") + ".";
			get("query").focus();
		} catch (error) {
			if (error.status && error.status < 500 && error.code !== "busy") setPending(null);
			report(error);
		} finally { busy = false; }
	}
	retry.onclick = save;
	get("preview").onclick = async () => {
		try {
			if (pending) return save();
			await runSearch.idle();
			if (!form.reportValidity() || !checkInputs(get("basket"))) return;
			const data = {...Object.fromEntries(new FormData(form)), items: sendRows([...cart.values()])};
			const quote = await api("preview", data, true);
			show("Подтвердите историческую продажу", summary(quote.plan), [button("Сохранить операцию", async () => {
				if (!pending) setPending({...data, quote: quote.quote, confirmed: true, key: crypto.randomUUID()});
				await save();
			})]);
		} catch (error) { report(error); }
	};
	fields.mode.onchange = draw;
	form.onsubmit = event => event.preventDefault();
	async function stores() {
		const choices = settings.stores.filter(row => row.company === fields.company.value)
			.map(row => [row.name, row.store_name]);
		select(fields.store, choices);
		select(journal.elements.store, [["", "Все торговые точки"], ...choices]);
		await payments();
	}
	async function payments() {
		const rows = fields.store.value ? await api("payments", upper()) : [];
		select(fields.payment, rows.map(row => [row.name, tenderLabel(row.name)]));
	}
	fields.company.onchange = () => stores().catch(report);
	fields.store.onchange = () => payments().catch(report);

	const journal = get("filter");
	async function listing(page = 1) {
		const result = await api("listing", {...upper(), ...Object.fromEntries(new FormData(journal)), page});
		get("records").replaceChildren(table(["Дата", "Номер", "Точка", "Режим", "Статус", "Итог", "Проводка"],
			result.rows.map(row => [row.posting_date, button(row.external_ref, () => detail(row.name)),
				settings.stores.find(store => store.name === row.store)?.store_name, types[row.mode],
				types[row.state], money(row.total), row.invoice])));
		if (page > 1) get("records").append(button("Назад", () => listing(page - 1)));
		if (result.next) get("records").append(button("Далее", () => listing(page + 1)));
	}
	journal.onsubmit = event => {event.preventDefault(); listing().catch(report);};
	async function detail(name) {
		const result = await api("detail", {name});
		const content = summary(result.payload);
		content.append(node("p", [result.name, result.owner, result.creation, types[result.state], result.invoice,
			result.payment_entry].filter(Boolean).join(" · ")));
		content.append(table(["Время", "Автор", "Действие", "Причина", "До", "После"],
			result.history.map(event => [event.creation, event.owner, types[event.action], event.reason,
				snapshot(event.old_payload), snapshot(event.new_payload)])));
		const actions = result.state === "Saved" ? [button("Отменить операцию", () => amend(result, "cancel"))] : [];
		if (result.state === "Saved" && result.mode === "archive")
			actions.unshift(button("Исправить корзину", () => amend(result, "correct")));
		show("Историческая операция " + result.name, content, actions);
	}
	function snapshot(payload) {
		if (!payload) return null;
		const plan = JSON.parse(payload), details = node("details");
		details.append(node("summary", money(plan.total)),
			table(["Артикул", "Штук", "Цена", "Скидка за ед.", "Себестоимость"], plan.items.map(row =>
				[row.sku, row.qty, money(row.price), money(row.discount), money(row.cost_total)])));
		return details;
	}
	function amend(result, action) {
		const box = node("div"), reason = node("input"), key = crypto.randomUUID();
		reason.required = true;
		reason.maxLength = 300;
		reason.setAttribute("aria-label", "Причина изменения");
		box.append(node("p", action === "cancel" && result.mode === "ledger" ?
			"При отмене ERPNext сторнирует платёж и продажу. При последующих движениях потребуется сверка." :
			"Укажите основание для журнала."), reason);
		const rows = result.payload.items.map(row => ({...row}));
		if (action === "correct") {
			box.append(table(["Артикул", "Штук", "Цена", "Скидка", "Себестоимость"], rows.map(row => [
				row.sku, input("Количество " + row.sku, row.qty, v => row.qty = v, 1),
				input("Цена " + row.sku, row.price, v => row.price = v, ".01"),
				input("Скидка " + row.sku, row.discount, v => row.discount = v, ".01"),
				input("Себестоимость " + row.sku, row.cost, v => row.cost = v, ".01", false),
			])));
		}
		show(action === "correct" ? "Исправить итог" : "Подтвердить отмену", box, [button("Подтвердить", async () => {
			if (!checkInputs(box)) return;
			await api("amend", {name: result.name, revision: result.revision, action, reason: reason.value.trim(), key,
				items: action === "correct" ? rows.map(({sku, qty, price, discount, cost}) => ({sku, qty, price, discount, cost})) : []}, true);
			await detail(result.name);
			if (journal.reportValidity()) await listing();
		})]);
	}
	(async () => {
		settings = await api("options");
		select(fields.company, settings.companies.map(name => [name, name]));
		await stores();
		const previousDay = new Date(settings.today + "T00:00:00Z");
		previousDay.setUTCDate(previousDay.getUTCDate() - 1);
		fields.date.max = previousDay.toISOString().slice(0, 10);
		journal.elements.end.value = settings.today;
		journal.elements.start.value = settings.today.slice(0, 8) + "01";
		if (!settings.configured) {
			status.textContent = "Сначала администратор подключает и сверяет исторический архив.";
			get("preview").disabled = true;
		}
		try { setPending(JSON.parse(sessionStorage.getItem(storageKey))); } catch { setPending(null); }
		const query = new URLSearchParams(location.search);
		if (query.has("operation")) await detail(query.get("operation"));
		if (query.has("journal")) {
			await listing();
			get("journal").scrollIntoView();
		}
	})().catch(report);
})();
