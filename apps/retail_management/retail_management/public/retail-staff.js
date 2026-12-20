const staffTable = document.querySelector("#staff-list");
const staffEditor = document.querySelector("#staff-editor");
const staffForm = document.querySelector("#staff-form");
const staffFields = staffForm.elements;
const staffSearch = document.querySelector("#staff-search");
const staffOutlet = document.querySelector("#staff-outlet");
const staffState = document.querySelector("#staff-state");
const staffStatus = document.querySelector("#staff-form-notice");
const staffHistory = document.querySelector("#staff-history");

let directory = [];
let formAction = null;
let selectedUser = null;
const dateTime = (value) => {
	if (!value) return "—";
	const [date, time] = value.replace("T", " ").split(" ");
	return date.split("-").reverse().join(".") + (time ? " " + time.slice(0, 5) : "");
};

const actionLabels = {
	created: "Создана учётная запись", renamed: "Изменено имя", moved: "Изменена торговая точка",
	enabled: "Доступ активирован", blocked: "Доступ заблокирован", password_reset: "Пароль сброшен",
};
const formNames = {
	create: ["first_name", "last_name", "email", "outlet", "password"],
	rename: ["first_name", "last_name"], move: ["outlet"], password: ["password"],
};

async function staffRpc(method, data) {
	if (method === "history") {
		return rpc("retail_management.staff.history?" + new URLSearchParams(data));
	}
	return rpc("retail_management.staff." + method, data ? {
		method: "POST",
		headers: {
			"Content-Type": "application/json",
			"X-Frappe-CSRF-Token": document.querySelector('meta[name="csrf-token"]').content,
		},
		body: JSON.stringify(data),
	} : {});
}

function renderStaff() {
	staffTable.replaceChildren();
	const query = staffSearch.value.trim().toLocaleLowerCase("ru");
	for (const person of directory) {
		if (query && !`${person.name} ${person.email}`.toLocaleLowerCase("ru").includes(query)) continue;
		if (staffOutlet.value && staffOutlet.value !== person.outlet) continue;
		if (staffState.value && staffState.value !== String(person.enabled)) continue;
		const row = staffTable.insertRow();
		for (const value of [
			person.name + " · " + person.email,
			(person.outlet_label || person.outlet) + " · Кассир",
			(person.enabled ? "Активен" : "Заблокирован") + " · " + (person.shift ? "Смена открыта" : "Смена закрыта"),
			dateTime(person.created) + " / " + dateTime(person.last_login),
		]) {
			row.insertCell().textContent = value;
		}
		const actions = row.insertCell();
		actions.className = "staff-actions";
		for (const [label, click] of [
			["Изменить данные", () => openEditor("rename", person, "Изменить данные")],
			["Назначить торговую точку", () => openEditor("move", person, "Назначить торговую точку")],
			[person.enabled ? "Заблокировать доступ" : "Активировать", () => toggleAccess(person)],
			["Сбросить пароль", () => openEditor("password", person, "Сбросить пароль")],
			["История действий", () => showHistory(person)],
		]) {
			const button = document.createElement("button");
			button.type = "button";
			button.textContent = label;
			button.addEventListener("click", click);
			actions.append(button);
		}
	}
	document.querySelector("#staff-empty").hidden = staffTable.rows.length > 0;
}

async function loadStaff() {
	const [listing, shifts] = await Promise.all([staffRpc("listing"), staffRpc("shifts")]);
	directory = listing.staff;
	const previous = staffOutlet.value || new URLSearchParams(location.search).get("outlet") || "";
	staffOutlet.replaceChildren(new Option("Все точки", ""));
	staffFields.outlet.replaceChildren();
	for (const outlet of listing.outlets) {
		staffOutlet.add(new Option(outlet.label || outlet.name, outlet.name));
		staffFields.outlet.add(new Option((outlet.label || outlet.name) + " · " + outlet.company, outlet.name));
	}
	staffOutlet.value = [...staffOutlet.options].some((option) => option.value === previous) ? previous : "";
	renderStaff();
	const shiftsList = document.querySelector("#staff-shifts");
	shiftsList.replaceChildren();
	for (const shift of shifts) {
		const line = document.createElement("li");
		const name = directory.find((person) => person.user === shift.user)?.name || shift.user;
		const payments = shift.payments.map((p) => tenderLabel(p.mode) + " " + currency(p.amount, shift.currency)).join(", ");
		line.textContent = `${name} · ${shift.outlet} · ${dateTime(shift.period_start_date)} · Продаж: ${shift.sales_count} · ${currency(shift.total, shift.currency)} ${payments}`;
		shiftsList.append(line);
	}
	document.querySelector("#staff-no-shifts").hidden = Boolean(shifts.length);
}

function openEditor(action, person, title) {
	staffForm.reset();
	staffStatus.textContent = "";
	formAction = action;
	selectedUser = person?.user;
	document.querySelector("#staff-form-title").textContent = title;
	for (const name of formNames.create) {
			const input = staffFields[name];
			const show = formNames[action].includes(name);
			input.disabled = !show;
		input.closest("label").hidden = !show;
	}
	if (person) {
		staffFields.first_name.value = person.first_name || "";
		staffFields.last_name.value = person.last_name || "";
		staffFields.outlet.value = person.outlet;
	}
	staffEditor.showModal();
}

async function toggleAccess(person) {
	if (!confirm((person.enabled ? "Отозвать доступ и завершить сессии" : "Разрешить новый вход") + " для " + person.name + "?")) return;
	try {
		await staffRpc("access", { user: person.user, enabled: !person.enabled });
		await loadStaff();
	} catch (error) { showError(error); }
}

async function showHistory(person) {
	try {
		const data = await staffRpc("history", { user: person.user });
		const content = document.querySelector("#staff-history-content");
		content.replaceChildren();
		for (const [title, lines] of [
			["Изменения доступа", data.events.map((row) => {
				const before = row.before_state ? JSON.parse(row.before_state) : null;
				const after = row.after_state ? JSON.parse(row.after_state) : null;
				const state = (value) => value ? [value.name, value.outlet, value.enabled ? "активен" : "заблокирован"].join(", ") : "";
				return [dateTime(row.creation), row.actor, actionLabels[row.action] || row.action, row.outlet,
					before || after ? state(before) + " → " + state(after) : ""].filter(Boolean).join(" · ");
			})],
			["Продажи", data.sales.map((row) => [dateTime(row.posting_date), row.name, row.outlet, currency(row.grand_total, row.currency)].join(" · "))],
			["Смены", data.shifts.map((row) => [row.name, row.outlet, dateTime(row.period_start_date),
				row.closed_at ? "Закрыта " + dateTime(row.closed_at) : "Открыта"].join(" · "))],
		]) {
			const heading = document.createElement("h3");
			heading.textContent = title;
			const list = document.createElement("ul");
			for (const line of lines.length ? lines : ["Записей пока нет."]) {
				const item = document.createElement("li");
				item.textContent = line;
				list.append(item);
			}
			content.append(heading, list);
		}
		staffHistory.showModal();
	} catch (error) { showError(error); }
}

staffForm.addEventListener("submit", async (event) => {
	event.preventDefault();
	if (formAction === "move" && !confirm("Перевести сотрудника и отозвать прежние сессии?")) return;
	if (formAction === "password" && !confirm("Заменить пароль и отозвать все сессии сотрудника?")) return;
	const payload = Object.fromEntries(new FormData(staffForm));
	if (selectedUser) payload.user = selectedUser;
	const submit = staffForm.querySelector('button[type="submit"]');
	submit.disabled = true;
	try {
		await staffRpc(formAction, payload);
		staffEditor.close();
		await loadStaff();
	} catch (error) { staffStatus.textContent = error.message; }
	finally { submit.disabled = false; }
});
staffEditor.addEventListener("close", () => staffForm.reset());
document.querySelector("#staff-add").addEventListener("click", () => openEditor("create", null, "Добавить сотрудника"));
document.querySelector("#staff-cancel").addEventListener("click", () => staffEditor.close());
document.querySelector("#staff-history-close").addEventListener("click", () => staffHistory.close());
for (const filter of [staffSearch, staffOutlet, staffState]) filter.addEventListener("input", renderStaff);
loadStaff().catch(showError);
