const { chromium } = require("playwright");
const assert = require("node:assert/strict");
const { randomBytes } = require("node:crypto");
const { mkdirSync, readFileSync } = require("node:fs");

async function run() {
	const [origin, fixture, artifacts] = process.argv.slice(2);
	const data = JSON.parse(readFileSync(fixture, "utf8"));
	const browser = await chromium.launch({ executablePath: process.env.RETAIL_CHROMIUM || "/usr/bin/chromium" });
	const tag = randomBytes(4).toString("hex");
	const name = "Проверочное платье " + tag;
	const sku = "BROWSER-" + tag;
	const viewport = { width: 1440, height: 1000 };
	const png = Buffer.from(data.photo, "base64");
	if (artifacts) mkdirSync(artifacts, { recursive: true });

	async function login(account, route) {
		const page = await browser.newPage({ locale: "ru-RU", viewport });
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
		const owner = await login(data.owner, "/retail-owner");
		await owner.getByRole("link", { name: "Каталог товаров" }).click();
		const editor = owner.locator("#catalog-editor");
		const category = "Браузерная категория " + tag;
		await owner.getByRole("button", { name: "Добавить категорию", exact: true }).click();
		await editor.getByLabel("Название", { exact: true }).fill(category);
		await editor.getByLabel("Родительская категория", { exact: true }).selectOption("Платья");
		await editor.getByRole("button", { name: "Сохранить" }).click();
		await owner.locator("#catalog-dialog").waitFor({ state: "hidden" });
		await owner.getByRole("button", { name: "Управление категориями", exact: true }).click();
		await editor.getByLabel("Поиск категории", { exact: true }).fill(tag);
		assert.equal(await editor.getByLabel("Категория", { exact: true }).inputValue(), category);
		await editor.getByRole("button", { name: "Отмена" }).click();
		await owner.getByRole("button", { name: "Добавить товар", exact: true }).click();
		await editor.getByLabel("Название", { exact: true }).fill(name);
		await editor.getByLabel("Категория", { exact: true }).selectOption(category);
		await editor.getByLabel("Описание").fill("Учебная карточка каталога одежды");
		await editor.getByRole("button", { name: "Сохранить" }).click();
		await owner.getByRole("heading", { name, exact: true }).waitFor();
		await owner.locator("#catalog-photo-file").setInputFiles({ name: "demo.png", mimeType: "image/png", buffer: png });
		await owner.locator("#catalog-hero img").waitFor();
		await owner.getByRole("button", { name: "Создать варианты", exact: true }).click();
		const combinations = ["42", "44", "46"].flatMap((size) => ["Бордовый", "Чёрный"].map((color) => [size, color]));
		for (const [index, [size, color]] of combinations.entries()) {
			if (index) await editor.getByRole("button", { name: "Добавить сочетание" }).click();
			await editor.getByLabel("Размер варианта", { exact: true }).nth(index).fill(size);
			await editor.getByLabel("Цвет варианта", { exact: true }).nth(index).fill(color);
		}
		await editor.getByLabel("Артикул варианта", { exact: true }).first().fill(sku);
		await editor.getByRole("button", { name: "Сохранить" }).click();
		await owner.locator("#catalog-variant-list").getByText(sku, { exact: true }).waitFor();
		assert.equal(await owner.locator("#catalog-variant-list tr").count(), 6);
		if (artifacts) await owner.locator("#catalog-card").screenshot({ path: artifacts + "/model.png" });
		await owner.locator("#catalog-variant-list tr").filter({ hasText: sku }).getByRole("button").click();
		await owner.getByRole("heading", { name: name + " · 42 · Бордовый" }).waitFor();
		await owner.locator("#catalog-price").click();
		await editor.getByLabel("Новая цена").fill("4500");
		await editor.getByRole("button", { name: "Сохранить" }).click();
		await owner.locator("#catalog-variant-list").getByText(/4[\s ]500/).waitFor();
		await owner.getByText("История переоценок", { exact: true }).click();
		await owner.locator("#catalog-price-history").getByText(/4[\s ]500/).waitFor();
		if (artifacts) await owner.locator("#catalog-card").screenshot({ path: artifacts + "/variant.png" });

		const filters = owner.locator("#catalog-filters");
		await filters.getByLabel("Вид каталога").selectOption("variants");
		await filters.getByLabel("Название, артикул или штрихкод").fill(sku);
		await filters.getByLabel("Размер", { exact: true }).fill("42");
		await filters.getByLabel("Цвет", { exact: true }).fill("Бордовый");
		await filters.getByLabel("Наличие").selectOption("out");
		await filters.getByRole("button", { name: "Показать товары" }).click();
		await owner.locator("#catalog-results").getByText(sku, { exact: true }).waitFor();
		assert.equal(await owner.locator("#catalog-results tr").count(), 1);
		if (artifacts) await owner.locator("main > section").first().screenshot({ path: artifacts + "/catalog.png" });

		const cashier = await login(data.cashier, "/retail-cashier");
		await cashier.getByRole("heading", { name: "Рабочее место кассира" }).waitFor();
		for (const route of ["/retail-catalog", "/api/method/retail_management.catalog.listing", "/api/resource/Item%20Price"]) {
			assert.equal(await cashier.evaluate(async (path) => (await fetch(path)).status, route), 403);
		}
		await cashier.getByLabel(/Артикул или штрихкод/).fill(sku);
		await cashier.getByRole("button", { name: "Найти" }).click();
		await cashier.getByText(name + " · 42 · Бордовый", { exact: true }).waitFor();
		if (artifacts) await cashier.screenshot({ path: artifacts + "/cashier.png" });
		console.log("Chromium PASS: модель, 6 вариантов, фото, цена и история, поиск, остатки и ограничения кассира");
	} finally {
		await browser.close();
	}
}

run().catch((error) => { console.error(error.message); process.exitCode = 1; });
