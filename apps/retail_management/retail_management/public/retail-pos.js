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
			(["pending", "adjustment"].includes(kind) ? kind : context.shift + ":" + kind);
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
				node("strong", money(decimal(actual(row) * row.qty))));
			const details = description(row, true);
			if (context.price_limit) priceEditor(row, details, locked);
			if (row.issue) details.append(node("span", row.issue, { role: "status" }));
			box.append(photo(row), details, actions);
			$("cart-lines").append(box);
		}
		const rows = [...cart.values()];
		$("empty").hidden = !!rows.length;
		$("quantity").textContent = rows.reduce((sum, row) => sum + row.qty, 0) + " шт.";
		$("total").textContent = money(rows.reduce((sum, row) => sum + decimal(row.qty * actual(row)), 0));
		$("clear").disabled = locked || !rows.length;
		$("discount").disabled = locked || !rows.length || prices().length > 0;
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
		save("cart", [...cart.values()].map(({ sku, qty, price, custom, reason }) => ({ sku, qty, price, custom, reason })));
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
		if (qty > 1000) throw new Error("Максимум 1000 штук в позиции.");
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
		$("success").hidden = true;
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
			if (current) cart.set(sku, { ...current, qty: row.qty, price: row.price, custom: row.custom, reason: row.reason, issue:
				current.available < row.qty ? "Изменился остаток." : row.price !== current.price ?
					"Цена изменилась. Проверьте итог перед оплатой." : "" });
			else row.issue = "Товар недоступен. Удалите позицию.";
		}
		renderCart();
	}
	function items() {
		return [...cart.values()].map(({ sku, qty }) => ({ sku, qty }));
	}
		const actual = row => row.custom ?? row.price;
	function prices() {
		return [...cart.values()].filter(row => row.custom != null).map(row =>
			({ sku: row.sku, price: row.custom, reason: row.reason }));
	}
	function priceEditor(row, details, locked) {
		const price = node("input", null, {type:"number", min:"0.01", step:"0.01", value:actual(row),
			"aria-label":"Цена " + row.sku, class:"pos-price"});
		price.disabled = locked;
		price.onchange = () => {
			if (!allowed() || !price.value || !price.reportValidity()) {
				price.value = actual(row);
				return;
			}
			row.custom = price.valueAsNumber === row.price ? null : price.valueAsNumber;
			row.reason ||= "Индивидуальная цена покупателю";
			edited();
		};
		const label = node("label","Цена, ₽ ");
		label.append(price);
		details.append(label);
		if (row.custom != null) {
			const diff = decimal(row.price - actual(row));
			const reason = node("input", null, {value:row.reason, maxlength:250,"aria-label":"Причина изменения цены"});
			reason.disabled = locked;
			reason.onchange = () => { row.reason = reason.value.trim(); edited(); };
			details.append(node("strong", (diff >= 0 ? "Скидка " : "Наценка ") + money(Math.abs(diff)*row.qty)
				+ " · " + decimal(Math.abs(diff)*100/row.price) + "%"), node("small","Причина изменения"), reason);
		}
	}
	$("suffix").value = RetailScanner.suffix();
	$("suffix").onchange = () => { RetailScanner.setSuffix($("suffix").value); $("scan").focus(); };
	let audio;
	function beep() {
		if (!$("sound").checked) return;
		try {
			audio ||= new AudioContext();
			const tone = audio.createOscillator(), gain = audio.createGain();
			tone.frequency.value = 830;
			gain.gain.value = 0.08;
			tone.connect(gain).connect(audio.destination);
			tone.start(); tone.stop(audio.currentTime + 0.1);
		} catch { say("Товар добавлен. Звук недоступен."); }
	}
	$("sound").checked = localStorage.getItem("retail-beep") === "1";
	$("sound").onchange = () => { localStorage.setItem("retail-beep", $("sound").checked ? "1":"0"); beep(); $("scan").focus(); };
	$("sale").onclick = () => context?.shift ? $("scan").focus() : $("open").click();
	$("recent").onclick = () => document.querySelector(".pos-history").scrollIntoView();
	const adjust = (method, body, post = false) =>
		call(method, body, post, "/api/method/retail_management.adjustments.");
	function select(choices) {
		const input = node("select", null);
		for (const [id, label] of choices) opt(input, id, label);
		return input;
	}
	function field(panel, text, input) {
		const label = node("label", text);
		label.append(input);
		panel.append(label);
		return input;
	}
	function operation(exchange) {
		if (read("adjustment")) return retry();
		if (!allowed()) return say("Откройте смену или проверьте незавершённую продажу.");
		const panel = node("div"), results = node("div");
		const text = field(panel, "Чек, название, артикул или штрихкод", node("input",null,{type:"search"}));
		const date = field(panel, "Дата продажи", node("input", null, {type:"date"}));
		let revision = 0;
		async function search(page = 1) {
			const request = ++revision;
			const data = await adjust("find",{text:text.value.trim(), date:date.value, page});
			if (request !== revision) return;
			results.replaceChildren(...data.rows.map(row =>
				button([row.name, stamp(row.posting_date, row.posting_time), money(row.rounded_total || row.grand_total)].join(" · "),
					() => choose(row.name, exchange))));
			if (!data.rows.length) results.textContent = "Чеки не найдены";
			if (page > 1) results.append(button("Назад", () => search(page - 1)));
			if (data.next) results.append(button("Далее", () => search(page + 1)));
		}
		RetailScanner.bind(text, () => search(), {clear:false, onError:showErrorInDialog});
		results.className = "pos-matches";
		panel.append(button("Найти чеки", () => search()), results);
		show(exchange ? "Обмен" : "Возвраты", panel);
		search().catch(showErrorInDialog);
	}
	$("return").onclick = () => operation(false);
	$("exchange").onclick = () => operation(true);
	async function choose(sale, exchange) {
		const data = await adjust("lines", {sale});
		if (!data.rows.length) throw new Error("Все позиции уже возвращены.");
		const panel = node("div"), title = exchange ? "Обмен" : "Возврат";
		panel.append(node("strong",sale));
		const controls = data.rows.map(row => {
			const qty = node("input",null,{type:"number", min:0, max:row.remaining, value:data.rows.length === 1 ? 1 : 0, class:"pos-number", required:""});
			const condition = select([["resell","Пригоден к продаже"],["defect","Бракованный"],["damaged","Повреждённый"]]);
			return {row, qty, condition};
		});
		panel.append(table(["Товар", "Доступно", "Вернуть", "Состояние"], controls.map(({row,qty,condition}) =>
			[[row.name, row.sku, money(row.price)].join(" · "),row.remaining,qty,condition])));
		const reason = field(panel,"Причина",select(["Не подошёл размер","Не подошёл фасон","Покупатель передумал","Обнаружен брак","Другая причина"].map(x=>[x,x])));
		const other = node("input",null,{placeholder:"Уточните причину", maxlength:450, hidden:""});
		panel.append(other);
		reason.onchange = () => { other.hidden = reason.selectedIndex !== 4; };
		const replacement = new Map();
		let scanner;
		if (exchange) {
			const input = field(panel,"Новый товар · сканируйте код или введите артикул",node("input"));
			const list = node("div");
			const draw = () => list.replaceChildren(...[...replacement.values()].map(p => {
				const item = node("p",p.name + " · " + p.sku + " · " + p.qty + " × " + money(p.price) + " ");
				item.append(button("Убрать",()=>{replacement.delete(p.sku); draw();}));
				return item;
			}));
			scanner = RetailScanner.bind(input, async code => {
				const product = await call("lookup",{query:code});
				const qty = (replacement.get(product.sku)?.qty || 0) + 1;
				if (qty > product.available) throw new Error("Недостаточный остаток для обмена.");
				replacement.set(product.sku, {...product,qty}); draw(); beep();
			},{onError:showErrorInDialog});
			panel.append(button("Добавить товар",scanner),list);
		}
		show(title,panel,[button("Рассчитать",async () => {
			await scanner?.idle();
			if (exchange && !replacement.size) throw new Error("Добавьте новый товар.");
			if (controls.some(c=>!c.qty.reportValidity())) return;
			if (!other.hidden && !other.value.trim()) throw new Error("Уточните причину возврата.");
			const body = {sale, shift:context.shift, reason:other.hidden ? reason.value : other.value.trim(),
				items:controls.filter(c=>c.qty.valueAsNumber).map(c=>({row:c.row.row,qty:c.qty.valueAsNumber,condition:c.condition.value})),
				replacement:[...replacement.values()].map(({sku,qty})=>({sku,qty}))};
			const result = await adjust("preview", body, true);
			confirmAdjustment(title, body, result, data.mode);
		})]);
	}
	function confirmAdjustment(title, body, result, original) {
		const panel = node("div"), delta = result.delta;
		panel.append(node("p", body.sale + " · " + body.reason),
			node("p","Возврат " + money(result.refund) + (body.replacement.length ? " · Замена " + money(result.total) : "")),
			node("h2",delta ? (delta > 0 ? "Получить " : "Выплатить ") + money(Math.abs(delta)) : "Без доплаты"));
		const mode = select(context.payment_options.map(m=>[m.name,tenderLabel(m.name)]));
		if (context.payments.includes(original)) mode.value = original;
		const reference = node("input"), basis = node("input");
		if (delta) {
			field(panel,"Фактический способ расчёта",mode);
			field(panel,"Номер банковской операции",reference);
			field(panel,"Причина смены способа оплаты",basis);
			mode.onchange = () => {
				reference.parentElement.hidden = context.payment_options.find(m=>m.name === mode.value)?.cash;
				basis.parentElement.hidden = mode.value === original;
			};
			mode.onchange();
		}
		const requestKey = crypto.randomUUID();
		show(title,panel,[button(delta ? "Деньги переданы · завершить" : "Завершить обмен", async () => {
			const payload = {...body,key:requestKey,mode:mode.value,confirmed_delta:delta,
				reference:reference.value.trim(),payment_reason:basis.value.trim()};
			if (delta && !reference.parentElement.hidden && !payload.reference) throw new Error("Введите номер банковской операции.");
			if (delta && original !== mode.value && !payload.payment_reason) throw new Error("Укажите причину смены способа.");
			await settle(payload);
		})]);
	}
	async function settle(payload) {
		async function send() {
			const prior = read("adjustment");
			if (prior && prior.key !== payload.key) throw new Error("Проверьте предыдущий расчёт.");
			save("adjustment",payload);
			busy = true;
			$("retry").hidden = false;
			try {
				const result = await adjust("submit",payload,true);
				save("adjustment",null);
				dialog.close();
				say("Проведено: " + [result.credit,result.replacement,result.payment?.payment].filter(Boolean).join(" · "));
				await refreshHistory();
			} catch (error) {
				if ([400,404,409].includes(error.status) && error.code !== "busy") save("adjustment",null);
				throw error;
			} finally {
				busy = false;
				$("retry").hidden = !read("adjustment");
				renderCart();
				if (!dialog.open) $("scan").focus();
			}
		}
		if (navigator.locks) await navigator.locks.request(key("adjustment"),send);
		else await send();
	}
	function retry() {
		const request = read("adjustment");
		if (request) show("Проверить расчёт", node("p",request.sale + " · " + money(request.confirmed_delta) +
			" · Не передавайте деньги повторно."),[button("Повторить запрос",()=>settle(request))]);
	}
	$("retry").onclick = retry;

	const scan = RetailScanner.bind($("scan"), async (code, shift) => {
		if (shift !== context?.shift) throw new Error("Смена изменилась. Отсканируйте товар заново.");
		assertEditable();
		const product = await call("lookup", { query: code });
		if (shift !== context.shift || dialog.open) throw new Error("Проверьте смену и повторите сканирование.");
		add(product);
		$("last").replaceChildren(photo(product), description(product, true),
			node("strong", "✓ " + cart.get(product.sku).qty + " шт."));
		beep();
	}, {
		capture: () => context?.shift,
		onError: (error) => {
			$("last").replaceChildren();
			say(error.code === "item_unavailable" ? "Штрихкод неизвестен или товар недоступен." : message(error));
		},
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
		return { key: quoteKey, payment, items: items(), ...(prices().length ? {prices: prices()} : {}) };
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
			[...cart].map(([sku, row]) => [sku, actual(row)]));
		const oldTotal = previous?.total ?? decimal([...cart.values()].reduce((sum, row) => sum + actual(row) * row.qty, 0));
		const changed = oldTotal !== result.total || result.items.some((row) => decimal(old.get(row.sku)) !== decimal(row.price));
		if (result.discount) content.append(node("p", "Согласованная скидка " + money(result.discount) +
			" · До скидки " + money(result.before_discount), { class: "pos-alert" }));
		if (changed) content.append(node("p", "Прежний итог " + money(oldTotal) +
			" · Актуальный итог " + money(result.total), { class: "pos-alert" }));
		content.append(table(["Товар", "Количество", "Цена за единицу", "Сумма"],
			result.items.map((row) => [row.name + " · " + row.sku, row.qty,
				decimal(old.get(row.sku)) === decimal(row.price) ? money(row.price) :
					money(old.get(row.sku)) + " → " + money(row.price), money(row.amount)])));
		content.append(node("strong", money(result.total) + " · " + tenderLabel(payment)));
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
					JSON.stringify(items()) !== JSON.stringify(base.items) || JSON.stringify(prices()) !== JSON.stringify(base.prices || [])) {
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
		dialog.close();
		$("last").replaceChildren();
		$("success").hidden = false;
		$("success").replaceChildren(node("strong", "Оплачено " + money(result.total) +
			(result.change ? " · Сдача " + money(result.change) : "")), button("Чек", () => showReceipt(result, true)));
		$("scan").focus();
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
			if (!pending && !dialog.open && document.activeElement === document.body) $("scan").focus();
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
			node("p", "Итого " + money(record.total) + " · " + tenderLabel(record.payment)),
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
				stamp(row.date, row.time), row.quantity, money(row.total), tenderLabel(row.payment),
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
					tenderLabel(line.name) + " · " + money(line.net) + (line.refunds ? " · Возвраты " + money(line.refunds) : "") + (line.cash ? " · Ожидается " + money(line.expected) : ""))));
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
		for (const mode of modes) opt(cash, mode.name, tenderLabel(mode.name));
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
			if (read("adjustment")) throw new Error("Проверьте незавершённый возврат.");
			if (pending) throw new Error("Сначала выясните результат отправленной продажи.");
			const summary = await call("closing_preview");
			const fields = node("div", null);
			fields.append(node("p", summary.sales_count + " продаж · Оборот " + money(summary.total)));
			const controls = new Map();
			fields.append(table(["Оплата", "Начало", "Продажи", "Доплаты", "Возвраты", "Ожидается", "Факт", "Расхождение"], summary.payments.map((row) => {
				const input = node("input", null, { type: "number", class: "pos-number", min: "0", step: "0.01",
					required: "", "aria-label": "Факт " + tenderLabel(row.name) });
				if (!row.cash) input.removeAttribute("min");
				const diff = node("span", "—");
				input.oninput = () => {
					diff.textContent = input.value === "" ? "—" : money(decimal(input.valueAsNumber - row.expected));
				};
				controls.set(row.name, input);
				return [tenderLabel(row.name), money(row.opening), money(row.sales), money(row.exchange_receipts),
					money(row.refunds), money(row.expected), input, diff];
			})));
			show("Закрыть смену", fields, [button("Подтвердить закрытие", async () => {
				if ([...controls.values()].some((input) => !input.reportValidity())) return;
				if (read("adjustment")) throw new Error("Проверьте незавершённый возврат.");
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
		document.dispatchEvent(new Event("retail-shift-context"));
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
		for (const mode of context.payment_options) opt($("payment"), mode.name, tenderLabel(mode.name));
		if (!context.payment_options.some(mode => tenderLabel(mode.name) === "Перевод на карту")) {
			const transfer = new Option("Перевод на карту · требуется настройка", "");
			transfer.disabled = true;
			$("payment").add(transfer);
		}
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
		$("retry").hidden = !read("adjustment");
		if (context.shift && !pending && document.activeElement === document.body) $("scan").focus();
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
