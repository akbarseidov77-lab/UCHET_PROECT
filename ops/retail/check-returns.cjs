const assert = require("node:assert/strict");
const { randomBytes } = require("node:crypto");
const { readFileSync } = require("node:fs");
const { chromium } = require("playwright");

async function main() {
	const [origin, fixture] = process.argv.slice(2);
	const users = JSON.parse(readFileSync(fixture, "utf8"));
	const browser = await chromium.launch({ executablePath: process.env.RETAIL_CHROMIUM || "/usr/bin/chromium" });
	const tag = randomBytes(5).toString("hex");
	async function login(account, route) {
		const context = await browser.newContext({ locale: "ru-RU", viewport: { width: 1366, height: 768 } });
		const page = await context.newPage();
		await page.goto(origin + "/login?redirect-to=" + route);
		await page.locator("#login_email").fill(account.email);
		await page.locator("#login_password").fill(account.password);
		await page.locator(".form-login button[type=submit]").click();
		await page.waitForURL((url) => url.pathname === route);
		return page;
	}
	function api(page, name, fields, post = true) {
		return page.evaluate(async ([method, values, write]) => {
			const url = "/api/method/retail_management." + method;
			const response = write ? await fetch(url, { method: "POST", headers: {
				"Content-Type": "application/json",
				"X-Frappe-CSRF-Token": document.querySelector('meta[name="csrf-token"]').content,
			}, body: JSON.stringify(values) }) : await fetch(url + "?" + new URLSearchParams(values));
			const data = await response.json();
			if (!response.ok) throw new Error(method + " " + JSON.stringify(data.message));
			return data.message;
		}, [name, fields, post]);
	}
	const btn = (page, name) => page.getByRole("button", { name, exact: true });
	try {
		const owner = await login(users.owner, "/retail-owner");
		const cashier = await login(users.cashier, "/retail-cashier");
		const setup = await api(owner, "catalog.options", { company: "" }, false);
		const company = setup.company;
		const store = setup.stores.find((row) => row.store_name === "Магазин №1").name;
		const model = (await api(owner, "catalog.model", { model: "", label: "Учебный обмен " + tag,
			category: "Платья", description: "", season: "", brand: "", legacy_sku: "" })).model;
		const [dress, trousers, replacement] = (await api(owner, "catalog.variants", {
			model, rows: ["42", "44", "46"].map((size) => ({ size, color: "Чёрный", sku: "" })),
		})).variants;
		for (const [sku, price] of [[dress, 3900], [trousers, 2800], [replacement, 4500]]) {
			await api(owner, "catalog.prices", { company, price_list: setup.prices[0].name, skus: [sku], price });
		}
		const supplier = (await api(owner, "suppliers.save", { company, supplier: "", label: "Учебный поставщик " + tag,
			supplier_type: "Company", tax_id: "", comment: "", person: "", phone: "", email: "", city: "",
			address: "" })).supplier;
		const day = (await api(owner, "returns_views.options", {}, false)).today;
		await api(owner, "purchases.save_receipt", { company, store, supplier, receipt: "", version: "", date: day,
			delivery_note: "", action: "receive", bill: null, payment: null, key: randomBytes(16).toString("hex"),
			items: [dress, trousers, replacement].map((sku) => ({ sku, qty: 10, price: 1500 })),
		});
		await owner.getByRole("link", { name: "Продажи и возвраты", exact: true }).click();
		await owner.waitForURL("**/retail-returns");
		const context = await api(cashier, "cashier.context", {}, false);
		if (context.shift) {
			const summary = await api(cashier, "cashier.closing_preview", {}, false);
			await api(cashier, "cashier.close_shift", { shift: summary.shift,
				counted: Object.fromEntries(summary.payments.map((row) => [row.name, Math.max(0, row.expected)])) });
			await cashier.reload();
		}
		const cashierDialog = cashier.getByRole("dialog");
		const ownerDialog = owner.getByRole("dialog");
		await btn(cashier, "Открыть смену").click();
		await cashierDialog.getByLabel("Наличные при открытии").fill("2000");
		await btn(cashier, "Подтвердить открытие").click();
		await cashier.getByText(/Смена открыта/).waitFor();
		const shift = (await api(cashier, "cashier.context", {}, false)).shift;
		async function add(sku) {
			await cashier.locator("#pos-scan").fill(sku);
			await btn(cashier, "Добавить по коду").click();
			await cashier.getByLabel("Количество " + sku).waitFor();
		}
		async function sell(expected, confirm = "Подтвердить продажу") {
			await btn(cashier, "Проверить и оплатить").click();
			if (expected) assert.equal(await cashierDialog.getByLabel("Получено наличными").inputValue(), String(expected));
			const response = cashier.waitForResponse((r) =>
				r.url().endsWith("/api/method/retail_management.cashier.sale") && r.request().method() === "POST");
			await btn(cashier, confirm).click();
			const result = await response;
			const payload = (await result.json()).message;
			assert.equal(result.status(), 200, JSON.stringify(payload));
			await cashier.getByText("Продажа успешно проведена.", { exact: true }).waitFor();
			await btn(cashier, "Следующий покупатель").click();
			await cashierDialog.waitFor({ state: "hidden" });
			return payload.sale;
		}
		async function find(sale) {
			await owner.getByLabel("Номер продажи").fill(sale);
			await btn(owner, "Найти продажи").click();
			await btn(owner, sale).click();
			await ownerDialog.getByRole("heading", { name: "Продажа " + sale }).waitFor();
		}
		await add(dress);
		const full = await sell(3900);
		await find(full);
		await btn(owner, "Оформить возврат").click();
		await btn(owner, "Рассчитать").click();
		await ownerDialog.getByText(/Восстановленная себестоимость/).waitFor();
		await btn(owner, "Провести возврат").click();
		await ownerDialog.getByText(/К выплате/).waitFor();
		await btn(owner, "Зарегистрировать выплату").click();
		await ownerDialog.getByLabel("Смена расчёта").selectOption(shift);
		await btn(owner, "Подтвердить фактическую выплату").click();
		await ownerDialog.getByText(/Расчёт зарегистрирован/).waitFor();
		await btn(owner, "Закрыть").click();

		await add(dress);
		await add(trousers);
		const partial = await sell(6700);
		await find(partial);
		await btn(owner, "Частичный возврат").click();
		await ownerDialog.getByLabel("Вернуть " + trousers).fill("1");
		await btn(owner, "Рассчитать").click();
		await btn(owner, "Провести возврат").click();
		await ownerDialog.getByText(/К выплате/).waitFor();
		const details = await api(owner, "returns_views.sale", { sale: partial }, false);
		assert.equal(details.credits[0].amount, 2800);
		assert.equal(details.lines.find((row) => row.sku === dress).available, 1);
		await btn(owner, "Обмен товара").click();
		await ownerDialog.getByLabel("Вернуть " + dress).fill("1");
		await ownerDialog.getByLabel("Артикул замены").fill(replacement);
		await ownerDialog.getByLabel("Смена расчёта").selectOption(shift);
		await btn(owner, "Рассчитать").click();
		await ownerDialog.getByText(/Доплата покупателя/).waitFor();
		await btn(owner, "Провести обмен").click();
		await ownerDialog.getByText(/Взаимозачёт/).waitFor();
		await btn(owner, "Закрыть").click();

		async function request(sku, reason) {
			await add(sku);
			await btn(cashier, "Запросить скидку").click();
			await cashierDialog.getByLabel("Причина запроса").fill(reason);
			await btn(cashier, "Отправить владельцу").click();
			await cashier.getByText("На согласовании", { exact: true }).waitFor();
			await btn(owner, "Обновить запросы").click();
			await owner.getByRole("row").filter({ hasText: reason }).getByRole("button", { name: "Открыть запрос" }).click();
			await ownerDialog.getByLabel("Основание решения").fill("Решение преподавателя");
		}
		await request(dress, "Учебное одобрение " + tag);
		await ownerDialog.getByLabel("Область скидки").selectOption(dress);
		await ownerDialog.getByLabel("Размер скидки").fill("10");
		await btn(owner, "Рассчитать скидку").click();
		await ownerDialog.getByText(/Валовая прибыль после скидки/).waitFor();
		await btn(owner, "Одобрить скидку").click();
		await ownerDialog.waitFor({ state: "hidden" });
		await cashier.reload();
		await cashier.getByText("Скидка одобрена", { exact: true }).waitFor();
		assert.ok(await sell(3510, "Подтвердить новую сумму"));
		await request(trousers, "Учебное отклонение " + tag);
		await btn(owner, "Отклонить").click();
		await ownerDialog.waitFor({ state: "hidden" });
		await btn(cashier, "Запросить скидку").click();
		await cashierDialog.getByText("Запрос отклонён", { exact: true }).waitFor();
		await btn(cashier, "Закрыть").click();
		assert.ok(await sell(2800));

		await btn(cashier, "Закрыть смену").click();
		const reconciliation = await api(cashier, "cashier.closing_preview", {}, false);
		const cash = reconciliation.payments.find((row) => row.cash);
		assert.equal(cash.refunds, 3900);
		assert.equal(cash.exchange_receipts, 600);
		for (const mode of reconciliation.payments) {
			await cashierDialog.getByLabel("Факт " + mode.name).fill(String(mode.expected));
		}
		await btn(cashier, "Подтвердить закрытие").click();
		await cashier.getByText("Смена успешно закрыта.", { exact: true }).waitFor();
		console.log("PASS 29 Chromium full and partial return, payout, exchange, approval and rejection, cash closing");
	} finally {
		await browser.close();
	}
}

main().catch((error) => { console.error(error); process.exitCode = 1; });
