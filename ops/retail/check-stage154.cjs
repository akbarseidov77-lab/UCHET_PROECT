const assert = require("node:assert/strict");
const fs = require("node:fs");
const { chromium } = require("playwright");

const data = JSON.parse(fs.readFileSync(0, "utf8"));
const origin = "http://127.0.0.1:8324";
async function run(browser) {
	const errors = [];
	async function open(sid, path) {
		const page = await browser.newPage({ viewport: { width: 1440, height: 1050 }, locale: "ru-RU" });
		page.setDefaultTimeout(10000);
		page.on("pageerror", error => errors.push(error.message));
		await page.context().addCookies([{ name: "sid", value: sid, url: origin }]);
		await page.goto(origin + path);
		return page;
	}
	const label = await open(data.owner, "/retail-labels?sku=" + data.sku);
	await label.locator("#labels-body .staff-table").waitFor();
	await label.locator('[name="store"]').selectOption(data.store);
	await label.locator('[name="query"]').fill(data.sku);
	await label.getByRole("button", { name: "Найти товары", exact: true }).click();
	await label.locator('input[aria-label="Тираж ' + data.sku + '"]').waitFor();
	await label.locator("#labels-kind").selectOption("matrix");
	const row = label.locator("#labels-body tbody tr").filter({has: label.getByText(data.sku, {exact: true})});
	await row.getByRole("button", { name: "Напечатать этикетку", exact: true }).click();
	const dialog = label.locator("#labels-dialog");
	await dialog.getByText("Предварительный просмотр", { exact: true }).waitFor();
	await dialog.getByText(data.matrix, { exact: true }).waitFor();
	await dialog.getByRole("link", { name: "Скачать PDF" }).waitFor();
	await label.waitForFunction(() => document.querySelector(".labels-proof")?.naturalWidth > 0);
	await label.screenshot({ path: data.directory + "/preview-matrix.png" });
	await dialog.getByRole("button", { name: "Повторить одну", exact: true }).click();
	await dialog.getByText("Тираж 1 экз.", { exact: true }).waitFor();
	await dialog.getByRole("button", { name: "Закрыть", exact: true }).click();
	await label.getByRole("button", { name: "Печать по остатку", exact: true }).click();
	await dialog.getByText("Печать по остатку", { exact: true }).waitFor();
	await label.screenshot({ path: data.directory + "/bulk-dialog.png" });
	await dialog.getByRole("button", { name: "Закрыть", exact: true }).click();
	await label.getByRole("button", { name: "Импорт кодов маркировки", exact: true }).click();
	await dialog.getByLabel("Артикул экземпляров").fill(data.sku);
	await dialog.locator('input[type="file"]').setInputFiles({
		name: "synthetic.json", mimeType: "application/json", buffer: Buffer.from(JSON.stringify([data.source])),
	});
	await dialog.getByRole("checkbox").check();
	await dialog.getByRole("button", { name: "Импортировать", exact: true }).click();
	await label.getByText(/Добавлено 1/).waitFor();
	await label.getByRole("button", { name: "Подготовить выбранные", exact: true }).click();
	await dialog.getByRole("checkbox", { name: data.sku + " " + data.serial }).check();
	await dialog.getByRole("button", { name: "Сформировать PDF", exact: true }).click();
	await dialog.getByText("Тираж 1 экз.", { exact: true }).waitFor();
	console.log("PASS Chromium label preview, download link, reprint, stock selection, GS1 import and exact unit");
	const cashier = await open(data.cashier, "/retail-cashier");
	await cashier.waitForSelector("#pos-open:visible, #pos-close:visible");
	if (await cashier.locator("#pos-open").isVisible()) {
		await cashier.locator("#pos-open").click();
		await cashier.getByText("Подтвердить открытие").click();
	}
	const scan = cashier.locator("#pos-scan");
	for (const code of [data.matrix, data.linear]) {
		await scan.fill(code);
		await scan.press("Enter");
	}
	await cashier.waitForFunction(sku =>
		document.querySelector('[aria-label="Количество ' + sku + '"]')?.value === "2", data.sku);
	assert.equal(await cashier.locator(".pos-line").count(), 1);
	assert.deepEqual(errors, []);
	console.log("PASS Chromium HID scans of both formats resolve to one variant in POS");
}

(async () => {
	const browser = await chromium.launch({ executablePath: process.env.RETAIL_CHROMIUM || "/usr/bin/chromium" });
	try { await run(browser); }
	finally { await browser.close(); }
})().catch(error => { console.error(error.message); process.exitCode = 1; });
