const { chromium } = require("playwright");
const assert = require("node:assert/strict");
const { randomBytes } = require("node:crypto");
const { mkdirSync, readFileSync } = require("node:fs");

async function run() {
	const [origin, fixture, acceptance, artifacts] = process.argv.slice(2);
	const users = JSON.parse(readFileSync(fixture, "utf8"));
	const { model } = JSON.parse(readFileSync(acceptance, "utf8"));
	const tag = randomBytes(4).toString("hex");
	const supplier = "Браузерный поставщик " + tag;
	const browser = await chromium.launch({ executablePath: process.env.RETAIL_CHROMIUM || "/usr/bin/chromium" });
	if (artifacts) mkdirSync(artifacts, { recursive: true });

	async function login(account, route) {
		const page = await browser.newPage({ locale: "ru-RU", viewport: { width: 1440, height: 1000 } });
		page.on("pageerror", (error) => console.error(error.message));
		page.on("dialog", (dialog) => dialog.accept());
		await page.goto(origin + "/login?redirect-to=" + route);
		await page.locator("#login_email").fill(account.email);
		await page.locator("#login_password").fill(account.password);
		await page.locator(".form-login button[type=submit]").click();
		await page.waitForURL((url) => url.pathname === route, { timeout: 20000 });
		return page;
	}

	try {
		const owner = await login(users.owner, "/retail-owner");
		await owner.getByRole("link", { name: "Поставщики", exact: true }).click();
		const editor = owner.locator("#purchase-editor");
		await owner.getByRole("button", { name: "Добавить поставщика" }).click();
		await editor.getByLabel("Название", { exact: true }).fill(supplier);
		await editor.getByLabel("Контактное лицо").fill("Учебный контакт");
		await editor.getByLabel("Телефон").fill("+7 900 000 00 07");
		await editor.getByLabel("Почта").fill("browser-" + tag + "@example.invalid");
		await editor.getByRole("button", { name: "Сохранить" }).click();
		await owner.getByRole("heading", { name: supplier, exact: true }).waitFor();
		if (artifacts) await owner.locator("#supplier-card").screenshot({ path: artifacts + "/supplier.png" });
		await owner.getByRole("link", { name: "История закупок", exact: true }).click();
		await owner.getByRole("button", { name: "Новая закупка" }).click();
		const head = owner.locator("#purchase-head");
		await head.getByLabel("Поставщик", { exact: true }).fill(supplier);
		await head.getByLabel("Торговая точка").selectOption({ label: "Магазин №1 · Магазин №1 - RT2" });
		await head.getByLabel("Номер накладной поставщика").fill("UI-" + tag);
		const search = owner.locator("#purchase-search");
		await search.getByLabel("Артикул модели").fill(model);
		await search.getByLabel("Цвет", { exact: true }).fill("Чёрный");
		await search.getByRole("button", { name: "Найти товар" }).click();
		await owner.getByRole("button", { name: "Добавить размерный ряд" }).click();
		const rows = owner.locator("#purchase-lines tr");
		assert.equal(await rows.count(), 4);
		const sku = (await rows.first().locator("td:nth-child(2)").innerText()).split(" · ").at(-1);
		for (const [index, value] of [2, 3, 4, 1].entries()) {
			await rows.nth(index).getByRole("spinbutton", { name: /Количество/ }).fill(String(value));
		}
		await owner.getByLabel("Общая цена за единицу").fill("1500");
		await owner.getByRole("button", { name: "Применить ко всем строкам" }).click();
		await owner.locator("#purchase-totals").getByText(/15\s000/).waitFor();
		if (artifacts) await owner.locator("#purchase-draft").screenshot({ path: artifacts + "/size-run.png" });
		await owner.getByRole("button", { name: "Принять товар", exact: true }).click();
		await editor.getByLabel("Номер счёта поставщика").fill("BILL-" + tag);
		await editor.getByRole("button", { name: "Сохранить" }).click();
		await owner.locator("#purchase-summary").getByText(/Принято.*15\s000/).waitFor();
		const receipt = await owner.locator("#purchase-title").innerText();
		await owner.getByRole("button", { name: "Зарегистрировать оплату" }).click();
		await editor.getByLabel("Сумма оплаты").fill("5000");
		await editor.getByLabel("Способ оплаты").selectOption({ label: "Наличные RT2" });
		await editor.getByRole("button", { name: "Сохранить" }).click();
		await owner.locator("#purchase-documents").getByText(/Частично оплачено.*10\s000/).waitFor();
		if (artifacts) await owner.locator("#purchase-card").screenshot({ path: artifacts + "/payment.png" });

		await owner.getByRole("button", { name: "Вернуть поставщику" }).click();
		await editor.getByLabel(new RegExp("Количество · " + sku)).fill("1");
		await editor.getByLabel("Причина возврата").fill("Синтетический возврат");
		await editor.getByRole("button", { name: "Сохранить" }).click();
		await owner.locator("#purchase-documents").getByText(/Корректировка счёта/).waitFor();
		assert.equal(await owner.locator("#purchase-title").innerText(), receipt);
		if (artifacts) await owner.locator("#purchase-card").screenshot({ path: artifacts + "/supplier-return.png" });

		await owner.goto(origin + "/retail-catalog");
		const catalog = owner.locator("#catalog-filters");
		await catalog.getByLabel("Вид каталога").selectOption("variants");
		await catalog.getByLabel("Название, артикул или штрихкод").fill(sku);
		await catalog.getByRole("button", { name: "Показать товары" }).click();
		await owner.locator("#catalog-results tr").filter({ hasText: sku }).locator("td:nth-child(3) button").click();
		await owner.getByText("История закупочных цен", { exact: true }).click();
		await owner.locator("#catalog-purchase-history").getByText(new RegExp(supplier)).waitFor();
		if (artifacts) await owner.locator("#catalog-card").screenshot({ path: artifacts + "/purchase-history.png" });

		const cashier = await login(users.cashier, "/retail-cashier");
		for (const route of ["/retail-purchases", "/retail-suppliers", "/api/resource/Purchase%20Invoice",
			"/api/method/retail_management.suppliers.listing"]) {
			assert.equal(await cashier.evaluate(async (path) => (await fetch(path)).status, route), 403);
		}
		console.log("Chromium PASS: поставщик, история, размерный ряд, поступление, оплата, возврат, закупочные цены и границы кассира");
	} finally {
		await browser.close();
	}
}

run().catch((error) => { console.error(error.message); process.exitCode = 1; });
