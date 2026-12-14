const { chromium } = require("playwright");
const assert = require("node:assert/strict");
const { randomBytes } = require("node:crypto");
const { mkdirSync, readFileSync } = require("node:fs");

async function run() {
	const [origin, fixture, artifacts] = process.argv.slice(2);
	const { sku, owner, technician, cashier } = JSON.parse(readFileSync(fixture, "utf8"));
	const browser = await chromium.launch({ executablePath: process.env.RETAIL_CHROMIUM || "/usr/bin/chromium" });
	const code = "UI-" + randomBytes(4).toString("hex").toUpperCase();
	const store = "Проверочный магазин " + code;
	const viewport = { width: 1440, height: 1000 };
	if (artifacts) mkdirSync(artifacts, { recursive: true });

	async function login(account, route) {
		const page = await browser.newPage({ locale: "ru-RU", viewport });
		page.on("pageerror", (error) => console.error(error.message));
		await page.goto(origin + "/login?redirect-to=" + route);
		await page.locator("#login_email").fill(account.email);
		await page.locator("#login_password").fill(account.password);
		await page.locator(".form-login button[type=submit]").click();
		await page.waitForURL("**" + route, { timeout: 20000 });
		return page;
	}

	try {
		const admin = await login(technician, "/retail-stores");
		await admin.getByRole("button", { name: "Добавить торговую точку" }).click();
		const create = admin.locator("#store-create-form");
		await create.getByLabel("Название").fill(store);
		await create.getByLabel("Код").fill(code);
		await create.getByLabel("Адрес").fill("Синтетическая улица, 3");
		await create.getByRole("button", { name: "Добавить", exact: true }).click();
		await admin.getByRole("heading", { name: store, exact: true }).waitFor();
		assert.equal(await admin.getByRole("row").filter({ hasText: store }).count(), 1);
		const ownerPage = await login(owner, "/retail-owner");
		await ownerPage.getByRole("link", { name: "Управление торговыми точками" }).click();
		await ownerPage.getByRole("button", { name: store, exact: true }).waitFor();
		assert.equal(await ownerPage.getByRole("button", { name: "Добавить торговую точку" }).count(), 0);
		await ownerPage.getByRole("button", { name: "Магазин №1", exact: true }).click();
		await ownerPage.getByRole("button", { name: "Переместить товары" }).click();
		const transfer = ownerPage.locator("#store-transfer-form");
		await transfer.getByLabel("Получатель").selectOption({ label: store });
		await transfer.getByLabel("Название, артикул или штрихкод").fill(sku);
		await transfer.getByRole("button", { name: "Найти на складе" }).click();
		await transfer.getByRole("button", { name: new RegExp(sku) }).click();
		await transfer.getByRole("spinbutton").fill("2");
		if (artifacts) await ownerPage.screenshot({ path: artifacts + "/transfer.png" });
		await transfer.getByRole("button", { name: "Подтвердить перемещение" }).click();
		await ownerPage.getByText(/Перемещение проведено/).waitFor();
		await ownerPage.getByRole("button", { name: store, exact: true }).click();
		await ownerPage.getByRole("heading", { name: store, exact: true }).waitFor();
		await ownerPage.getByRole("button", { name: "История перемещений", exact: true }).click();
		await ownerPage.locator("#store-movements").getByText(new RegExp(sku)).waitFor();
		await ownerPage.getByRole("button", { name: "Остатки товаров", exact: true }).click();
		await ownerPage.getByLabel("Артикул варианта").fill(sku);
		await ownerPage.getByRole("button", { name: "Показать остатки" }).click();
		await ownerPage.locator("#store-stock-totals").getByText(/Единиц: 2/).waitFor();
		assert.equal(await ownerPage.locator("#store-stock-rows tr").count(), 1);
		if (artifacts) await ownerPage.screenshot({ path: artifacts + "/store-card.png", fullPage: true });

		const cashierPage = await login(cashier, "/retail-cashier");
		await cashierPage.getByRole("heading", { name: "Рабочее место кассира" }).waitFor();
		for (const route of ["/retail-stores", "/api/method/retail_management.stores.listing"]) {
			assert.equal(await cashierPage.evaluate(async (path) => (await fetch(path)).status, route), 403);
		}
		if (artifacts) await cashierPage.screenshot({ path: artifacts + "/cashier.png" });
		console.log("Chromium: создание, остатки, перемещение, карточка, история и границы ролей PASS");
	} finally {
		await browser.close();
	}
}

run().catch((error) => { console.error(error.message); process.exitCode = 1; });
