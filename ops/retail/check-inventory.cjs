const { chromium } = require("playwright");
const assert = require("node:assert/strict");
const { randomBytes } = require("node:crypto");
const { mkdirSync, readFileSync } = require("node:fs");

async function run() {
	const [origin, fixture, artifacts] = process.argv.slice(2);
	const users = JSON.parse(readFileSync(fixture, "utf8"));
	const tag = randomBytes(4).toString("hex");
	const label = "Учебная коллекция " + tag;
	const browser = await chromium.launch({ executablePath: process.env.RETAIL_CHROMIUM || "/usr/bin/chromium" });
	if (artifacts) mkdirSync(artifacts, { recursive: true });

	async function login(user, route) {
		const page = await browser.newPage({ locale: "ru-RU", viewport: { width: 1520, height: 1000 } });
		page.on("pageerror", (error) => console.error(error.message));
		await page.goto(origin + "/login?redirect-to=" + route);
		await page.locator("#login_email").fill(user.email);
		await page.locator("#login_password").fill(user.password);
		await page.locator(".form-login button[type=submit]").click();
		await page.waitForURL((url) => url.pathname === route, { timeout: 20000 });
		return page;
	}
	async function post(page, method, data) {
		return page.evaluate(async ([name, payload]) => {
			const response = await fetch("/api/method/retail_management." + name, {
				method: "POST",
				headers: { "Content-Type": "application/json",
					"X-Frappe-CSRF-Token": document.querySelector('meta[name="csrf-token"]').content },
				body: JSON.stringify(payload),
			});
			const body = await response.json();
			if (!response.ok) throw new Error(JSON.stringify(body.message));
			return body.message;
		}, [method, data]);
	}
	try {
		const owner = await login(users.owner, "/retail-owner");
		const model = (await post(owner, "catalog.model", {
			model: "", label, category: "Платья", description: "", brand: "", season: "", legacy_sku: "",
		})).model;
		const [short, extra] = (await post(owner, "catalog.variants", {
			model, rows: [{ size: "44", color: "Чёрный", sku: "" }, { size: "46", color: "Чёрный", sku: "" }],
		})).variants;
		await post(owner, "catalog.photo", { sku: model, image: users.photo });
		const barcode = "000" + parseInt(tag, 16);
		await post(owner, "catalog.barcodes", { sku: extra, codes: [barcode] });
		await owner.getByRole("link", { name: "Склад и остатки" }).click();
		await owner.locator("#inv-store").selectOption({ label: "Магазин №1" });
		const btn = (name) => owner.getByRole("button", { name, exact: true });
		const content = owner.locator("#inv-body");
		const dialog = owner.getByRole("dialog");
		const notice = owner.locator("#retail-notice");
		const shot = async (name, locator = owner.locator("main")) => {
			if (artifacts) await locator.screenshot({ path: artifacts + "/" + name + ".png" });
		};

		for (const [sku, size, qty] of [[short, 44, "5"], [extra, 46, "3"]]) {
			await btn("Ввести начальные остатки").click();
			await content.getByLabel("Артикул", { exact: true }).fill(sku);
			await content.getByLabel("Дата начального среза").fill(new Date().toISOString().slice(0, 10));
			await content.getByLabel("Основание", { exact: true }).fill("Учебный начальный срез · размер " + size);
			await content.getByLabel("Количество", { exact: true }).fill(qty);
			await content.getByLabel("Учётная цена единицы").fill("1500");
			await btn("Проверить начальный остаток").click();
			await dialog.getByText(/шт.*₽/).waitFor();
			if (sku === short) await shot("opening", dialog);
			await btn("Провести начальный остаток").click();
			await notice.getByText(/Проведено MAT-STE/).waitFor();
		}

		await btn("Остатки товаров").click();
		const query = owner.getByLabel("Поиск по товару или штрихкоду");
		await query.fill(label);
		await btn("Применить фильтры").click();
		await content.getByRole("row").filter({ hasText: short }).waitFor();
		await content.getByRole("row").filter({ hasText: extra }).waitFor();
		await shot("balances");

		await btn("Инвентаризация").click();
		await content.locator("select[name=scope]").selectOption("selected");
		await content.getByLabel("Артикулы через запятую").fill(short + "," + extra);
		await btn("Начать инвентаризацию").click();
		await content.getByLabel("Факт " + short).fill("4");
		await content.getByLabel("Основание " + short).fill("Учебный акт " + tag);
		await content.getByLabel("Факт " + extra).fill("3");
		await content.getByLabel("Цена излишка " + extra).fill("1500");
		await content.getByLabel("Основание " + extra).fill("Найдена единица");
		await content.getByLabel("Сканирование штрихкода").fill(barcode);
		await btn("Учесть сканирование").click();
		await owner.waitForFunction((sku) =>
			document.querySelector('[aria-label="Факт ' + sku + '"]').value === "4", extra);
		await btn("Сохранить подсчёт").click();
		await notice.getByText("Подсчёт сохранён.").waitFor();
		await shot("count");
		await btn("Посмотреть расхождения").click();
		await dialog.getByText("Недостача", { exact: true }).waitFor();
		await dialog.getByText("Оприходовать излишки", { exact: true }).waitFor();
		await shot("differences", dialog);
		await btn("Подтвердить инвентаризацию").click();
		await notice.getByText("Инвентаризация завершена.").waitFor();

		await btn("Списать товар").click();
		await content.getByLabel("Артикул", { exact: true }).fill(extra);
		await content.getByLabel("Количество", { exact: true }).fill("1");
		await content.getByLabel("Уникальный номер акта / основание потери").fill("Брак " + tag);
		await content.getByLabel("Комментарий", { exact: true }).fill("Повреждение при выкладке");
		await btn("Проверить списание").click();
		await dialog.getByText(/Потеря.*1\s500/).waitFor();
		await shot("writeoff", dialog);
		await btn("Провести списание").click();
		await notice.getByText(/Проведено MAT-STE/).waitFor();

		await btn("История движения").click();
		await query.fill(label);
		await btn("Применить фильтры").click();
		await content.getByText("Инвентаризация · недостача", { exact: true }).waitFor();
		await content.getByText("Оприходование излишка", { exact: true }).waitFor();
		await content.getByText("Списание", { exact: true }).waitFor();
		await shot("movements");
		await content.getByRole("button", { name: /^MAT-STE/ }).first().click();
		await dialog.getByRole("heading", { name: /^MAT-STE/ }).waitFor();
		await btn("Закрыть").click();

		await btn("Возраст запасов").click();
		await query.fill(label);
		await btn("Применить фильтры").click();
		const ageRow = content.getByRole("row").filter({ hasText: extra });
		await ageRow.getByText(/2 шт\./).waitFor();
		await ageRow.getByText(/1 шт\./).waitFor();
		await shot("ageing");

		const cashier = await login(users.cashier, "/retail-cashier");
		const denied = await cashier.evaluate(async () => (await fetch("/retail-inventory")).status);
		assert.equal(denied, 403);
		const deniedApi = await cashier.evaluate(async () => (await fetch("/api/resource/Stock%20Entry")).status);
		assert.equal(deniedApi, 403);
		const response = await cashier.goto(origin + "/retail-inventory");
		assert.equal(response.status(), 403);
		assert.ok(!(await cashier.locator("body").innerText()).includes("Остатки товаров"));
		if (artifacts) await cashier.screenshot({ path: artifacts + "/cashier-denied.png" });
		console.log("PASS 21 Chromium: остатки, начальный ввод, подсчёт, расхождения, списание, журнал, возраст и доступ.");
	} finally {
		await browser.close();
	}
}

run().catch((error) => { console.error(error.message); process.exitCode = 1; });
