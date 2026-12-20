(async () => {
	const { keys, labels, node, call, read, text } = RetailAttendance;
	const get = (id) => document.getElementById("attendance-" + id);
	const report = get("report"),
		correction = get("correction"),
		importer = get("import");
	const out = get("results"),
		dayPanel = get("day"),
		planPanel = get("import-plan");
	const number = new Intl.NumberFormat("ru-RU", { maximumFractionDigits: 2 });
	const weekdays = ["Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота", "Воскресенье"];
	const metrics = {
		...labels,
		fitting_rate: "Конверсия в примерку",
		purchase_rate: "Конверсия в покупку",
		revenue_per_visitor: "Выручка на посетителя",
		average_check: "Средний чек",
		sold_qty: "Продано товаров",
	};
	const values = (form) => Object.fromEntries(new FormData(form));
	const api = (module, method, fields, post) => call("attendance" + module, method, fields, post);
	const summary = (counts) =>
		keys.map((key) => (counts[key] === null ? "—" : number.format(counts[key]))).join(" / ");
	function select(input, choices) {
		input.replaceChildren(...choices.map(([value, label]) => new Option(label, value)));
	}
	function rowTable(headers, rows) {
		const wrapper = node("div");
		wrapper.className = "staff-scroll";
		const table = node("table");
		table.className = "staff-table";
		const header = table.createTHead().insertRow();
		for (const value of headers) {
			const th = node("th", value);
			th.scope = "col";
			header.append(th);
		}
		const body = table.createTBody();
		for (const values of rows) {
			const row = body.insertRow();
			for (const value of values) row.insertCell().textContent = value;
		}
		wrapper.append(table);
		return wrapper;
	}
	function run(button, status, action) {
		button.disabled = true;
		status.textContent = "Загрузка…";
		return Promise.resolve()
			.then(action)
			.catch((error) => {
				status.textContent = text(error);
			})
			.finally(() => {
				button.disabled = false;
			});
	}
	function button(label, action) {
		const element = node("button", label);
		element.type = "button";
		element.onclick = () => action(element);
		return element;
	}
	function field(parent, label, input) {
		const wrapper = node("label", label);
		wrapper.append(input);
		parent.append(wrapper);
		return input;
	}
	function metric(data, key, code) {
		const value = data[key];
		if (value === null || value === undefined) return "—";
		if (key === "revenue_per_visitor" || key === "average_check") return currency(value, code);
		const count = number.format(value);
		if (key.endsWith("_rate")) return count + "%";
		if (keys.includes(key) && data.coverage[key] !== data.store_days)
			return count + " (" + data.coverage[key] + " из " + data.store_days + " дней × точек)";
		return count;
	}
	function comparisonRows(current, previous, names, code) {
		return current.map((row, index) => [
			names[index],
			...Object.keys(metrics).map((key) =>
				[metric(row, key, code), metric(previous[index] || {}, key, code)].join(" / ")
			),
		]);
	}
	function draw(result, target, key) {
		const max = key.endsWith("_rate")
			? 100
			: Math.max(
					1,
					...result.current.chart.map((row) => row[key] || 0),
					...result.previous.chart.map((row) => row[key] || 0)
			  );
		target.replaceChildren();
		for (const [name, period] of [
			["Текущий период", result.current],
			["Период сравнения", result.previous],
		]) {
			const graph = node("div");
			graph.className = "attendance-chart";
			for (const row of period.chart) {
				const value = row[key];
				const item = node("div");
				item.className = "attendance-bar";
				const track = node("div");
				track.className = "attendance-track";
				const bar = node("span");
				bar.style.width = ((value || 0) / max) * 100 + "%";
				track.setAttribute("aria-hidden", "true");
				track.append(bar);
				item.append(
					node("span", row.date.slice(5).split("-").reverse().join(".")),
					track,
					node(
						"span",
						value === null ? "—" : number.format(value) + (key.endsWith("_rate") ? "%" : "")
					)
				);
				item.title = row.date + " · " + metric(row, key, result.currency);
				graph.append(item);
			}
			target.append(node("h3", name), graph);
		}
	}
	async function showReport() {
		if (!report.reportValidity()) return;
		const request = values(report);
		const status = get("status");
		await run(report.querySelector("button"), status, async () => {
			const result = await api("_report", "report", request);
			if (request.company !== report.elements.company.value) return;
			const { current, previous } = result;
			status.textContent = "Период сравнения " + result.previous_range.join(" — ");
			const chart = node("div"),
				selector = node("select"),
				fieldset = node("div");
			fieldset.className = "staff-fields";
			select(
				selector,
				Object.entries(metrics).filter(([key]) =>
					[...keys, "purchase_rate", "fitting_rate"].includes(key)
				)
			);
			field(fieldset, "Показатель графика", selector);
			selector.onchange = () => draw(result, chart, selector.value);
			selector.onchange();
			const compare = ["Срез", ...Object.values(metrics)];
			out.replaceChildren(
				rowTable(
					["Показатель", "Текущий период", "Период сравнения"],
					Object.entries(metrics).map(([key, label]) => [
						label,
						metric(current.totals, key, result.currency),
						metric(previous.totals, key, result.currency),
					])
				),
				node(
					"p",
					"Средний чек и проданные товары показаны по проведённым продажам. По каждому разрезу ниже указаны текущий итог и итог периода сравнения."
				),
				fieldset,
				chart,
				node("h3", "Дни недели"),
				rowTable(
					compare,
					comparisonRows(current.weekdays, previous.weekdays, weekdays, result.currency)
				),
				node("h3", "Торговые точки"),
				rowTable(
					compare,
					comparisonRows(
						current.stores,
						previous.stores,
						current.stores.map((row) => row.label),
						result.currency
					)
				)
			);
		});
	}
	report.onsubmit = (event) => {
		event.preventDefault();
		showReport();
	};

	const editStatus = get("edit-status");
	const actionNames = { register: "Касса", correction: "Исправление", import: "Импорт Excel" };
	function editDay(request, data, page = 1) {
		const form = node("form"),
			counts = node("div");
		counts.className = "staff-fields attendance-fields";
		const inputs = keys.map((key) => {
			const input = node("input");
			Object.assign(input, {
				type: "number",
				min: 0,
				max: 1000000,
				step: 1,
				value: data.value[key] ?? "",
			});
			return field(counts, labels[key], input);
		});
		const reason = node("input");
		reason.required = true;
		reason.maxLength = 400;
		field(counts, "Причина исправления", reason);
		const save = node("button", "Сохранить исправление");
		form.append(counts, save);
		form.onsubmit = (event) => {
			event.preventDefault();
			run(save, editStatus, async () => {
				const result = await api(
					"",
					"correct",
					{
						...request,
						reason: reason.value.trim(),
						value: Object.fromEntries(keys.map((key, i) => [key, read(inputs[i])])),
						revision: data.revision,
						key: crypto.randomUUID(),
					},
					true
				);
				editDay(request, result);
				editStatus.textContent = "Сохранено.";
				showReport();
			});
		};
		const rows = data.history.map((entry) => [
			entry.creation,
			entry.owner,
			entry.shift || "—",
			actionNames[entry.action],
			summary(entry.before),
			summary(entry.after),
			entry.reason || "—",
		]);
		dayPanel.replaceChildren(
			node("p", data.date),
			form,
			node("h3", "История изменений"),
			node("p", "Порядок чисел в журнале — посетители, примерившие, покупатели."),
			rows.length
				? rowTable(["Когда", "Кто", "Смена", "Действие", "До", "После", "Причина"], rows)
				: node("p", "Записей пока нет.")
		);
		function history(label, target) {
			dayPanel.append(
				button(label, (control) =>
					run(control, editStatus, async () => {
						editDay(request, await api("", "day_details", { ...request, page: target }), target);
						editStatus.textContent = "";
					})
				)
			);
		}
		if (page > 1) history("Назад", page - 1);
		if (data.next) history("Ещё записи", page + 1);
	}
	correction.onsubmit = (event) => {
		event.preventDefault();
		const request = values(correction);
		run(correction.querySelector("button"), editStatus, async () => {
			const data = await api("", "day_details", { ...request, page: 1 });
			if (
				correction.elements.store.value !== request.store ||
				correction.elements.date.value !== request.date
			)
				return;
			editDay(request, data);
			editStatus.textContent = "Для неизвестного значения оставьте поле пустым.";
		});
	};
	correction.onchange = () => {
		dayPanel.replaceChildren();
		editStatus.textContent = "";
	};

	const importStatus = get("import-status");
	const importFields = ["date", ...keys];
	const hints = {
		date: ["дата", "день"],
		visitors: ["посетители", "посещения", "всего посетителей"],
		fittings: ["примерки", "примерившие", "примерившие одежду"],
		buyers: ["покупатели", "купили"],
	};
	const readBook = (file) =>
		new Promise((resolve, reject) => {
			if (file.size > 2 * 1024 * 1024) return reject(new Error("Выберите файл XLSX до 2 МБ."));
			const reader = new FileReader();
			reader.onload = () => resolve(reader.result.split(",")[1]);
			reader.onerror = () => reject(new Error("Не удалось прочитать книгу."));
			reader.readAsDataURL(file);
		});
	let importGeneration = 0;
	importer.onchange = () => {
		importGeneration++;
		planPanel.replaceChildren();
		importStatus.textContent = "";
	};
	importer.onsubmit = (event) => {
		event.preventDefault();
		const generation = ++importGeneration;
		const source = importer.elements.file.files[0],
			store = importer.elements.store.value;
		run(importer.querySelector("button"), importStatus, async () => {
			const file = await readBook(source);
			const book = await api("_import", "inspect", { file, store }, true);
			if (generation !== importGeneration) return;
			if (!book.sheets.length) throw new Error("В книге нет листов с заголовками.");
			const map = node("div"),
				preview = node("div");
			map.className = "staff-fields attendance-mappings";
			const sheetInput = field(map, "Лист", node("select"));
			select(
				sheetInput,
				book.sheets.map((row) => [row.name, row.name])
			);
			const controls = Object.fromEntries(
				importFields.map((key) => [
					key,
					field(map, key === "date" ? "Дата" : labels[key], node("select")),
				])
			);
			sheetInput.onchange = () => {
				preview.replaceChildren();
				const sheet = book.sheets.find((row) => row.name === sheetInput.value);
				const entries = sheet.headers.map((name, i) => [
					String(i),
					i + 1 + " · " + (name || "Без названия"),
				]);
				for (const key of importFields) {
					const input = controls[key];
					select(input, [["", "Выберите столбец"], ...entries]);
					const candidates = sheet.headers
						.map((header, index) =>
							hints[key].includes(header.trim().toLowerCase()) ? index : -1
						)
						.filter((i) => i >= 0);
					if (candidates.length === 1) input.value = String(candidates[0]);
					input.onchange = () => preview.replaceChildren();
				}
			};
			sheetInput.onchange();
			planPanel.replaceChildren(
				map,
				button("Проверить строки", (control) =>
					run(control, importStatus, async () => {
						const selected = importFields.map((key) => controls[key].value);
						if (selected.some((value) => value === ""))
							throw new Error("Выберите все четыре столбца.");
						const fields = {
							file,
							store,
							sheet: sheetInput.value,
							columns: Object.fromEntries(
								importFields.map((key, i) => [key, Number(selected[i])])
							),
						};
						const result = await api("_import", "preview", fields, true);
						if (
							generation !== importGeneration ||
							fields.sheet !== sheetInput.value ||
							selected.some((value, i) => value !== controls[importFields[i]].value)
						)
							return;
						const states = {
							new: "К импорту",
							identical: "Уже учтено",
							conflict: "Отличается от сохранённого",
						};
						preview.replaceChildren(
							rowTable(
								["Дата", ...Object.values(labels), "Результат"],
								result.rows.map((row) => [
									row.date,
									...keys.map((key) => row.value[key] ?? "—"),
									states[row.state],
								])
							)
						);
						const conflicts = result.rows.filter((row) => row.state === "conflict");
						importStatus.textContent =
							"Проверено строк: " +
							result.rows.length +
							". Конфликтов: " +
							conflicts.length +
							".";
						if (!conflicts.length)
							preview.append(
								button("Импортировать итоги", (save) =>
									run(save, importStatus, async () => {
										const done = await api(
											"_import",
											"apply",
											{ ...fields, token: result.token },
											true
										);
										preview.replaceChildren();
										importStatus.textContent =
											"Добавлено " +
											done.inserted +
											" · совпало " +
											done.unchanged +
											".";
										showReport();
									})
								)
							);
					})
				),
				preview
			);
			importStatus.textContent = "Проверьте соответствие столбцов.";
		});
	};

	async function configure(company = "") {
		const result = await api("_report", "options", { company });
		select(
			report.elements.company,
			result.companies.map((name) => [name, name])
		);
		report.elements.company.value = result.company;
		const stores = result.stores.map((row) => [row.name, row.store_name]);
		select(report.elements.store, [["", "Все точки"], ...stores]);
		for (const form of [correction, importer]) select(form.elements.store, stores);
		correction.onchange();
		importer.onchange();
		if (!report.elements.end.value) {
			report.elements.start.value = result.today.slice(0, 8) + "01";
			report.elements.end.value = correction.elements.date.value = result.today;
			correction.elements.date.max = result.today;
		}
		await showReport();
	}
	report.elements.company.onchange = async () => {
		out.replaceChildren();
		try {
			await configure(report.elements.company.value);
		} catch (error) {
			get("status").textContent = text(error);
		}
	};
	await configure();
})().catch(showError);
