const assert = require("node:assert/strict");
const fs = require("node:fs");
const { chromium } = require("playwright");

const data = JSON.parse(fs.readFileSync(0, "utf8"));

async function check(browser) {
	const page = await browser.newPage({ viewport: { width: 1440, height: 1000 }, locale: "ru-RU" });
	const errors = [];
	page.on("pageerror", error => errors.push(error.message));
	await page.context().addCookies([{ name: "sid", value: data.sid, url: data.origin }]);
	await page.goto(data.origin + "/retail-cashier");
	await page.getByRole("link", {name: "Историческая продажа"}).click();
	const form = page.locator("#history-form");
	await form.locator('[name="store"]').selectOption(data.store);
	await form.locator('[name="date"]').fill(data.date);
	await form.locator('[name="mode"]').selectOption("archive");
	await form.locator('[name="payment"]').selectOption(data.payment);
	await form.locator('[name="reference"]').fill(data.reference);
	await form.locator('[name="reason"]').fill("Восстановление учебных продаж");
	const scanner = page.locator("#history-query");
	await scanner.fill(data.barcode);
	await scanner.press("Enter");
	await page.getByLabel("Цена " + data.first, {exact: true}).fill("1600");
	await page.getByLabel("Скидка " + data.first).fill("300");
	await page.getByLabel("Себестоимость " + data.first).fill("750");
	await scanner.fill(data.second);
	await page.getByRole("button", {name: "Найти товар", exact: true}).click();
	await page.getByRole("button", {name: new RegExp(data.second)}).click();
	await page.getByLabel("Цена " + data.second, {exact: true}).fill("2300");
	await page.getByRole("button", {name: "Проверить продажу"}).click();
	await page.getByRole("dialog").getByText(/Валовая прибыль неизвестна/).waitFor();
	await page.screenshot({ path: data.directory + "/preview.png" });
	await page.getByRole("button", {name: "Сохранить операцию"}).click();
	await page.locator("#history-status").getByText(/сохранена/).waitFor();
	assert.equal(await form.locator('[name="date"]').inputValue(), data.date);
	assert.equal(await form.locator('[name="store"]').inputValue(), data.store);
	await page.getByRole("button", {name: "Найти записи"}).click();
	await page.getByRole("button", {name: data.reference}).click();
	await page.getByRole("dialog").getByText("Создание", {exact: true}).waitFor();
	await page.screenshot({ path: data.directory + "/journal.png" });
	await page.reload();
	await page.getByRole("button", {name: "Найти записи"}).click();
	await page.getByRole("button", {name: data.reference}).waitFor();
	assert.deepEqual(errors, []);
	console.log("PASS Chromium ordinary POS link, HID and manual search, historical preview, save, audit and reload");
}

(async () => {
	const browser = await chromium.launch({ executablePath: process.env.RETAIL_CHROMIUM || "/usr/bin/chromium" });
	try { await check(browser); }
	finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
