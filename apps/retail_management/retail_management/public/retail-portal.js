const notice = document.querySelector("#retail-notice");
const currency = (value, code) =>
	new Intl.NumberFormat("ru-RU", { style: "currency", currency: code }).format(value);

async function rpc(method, options = {}) {
	const response = await fetch("/api/method/" + method, options);
	const payload = await response.json();
	if (!response.ok) {
		throw new Error(payload.message?.error?.message ?? "Не удалось выполнить операцию.");
	}
	return payload.message;
}

async function cashier(method, params = {}) {
	return rpc("retail_management.cashier." + method + "?" + new URLSearchParams(params));
}

function showError(error) {
	notice.textContent = error instanceof TypeError ? "Нет связи с сервером. Повторите запрос." : error.message;
	notice.hidden = false;
}

document.querySelector("#retail-logout").addEventListener("click", async () => {
	try {
		await rpc("logout", {
			method: "POST",
			headers: { "X-Frappe-CSRF-Token": document.querySelector('meta[name="csrf-token"]').content },
		});
		location.assign("/login");
	} catch (error) {
		showError(error);
	}
});

if (document.querySelector("#retail-cashier")) {
	const shiftText = document.querySelector("#retail-shift");
	const sales = document.querySelector("#retail-sales");
	const empty = document.querySelector("#retail-sales-empty");
	const product = document.querySelector("#retail-product");

	async function loadShift() {
		try {
			const state = await cashier("context");
			shiftText.textContent = (state.outlet_label || state.outlet) + (state.shift ? " · Смена открыта" : " · Смена не открыта");
			if (!state.shift) {
				empty.textContent = "Продажи появятся после открытия смены.";
				return;
			}
			const [rows, totals] = await Promise.all([cashier("sales"), cashier("shift_totals")]);
			shiftText.textContent += " · Оборот: " + currency(totals.total, totals.currency);
			for (const row of rows) {
				const item = document.createElement("li");
				item.textContent = row.sale + " · " + currency(row.total, row.currency);
				sales.append(item);
			}
			empty.textContent = "В этой смене пока нет продаж.";
			empty.hidden = rows.length > 0;
			sales.hidden = !rows.length;
		} catch (error) {
			shiftText.textContent = "Не удалось загрузить состояние кассы.";
			empty.textContent = "Список продаж недоступен.";
			showError(error);
		}
	}
	loadShift();

	const scan = RetailScanner.bind(document.querySelector("#retail-query"), async (query) => {
		product.textContent = "Ищем товар…";
		const button = document.querySelector("#retail-search button");
		button.disabled = true;
		try {
			const item = await cashier("lookup", { query });
			const title = document.createElement("strong");
			title.textContent = item.name;
			const details = document.createElement("p");
			details.textContent = [item.sku, item.category, ...item.attributes.map((a) => a.attribute_value)].join(" · ");
			const stock = document.createElement("p");
			stock.textContent = currency(item.price, item.currency) + " · В наличии: " +
				new Intl.NumberFormat("ru-RU").format(item.available);
			product.replaceChildren(title, details, stock);
			if (item.photo?.startsWith("/files/")) {
				const image = document.createElement("img");
				image.alt = "Фото товара";
				image.src = item.photo;
				product.append(image);
			}
		} catch (error) {
			product.textContent = error instanceof TypeError ? "Нет связи с сервером. Повторите поиск." : error.message;
		} finally {
			button.disabled = false;
		}
	});
	document.querySelector("#retail-search").addEventListener("submit", (event) => {
		event.preventDefault();
		scan();
	});
}
