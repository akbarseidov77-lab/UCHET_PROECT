(async () => {
	const get = name => document.getElementById("register-" + name);
	const outlet = get("outlet"), bank = get("bank"), limit = get("limit");
	const api = (method, body) => rpc("retail_management.register." + method, body ? {
		method:"POST", headers:{"Content-Type":"application/json",
			"X-Frappe-CSRF-Token":document.querySelector('meta[name="csrf-token"]').content}, body:JSON.stringify(body)
	} : {});
	function bind(id, action) {
		get(id).onclick = async () => {
			get(id).disabled = true;
			try { await action(); }
			catch (error) { get("message").textContent = error.message; }
			finally { get(id).disabled = false; }
		};
	}
	const settings = await api("options");
	for (const row of settings.stores) outlet.add(new Option(row.store_name + " · " + row.company,row.pos_template));
	if (!outlet.length) throw new Error("Нет доступных торговых точек.");
	const company = () => settings.stores[outlet.selectedIndex].company;
	if (settings.assigned.includes(null)) throw new Error("Проверьте назначение личного профиля владельца.");
	if (settings.stores.some(s=>settings.assigned.includes(s.pos_template))) outlet.value = settings.assigned[0];
	outlet.onchange = () => {
		limit.value = settings.companies.find(row=>row.name === company()).retail_price_limit || 0;
		bank.replaceChildren(new Option("Оставить без изменений",""));
		for (const row of settings.accounts.filter(a=>a.company === company())) bank.add(new Option(row.name,row.name));
	};
	outlet.onchange();
	bind("assign", async () => {
		await api("assign",{outlet:outlet.value});
		location.assign("/retail-cashier");
	});
	bind("save", async () => {
		if (!limit.reportValidity() || !confirm("Изменить настройки " + company() + "? " + bank.selectedOptions[0].text)) return;
		const body = {company:company(),limit:limit.valueAsNumber,account:bank.value};
		await api("configure",body);
		settings.companies.find(row=>row.name === body.company).retail_price_limit = body.limit;
		get("message").textContent = "Настройки сохранены. Обновите страницу кассы.";
	});
	async function history(page) {
		const rows = await api("changes?page=" + page);
		if (page === 1) get("changes").replaceChildren();
		for (const sale of rows) for (const change of sale.changes) {
			const line = document.createElement("p");
			line.textContent = [sale.creation, sale.owner, sale.name, change.sku, change.qty + " шт.",
				currency(change.original,"RUB") + " → " + currency(change.price,"RUB"),
				"Разница " + currency((change.original-change.price)*change.qty,"RUB"), change.reason].join(" · ");
			get("changes").append(line);
		}
		if (!rows.length) get("changes").append("Больше записей нет.");
		if (rows.length === 30) {
			const next = document.createElement("button");
			next.textContent = "Показать ещё";
			next.onclick = () => { next.remove(); history(page+1).catch(showError); };
			get("changes").append(next);
		}
	}
	bind("history",()=>history(1));
})().catch(showError);
