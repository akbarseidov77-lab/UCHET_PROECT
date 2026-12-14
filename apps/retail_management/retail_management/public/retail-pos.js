(() => {
	const $ = (name) => document.getElementById("pos-" + name);
	const dialog = $("dialog");
	const cart = new Map();
	let context, pending, busy = false, quoteKey, query = "", productPage = 1, historyPage = 1, shiftPage = 1;
	let access = false;
	const csrf = document.querySelector('meta[name="csrf-token"]').content;
	const apiRoot = "/api/method/retail_management.cashier.";

	function node(tag, text, attributes = {}) {
		const element = document.createElement(tag);
		if (text !== null) element.textContent = text;
		for (const [key, value] of Object.entries(attributes)) element.setAttribute(key, value);
		return element;
	}
	function money(value) {
		return currency(value, context?.currency || "RUB");
	}
	function stamp(date, time) {
		if (!date) return "";
		const [year, month, day] = date.slice(0, 10).split("-");
		return [day, month, year].join(".") + (time ? " · " + time.slice(0, 5) : "");
	}
	function decimal(value) {
		return Math.round(Number(value) * 100) / 100;
	}
	function key(kind) {
		return "retail-pos:" + context.device_scope + ":" +
			(kind === "pending" ? kind : context.shift + ":" + kind);
	}
	function read(kind) {
		try { return JSON.parse(localStorage.getItem(key(kind))); } catch { return null; }
	}
	function save(kind, value) {
		if (value === null) localStorage.removeItem(key(kind));
		else localStorage.setItem(key(kind), JSON.stringify(value));
	}
	function say(text) {
		notice.textContent = text;
		notice.hidden = !text;
	}
	function message(error) {
		return error instanceof TypeError || !navigator.onLine ? "Нет связи с сервером. Повторите попытку."
			: error.message;
	}
	async function call(method, values = {}, post = false, root = apiRoot) {
		const response = await fetch(root + method + (post ? "" : "?" + new URLSearchParams(values)), post ? {
			method: "POST", headers: { "Content-Type": "application/json", "X-Frappe-CSRF-Token": csrf },
			body: JSON.stringify(values),
		} : { cache: "no-store" });
		const body = await response.json().catch(() => null);
		if (!response.ok) {
			if (response.status === 401 || response.status === 403) {
				access = false;
				cart.clear();
				$("outlet").textContent = "Касса недоступна";
				$("identity").textContent = "";
				$("shift").textContent = "Доступ к торговой точке прекращён.";
				for (const item of ["products", "history", "totals", "payment-totals"]) $(item).replaceChildren();
				renderCart();
			}
			const detail = body?.message?.error || {};
			throw Object.assign(new Error(detail.message || (response.status === 403 ?
				"Доступ к торговой точке прекращён." : "Операция не подтверждена сервером.")), detail,
				{ status: response.status });
		}
		if (!body || !("message" in body)) throw new TypeError("Unexpected response");
		return body.message;
	}
	function showErrorInDialog(error) {
		$("dialog-error").textContent = message(error);
		$("dialog-error").hidden = false;
	}
	function button(text, action, attrs = {}) {
		const el = node("button", text, { type: "button", ...attrs });
		el.onclick = async () => {
			if (el.disabled) return;
			el.disabled = true;
			try { await action(); }
			catch (error) { if (dialog.open) showErrorInDialog(error); else say(message(error)); }
			finally { el.disabled = false; }
		};
		return el;
	}
	function opt(el, value, text) {
		el.append(node("option", text, { value }));
	}
	function table(headers, rows) {
		const box = node("div", null, { class: "staff-scroll" });
		const table = node("table", null, { class: "staff-table" });
		const head = table.createTHead().insertRow();
		for (const name of headers) head.append(node("th", name, { scope: "col" }));
		const body = table.createTBody();
		for (const cells of rows) {
			const row = body.insertRow();
			for (const value of cells) {
				const cell = row.insertCell();
				if (value instanceof Node) cell.append(value);
				else cell.textContent = value ?? "—";
			}
		}
		box.append(table);
		return box;
	}
	function show(title, content, actions = []) {
		$("dialog-title").textContent = title;
		$("dialog-error").hidden = true;
		$("dialog-content").replaceChildren(content);
		$("dialog-actions").replaceChildren(...actions, button("Закрыть", () => {
			if (busy) return;
			dialog.close();
		}));
		if (!dialog.open) dialog.showModal();
	}
	dialog.addEventListener("cancel", (event) => { if (busy) event.preventDefault(); });

	function photo(row) {
		return row.photo?.startsWith("/files/")
			? node("img", null, { class: "pos-photo", src: row.photo, alt: "" })
			: node("div", null, { class: "pos-photo", "aria-hidden": "true" });
	}
	function description(row, stock = false) {
		const box = node("div", null, { class: "pos-description" });
		box.append(node("strong", row.name || row.sku), node("span", [row.sku, row.size, row.color].filter(Boolean).join(" · ")));
		if (stock) box.append(node("small", money(row.price) + " · В наличии " + row.available));
		return box;
	}
	function allowed() {
		return access && context?.shift && !pending && !busy && navigator.onLine;
	}
	function renderCart() {
		const locked = !allowed();
		$("cart-lines").replaceChildren();
		for (const row of cart.values()) {
			const box = node("div", null, { class: "pos-line" });
			const input = node("input", null, { type: "number", class: "pos-number", min: "1", step: "1",
				max: String(Math.max(1, Math.min(row.available, 1000))), "aria-label": "Количество " + row.sku });
			input.value = row.qty;
			input.disabled = locked;
			input.onchange = () => {
				try { change(row, Number(input.value)); }
				catch (error) { input.value = row.qty; say(message(error)); }
			};
			const actions = node("div", null, { class: "pos-actions" });
			const controls = [
				button("−", () => change(row, row.qty - 1), { "aria-label": "Уменьшить " + row.sku }),
				button("+", () => change(row, row.qty + 1), { "aria-label": "Увеличить " + row.sku }),
				button("Удалить", () => { assertEditable(); cart.delete(row.sku); edited(); },
					{ "aria-label": "Удалить " + row.sku }),
			];
			controls.forEach((el) => { el.disabled = locked; });
			actions.append(controls[0], input, controls[1], controls[2],
				node("strong", money(decimal(row.price * row.qty))));
			const details = description(row, true);
			if (row.issue) details.append(node("span", row.issue, { role: "status" }));
			box.append(photo(row), details, actions);
			$("cart-lines").append(box);
		}
		const rows = [...cart.values()];
		$("empty").hidden = !!rows.length;
		$("quantity").textContent = rows.reduce((sum, row) => sum + row.qty, 0) + " шт.";
		$("total").textContent = money(rows.reduce((sum, row) => sum + decimal(row.qty * row.price), 0));
		$("clear").disabled = locked || !rows.length;
		$("discount").disabled = locked || !rows.length;
		$("checkout").disabled = !access || !context?.shift || !!pending || busy || !navigator.onLine;
		$("payment").disabled = locked;
		$("scan").disabled = locked;
		$("scan-add").disabled = locked;
		$("open").disabled = !!pending || busy || !navigator.onLine || !access;
		$("close").disabled = $("open").disabled;
		$("pending").hidden = !pending || !access;
		$("recover").disabled = busy || !navigator.onLine;
		$("offline").hidden = navigator.onLine;
	}
	function assertEditable() {
		if (!allowed()) throw new Error(pending ? "Сначала проверьте результат предыдущей продажи." :
			!navigator.onLine ? "Нет связи с сервером." : "Откройте смену перед продажей.");
	}
	function edited() {
		quoteKey = null;
		save("discount", null);
		$("discount-state").textContent = "";
		save("cart", [...cart.values()].map(({ sku, qty, price }) => ({ sku, qty, price })));
		renderCart();
	}
	function change(row, qty) {
		assertEditable();
		if (!Number.isInteger(qty) || qty < 1 || qty > 1000) throw new Error("Введите целое количество от 1 до 1000.");
		if (qty > row.available) throw new Error("Доступный остаток " + row.available + " шт.");
		row.qty = qty;
		row.issue = "";
		edited();
	}
	function add(product) {
		assertEditable();
		const prior = cart.get(product.sku);
		const qty = (prior?.qty || 0) + 1;
		if (qty > product.available) throw new Error("Доступный остаток " + product.available + " шт.");
		if (prior) {
			prior.available = product.available;
			prior.qty = qty;
			if (prior.price !== product.price) prior.issue = "Цена изменилась. Проверьте итог перед оплатой.";
		} else {
			if (cart.size >= 40) throw new Error("В одной продаже может быть до 40 позиций.");
			cart.set(product.sku, { ...product, qty });
		}
		edited();
		say("Товар добавлен.");
	}
	async function restore() {
		const rows = read("cart");
		if (!Array.isArray(rows) || !rows.length) return;
		for (const row of rows) {
			if (typeof row.sku === "string" && Number.isInteger(row.qty) && row.qty > 0 && Number.isFinite(row.price)) {
				cart.set(row.sku, { ...row, available: 0, issue: "Проверяем остаток." });
			}
		}
		renderCart();
		const { rows: checked } = await call("restore", { items: items() }, true);
		const bySku = new Map(checked.map((row) => [row.sku, row]));
		for (const [sku, row] of cart) {
			const current = bySku.get(sku);
			if (current) cart.set(sku, { ...current, qty: row.qty, price: row.price, issue:
				current.available < row.qty ? "Изменился остаток." : row.price !== current.price ?
					"Цена изменилась. Проверьте итог перед оплатой." : "" });
			else row.issue = "Товар недоступен. Удалите позицию.";
		}
		renderCart();
	}
	function items() {
		return [...cart.values()].map(({ sku, qty }) => ({ sku, qty }));
	}
	const scan = RetailScanner.bind($("scan"), async (code, shift) => {
		if (shift !== context?.shift) throw new Error("Смена изменилась. Отсканируйте товар заново.");
		assertEditable();
		add(await call("lookup", { query: code }));
	}, {
		capture: () => context?.shift,
		onError: (error) => say(message(error)),
	});
	$("scan-add").onclick = scan;
	async function search(page) {
		const result = await call("search", { query, page });
		productPage = page;
		$("products").replaceChildren();
		for (const row of result.rows) {
			const el = node("div", null, { class: "pos-product" });
			el.append(photo(row), description(row, true), button("Добавить", () => add(row),
				{ "aria-label": "Добавить " + row.sku }));
			$("products").append(el);
		}
		if (!result.rows.length) $("products").append(node("p", "Подходящих товаров с ценой на этой странице нет."));
		$("product-pages").hidden = page === 1 && !result.next;
		$("products-prev").disabled = page === 1;
		$("products-next").disabled = !result.next;
	}
	$("search").onsubmit = async (event) => {
		event.preventDefault();
		query = $("query").value.trim();
		if (!query) return;
		try { await search(1); } catch (error) { say(message(error)); }
	};
	$("products-prev").onclick = () => search(productPage - 1).catch((error) => say(message(error)));
	$("products-next").onclick = () => search(productPage + 1).catch((error) => say(message(error)));
	$("clear").onclick = () => {
		const content = node("p", "Удалить все позиции из текущей корзины?");
		show("Очистить корзину", content, [button("Очистить корзину", () => {
			assertEditable(); cart.clear(); edited(); dialog.close(); $("scan").focus();
		})]);
	};

	const discountRoot = "/api/method/retail_management.discounts.";
	const discountStates = { Pending: "На согласовании", Approved: "Скидка одобрена",
		Rejected: "Запрос отклонён", Cancelled: "Скидка отозвана", Expired: "Срок согласования истёк",
		Used: "Скидка использована" };
	function checkoutBase(currentKey) {
		const payment = $("payment").value;
		if (!payment) throw new Error("Выберите способ оплаты.");
		quoteKey = currentKey || quoteKey || crypto.randomUUID();
		return { key: quoteKey, payment, items: items() };
	}
	async function discountState(saved) {
		const state = await call("status", { key: saved.key }, false, discountRoot);
		$("discount-state").textContent = state ? discountStates[state.state] : "";
		return state;
	}
	function resetApproval() {
		quoteKey = null;
		save("discount", null);
		$("discount-state").textContent = "";
	}
	$("payment").onchange = resetApproval;
	$("discount").onclick = async () => {
		try {
			await scan.idle();
			assertEditable();
			const saved = read("discount");
			const existing = saved ? await discountState(saved) : null;
			if (existing) {
				const panel = node("div", null);
				panel.append(node("p", discountStates[existing.state]), node("p", existing.decision || ""));
				const actions = existing.state === "Approved" ? [button("Проверить итог со скидкой", () => prepare(saved.key))]
					: existing.state === "Pending" ? [] : [button("Новый запрос", () => {
						resetApproval();
						dialog.close();
						$("discount").click();
					})];
				show("Согласование скидки", panel, actions);
				return;
			}
			const base = checkoutBase();
			const result = await call("quote", base, true);
			const reason = node("input", null, { required: "", maxlength: "500" });
			const panel = node("div", null);
			const label = node("label", "Причина запроса");
			label.append(reason);
			panel.append(node("p", "Итог до скидки " + money(result.total)), label);
			show("Запросить скидку", panel, [button("Отправить владельцу", async () => {
				if (!reason.reportValidity()) return;
				await call("request", { ...base, quote: result.quote, reason: reason.value.trim() }, true, discountRoot);
				save("discount", { key: base.key, payment: base.payment });
				$("discount-state").textContent = discountStates.Pending;
				dialog.close();
			})]);
		} catch (error) { say(message(error)); }
	};

	async function prepare(currentKey = null, previous = null) {
		await scan.idle();
		assertEditable();
		if (!cart.size) throw new Error("Добавьте товары в корзину.");
		const base = checkoutBase(currentKey);
		const payment = base.payment;
		let result;
		try {
			result = await call("quote", base, true);
		} catch (error) {
			if (error.code === "discount_changed") resetApproval();
			throw error;
		}
		const content = node("div", null);
		const old = new Map(previous ? previous.items.map((row) => [row.sku, row.price]) :
			[...cart].map(([sku, row]) => [sku, row.price]));
		const oldTotal = previous?.total ?? decimal([...cart.values()].reduce((sum, row) => sum + row.price * row.qty, 0));
		const changed = oldTotal !== result.total || result.items.some((row) => decimal(old.get(row.sku)) !== decimal(row.price));
		if (result.discount) content.append(node("p", "Согласованная скидка " + money(result.discount) +
			" · До скидки " + money(result.before_discount), { class: "pos-alert" }));
		if (changed) content.append(node("p", "Прежний итог " + money(oldTotal) +
			" · Актуальный итог " + money(result.total), { class: "pos-alert" }));
		content.append(table(["Товар", "Количество", "Цена за единицу", "Сумма"],
			result.items.map((row) => [row.name + " · " + row.sku, row.qty,
				decimal(old.get(row.sku)) === decimal(row.price) ? money(row.price) :
					money(old.get(row.sku)) + " → " + money(row.price), money(row.amount)])));
		content.append(node("strong", money(result.total) + " · " + payment));
		let cash;
		if (result.cash) {
			cash = node("input", null, { type: "number", min: String(result.total), step: "0.01", required: "",
				"aria-label": "Получено наличными" });
			const changeDue = node("p", "Сдача " + money(0), { role: "status" });
			cash.value = String(result.total);
			cash.oninput = () => {
				changeDue.textContent = cash.valueAsNumber >= result.total ?
					"Сдача " + money(decimal(cash.valueAsNumber - result.total)) : "Нужно доплатить.";
			};
			const label = node("label", "Получено наличными");
			label.append(cash);
			content.append(label, changeDue);
		}
		show(changed ? "Цена изменилась. Подтвердите новую сумму" : "Подтвердите оплату", content, [
			button(changed ? "Подтвердить новую сумму" : "Подтвердить продажу", async () => {
				if (cash && !cash.reportValidity()) return;
				if (!context || context.shift !== result.shift || !allowed() ||
					JSON.stringify(items()) !== JSON.stringify(base.items)) {
					throw new Error("Состав корзины или состояние кассы изменились. Проверьте итог заново.");
				}
				const value = { ...base, quote: result.quote, received: cash ? cash.valueAsNumber : null };
				const submit = async () => {
					pending = read("pending");
					if (pending) {
						dialog.close();
						renderCart();
						return;
					}
					save("pending", { shift: result.shift, request: value });
					pending = read("pending");
					await sendPending();
				};
				if (navigator.locks) await navigator.locks.request(key("pending"), submit);
				else await submit();
			}),
		]);
	}
	$("checkout").onclick = () => prepare().catch((error) => say(message(error)));
	async function finish(result, shift) {
		if (shift === context.shift) {
			resetApproval();
			cart.clear();
			save("cart", null);
		}
		save("pending", null);
		pending = null;
		quoteKey = null;
		renderCart();
		showReceipt(result, true);
		say("Продажа успешно проведена.");
		await refreshHistory();
	}
	async function sendPending() {
		if (busy || !pending) return;
		busy = true;
		renderCart();
		try {
			const data = pending;
			const result = await call("sale", data.request, true);
			await finish(result, data.shift);
		} catch (error) {
			const uncertain = error.status === undefined || error.status >= 500 || error.code === "busy" ||
				error.status === 403 || error.status === 401;
			if (uncertain) {
				dialog.close();
				$("pending-message").textContent = message(error) + " Сохранён ключ исходного запроса.";
			} else {
				const oldKey = pending?.request.key;
				save("pending", null);
				pending = null;
				dialog.close();
				if (error.code === "discount_changed") resetApproval();
				if (error.code === "price_changed" || error.code === "quote_required") {
					busy = false;
					await prepare(oldKey, error.previous);
				} else say(message(error));
			}
		} finally {
			busy = false;
			renderCart();
		}
	}
	async function recover(retry = true) {
		if (!pending || busy || !access || !navigator.onLine) return;
		const saved = pending;
		try {
			const status = await call("status", { key: saved.request.key }, true);
			if (pending?.request.key !== saved.request.key) return;
			if (status.state === "complete") await finish(status.result, saved.shift);
			else if (retry) await sendPending();
		} catch (error) {
			$("pending-message").textContent = message(error);
		}
	}
	$("recover").onclick = () => recover();
	function showReceipt(record, paid = false) {
		const content = node("article", null, { class: "pos-receipt" });
		content.append(node("strong", record.outlet || context.outlet_label),
			node("p", [record.sale, stamp(record.date, record.time)].filter(Boolean).join(" · ")),
			table(["Товар", "Кол-во", "Цена", "Сумма"], (record.items || []).map((row) =>
				[row.name + " · " + row.sku, row.qty, money(row.price), money(row.amount)])),
			node("p", "Итого " + money(record.total) + " · " + (record.payment || "")),
			node("p", "Внутреннее подтверждение покупки. Не является фискальным кассовым чеком."));
		if (record.change !== null && record.change !== undefined) {
			content.append(node("p", "Получено " + money(record.received) + " · Сдача " + money(record.change)));
		}
		show(paid ? "Продажа проведена" : "Подтверждение покупки", content, [
			button("Печать", () => {
				document.body.classList.add("pos-print");
				window.print();
				document.body.classList.remove("pos-print");
			}), ...(paid ? [button("Следующий покупатель", () => { dialog.close(); $("scan").focus(); })] : []),
		]);
	}
	async function loadHistory(page = 1) {
		const result = await call("history", { shift: $("history-shift").value, page });
		historyPage = page;
		$("history").replaceChildren(result.rows.length ? table(["Продажа", "Дата", "Количество", "Сумма", "Оплата", "Состав"],
			result.rows.map((row) => [
				button(row.sale, async () => showReceipt(await call("receipt", { sale: row.sale }))),
				stamp(row.date, row.time), row.quantity, money(row.total), row.payment,
				row.items.map((item) => item.name + " × " + item.qty).join(", "),
			])) : node("p", "В этой смене пока нет продаж."));
		$("history-pages").hidden = page === 1 && !result.next;
		$("history-prev").disabled = page === 1;
		$("history-next").disabled = !result.next;
	}
	async function loadShifts(page = 1) {
		const result = await call("shifts", { page });
		shiftPage = page;
		const el = $("history-shift");
		if (page === 1) el.replaceChildren(node("option", "Текущая смена", { value: "" }));
		for (const row of result.rows) if (row.name !== context.shift) {
			opt(el, row.name, stamp(row.period_start_date, row.period_start_date.slice(11)) + " · " + row.name);
		}
		$("more-shifts").hidden = !result.next;
	}
	async function refreshHistory() {
		if (!access) return;
		try {
			await loadHistory();
			if (context.shift) {
				const data = await call("shift_totals");
				$("totals").textContent = data.sales_count + " продаж · " + data.quantity + " шт. · Оборот " + money(data.total);
				$("payment-totals").replaceChildren(...data.payments.map((line) => node("p",
					line.name + " · " + money(line.net) + (line.refunds ? " · Возвраты " + money(line.refunds) : "") + (line.cash ? " · Ожидается " + money(line.expected) : ""))));
			}
		} catch (error) { say(message(error)); }
	}
	$("history-shift").onchange = () => loadHistory().catch((error) => say(message(error)));
	$("history-prev").onclick = () => loadHistory(historyPage - 1).catch((error) => say(message(error)));
	$("history-next").onclick = () => loadHistory(historyPage + 1).catch((error) => say(message(error)));
	$("more-shifts").onclick = () => loadShifts(shiftPage + 1).catch((error) => say(message(error)));
	$("open").onclick = () => {
		const fields = node("div", null);
		const cash = node("select", null, { "aria-label": "Наличный способ оплаты" });
		const modes = context.payment_options.filter((mode) => mode.cash);
		for (const mode of modes) opt(cash, mode.name, mode.name);
		const opening = node("input", null, { type: "number", min: "0", step: "0.01", required: "",
			"aria-label": "Наличные при открытии" });
		opening.value = "0";
		opening.disabled = !modes.length;
		if (modes.length) {
			const label = node("label", "Наличный способ оплаты");
			label.append(cash);
			fields.append(label);
		}
		const label = node("label", "Наличные при открытии");
		label.append(opening);
		fields.append(label);
		show("Открыть смену", fields, [button("Подтвердить открытие", async () => {
			if (!opening.reportValidity()) return;
			await call("open_shift", { opening: opening.valueAsNumber, cash_mode: cash.value }, true);
			dialog.close();
			await load();
			$("scan").focus();
		})]);
	};
	$("close").onclick = async () => {
		await scan.idle();
		try {
			if (pending) throw new Error("Сначала выясните результат отправленной продажи.");
			const summary = await call("closing_preview");
			const fields = node("div", null);
			fields.append(node("p", summary.sales_count + " продаж · Оборот " + money(summary.total)));
			const controls = new Map();
			fields.append(table(["Оплата", "Начало", "Продажи", "Доплаты", "Возвраты", "Ожидается", "Факт", "Расхождение"], summary.payments.map((row) => {
				const input = node("input", null, { type: "number", class: "pos-number", min: "0", step: "0.01",
					required: "", "aria-label": "Факт " + row.name });
				const diff = node("span", "—");
				input.oninput = () => {
					diff.textContent = input.value === "" ? "—" : money(decimal(input.valueAsNumber - row.expected));
				};
				controls.set(row.name, input);
				return [row.name, money(row.opening), money(row.sales), money(row.exchange_receipts),
					money(row.refunds), money(row.expected), input, diff];
			})));
			show("Закрыть смену", fields, [button("Подтвердить закрытие", async () => {
				if ([...controls.values()].some((input) => !input.reportValidity())) return;
				if (pending) throw new Error("Сначала выясните результат отправленной продажи.");
				await call("close_shift", { shift: summary.shift, counted: Object.fromEntries([...controls].map(
					([mode, input]) => [mode, input.valueAsNumber])) }, true);
				save("cart", null);
				dialog.close();
				await load();
				say("Смена успешно закрыта.");
			})]);
		} catch (error) { say(message(error)); }
	};
	async function load() {
		context = await call("context");
		access = true;
		cart.clear();
		pending = read("pending");
		$("outlet").textContent = context.outlet_label;
		$("identity").textContent = context.cashier;
		$("shift").textContent = context.shift ?
			"Смена открыта · " + stamp(context.opened_at, context.opened_at.slice(11)) : "Смена закрыта";
		$("open").hidden = !!context.shift;
		$("close").hidden = !context.shift;
		$("totals").textContent = "";
		$("payment-totals").replaceChildren();
		$("payment").replaceChildren();
		for (const mode of context.payment_options) opt($("payment"), mode.name, mode.name);
		const fallback = context.payment_options.find((mode) => mode.default);
		if (fallback) $("payment").value = fallback.name;
		renderCart();
		if (context.shift && !pending) {
			await restore();
			const saved = read("discount");
			if (saved && context.payment_options.some((mode) => mode.name === saved.payment)) {
				quoteKey = saved.key;
				$("payment").value = saved.payment;
				await discountState(saved);
			}
		}
		if (pending) await recover(false);
		await loadShifts();
		await refreshHistory();
	}
	window.addEventListener("offline", renderCart);
	window.addEventListener("online", () => { renderCart(); if (access) recover(); else load().catch((e) => say(message(e))); });
	window.addEventListener("storage", (event) => {
		if (context && event.key === key("pending")) {
			const current = read("pending");
			if (!current && pending) {
				// The other tab may have received the receipt. This tab must verify it
				// before it unlocks its view of the old cart.
				recover(false);
			} else {
				pending = current;
				renderCart();
			}
		}
	});
	load().catch((error) => say(message(error)));
})();
