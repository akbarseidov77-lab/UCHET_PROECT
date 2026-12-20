const assert = require("node:assert/strict");
const { randomBytes } = require("node:crypto");
const { mkdirSync, readFileSync } = require("node:fs");
const { chromium } = require("playwright");

async function main() {
	const [origin, fixture, assets] = process.argv.slice(2);
	const users = JSON.parse(readFileSync(fixture, "utf8"));
	const browser = await chromium.launch({ executablePath: process.env.RETAIL_CHROMIUM || "/usr/bin/chromium" });
	const tag = randomBytes(4).toString("hex");
	if (assets) mkdirSync(assets, { recursive: true });

	async function login(account, route, context) {
		const session = context || await browser.newContext({ locale: "ru-RU", viewport: { width: 1366, height: 768 } });
		const page = await session.newPage();
		page.on("pageerror", (error) => console.error(error.message));
		await page.goto(origin + "/login?redirect-to=" + route);
		await page.locator("#login_email").fill(account.email);
		await page.locator("#login_password").fill(account.password);
		await page.locator(".form-login button[type=submit]").click();
		await page.waitForURL((url) => url.pathname === route);
		return page;
	}

	function call(page, method, data, write = true) {
		return page.evaluate(async ([name, body, mutate]) => {
			const url = "/api/method/retail_management." + name;
			const response = !mutate ? await fetch(url + "?" + new URLSearchParams(body)) : await fetch(url, {
				method: "POST", headers: { "Content-Type": "application/json",
					"X-Frappe-CSRF-Token": document.querySelector('meta[name="csrf-token"]').content },
				body: JSON.stringify(body),
			});
			const payload = await response.json();
			if (!response.ok) throw new Error(JSON.stringify(payload.message));
			return payload.message;
		}, [method, data, write]);
	}

	async function shot(page, name, locator = page.locator("main")) {
		if (assets) await locator.screenshot({ path: assets + "/" + name + ".png" });
	}

	try {
		const owner = await login(users.owner, "/retail-owner");
		const setup = await call(owner, "catalog.options", { company: "" }, false);
		const company = setup.company;
		const store = setup.stores.find((row) => row.store_name === "Магазин №1").name;
		const model = (await call(owner, "catalog.model", { model: "", label: "Учебный POS " + tag, category: "Платья",
			description: "", season: "", brand: "", legacy_sku: "" })).model;
		const rows = [{ size: "42", color: "Чёрный", sku: "" }, { size: "44", color: "Чёрный", sku: "" },
			{ size: "46", color: "Бордовый", sku: "" }, { size: "48", color: "Чёрный", sku: "" }];
		const [dress, trousers, blouse, fifo] = (await call(owner, "catalog.variants", { model, rows })).variants;
		await call(owner, "catalog.photo", { sku: model, image: users.photo });
		const code = "000" + tag;
		await call(owner, "catalog.barcodes", { sku: dress, codes: [code] });
		const price = (sku, value) => call(owner, "catalog.prices",
			{ company, price_list: setup.prices[0].name, skus: [sku], price: value });
		await price(dress, 3900);
		await price(trousers, 2800);
		await price(blouse, 1900);
		await price(fifo, 3900);
		const supplier = (await call(owner, "suppliers.save", { company, supplier: "", label: "Учебная поставка " + tag,
			supplier_type: "Company", tax_id: "", comment: "", person: "", phone: "", email: "", city: "",
			address: "" })).supplier;
		const receive = (items) => call(owner, "purchases.save_receipt", { company, store, supplier, receipt: "", version: "",
			date: new Date().toISOString().slice(0, 10), delivery_note: "", action: "receive", bill: null, payment: null,
			key: randomBytes(16).toString("hex"), items });
		await receive([dress, trousers, blouse].map((sku) => ({ sku, qty: 6, price: 1500 })));
		await receive([{ sku: fifo, qty: 1, price: 1500 }]);
		await receive([{ sku: fifo, qty: 1, price: 1700 }]);
		const stock = async () => (await call(owner, "inventory_views.balances", { company, store, category: "",
			model: "", size: "", color: "", sku: dress, query: "", availability: "", page: 1 }, false)).rows[0].actual_qty;

		const cashier = await login(users.cashier, "/retail-cashier");
		const btn = (name) => cashier.getByRole("button", { name, exact: true });
		const dialog = cashier.getByRole("dialog");
		const outlet = await call(cashier, "cashier.context", {}, false);
		assert.equal(outlet.outlet, "Магазин №1");
		if (outlet.shift) {
			const summary = await call(cashier, "cashier.closing_preview", {}, false);
			await call(cashier, "cashier.close_shift", { shift: summary.shift,
				counted: Object.fromEntries(summary.payments.map((row) => [row.name, row.expected])) });
			await cashier.reload();
		}
		await btn("Открыть смену").click();
		await dialog.getByLabel("Наличные при открытии").fill("2000");
		await btn("Подтвердить открытие").click();
		await cashier.locator("#pos-shift").getByText(/Смена открыта/).waitFor();
		const shift = (await call(cashier, "cashier.context", {}, false)).shift;
		const scan = cashier.locator("#pos-scan");
		const delay = (route) => new Promise((resolve) => setTimeout(resolve, 175)).then(() => route.continue());
		await cashier.route("**/api/method/retail_management.cashier.lookup?*", delay);
		for (let n = 0; n < 3; n++) {
			await scan.pressSequentially(code);
			await scan.press("Enter");
		}
		await cashier.waitForFunction((sku) => document.querySelector('[aria-label="Количество ' + sku + '"]')?.value === "3", dress);
		await cashier.unroute("**/api/method/retail_management.cashier.lookup?*", delay);
		const qty = cashier.getByLabel("Количество " + dress);
		await qty.fill("1");
		await qty.press("Tab");
		await cashier.locator("#pos-query").fill(tag);
		await btn("Найти").click();
		for (const sku of [trousers, blouse]) await btn("Добавить " + sku).click();
		assert.match(await cashier.locator("#pos-total").innerText(), /8\s600/);
		assert.equal(await stock(), 6);
		await shot(cashier, "basket");
		await cashier.reload();
		await cashier.getByLabel("Количество " + dress).waitFor();
		assert.equal((await call(cashier, "cashier.context", {}, false)).shift, shift);
		assert.equal(await cashier.locator("#pos-cart-lines .pos-line").count(), 3);
		await cashier.context().setOffline(true);
		await cashier.locator("#pos-offline").waitFor();
		assert.equal(await btn("Проверить и оплатить").isDisabled(), true);
		await cashier.context().setOffline(false);
		await btn("Удалить " + trousers).click();
		await btn("Удалить " + blouse).click();
		await price(dress, 4500);
		await btn("Проверить и оплатить").click();
		await dialog.getByText("Цена изменилась. Подтвердите новую сумму", { exact: true }).waitFor();
		await dialog.getByText(/Прежний итог.*3\s900.*4\s500/).waitFor();
		await shot(cashier, "reprice", dialog);
		await price(dress, 4600);
		await btn("Подтвердить новую сумму").click();
		await dialog.getByText(/Прежний итог.*4\s500.*4\s600/).waitFor();
		await dialog.getByLabel("Получено наличными").fill("5000");
		await dialog.getByText(/Сдача 400/).waitFor();
		await shot(cashier, "cash", dialog);
		let release;
		const sent = new Promise((resolve) => { release = resolve; });
		const lose = async (route) => {
			try {
				const local = new URL(route.request().url());
				const hostname = local.hostname;
				local.hostname = "127.0.0.1";
				const response = await route.fetch({ url: local.toString(),
					headers: { ...await route.request().allHeaders(), host: hostname } });
				release(response.status());
			} catch (error) {
				release(String(error.message).split("\n", 1)[0]);
			}
			await route.abort();
		};
		await cashier.route("**/api/method/retail_management.cashier.sale", lose);
		await btn("Подтвердить новую сумму").click();
		await cashier.locator("#pos-pending").waitFor();
		assert.equal(await sent, 200);
		assert.equal(await stock(), 5);
		await shot(cashier, "recover");
		await cashier.unroute("**/api/method/retail_management.cashier.sale", lose);
		await cashier.reload();
		await btn("Чек").click();
		await dialog.getByText("Продажа проведена", { exact: true }).waitFor();
		await dialog.getByText(/Не является фискальным кассовым чеком/).waitFor();
		await dialog.getByText(/Получено.*5\s000.*Сдача.*400/).waitFor();
		await shot(cashier, "receipt", dialog);
		await cashier.evaluate(() => { window.print = () => { window.printCalled = true; }; });
		await btn("Печать").click();
		assert.equal(await cashier.evaluate(() => window.printCalled), true);
		await cashier.emulateMedia({ media: "print" });
		await cashier.evaluate(() => document.body.classList.add("pos-print"));
		assert.equal(await cashier.locator(".pos-receipt").isVisible(), true);
		assert.equal(await cashier.locator("#pos-search").isVisible(), false);
		await cashier.evaluate(() => document.body.classList.remove("pos-print"));
		await cashier.emulateMedia({ media: "screen" });
		await btn("Следующий покупатель").click();
		assert.equal(await cashier.locator("#pos-cart-lines .pos-line").count(), 0);
		assert.equal(await cashier.evaluate(() => document.activeElement.id), "pos-scan");
		await btn("Закрыть смену").click();
		await dialog.getByLabel(/Факт Наличные/).fill("6400");
		await dialog.getByText(/−200|-200/).waitFor();
		await shot(cashier, "closing", dialog);
		await btn("Подтвердить закрытие").click();
		await cashier.locator("#pos-shift").getByText("Смена закрыта", { exact: true }).waitFor();

		await btn("Открыть смену").click();
		await btn("Подтвердить открытие").click();
		await cashier.waitForFunction(() => !document.querySelector("#pos-scan").disabled);
		for (const amount of [3900, 3500]) {
			await price(fifo, amount);
			await cashier.locator("#pos-scan").fill(fifo);
			await cashier.locator("#pos-scan").press("Enter");
			await cashier.getByLabel("Количество " + fifo).waitFor();
			await cashier.locator("#pos-payment").selectOption({ label: "Карта" });
			await btn("Проверить и оплатить").click();
			await btn("Подтвердить продажу").click();
			await btn("Чек").click();
			await dialog.getByText("Продажа проведена", { exact: true }).waitFor();
			await dialog.getByText(new RegExp("Итого " + String(amount)[0] + "\\s" + String(amount).slice(1))).waitFor();
			await btn("Следующий покупатель").click();
		}
		await cashier.locator("#pos-scan").pressSequentially(code);
		await cashier.locator("#pos-scan").press("Enter");
		await cashier.getByLabel("Количество " + dress).waitFor();
		await btn("Выйти").click();
		await cashier.waitForURL((url) => url.pathname === "/login");

		const password = "Bb9!" + randomBytes(22).toString("hex");
		const actor = await call(owner, "staff.create", { first_name: "Учебный", last_name: "Продавец",
			email: "pos-" + tag + "@retail.example.com", outlet: outlet.outlet, password });
		const other = await login({ email: "pos-" + tag + "@retail.example.com", password }, "/retail-cashier",
			cashier.context());
		await other.getByRole("button", { name: "Открыть смену", exact: true }).click();
		await other.getByRole("button", { name: "Подтвердить открытие", exact: true }).click();
		await other.locator("#pos-shift").getByText(/Смена открыта/).waitFor();
		assert.equal(await other.locator("#pos-cart-lines .pos-line").count(), 0);
		await other.setViewportSize({ width: 390, height: 844 });
		assert.ok(await other.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth));
		await shot(other, "mobile");
		await call(owner, "staff.access", { user: actor.user, enabled: false });
		const denied = await other.evaluate(async () => (await fetch(
			"/api/method/retail_management.cashier.lookup?query=TEST")).status);
		assert.ok([401, 403].includes(denied), "revoked session status " + denied);
		await other.locator("#pos-scan").fill(code);
		await other.locator("#pos-scan").press("Enter");
		await other.locator("#pos-shift").getByText("Доступ к торговой точке прекращён.").waitFor();
		console.log("PASS 04,05,06,23,24,27 Chromium 1366×768: быстрые сканы, корзина, переоценка, потеря ответа, печать и смена");
	} finally {
		await browser.close();
	}
}

main().catch((error) => { console.error(error.stack); process.exitCode = 1; });
