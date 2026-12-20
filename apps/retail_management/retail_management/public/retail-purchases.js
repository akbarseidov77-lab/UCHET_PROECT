(() => {
	const el = (id) => document.getElementById(id);
	const formData = (form) => Object.fromEntries(new FormData(form));
	const supplierPage = Boolean(el("supplier-directory"));
	const filters = el(supplierPage ? "supplier-filters" : "purchase-filters");
	const company = el("purchase-company");
	const editor = el("purchase-editor");
	const modal = el("purchase-dialog");
	const head = el("purchase-head");
	const cart = new Map();
	const supplierNames = new Map();
	const paymentStates = {
		no_invoice: "Без счёта", unpaid: "Не оплачено", partial: "Частично оплачено",
		paid: "Оплачено", settled: "Задолженность закрыта",
	};
	let settings;
	let page = 1;
	let selected;
	let draft;
	let saveEditor;
	let productRows = [];
	let productPage = 1;
	let pending;
	let directoryRequest = 0;

	function call(method, data, post = false) {
		return rpc("retail_management." + method + (post ? "" : "?" + new URLSearchParams(data)), post ? {
			method: "POST",
			headers: {
				"Content-Type": "application/json",
				"X-Frappe-CSRF-Token": document.querySelector('meta[name="csrf-token"]').content,
			},
			body: JSON.stringify(data),
		} : {});
	}

	function mutate(method, payload) {
		const now = JSON.stringify([method, payload]);
		if (now !== pending?.payload) pending = { payload: now, key: crypto.randomUUID() };
		return call(method, { ...payload, key: pending.key }, true).then((result) => {
			pending = null;
			return result;
		});
	}

	function money(value, code = settings.currency) {
		return value == null ? "—" : currency(Number(value), code);
	}

	function numbers(value) {
		return new Intl.NumberFormat("ru-RU", { maximumFractionDigits: 4 }).format(value ?? 0);
	}

	function message(text) {
		const node = el("retail-notice");
		node.hidden = false;
		node.textContent = text;
	}

	function bind(id, event, action) {
		el(id).addEventListener(event, (ev) => {
			try { Promise.resolve(action(ev)).catch(showError); }
			catch (error) { showError(error); }
		});
	}

	function click(id, action) {
		bind(id, "click", action);
	}

	function button(label, action) {
		const node = document.createElement("button");
		node.type = "button";
		node.textContent = label;
		node.addEventListener("click", () => Promise.resolve().then(action).catch(showError));
		return node;
	}

	function link(label, url) {
		if (!url) return label;
		const node = document.createElement("a");
		node.href = url;
		node.textContent = label;
		return node;
	}

	function options(select, rows, preferred) {
		select.replaceChildren(...rows.map(([value, label]) => new Option(label, value)));
		if (rows.some(([value]) => value === preferred)) select.value = preferred;
	}

	function cells(table, values) {
		const row = table.insertRow();
		for (const value of values) {
			const cell = row.insertCell();
			if (value instanceof Node) cell.append(value);
			else cell.textContent = value ?? "—";
		}
		return row;
	}

	function listItem(list, ...parts) {
		const node = document.createElement("li");
		node.append(...parts);
		list.append(node);
	}

	function dateText(value) {
		return value?.slice(0, 10) || "—";
	}

	function state(row) {
		if (row.docstatus === 2 || row.status === 2) return "Отменено";
		if (row.docstatus === 0 || row.status === 0) return "Черновик";
		return row.is_return ? "Возврат" : "Принято";
	}

	function field(label, name, props = {}) {
		const wrap = document.createElement("label");
		wrap.textContent = label;
		const input = document.createElement(props.choices ? "select" : props.type === "textarea" ? "textarea" : "input");
		input.name = name;
		input.setAttribute("aria-label", label);
		input.required = Boolean(props.required);
		if (props.choices) options(input, props.choices, props.value);
		else {
			if (input instanceof HTMLInputElement) input.type = props.type || "text";
			input.value = props.value ?? "";
			if (props.max != null) input.max = props.max;
			if (props.min != null) input.min = props.min;
			if (props.step != null) input.step = props.step;
		}
		if (props.onChange) input.addEventListener("change", () => props.onChange(input.value));
		wrap.append(input);
		el("purchase-editor-fields").append(wrap);
		return input;
	}

	function dialog(title, setup, save) {
		el("purchase-editor-title").textContent = title;
		el("purchase-editor-fields").replaceChildren();
		el("purchase-editor-status").textContent = "";
		saveEditor = save;
		setup();
		modal.showModal();
	}

	editor.onsubmit = async (event) => {
		event.preventDefault();
		const save = editor.querySelector('[type=submit]');
		save.disabled = true;
		el("purchase-editor-status").textContent = "";
		try {
			if (await saveEditor(formData(editor)) !== false) modal.close();
		} catch (error) {
			el("purchase-editor-status").textContent = error.message;
		} finally {
			save.disabled = false;
		}
	};
	click("purchase-editor-close", () => modal.close());

	async function supplierOptions(query = "") {
		const result = await call("suppliers.listing", { company: company.value, query, status: "active", page: 1 });
		for (const row of result.rows) supplierNames.set(row.supplier_name, row.name);
		el("purchase-supplier-options")?.replaceChildren(...result.rows.map((row) => new Option(row.supplier_name)));
	}

	function supplierEditor(card, next) {
		const row = card?.supplier || {};
		dialog(card ? "Изменить сведения о поставщике" : "Добавить поставщика", () => {
			field("Название", "label", { value: row.supplier_name, required: true });
			field("Тип поставщика", "supplier_type", { value: row.supplier_type,
				choices: [["Company", "Организация"], ["Individual", "ИП или физическое лицо"]] });
			field("Контактное лицо", "person", { value: card?.contact.first_name });
			field("Телефон", "phone", { value: card?.contact.phone });
			field("Почта", "email", { value: card?.contact.email_id, type: "email" });
			field("Город", "city", { value: card?.address.city });
			field("Улица и дом", "address", { value: card?.address.address_line1 });
			field("ИНН или налоговый номер", "tax_id", { value: row.tax_id });
			field("Комментарий", "comment", { value: row.supplier_details ?
				new DOMParser().parseFromString(row.supplier_details, "text/html").body.textContent : "", type: "textarea" });
		}, async (data) => {
			const result = await call("suppliers.save", { ...data, company: company.value, supplier: row.name || "" }, true);
			await next(result.supplier, data.label);
		});
	}

	async function loadSettings(preferred = company.value) {
		settings = await call("purchases.options", { company: preferred });
		options(company, settings.companies.map((name) => [name, name]), settings.company);
		const stores = settings.stores.map((store) => [store.name, store.store_name]);
		if (supplierPage) {
			const period = el("supplier-period").elements.store;
			options(period, [["", "Все точки"], ...stores], period.value);
		} else {
			options(filters.elements.store, [["", "Все точки"], ...stores], filters.elements.store.value);
			options(head.elements.store, settings.stores.filter((store) => store.active)
				.map((store) => [store.name, store.store_name + " · " + store.warehouse]));
			const groups = el("purchase-search").elements.category;
			options(groups, [["", "Все категории"], ...settings.categories.map((name) => [name, name])]);
			await supplierOptions();
		}
		el(supplierPage ? "supplier-add" : "purchase-new").disabled = false;
	}

	async function loadList(next = 1) {
		const ticket = ++directoryRequest;
		const data = formData(filters);
		if (!supplierPage) data.supplier = supplierNames.get(data.supplier) || data.supplier;
		const result = await call(supplierPage ? "suppliers.listing" : "purchase_views.listing",
			{ ...data, company: company.value, page: next });
		if (ticket !== directoryRequest) return;
		const table = el("purchase-results");
		table.replaceChildren();
		for (const row of result.rows) {
			if (supplierPage) {
				cells(table, [button(row.supplier_name, () => openSupplier(row.name)),
					[row.phone, row.email].filter(Boolean).join(" · ") || "—", row.city,
					money(row.outstanding), row.archived ? "В архиве" : "Действует", dateText(row.creation)]);
			} else {
				cells(table, [button(row.name, () => openReceipt(row.name)), row.posting_date, row.supplier_name,
					row.store_name, numbers(row.total_qty), money(row.grand_total, row.currency), state(row),
					paymentStates[row.payment_state], row.author]);
			}
		}
		page = result.page;
		el("purchase-page").textContent = "Страница " + page;
		el("purchase-prev").disabled = page <= 1;
		el("purchase-next").disabled = !result.next;
		el("purchase-empty").hidden = result.rows.length > 0;
	}

	async function openSupplier(name) {
		selected = await call("suppliers.detail", { company: company.value, supplier: name,
			...formData(el("supplier-period")) });
		const { supplier: row, contact, address, summary, outstanding, currency: code } = selected;
		el("supplier-card").hidden = false;
		el("supplier-title").textContent = row.supplier_name;
		el("supplier-contact").textContent = [row.name, contact.first_name, contact.phone, contact.email_id]
			.filter(Boolean).join(" · ");
		el("supplier-address").textContent = [address.city, address.address_line1, row.tax_id].filter(Boolean).join(" · ");
		el("supplier-comment").textContent = new DOMParser().parseFromString(row.supplier_details || "", "text/html").body.textContent;
		el("supplier-history").href = "/retail-purchases?" + new URLSearchParams({ supplier: name, company: company.value });
		el("supplier-state").textContent = row.retail_supplier_archived || row.disabled ? "Активировать" : "Архивировать";
		el("supplier-summary").textContent = `Закупок: ${numbers(summary.count)} · Товаров: ${numbers(summary.qty)} · Поступило: ${money(summary.received ?? 0, code)} · Возвращено: ${money(summary.returned ?? 0, code)} · Последняя закупка: ${dateText(summary.last_date)} · Расчёты по организации: ${money(outstanding, code)}`;
		el("supplier-products").replaceChildren();
		for (const row of summary.products) cells(el("supplier-products"), [row.item_code, row.item_name, numbers(row.qty)]);
		el("supplier-card").scrollIntoView({ block: "start" });
	}

	let scanDraft = 0;
	let purchaseScan;
	function resetDraft(record) {
		scanDraft++;
		el("purchase-scan").value = "";
		draft = record?.receipt;
		head.reset();
		cart.clear();
		options(head.elements.store, settings.stores.filter((store) => store.active || store.name === draft?.store)
			.map((store) => [store.name, store.store_name + " · " + store.warehouse]), draft?.store);
		head.elements.store.disabled = false;
		head.elements.date.value = draft?.date || settings.today;
		head.elements.delivery_note.value = draft?.delivery_note || "";
		if (draft) {
			supplierNames.set(draft.supplier_name, draft.supplier);
			head.elements.supplier.value = draft.supplier_name;
			for (const item of record.items) cart.set(item.sku, { ...item });
		}
		el("purchase-draft-title").textContent = draft ? `Черновик ${draft.name}` : "Новая закупка";
		el("purchase-search").reset();
		el("purchase-search-results").replaceChildren();
		el("purchase-size-run").hidden = true;
		el("purchase-more-products").hidden = true;
		el("purchase-draft").hidden = false;
		renderCart();
		el("purchase-draft").scrollIntoView({ block: "start" });
	}

	function addProduct(product) {
		if (!cart.has(product.name)) {
			cart.set(product.name, { sku: product.name, name: product.item_name, qty: 1, price: 0,
				retail: product.price, photo: product.photo, size: product.size, color: product.color });
		}
	}

	async function searchProducts(next = 1) {
		const result = await call("purchase_views.products", { ...formData(el("purchase-search")),
			company: company.value, page: next });
		productPage = next;
		productRows = next === 1 ? result.rows : [...productRows, ...result.rows];
		const list = el("purchase-search-results");
		list.replaceChildren();
		for (const row of productRows) {
			listItem(list, button("Добавить товар · " + [row.item_name, row.name, row.size, row.color]
				.filter(Boolean).join(" · "), () => { addProduct(row); renderCart(); }));
		}
		if (!productRows.length) listItem(list, "Товары не найдены.");
		const search = el("purchase-search").elements;
		el("purchase-size-run").hidden = !search.model.value || !search.color.value || !productRows.length || result.next;
		el("purchase-more-products").hidden = !result.next;
	}

	function numberInput(label, value, step, changed) {
		const input = document.createElement("input");
		input.type = "number";
		input.min = step;
		input.step = step;
		input.required = true;
		input.value = value;
		input.setAttribute("aria-label", label);
		input.oninput = () => changed(input.valueAsNumber);
		return input;
	}

	function calc() {
		let qty = 0;
		let total = 0;
		for (const item of cart.values()) {
			const amount = (item.qty || 0) * (item.price || 0);
			qty += item.qty || 0;
			total += amount;
			item.amountCell.textContent = money(amount);
			const margin = item.retail - item.price;
			item.marginCell.textContent = item.retail > 0 && item.price > 0
				? `${numbers(100 * margin / item.price)}% / ${numbers(100 * margin / item.retail)}%` : "—";
		}
		el("purchase-totals").textContent = `Единиц: ${numbers(qty)} · Товар по введённым ценам, без налогов и дополнительных расходов: ${money(total)}. Наценка считается от закупочной цены, маржинальность — от розницы.`;
	}

	function renderCart() {
		const table = el("purchase-lines");
		table.replaceChildren();
		for (const item of cart.values()) {
			const image = document.createElement("img");
			image.className = "catalog-thumb";
			image.alt = item.name;
			if (item.photo) image.src = item.photo;
			const row = cells(table, [item.photo ? image : "—", item.name + " · " + item.sku,
				[item.size, item.color].filter(Boolean).join(" · ") || "—",
				numberInput("Количество " + item.sku, item.qty, "1", (value) => { item.qty = value; calc(); }),
				numberInput("Закупочная цена " + item.sku, item.price || "", "0.01", (value) => { item.price = value; calc(); }),
				"", money(item.retail), "", button("Убрать", () => { cart.delete(item.sku); renderCart(); })]);
			item.amountCell = row.cells[5];
			item.marginCell = row.cells[7];
		}
		calc();
	}

	function receiptPayload(action, bill = null, payment = null) {
		if (!head.reportValidity()) throw new Error("Проверьте поставщика, склад и дату.");
		if (!cart.size || [...el("purchase-lines").querySelectorAll("input")].some((input) => !input.reportValidity())) {
			throw new Error("Добавьте товар и проверьте количество и цену каждой строки.");
		}
		const data = formData(head);
		data.supplier = supplierNames.get(data.supplier) || data.supplier;
		return { ...data, company: company.value, receipt: draft?.name || "", version: draft?.version || "",
			action, bill, payment, items: [...cart.values()].map(({ sku, qty, price }) => ({ sku, qty, price })) };
	}

	async function saveReceipt(action, bill, payment) {
		await purchaseScan.idle();
		const result = await mutate("purchases.save_receipt", receiptPayload(action, bill, payment));
		el("purchase-draft").hidden = true;
		message(action === "draft" ? "Черновик сохранён" : "Поступление проведено");
		await loadList();
		await openReceipt(result.receipt);
	}

	function paymentFields(max, prefix = "") {
		field("Сумма оплаты", prefix + "amount", { type: "number", min: "0.01", max, step: "0.01" });
		field("Способ оплаты", prefix + "mode", { choices: [["", "Выберите способ"], ...settings.modes.map((mode) => [mode.name, tenderLabel(mode.name)])] });
		field("Дата оплаты", prefix + "payment_date", { type: "date", value: settings.today });
		field("Номер или ссылка на платёж", prefix + "reference");
	}

	function paymentData(data) {
		return { amount: Number(data.amount), mode: data.mode, date: data.payment_date, reference: data.reference };
	}

	function receiveDialog() {
		receiptPayload("receive");
		dialog("Подтвердить поступление", () => {
			field("Номер счёта поставщика (если получен)", "bill");
			field("Дата счёта", "bill_date", { type: "date", value: settings.today });
			paymentFields();
		}, async (data) => {
			if (!confirm("Провести поступление и указанные финансовые документы?")) return false;
			await saveReceipt("receive", data.bill ? { number: data.bill, date: data.bill_date } : null,
				data.amount ? paymentData(data) : null);
		});
	}

	function billDialog() {
		dialog("Создать счёт поставщика", () => {
			field("Номер счёта", "number", { required: true });
			field("Дата счёта", "date", { type: "date", value: settings.today, required: true });
		}, async (data) => {
			if (!confirm("Зарегистрировать задолженность по полученному счёту?")) return false;
			await mutate("purchases.invoice", { ...data, company: company.value, receipt: selected.receipt.name });
			await openReceipt(selected.receipt.name);
			await loadList(page);
		});
	}

	function payDialog(invoice) {
		dialog("Зарегистрировать оплату", () => paymentFields(invoice.outstanding_amount), async (data) => {
			if (!data.amount || !data.mode) throw new Error("Укажите сумму и способ оплаты.");
			if (!confirm(`Зарегистрировать фактическую оплату ${money(data.amount)}?`)) return false;
			await mutate("purchases.pay", { company: company.value, receipt: selected.receipt.name,
				invoice: invoice.name, payment: paymentData(data) });
			await openReceipt(selected.receipt.name);
			await loadList(page);
		});
	}

	function returnDialog() {
		const doc = selected;
		dialog("Вернуть поставщику", () => {
			field("Дата возврата", "date", { type: "date", value: settings.today, required: true });
			field("Причина возврата", "reason", { required: true });
			for (const row of doc.items) {
				const max = row.qty - row.returned;
				if (max > 0) field(`Количество · ${row.sku} (до ${numbers(max)})`, "qty_" + row.row,
					{ type: "number", value: "0", min: "0", step: "1", max });
			}
		}, async (data) => {
			const items = Object.entries(data).filter(([key, qty]) => key.startsWith("qty_") && Number(qty) > 0)
				.map(([key, qty]) => ({ row: key.slice(4), qty: Number(qty) }));
			if (!items.length) throw new Error("Укажите хотя бы одну позицию возврата.");
			if (!confirm("Провести возврат и связанный финансовый документ при наличии счёта?")) return false;
			await mutate("purchases.return_goods", { company: company.value, receipt: doc.receipt.name,
				items, reason: data.reason, date: data.date });
			await openReceipt(doc.receipt.name);
			await loadList(page);
		});
	}

	async function openReceipt(name) {
		selected = await call("purchase_views.detail", { company: company.value, receipt: name });
		const { receipt, items, invoices, payments, returns, credits, orders } = selected;
		el("purchase-card").hidden = false;
		el("purchase-title").textContent = receipt.name;
		el("purchase-summary").textContent =
			[receipt.date, receipt.supplier_name, state(receipt), money(receipt.total, receipt.currency),
				receipt.source && "Основание " + receipt.source].filter(Boolean).join(" · ");
		el("purchase-reason").textContent = receipt.is_return ? receipt.reason || "" : "";
		el("purchase-edit-draft").hidden = !receipt.editable;
		el("purchase-bill").hidden = receipt.status !== 1 || Boolean(receipt.is_return || invoices.length);
		el("purchase-return").hidden = receipt.status !== 1 || Boolean(receipt.is_return) ||
			!items.some((row) => row.qty > row.returned);
		const print = el("purchase-labels");
		print.hidden = receipt.status !== 1 || !!receipt.is_return;
		print.href = "/retail-labels?" + new URLSearchParams({ company: company.value, receipt: name });
		el("purchase-native").hidden = !receipt.url;
		if (receipt.url) el("purchase-native").href = receipt.url;
		const lines = el("purchase-card-lines");
		lines.replaceChildren();
		for (const row of items) {
			cells(lines, [row.sku + " · " + row.name, numbers(row.qty), money(row.price, receipt.currency),
				money(row.amount, receipt.currency), numbers(row.returned)]);
		}
		const docs = el("purchase-documents");
		docs.replaceChildren();
		for (const row of orders) listItem(docs, "Заказ поставщику · ", link(row.name, row.url));
		for (const row of invoices) {
			listItem(docs, "Счёт · ", link(row.name, row.url), " · " + paymentStates[row.payment_state],
				" · Задолженность " + money(row.outstanding_amount, receipt.currency),
				...(row.docstatus === 1 && row.outstanding_amount > 0
					? [" ", button("Зарегистрировать оплату", () => payDialog(row))] : []));
		}
		for (const row of payments) listItem(docs, "Оплата · ", link(row.name, row.url),
			" · " + dateText(row.posting_date) + " · " + money(row.allocated_amount, receipt.currency),
			row.docstatus === 2 ? " · Отменено" : "");
		for (const row of returns) listItem(docs, "Возврат · ", link(row.name, row.url),
			" · " + dateText(row.posting_date) + " · " + (row.remarks || ""));
		for (const row of credits) listItem(docs, "Корректировка счёта · ", link(row.name, row.url),
			" · " + money(row.grand_total, receipt.currency));
		if (!docs.children.length) listItem(docs, "Связанных документов пока нет.");
		el("purchase-card").scrollIntoView({ block: "start" });
	}

	bind(filters.id, "submit", (event) => { event.preventDefault(); return loadList(); });
	click("purchase-prev", () => loadList(page - 1));
	click("purchase-next", () => loadList(page + 1));
	bind("purchase-company", "change", async () => {
		supplierNames.clear();
		selected = null;
		el(supplierPage ? "supplier-card" : "purchase-card").hidden = true;
		if (head) el("purchase-draft").hidden = true;
		await loadSettings(company.value);
		await loadList();
	});
	if (supplierPage) {
		click("supplier-add", () => supplierEditor(null, async (name) => { await loadList(); await openSupplier(name); }));
		click("supplier-edit", () => supplierEditor(selected, async (name) => { await loadList(page); await openSupplier(name); }));
		click("supplier-state", async () => {
			const row = selected.supplier;
			const active = Boolean(row.retail_supplier_archived || row.disabled);
			if (!confirm(active ? "Активировать поставщика?" : "Архивировать поставщика?")) return;
			await call("suppliers.set_active", { company: company.value, supplier: row.name, active }, true);
			await loadList(page);
			await openSupplier(row.name);
		});
		bind("supplier-period", "submit", (event) => { event.preventDefault(); return openSupplier(selected.supplier.name); });
	} else {
		click("purchase-new", () => resetDraft());
		click("purchase-edit-draft", () => resetDraft(selected));
		click("purchase-close-draft", () => { el("purchase-draft").hidden = true; });
		click("purchase-supplier-add", () => supplierEditor(null, async (value, label) => {
			supplierNames.set(label, value);
			head.elements.supplier.value = label;
		}));
		for (const input of [filters.elements.supplier, head.elements.supplier]) {
			let debounce;
			input.oninput = () => {
				clearTimeout(debounce);
				debounce = setTimeout(() => supplierOptions(input.value).catch(showError), 220);
			};
		}
		purchaseScan = RetailScanner.bind(el("purchase-scan"), async (code, context) => {
			if (!context.store) throw new Error("Выберите точку поступления.");
			const product = await call("barcodes.lookup", { code, store: context.store,
				company: context.company, purpose: "purchase" });
			if (scanDraft !== context.version || head.elements.store.value !== context.store ||
				company.value !== context.company) throw new Error("Закупка изменилась. Повторите сканирование.");
			const existing = cart.get(product.name);
			if (existing) {
				if (context.prices.has(product.name) && existing.price !== context.prices.get(product.name)) {
					throw new Error("Цена строки изменилась. Проверьте закупочные условия и повторите сканирование.");
				}
				existing.qty = (existing.qty || 0) + 1;
			} else addProduct(product);
			renderCart();
		}, {
			capture: () => ({ store: head.elements.store.value, company: company.value, version: scanDraft,
				prices: new Map([...cart].map(([sku, row]) => [sku, row.price])) }),
			onError: showError,
		});
		el("purchase-scan-add").onclick = purchaseScan;
		bind("purchase-search", "submit", (event) => { event.preventDefault(); return searchProducts(); });
		click("purchase-more-products", () => searchProducts(productPage + 1));
		click("purchase-size-run", () => {
			if (!confirm(`Добавить выбранный ряд из ${productRows.length} размеров?`)) return;
			for (const row of productRows) addProduct(row);
			renderCart();
		});
		click("purchase-apply-price", () => {
			const price = el("purchase-common-price").valueAsNumber;
			if (!(price > 0)) throw new Error("Укажите общую положительную цену.");
			for (const item of cart.values()) item.price = price;
			renderCart();
		});
		click("purchase-save", async (event) => {
			const target = event.currentTarget || el("purchase-save");
			target.disabled = true;
			try { await saveReceipt("draft"); } finally { target.disabled = false; }
		});
		click("purchase-receive", receiveDialog);
		click("purchase-bill", billDialog);
		click("purchase-return", returnDialog);
	}
	const params = new URLSearchParams(location.search);
	loadSettings(params.get("company") || "").then(async () => {
		if (!supplierPage && params.has("supplier")) filters.elements.supplier.value = params.get("supplier");
		await loadList();
	}).catch(showError);
})();
