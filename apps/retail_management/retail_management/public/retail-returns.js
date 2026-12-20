(() => {
	const $ = (name) => document.getElementById("return-" + name);
	const dialog = $("dialog");
	const filter = $("filters");
	const csrf = document.querySelector('meta[name="csrf-token"]').content;
	const states = { none: "Без возврата", partial: "Частичный возврат", full: "Полный возврат",
		Pending: "На согласовании", Approved: "Одобрен", Rejected: "Отклонён", Cancelled: "Отозван",
		Used: "Использован", Expired: "Срок истёк" };
	const conditions = { resell: "Годен к продаже", damaged: "Повреждён", defect: "Брак", review: "На проверку" };
	let settings;

	function node(tag, text, attributes = {}) {
		const element = document.createElement(tag);
		if (text !== null) element.textContent = text;
		for (const [name, value] of Object.entries(attributes)) element.setAttribute(name, value);
		return element;
	}
	function say(text) {
		notice.textContent = text;
		notice.hidden = !text;
	}
	function showErrorHere(error) {
		if (dialog.open) {
			$("dialog-error").hidden = false;
			$("dialog-error").textContent = error instanceof TypeError ? "Нет связи. Повторите операцию." : error.message;
		} else showError(error);
	}
	async function api(method, values, post = false) {
		const url = "retail_management." + method;
		if (!post) return rpc(url + "?" + new URLSearchParams(values), { cache: "no-store" });
		return rpc(url, { method: "POST", headers: {
			"Content-Type": "application/json", "X-Frappe-CSRF-Token": csrf,
		}, body: JSON.stringify(values) });
	}
	async function write(method, values) {
		const bytes = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(JSON.stringify([method, values])));
		const id = "retail-return:" + Array.from(new Uint8Array(bytes), (byte) => byte.toString(16).padStart(2, "0")).join("");
		const key = sessionStorage.getItem(id) || crypto.randomUUID();
		sessionStorage.setItem(id, key);
		return api(method, { ...values, key }, true);
	}
	function button(text, run) {
		const el = node("button", text, { type: "button" });
		el.onclick = async () => {
			el.disabled = true;
			$("dialog-error").hidden = true;
			try { await run(); } catch (error) { showErrorHere(error); }
			finally { el.disabled = false; }
		};
		return el;
	}
	function putOptions(select, pairs) {
		select.replaceChildren(...pairs.map(([value, label]) => node("option", label, { value })));
	}
	function select(options, name) {
		const el = node("select", null, { "aria-label": name });
		putOptions(el, options);
		return el;
	}
	function field(label, input) {
		const wrapper = node("label", label);
		wrapper.append(input);
		return wrapper;
	}
	function table(headers, rows) {
		const box = node("div", null, { class: "staff-scroll" });
		const el = node("table", null, { class: "staff-table" });
		const head = el.createTHead().insertRow();
		for (const title of headers) head.append(node("th", title, { scope: "col" }));
		const body = el.createTBody();
		for (const values of rows) {
			const row = body.insertRow();
			for (const value of values) {
				const cell = row.insertCell();
				if (value instanceof Node) cell.append(value);
				else cell.textContent = value ?? "—";
			}
		}
		box.append(el);
		return box;
	}
	function show(title, content, actions = []) {
		$("dialog-title").textContent = title;
		$("dialog-content").replaceChildren(content);
		$("dialog-error").hidden = true;
		$("dialog-actions").replaceChildren(...actions, button("Закрыть", () => dialog.close()));
		if (!dialog.open) dialog.showModal();
	}
	function pagination(target, page, next, load) {
		target.replaceChildren();
		if (page > 1) target.append(button("Назад", () => load(page - 1)));
		if (next) target.append(button("Далее", () => load(page + 1)));
	}
	function formValues(form) {
		return Object.fromEntries(Array.from(new FormData(form), ([key, value]) => [key, value.trim()]));
	}
	function storeName(name) {
		return settings.stores.find((store) => store.name === name)?.store_name || name;
	}
	function person(name) {
		return settings.employees.find((row) => row.name === name)?.full_name || name;
	}
	function documentLink(doctype, name) {
		return node("a", name, { href: "/desk/" + doctype + "/" + encodeURIComponent(name),
			target: "_blank", rel: "noopener" });
	}
	async function loadSales(page = 1) {
		const result = await api("returns_views.sales", { ...formValues(filter), page });
		$("list").replaceChildren(result.rows.length ? table(
			["Продажа", "Дата и время", "Точка", "Продавец", "Шт.", "До скидки", "Скидка", "Оплачено", "Оплата", "Возвраты", "Статус"],
			result.rows.map((row) => {
				const money = (amount) => currency(amount, row.currency);
				return [button(row.name, () => sale(row.name)), row.posting_date + " " + row.posting_time.slice(0, 5),
					storeName(row.store), person(row.owner), row.total_qty, money(row.before_discount), money(row.discount),
					money(row.total), tenderLabel(row.mode), money(row.refunded), states[row.status]];
			})) : node("p", "Продажи по выбранным фильтрам не найдены."));
		pagination($("pages"), page, result.next, loadSales);
	}
	async function sale(name) {
		const data = await api("returns_views.sale", { sale: name });
		const money = (amount) => currency(amount, data.currency);
		const content = node("div", null);
		content.append(node("p", [data.warehouse, person(data.owner), data.date, data.time.slice(0, 5),
			tenderLabel(data.mode), money(data.total)].join(" · ")), documentLink("sales-invoice", data.sale));
		if (data.origin) {
			const info = node("p", "Исходный возврат при обмене ");
			info.append(documentLink("sales-invoice", data.origin));
			content.append(info);
		}
		if (data.approval) content.append(node("p", "Скидка согласована " + person(data.approval.decided_by) + " · " +
			data.approval.decided_at + " · " + data.approval.decision));
		content.append(table(["Артикул", "Размер", "Цвет", "Шт.", "Исходная цена", "Скидка", "Оплачено",
			"Себестоимость", "Возвращено", "Доступно"], data.lines.map((row) =>
			[row.sku, row.size, row.color, row.qty, money(row.rate), money(row.discount), money(row.paid),
				money(row.cost), row.returned, row.available])));
		for (const credit of data.credits) {
			const block = node("section", null);
			block.append(node("h3", "Возврат " + credit.name),
				node("p", [credit.creation, person(credit.owner), credit.retail_return_reason || "",
					money(credit.amount), credit.remaining ? "К выплате " + money(credit.remaining) :
						(credit.links.payments?.length ? "Расчёт зарегистрирован" : "Обязательство погашено")].join(" · ")),
				documentLink("sales-invoice", credit.name));
			if (credit.conditions.length) block.append(table(["Товар", "Шт.", "Состояние", "Склад"],
				credit.conditions.map((row) => [row.item_code, -row.qty, conditions[row.retail_return_condition],
					row.warehouse])));
			for (const item of credit.conditions) {
				if (!["damaged", "defect", "review"].includes(item.retail_return_condition) ||
					credit.links.writeoffs?.some(link => !link.retail_credit_line || link.retail_credit_line === item.name)) continue;
				for (const [action, label] of [["release", "Вернуть в продажу"], ["issue", "Списать"]]) {
					block.append(button(label + " · " + item.item_code, async () => {
						if (!confirm(label + " " + item.item_code + " · " + (-item.qty) + " шт.?")) return;
						await write("returns.disposition", {sale:name, credit:credit.name, row:item.name, action});
						await sale(name);
					}));
				}
			}
			for (const [key, type, label] of [
				["payments", "payment-entry", "Расчёт"], ["replacements", "sales-invoice", "Замена"],
				["offsets", "journal-entry", "Взаимозачёт"], ["writeoffs", "stock-entry", "Списание"],
			]) for (const link of credit.links[key] || []) {
				const row = node("p", (link.purpose === "Material Transfer" ? "Возвращено в продажу" : label) + " ");
				row.append(documentLink(type, link.name));
				if (key === "payments") row.append(" · " + [money(link.paid_amount), tenderLabel(link.mode_of_payment),
					link.retail_settlement_shift, link.retail_payment_basis, link.reference_no].filter(Boolean).join(" · "));
				block.append(row);
			}
			if (credit.remaining > 0 && credit.retail_return_store) block.append(button("Зарегистрировать выплату",
				() => payout(data, credit)));
			content.append(block);
		}
		const actions = data.lines.some((row) => row.available > 0) ? [
			button("Оформить возврат", () => adjustment(data, false, false)),
			button("Частичный возврат", () => adjustment(data, true, false)),
			button("Обмен товара", () => adjustment(data, true, true)),
		] : [];
		show("Продажа " + name, content, actions);
	}
	function paymentControls(data, mode) {
		const store = settings.stores.find((row) => row.name === data.store);
		const profileNames = settings.profiles.filter((row) => row.warehouse === data.warehouse).map((row) => row.name);
		const payment = select([[mode, tenderLabel(mode)], ...settings.modes.filter((row) =>
			row.company === store?.company && row.name !== mode).map((row) => [row.name, tenderLabel(row.name)])], "Способ расчёта");
		const shift = select([["", "Вне смены"], ...settings.shifts.filter((row) => profileNames.includes(row.pos_profile))
			.map((row) => [row.name, row.name + " · " + person(row.user)])], "Смена расчёта");
		const reference = node("input", null, { maxlength: "140" });
		const reason = node("input", null, { maxlength: "500" });
		const content = node("div", null, { class: "return-filters" });
		content.append(field("Способ расчёта", payment), field("Смена расчёта", shift),
			field("Номер фактического платежа", reference), field("Основание изменения способа", reason));
		return { content, get values() { return { mode: payment.value, shift: shift.value,
			reference: reference.value.trim(), payment_reason: reason.value.trim() }; } };
	}
	async function payout(data, credit) {
		settings = await api("returns_views.options", {});
		const payment = paymentControls(data, credit.retail_return_mode);
		const content = node("div", null);
		content.append(node("p", "К выплате " + currency(credit.remaining, data.currency)), payment.content);
		show("Зарегистрировать выплату", content, [button("Подтвердить фактическую выплату", async () => {
			const result = await write("returns.pay", { credit: credit.name, ...payment.values });
			say("Выплата зарегистрирована · " + result.payment);
			await sale(data.sale);
		}), button("К продаже", () => sale(data.sale))]);
	}
	async function adjustment(data, partial, exchange) {
		settings = await api("returns_views.options", {});
		const title = exchange ? "Обмен товара" : partial ? "Частичный возврат" : "Оформить возврат";
		const content = node("div", null);
		const open = data.lines.filter((row) => row.available > 0);
		const money = (amount) => currency(amount, data.currency);
		const controls = [];
		content.append(table(["Артикул", "Доступно", "Количество к возврату", "Состояние"], open.map((row) => {
			const qty = node("input", null, { type: "number", min: "0", max: row.available, step: "1", required: "",
				"aria-label": "Вернуть " + row.sku, value: partial ? "0" : row.available });
			qty.readOnly = !partial;
			const condition = select(Object.entries(conditions), "Состояние " + row.sku);
			controls.push({ row: row.row, qty, condition });
			return [row.sku, row.available, qty, condition];
		})));
		const category = select(["Не подошёл размер", "Не подошёл фасон", "Обнаружен брак", "Покупатель передумал", "Ошибка при продаже", "Иное"]
			.map((name) => [name, name]), "Причина возврата");
		const reason = node("input", null, { maxlength: "450" });
		content.append(field("Причина возврата", category), field("Комментарий", reason));
		const replacements = [];
		const payment = paymentControls(data, data.mode);
		const newItems = node("div", null);
		function addReplacement() {
			const row = node("div", null, { class: "return-nav" });
			const sku = node("input", null, { required: "", maxlength: "140", "aria-label": "Артикул замены" });
			const qty = node("input", null, { required: "", type: "number", min: "1", max: "1000",
				value: "1", "aria-label": "Количество замены" });
			const group = { sku, qty };
			replacements.push(group);
			row.append(field("Артикул замены", sku), field("Количество замены", qty),
				button("Удалить позицию", () => { replacements.splice(replacements.indexOf(group), 1); row.remove(); }));
			newItems.append(row);
		}
		if (exchange) {
			addReplacement();
			content.append(newItems, button("Добавить позицию замены", addReplacement), payment.content);
		}
		const calculate = button("Рассчитать", async () => {
			if (![...controls.map((row) => row.qty), ...replacements.flatMap((row) => [row.sku, row.qty])]
				.every((input) => input.reportValidity())) return;
			const items = controls.filter((row) => row.qty.valueAsNumber > 0).map((row) =>
				({ row: row.row, qty: row.qty.valueAsNumber, condition: row.condition.value }));
			if (!items.length) throw new Error("Укажите количество возвращаемых товаров.");
			if (category.value === "Иное" && !reason.value.trim()) throw new Error("Укажите основание возврата.");
			const base = { sale: data.sale, items, reason: [category.value, reason.value.trim()].filter(Boolean).join(" · ") };
			const replacement = replacements.map((row) => ({ sku: row.sku.value.trim(), qty: row.qty.valueAsNumber }));
			const values = exchange ? { ...base, replacement } : base;
			const result = await api(exchange ? "returns.exchange_preview" : "returns.preview", values, true);
			const preview = node("div", null, { class: "return-result" });
			preview.append(node("p", "Исходный склад " + result.warehouse + " · Оплачено " + money(result.paid)),
				node("p", result.reason),
				node("p", "Сумма возврата " + money(result.refund) + " · Восстановленная себестоимость " +
					money(result.cost) + " · Изменение валовой прибыли " + money(result.margin_change)),
				table(["Артикул", "Количество", "Состояние"], result.lines.map((row) =>
					[row.sku, row.qty, conditions[row.condition]])));
			const settlement = payment.values;
			if (exchange) preview.append(node("p", "Стоимость замены " + money(result.replacement.total)),
				node("strong", result.delta < 0 ? "Вернуть разницу " + money(-result.delta)
					: result.delta > 0 ? "Доплата покупателя " + money(result.delta) : "Равноценный обмен"));
			show(title + " · подтверждение", preview, [
				button(exchange ? "Провести обмен" : "Провести возврат", async () => {
					const response = await write(exchange ? "returns.exchange" : "returns.create",
						exchange ? { ...values, ...settlement, confirmed_delta: result.delta } : values);
					say((exchange ? "Обмен проведён · " : "Возврат проведён · ") + response.credit);
					await sale(data.sale);
					await loadSales();
				}), button("Изменить", () => show(title, content, [calculate])),
			]);
		});
		show(title, content, [calculate, button("К продаже", () => sale(data.sale))]);
	}
	async function requests(page = 1) {
		const result = await api("returns_views.requests", { page });
		$("requests").replaceChildren(result.rows.length ? table(
			["Время", "Точка", "Продавец", "Корзина", "Основание", "Статус", "Решение", "Действие"],
			result.rows.map((row) => [row.creation.slice(0, 16), row.warehouse, person(row.owner),
				currency(row.snapshot.total, row.snapshot.currency), row.basis, states[row.state],
				row.decision, button("Открыть запрос", () => discount(row))])) : node("p", "Запросов на скидку пока нет."));
		pagination($("request-pages"), page, result.next, requests);
	}
	function discount(row) {
		const money = (amount) => currency(amount, row.snapshot.currency);
		const content = node("div", null);
		content.append(node("p", [states[row.state], row.warehouse, row.shift, person(row.owner), row.basis].join(" · ")),
			table(["Артикул", "Количество", "Цена", "Сумма"], row.snapshot.items.map((item) =>
				[item.sku, item.qty, money(item.price), money(item.amount)])));
		if (row.decided_by) content.append(node("p",
			"Решение " + [person(row.decided_by), row.decided_at, row.decision].join(" · ")));
		if (row.terms) content.append(node("p", "Согласованная скидка " + money(row.terms.discount) +
			" · Итог " + money(row.terms.estimate)));
		if (row.sale) content.append(documentLink("sales-invoice", row.sale));
		const actions = [];
		if (["Pending", "Approved"].includes(row.state)) {
			const reason = node("input", null, { required: "", maxlength: "500" });
			const decide = async (action, values = {}) => {
				if (!reason.reportValidity()) return;
				await api("discounts.decide", { request: row.name, action, reason: reason.value.trim(), ...values }, true);
				dialog.close();
				await requests();
			};
			if (row.state === "Pending") {
				const target = select([["", "Вся покупка"], ...row.snapshot.items.map((item) =>
					[item.sku, item.sku + " · " + item.name])], "Область скидки");
				const kind = select([["percent", "Процент"], ["fixed", "Фиксированная сумма"]], "Тип скидки");
				const value = node("input", null, { required: "", min: "0.01", step: "0.01", type: "number" });
				const controls = node("div", null, { class: "return-filters" });
				controls.append(field("Область скидки", target), field("Тип скидки", kind),
					field("Размер скидки", value), field("Основание решения", reason));
				const result = node("p", "Итог до скидки " + money(row.snapshot.total), { class: "return-result" });
				content.append(controls, result);
				let confirmed = null;
				const approve = button("Одобрить скидку", () => decide("approve", confirmed));
				approve.disabled = true;
				for (const input of [kind, target, value]) input.addEventListener("input", () => { approve.disabled = true; });
				actions.push(button("Рассчитать скидку", async () => {
					if (!value.reportValidity()) return;
					const values = { kind: kind.value, sku: target.value, value: value.valueAsNumber };
					const quote = await api("returns_views.discount_preview", { request: row.name, ...values }, true);
					confirmed = values;
					result.textContent = "До скидки " + money(quote.total) + " · После скидки " + money(quote.estimate) +
						" · Оценка себестоимости " + money(quote.cost) + " · Валовая прибыль до скидки " + money(quote.before_margin) +
						" · Валовая прибыль после скидки " + money(quote.margin);
					approve.disabled = false;
				}), approve, button("Отклонить", () => decide("reject")));
			} else {
				content.append(field("Основание отзыва", reason));
				actions.push(button("Отозвать скидку", () => decide("cancel")));
			}
		}
		show("Запрос на скидку " + row.name, content, actions);
	}
	async function financial() {
		const { from_date, to_date, store } = formValues(filter);
		const result = await api("returns_views.financial", { from_date, to_date, store });
		const keys = ["gross", "discounts", "sales", "returns", "net_revenue", "cost", "restored", "net_cost", "margin"];
		$("money").replaceChildren(result.length ? table(
			["Точка", "До скидки", "Скидки", "Продажи", "Возвраты", "Чистая выручка", "Себестоимость продаж",
				"Восстановлено", "Чистая себестоимость", "Валовая прибыль"],
			result.map((row) => [storeName(row.store), ...keys.map((key) => currency(row[key], row.currency))]))
			: node("p", "Нет операций за период."));
	}
	filter.onsubmit = (event) => { event.preventDefault(); loadSales().catch(showErrorHere); };
	$("show-finance").onclick = () => financial().catch(showErrorHere);
	$("refresh-discounts").onclick = () => requests().catch(showErrorHere);
	const seasonal = $("seasonal");
	const priceLists = () => putOptions(seasonal.elements.price_list, [...new Set(settings.profiles.filter(
		(row) => row.company === seasonal.elements.company.value && row.selling_price_list).map((row) => row.selling_price_list))]
		.map((name) => [name, name]));
	seasonal.elements.company.onchange = priceLists;
	seasonal.onsubmit = async (event) => {
		event.preventDefault();
		try {
			const values = formValues(seasonal);
			const result = await api("discounts.seasonal", { ...values, price: Number(values.price) }, true);
			say("Акционная цена сохранена · " + result.price);
		} catch (error) { showErrorHere(error); }
	};
	async function init() {
		settings = await api("returns_views.options", {});
		for (const name of ["from_date", "to_date"]) filter.elements[name].value = settings.today;
		putOptions(filter.elements.store, [["", "Все точки"], ...settings.stores.map((row) => [row.name, row.store_name])]);
		putOptions(filter.elements.employee, [["", "Все продавцы"], ...settings.employees.map((row) => [row.name, row.full_name])]);
		putOptions(seasonal.elements.company, settings.companies.map((name) => [name, name]));
		priceLists();
		await Promise.all([loadSales(), requests()]);
	}
	init().catch(showErrorHere);
})();
