(() => {
	"use strict";
	const get = (name) => document.getElementById("excel-" + name);
	const csrf = document.querySelector('meta[name="csrf-token"]').content;
	const settingsForm = get("settings");
	const revisions = { company: 0, job: 0 };
	const modes = { catalog: "Только каталог", opening: "Начальные остатки", update: "Обновление справочника" };
	const pending = "В очереди / выполняется";
	let options, job, preview;
	let busy = false;
	let pollTimer;

	function node(tag, text, className) {
		const el = document.createElement(tag);
		if (text !== undefined) el.textContent = text;
		if (className) el.className = className;
		return el;
	}
	const number = (value) => value == null ? "—" : new Intl.NumberFormat("ru-RU", { maximumFractionDigits: 2 }).format(value);
	const money = (value) => value == null ? "—" : number(value) + " ₽";
	const status = (message) => { get("status").textContent = message; };
	function url(method, query) {
		return "/api/method/retail_management." + method + (query ? "?" + new URLSearchParams(query) : "");
	}
	async function api(method, parameters, post = false) {
		const response = await fetch(url("excel_import." + method, post ? null : parameters), post ? {
			method: "POST", headers: { "Content-Type": "application/json", "X-Frappe-CSRF-Token": csrf },
			body: JSON.stringify(parameters),
		} : { cache: "no-store" });
		const value = await response.json();
		if (!response.ok) throw Error(value.message?.error?.message || "Операция недоступна.");
		return value.message;
	}
	function link(label, method, fields) {
		const el = node("a", label);
		el.href = url(method, fields);
		return el;
	}
	function control(label, run) {
		const el = node("button", label);
		el.type = "button";
		el.onclick = () => perform(run);
		return el;
	}
	async function perform(run) {
		if (busy) return;
		busy = true;
		try { await run(); } catch (error) { status(error.message); }
		finally { busy = false; }
	}
	function select(el, pairs, value) {
		el.replaceChildren(...pairs.map(([key, label]) => {
			const option = node("option", label);
			option.value = key;
			return option;
		}));
		if (pairs.some(([key]) => key === value)) el.value = value;
	}
	function table(headings, rows) {
		const box = node("div", undefined, "staff-scroll");
		if (!rows.length) { box.append(node("p", "Записей нет.")); return box; }
		const el = node("table", undefined, "staff-table");
		const head = el.createTHead().insertRow();
		for (const label of headings) {
			const cell = node("th", label);
			cell.scope = "col";
			head.append(cell);
		}
		const body = el.createTBody();
		for (const values of rows) {
			const line = body.insertRow();
			for (const value of values) line.insertCell().append(value ?? "—");
		}
		box.append(el);
		return box;
	}
	function invalidate() {
		preview = null;
		get("confirm").disabled = true;
		get("confirm").textContent = "Подтвердить импорт";
		get("review").hidden = true;
	}
	function reset() {
		revisions.job++;
		clearTimeout(pollTimer);
		job = null;
		invalidate();
		get("settings").hidden = true;
		get("result").hidden = true;
	}
	function sheetMatches(kind, schema) {
		return job.sheets.find((sheet) => sheet.name === schema.label)?.name ||
			(kind === "products" ? job.sheets.find((sheet) => sheet.name === "CSV")?.name : undefined);
	}
	function mapping(kind, schema, previous) {
		const section = node("details", undefined, "excel-mapping");
		section.dataset.kind = kind;
		section.append(node("summary", schema.label));
		const caption = node("label", "Лист");
		const sheets = node("select");
		sheets.dataset.sheet = kind;
		select(sheets, [["", "Пропустить лист"], ...job.sheets.map((sheet) => [sheet.name, sheet.name])],
			previous?.sheet || sheetMatches(kind, schema) || "");
		caption.append(sheets);
		section.append(caption);
		const body = node("div");
		section.append(body);
		function columns(saved) {
			const sheet = job.sheets.find((item) => item.name === sheets.value);
			body.replaceChildren();
			if (!sheet) return;
			const grid = node("div", undefined, "staff-fields");
			const guesses = saved || sheet.suggestions[kind];
			for (const [key, label] of Object.entries(schema.fields)) {
				const field = node("label", label);
				const input = node("select");
				input.dataset.field = key;
				select(input, [["", "Столбец не выбран"], ...sheet.headers.map((name, index) =>
					[String(index), (index + 1) + " · " + name])], guesses?.[key] === undefined ? "" : String(guesses[key]));
				field.append(input);
				grid.append(field);
			}
			body.append(node("p", "Исходных строк " + number(sheet.rows), "excel-review-label"), grid,
				table(sheet.headers, sheet.sample));
		}
		sheets.onchange = () => columns();
		columns(previous?.columns);
		section.open = Boolean(sheets.value && (kind === "products" || !job.sheets.some((sheet) => sheet.name === "Товары")));
		return section;
	}
	function settings(data, previous = null) {
		const version = ++revisions.job;
		job = data;
		clearTimeout(pollTimer);
		get("settings").hidden = false;
		invalidate();
		get("result").hidden = true;
		get("file-summary").textContent = data.filename + " · " + data.status;
		const fields = settingsForm.elements;
		fields.mode.value = previous?.mode || (data.sheets.some((sheet) => sheet.name === "Начальные остатки" && sheet.rows)
			? "opening" : "catalog");
		fields.date.value = previous?.date || options.today;
		fields.allow_prices.checked = Boolean(previous?.allow_prices);
		fields.allow_order.checked = Boolean(previous?.allow_order);
		fields.allow_numeric.checked = Boolean(previous?.allow_numeric);
		select(fields.price_list, [["", "Без розничных цен"], ...options.price_lists.map((r) => [r.name, r.name])],
			previous?.price_list || (options.price_lists.length === 1 ? options.price_lists[0].name : ""));
		select(fields.store, [["", "По строкам файла"], ...options.stores.filter((row) => row.active).map((r) => [r.name, r.store_name])], previous?.store || "");
		get("mappings").replaceChildren(...Object.entries(options.schema).map(([kind, schema]) =>
			mapping(kind, schema, previous?.maps?.[kind])));
		if (data.preview) renderPreview({ ...data.preview, job: data.job, status: data.status, token: data.token });
		if (data.result) renderResult(data.result);
		if (data.status === pending) poll(data.job, version);
	}
	function mappingConfig() {
		const fields = settingsForm.elements;
		const config = { mode: fields.mode.value, store: fields.store.value, price_list: fields.price_list.value,
			date: fields.date.value, allow_prices: fields.allow_prices.checked, allow_order: fields.allow_order.checked,
			allow_numeric: fields.allow_numeric.checked, maps: {} };
		for (const block of get("mappings").querySelectorAll("[data-kind]")) {
			const sheet = block.querySelector("[data-sheet]").value;
			if (!sheet || (block.dataset.kind === "stock" && config.mode !== "opening")) continue;
			const descriptor = job.sheets.find((entry) => entry.name === sheet);
			if (!descriptor?.rows && block.dataset.kind !== "stock") continue;
			const columns = {};
			for (const input of block.querySelectorAll("[data-field]")) {
				if (input.value !== "") columns[input.dataset.field] = Number(input.value);
			}
			config.maps[block.dataset.kind] = { sheet, columns };
		}
		return config;
	}
	function renderPreview(data) {
		preview = data;
		const summary = data.summary;
		get("review").hidden = false;
		get("review-file").href = url("excel_import.archive", { job: data.job, kind: "report" });
		get("confirm").disabled = !data.duplicate_of && (data.errors > 0 || !["Готов к проведению", pending].includes(data.status));
		get("confirm").textContent = data.status === pending ? "Повторить подтверждение" : "Подтвердить импорт";
		get("preview").replaceChildren(node("p", data.duplicate_of ? "Данные уже проведены. Подтверждение вернёт исходный результат." :
			"Ошибок " + number(data.errors) + " · Предупреждений " + number(data.warnings)),
		table(["Строк", "SKU", "Новые категории", "Модели", "Варианты", "Сопоставлено", "Поставщики", "Коды"],
			[[summary.rows, summary.sku, summary.new_categories, summary.new_models, summary.new_variants,
				summary.matched, summary.suppliers, summary.barcodes].map(number)]),
		table(["Магазин", "Количество", "Учётная стоимость", "Розничная оценка", "Вещей без цены"],
			[...(summary.stores || []), summary].map((r) => [
				options.stores.find((x) => x.name === r.store)?.store_name || r.store || "Итого", number(r.qty),
				money(r.cost), money(r.retail), number(r.unpriced_qty)])),
		table(["Лист", "Строка", "Поле", "Значение", "Уровень", "Проверка", "Исправление"], data.issues.map((r) =>
			[r.sheet, r.row, r.column, r.value, r.level, r.message, r.fix])),
		table(["Лист", "Строка", "Действие", "Артикул или документ", "Точка", "Количество", "Стоимость единицы"],
			data.rows.map((r) => [r.sheet, r.row, r.action, r.target, r.store, number(r.qty), money(r.cost)])));
	}
	function renderResult(data) {
		status(data.message || data.status);
		if (data.status === pending && preview) {
			get("confirm").textContent = "Повторить подтверждение";
			get("confirm").disabled = false;
		}
		if (!data.reconciliation) return;
		get("result").hidden = false;
		get("confirm").disabled = true;
		const r = data.reconciliation;
		const documents = node("details");
		documents.append(node("summary", "Складские документы"));
		const entries = node("ul");
		for (const name of data.stock_entries) {
			const item = node("li");
			const entry = node("a", name);
			entry.href = "/desk/stock-entry/" + encodeURIComponent(name);
			item.append(entry);
			entries.append(item);
		}
		documents.append(entries);
		get("reconciliation").replaceChildren(table(["Показатель", "Исходное", "Фактическое", "Разница"], [
			["Количество", number(data.summary.qty), number(r.qty), number(r.qty_difference)],
			["Учётная стоимость", money(data.summary.cost), money(r.cost), money(r.cost_difference)],
		]), node("p", "Создано карточек " + number(data.items_created.length) + " · документов " + number(data.stock_entries.length)),
		table(["Склад", "Количество", "Сверенная стоимость"], r.stores.map((x) => [x.warehouse, number(x.qty), money(x.cost)])),
		link("Скачать сверку XLSX", "excel_import.archive", { job: data.job, kind: "result" }));
		if (data.stock_entries.length) get("reconciliation").append(documents);
	}
	function poll(name, version) {
		clearTimeout(pollTimer);
		pollTimer = setTimeout(async () => {
			if (version !== revisions.job) return;
			try {
				const current = await api("progress", { job: name });
				if (version !== revisions.job) return;
				if (current.status === pending) {
					status("Задание в очереди или выполняется. Результат появится в истории.");
					poll(name, version);
				} else {
					get("confirm").disabled = true;
					renderResult(current.result || current);
					await history();
				}
			} catch (error) { status(error.message); }
		}, 2400);
	}
	async function openJob(name, reuse = false) {
		const version = revisions.company;
		const data = await api("inspect", { job: name });
		if (version !== revisions.company) return;
		if (reuse && job) {
			settings({ ...job, preview: null, result: null }, data.config);
			status("Настройки предыдущего задания применены. Сверьте листы и заголовки.");
		} else {
			settings(data, data.config);
			status(data.status);
		}
	}
	async function history(page = 1) {
		const version = revisions.company;
		const data = await api("history", { company: options.company, page });
		if (version !== revisions.company) return;
		get("history").replaceChildren(...(data.rows.length ? data.rows.map((row) => {
			const entry = node("article", undefined, "excel-history-entry");
			entry.append(node("strong", row.filename), node("p", row.status + " · " +
				new Intl.DateTimeFormat("ru-RU", { timeZone: "Europe/Moscow", dateStyle: "short", timeStyle: "short" })
					.format(new Date(row.creation)) + (row.mode ? " · " + modes[row.mode] : "")),
			node("p", row.summary ? "SKU " + number(row.summary.sku) + " · " + money(row.summary.cost) : row.owner));
			const actions = node("div", undefined, "catalog-actions");
			actions.append(control("Открыть", () => openJob(row.name)),
				link("Файл", "excel_import.archive", { job: row.name, kind: "source" }));
			if (row.summary) {
				actions.append(link("Проверка XLSX", "excel_import.archive", { job: row.name, kind: "report" }));
				if (job && job.job !== row.name) actions.append(control("Повторить настройки", () => openJob(row.name, true)));
			}
			entry.append(actions);
			return entry;
		}) : [node("p", "Заданий ещё нет.")]));
		const navigation = get("pagination");
		navigation.replaceChildren();
		if (page > 1) navigation.append(control("Назад", () => history(page - 1)));
		if (data.next) navigation.append(control("Далее", () => history(page + 1)));
	}
	async function setCompany(company) {
		const version = ++revisions.company;
		reset();
		get("history").replaceChildren();
		options = await api("options", { company });
		if (version !== revisions.company) return;
		select(get("company"), options.companies.map((x) => [x, x]), options.company);
		const form = get("export");
		select(form.elements.store, [["", "Все точки"], ...options.stores.map((x) => [x.name, x.store_name])], "");
		form.elements.from_date.value = options.today.slice(0, 8) + "01";
		form.elements.to_date.value = options.today;
		get("template").href = url("excel_import.template", { company: options.company, example: "0" });
		get("example").href = url("excel_import.template", { company: options.company, example: "1" });
		status("");
		await history();
	}
	function encoded(file) {
		return new Promise((resolve, reject) => {
			const reader = new FileReader();
			reader.onload = () => resolve(reader.result.split(",")[1]);
			reader.onerror = () => reject(Error("Не удалось прочитать файл."));
			reader.readAsDataURL(file);
		});
	}
	get("company").onchange = (event) => perform(() => setCompany(event.target.value));
	get("upload").onsubmit = (event) => {
		event.preventDefault();
		perform(async () => {
			const file = get("upload").elements.workbook.files[0];
			if (!file) throw Error("Выберите файл.");
			if (file.size > 8 * 1024 * 1024) throw Error("Максимальный размер файла 8 МБ.");
			status("Чтение файла…");
			const data = await api("upload", { company: options.company, filename: file.name, content: await encoded(file) }, true);
			settings(data);
			status("Файл загружен. Проверьте сопоставление столбцов.");
			await history();
		});
	};
	settingsForm.onchange = invalidate;
	settingsForm.onsubmit = (event) => {
		event.preventDefault();
		perform(async () => {
			status("Проверка данных…");
			const data = await api("validate", { job: job.job, config: mappingConfig() }, true);
			renderPreview(data);
			status(data.status);
			await history();
		});
	};
	get("confirm").onclick = () => {
		if (!preview || get("confirm").disabled) return;
		get("dialog-text").textContent = "Задание " + job.job + " · " + number(preview.summary.sku) +
			" артикулов · " + number(preview.summary.qty) + " единиц · " + money(preview.summary.cost);
		get("dialog").showModal();
	};
	get("cancel").onclick = () => get("dialog").close();
	get("execute").onclick = () => perform(async () => {
		get("dialog").close();
		const active = preview;
		get("confirm").disabled = true;
		status("Проведение…");
		try {
			const data = await api("confirm", { job: active.job, token: active.token }, true);
			renderResult(data);
			await history();
			if (data.status === pending) poll(active.job, revisions.job);
		} catch (error) {
			get("confirm").disabled = false;
			throw error;
		}
	});
	get("export").onsubmit = (event) => {
		event.preventDefault();
		const fields = Object.fromEntries(new FormData(event.target));
		const href = url("excel_export.export", { ...fields, company: options.company, model: "", size: "", color: "",
			query: "", group: "name", sort: "net_revenue", direction: "desc" });
		const a = node("a");
		a.href = href;
		a.download = "retail.xlsx";
		a.click();
	};
	perform(() => setCompany(""));
})();
