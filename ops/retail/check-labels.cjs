const { chromium } = require("playwright");
const assert = require("node:assert/strict");
const { randomBytes } = require("node:crypto");
const { mkdirSync, readFileSync } = require("node:fs");

async function run() {
	const [origin, fixture, artifacts] = process.argv.slice(2);
	const users = JSON.parse(readFileSync(fixture, "utf8"));
	const tag = randomBytes(4).toString("hex");
	const collection = "Учебная коллекция " + tag;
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
	async function rpc(page, method, data, write = true) {
		return page.evaluate(async ([name, payload, mutate]) => {
			const url = "/api/method/retail_management." + name;
			const response = !mutate ? await fetch(url + "?" + new URLSearchParams(payload)) :
				await fetch(url, {
					method: "POST",
					headers: { "Content-Type": "application/json",
						"X-Frappe-CSRF-Token": document.querySelector('meta[name="csrf-token"]').content },
					body: JSON.stringify(payload),
				});
			const body = await response.json();
			if (!response.ok) throw new Error(JSON.stringify(body.message));
			return body.message;
		}, [method, data, write]);
	}
	async function scan(field, code, count, suffix = "Enter") {
		await field.waitFor({ state: "visible" });
		await field.focus();
		for (let n = 0; n < count; n++) {
			await field.pressSequentially(code);
			await field.press(suffix);
		}
	}

	try {
		const owner = await login(users.owner, "/retail-owner");
		const btn = (name) => owner.getByRole("button", { name, exact: true });
		const notice = owner.locator("#retail-notice");
		const shot = async (name, target = owner.locator("main")) => {
			if (artifacts) await target.screenshot({ path: artifacts + "/" + name + ".png" });
		};
		const setup = await rpc(owner, "labels.options", { company: "" }, false);
		const company = setup.company;
		const store = setup.stores.find((row) => row.store_name === "Магазин №1").name;
		const model = (await rpc(owner, "catalog.model", {
			model: "", label: collection, category: "Платья", description: "", brand: "", season: "", legacy_sku: "",
		})).model;
		const [sku, alternate] = (await rpc(owner, "catalog.variants", {
			model, rows: [{ size: "44", color: "Чёрный", sku: "" }, { size: "46", color: "Чёрный", sku: "" }],
		})).variants;
		await rpc(owner, "catalog.photo", { sku: model, image: users.photo });
		const catalogPrice = { company, price_list: "Розница RT2", skus: [sku, alternate] };
		const catalogs = await rpc(owner, "catalog.options", { company }, false);
		catalogPrice.price_list = catalogs.prices[0].name;
		await rpc(owner, "catalog.prices", { ...catalogPrice, price: 3900 });
		const supplier = (await rpc(owner, "suppliers.save", { company, supplier: "", label: "Учебный поставщик " + tag,
			supplier_type: "Company", tax_id: "", comment: "", person: "", phone: "", email: "", city: "", address: "",
		})).supplier;
		const received = (await rpc(owner, "purchases.save_receipt", { company, supplier, store, receipt: "", version: "",
			date: new Date().toISOString().slice(0, 10), delivery_note: "", action: "receive", bill: null, payment: null,
			items: [{ sku, qty: 3, price: 1500 }, { sku: alternate, qty: 2, price: 1750 }],
			key: randomBytes(16).toString("hex"),
		})).receipt;

		await owner.getByRole("link", { name: "Каталог товаров", exact: true }).click();
		const filters = owner.locator("#catalog-filters");
		await filters.getByLabel("Вид каталога").selectOption("variants");
		await filters.getByLabel("Название, артикул или штрихкод").fill(sku);
		await btn("Показать товары").click();
		await owner.locator("#catalog-results tr").filter({ hasText: sku }).locator("td:nth-child(3) button").click();
		await btn("Сгенерировать штрихкод").click();
		await notice.getByText(/Внутренний код RT/).waitFor();
		const code = (await notice.innerText()).match(/RT[0-9]{10}/)[0];
		await owner.getByRole("link", { name: "Напечатать этикетку", exact: true }).click();
		await owner.getByLabel("Тираж " + sku).fill("2");
		await btn("Напечатать этикетку").click();
		const preview = owner.getByRole("dialog");
		await preview.getByText(/Тираж 2/).waitFor();
		await preview.getByText(/3\s900/).waitFor();
		await owner.waitForFunction(() => document.querySelector(".labels-proof")?.naturalWidth > 0);
		const pdfUrl = await preview.getByRole("link", { name: "Открыть PDF для печати" }).getAttribute("href");
		assert.equal(await owner.evaluate(async (path) => (await fetch(path)).headers.get("content-type"), pdfUrl),
			"application/pdf");
		await shot("preview", preview);
		await btn("Закрыть").click();

		await owner.goto(origin + "/retail-purchases?" + new URLSearchParams({ company }));
		await owner.getByRole("button", { name: received, exact: true }).click();
		await owner.getByRole("link", { name: "Напечатать этикетки", exact: true }).click();
		await owner.getByText("По поступлению 5 шт.", { exact: false }).waitFor();
		await btn("Массовая генерация").click();
		await preview.getByLabel("Область генерации").selectOption("receipt");
		await btn("Проверить состав").click();
		await preview.getByText(/Требуется внутренних кодов 1/).waitFor();
		await shot("mass-generation", preview);
		await btn("Сгенерировать").click();
		await owner.getByText(/Обработано 2 SKU/).waitFor();
		await shot("receipt-labels");
		await btn("Подготовить всё поступление").click();
		await preview.getByText(/Тираж 5/).waitFor();
		await btn("Закрыть").click();

		await rpc(owner, "catalog.prices", { ...catalogPrice, price: 4500 });
		await owner.goto(origin + "/retail-labels?" + new URLSearchParams({ company, sku, kind: "price" }));
		await btn("Напечатать ценник").click();
		await preview.getByText(/4\s500/).waitFor();
		await shot("price", preview);
		await btn("Закрыть").click();
		await owner.locator("#labels-settings summary").click();
		await owner.locator("#labels-suffix").selectOption("Tab");

		await owner.goto(origin + "/retail-purchases");
		await btn("Новая закупка").click();
		const before = (await rpc(owner, "inventory_views.balances", {
			company, store, category: "", model: "", size: "", color: "", sku, query: "", availability: "", page: 1,
		}, false)).rows[0].actual_qty;
		const purchaseInput = owner.locator("#purchase-scan");
		await scan(purchaseInput, code, 2, "Tab");
		await owner.waitForFunction((key) => document.querySelector('[aria-label="Количество ' + key + '"]')?.value === "2", sku);
		await scan(purchaseInput, "000unknown", 1);
		await notice.getByText(/Штрихкод не найден/).waitFor();
		assert.equal(await owner.locator("#purchase-lines tr").count(), 1);
		const after = (await rpc(owner, "inventory_views.balances", {
			company, store, category: "", model: "", size: "", color: "", sku, query: "", availability: "", page: 1,
		}, false)).rows[0].actual_qty;
		assert.equal(after, before);
		await shot("purchase-scan", owner.locator("#purchase-draft"));

		await owner.goto(origin + "/retail-inventory");
		await owner.locator("#inv-store").selectOption(store);
		await btn("Инвентаризация").click();
		const body = owner.locator("#inv-body");
		await body.locator("select[name=scope]").selectOption("selected");
		await body.getByLabel("Артикулы через запятую").fill(sku);
		await btn("Начать инвентаризацию").click();
		await scan(owner.locator("#inv-scan-code"), code, 3);
		await owner.waitForFunction((key) => document.querySelector('[aria-label="Факт ' + key + '"]')?.value === "3", sku);
		await shot("inventory-scan");
		await body.getByLabel("Факт " + sku).fill("2");
		await btn("Сохранить подсчёт").click();
		await notice.getByText("Подсчёт сохранён.").waitFor();
		assert.equal(await body.getByLabel("Факт " + sku).inputValue(), "2");

		await owner.goto(origin + "/retail-stores");
		await btn("Магазин №1").click();
		await btn("Переместить товары").click();
		await scan(owner.locator("#transfer-scan"), code, 2);
		const transfer = owner.locator("#store-transfer-dialog");
		await owner.waitForFunction(() =>
			document.querySelector('#transfer-cart input[type="number"]')?.value === "2");
		await shot("transfer-scan", transfer);
		await transfer.getByRole("button", { name: "Отмена", exact: true }).click();

		const cashier = await login(users.cashier, "/retail-cashier");
		for (const path of ["/retail-labels", pdfUrl, "/api/resource/Purchase%20Receipt"]) {
			assert.equal(await cashier.evaluate(async (url) => (await fetch(url)).status, path), 403);
		}
		await cashier.locator("#retail-query").fill(code);
		await cashier.locator("#retail-query").press("Enter");
		await cashier.locator("#retail-product").getByText(/Учебная коллекция/).first().waitFor();
		assert.ok((await cashier.locator("#retail-product").innerText()).includes("В наличии: 3"));
		console.log("PASS 16, 17, 18, 22 Chromium: код, печать, переоценка, суффиксы, подсчёт и граница кассы");
	} finally {
		await browser.close();
	}
}

run().catch((error) => { console.error(error.stack); process.exitCode = 1; });
