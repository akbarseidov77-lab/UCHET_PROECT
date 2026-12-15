const assert = require("node:assert/strict");
const { readFileSync, mkdirSync } = require("node:fs");
const { join } = require("node:path");
const { chromium } = require("playwright");

async function open(browser, origin, account, viewport, route) {
	const context = await browser.newContext({ locale: "ru-RU", viewport, acceptDownloads: true });
	const page = await context.newPage();
	await page.goto(origin + "/login?redirect-to=" + route);
	await page.locator("#login_email").fill(account.email);
	await page.locator("#login_password").fill(account.password);
	await page.locator(".form-login button[type=submit]").click();
	await page.waitForURL((url) => url.pathname === route);
	return page;
}

async function main() {
	const [origin, credentialPath, output] = process.argv.slice(2);
	const users = JSON.parse(readFileSync(credentialPath, "utf8"));
	mkdirSync(output, { recursive: true });
	const browser = await chromium.launch({ executablePath: process.env.RETAIL_CHROMIUM || "/usr/bin/chromium" });
	try {
		const owner = await open(browser, origin, users.owner, { width: 1366, height: 768 }, "/retail-owner");
		const shot = (name) => owner.screenshot({ path: join(output, name + ".png") });
		await owner.locator("#dashboard-kpis button").first().waitFor();
		await shot("overview");
		await owner.locator("#dashboard-chart").scrollIntoViewIfNeeded();
		assert.ok(await owner.locator("#dashboard-chart").evaluate((c) =>
			c.getContext("2d").getImageData(0, 0, c.width, c.height).data.some((x) => x !== 0)));
		await owner.locator("#dashboard-metric").selectOption("management_profit");
		assert.ok(await owner.locator("#dashboard-chart").evaluate((c) => {
			const pixels = c.getContext("2d").getImageData(0, 0, c.width, c.height).data;
			for (let i = 0; i < pixels.length; i += 4) {
				if (pixels[i] === 185 && pixels[i + 1] === 88 && pixels[i + 2] === 78 && pixels[i + 3] === 255) return true;
			}
			return false;
		}), "Синтетический убыток показан отрицательным столбцом");
		await shot("chart");
		await owner.locator('#dashboard-filters select[name="preset"]').selectOption("seven");
		await owner.locator("#dashboard-kpis button").first().waitFor();
		await owner.locator('#dashboard-filters select[name="store"]').selectOption({ index: 1 });
		await owner.locator("#dashboard-kpis button").first().waitFor();
		await owner.getByRole("button", { name: /^Чистая выручка/ }).first().click();
		await owner.locator("#dashboard-dialog table").waitFor();
		const download = owner.waitForEvent("download");
		await owner.getByRole("link", { name: "Скачать продажи CSV" }).click();
		assert.equal((await download).suggestedFilename(), "sales.csv");
		await owner.getByRole("button", { name: "Закрыть", exact: true }).click();
		await owner.locator('#dashboard-filters select[name="store"]').selectOption("");
		await owner.locator("#dashboard-kpis button").first().waitFor();
		await owner.locator("#dashboard-stores").scrollIntoViewIfNeeded();
		await shot("stores");
		await owner.locator("#dashboard-alerts").scrollIntoViewIfNeeded();
		await shot("alerts");
		await owner.locator('[data-panel="products"]').click();
		await owner.locator("#dashboard-product-rows tbody").waitFor();
		await owner.locator('#dashboard-product-filters select[name="group"]').selectOption("item_group");
		await owner.getByRole("button", { name: "Применить", exact: true }).click();
		await owner.locator("#dashboard-product-rows tbody").waitFor();
		await shot("rankings");
		await owner.locator('[data-panel="inventory"]').click();
		await owner.locator("#dashboard-age-rows table").first().waitFor();
		await owner.locator('[data-panel="money"]').click();
		await owner.getByRole("heading", { name: "Текущая задолженность" }).waitFor();
		await owner.locator('[data-panel="employees"]').click();
		await owner.locator("#dashboard-employee-rows table").first().waitFor();
		const mobile = await open(browser, origin, users.owner, { width: 390, height: 844 }, "/retail-owner");
		await mobile.locator("#dashboard-kpis button").first().waitFor();
		assert.equal(await mobile.evaluate(() => document.documentElement.scrollWidth), 390);
		await mobile.screenshot({ path: join(output, "mobile.png") });
		const cashier = await open(browser, origin, users.cashier, { width: 1366, height: 768 }, "/retail-cashier");
		const denied = await cashier.goto(origin + "/retail-owner");
		assert.equal(denied.status(), 403);
		console.log("PASS Chromium: desktop, mobile, charts, filters, detail, CSV and cashier");
	} finally {
		await browser.close();
	}
}
main().catch((error) => { console.error(error); process.exitCode = 1; });
