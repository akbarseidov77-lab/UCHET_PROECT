const { chromium } = require("playwright");
const assert = require("node:assert/strict");
const fs = require("node:fs");

async function verify() {
	const [origin, credentialsPath, sku, artifacts] = process.argv.slice(2);
	const credentials = JSON.parse(fs.readFileSync(credentialsPath, "utf8"));
	const browser = await chromium.launch({ executablePath: process.env.RETAIL_CHROMIUM || "/usr/bin/chromium" });
	try {
		async function enter(page, email, route) {
			await page.goto(origin + "/login?redirect-to=" + route);
			await page.locator("#login_email").fill(email);
			await page.locator("#login_password").fill(credentials[email]);
			await page.locator(".form-login button[type=submit]").click();
			await page.waitForURL("**" + route, { timeout: 15000 });
		}
		const ownerContext = await browser.newContext({ locale: "ru-RU", viewport: { width: 1280, height: 850 } });
		const owner = await ownerContext.newPage();
		await enter(owner, "owner@retail.example.com", "/retail-owner");
		await owner.getByRole("heading", { name: "Управление магазином" }).waitFor({ timeout: 10000 });
		const links = await owner.locator("nav a[href^='/desk/']").evaluateAll((entries) => entries.map((entry) => ({
			url: entry.href, label: entry.textContent.trim(),
		})));
		assert(links.length >= 9, links);
		if (artifacts) await owner.screenshot({ path: artifacts + "/owner.png", fullPage: true });
		const desk = await owner.context().newPage();
		for (const { url, label } of links) {
			const response = await desk.goto(url, { waitUntil: "domcontentloaded" });
			assert(response.ok(), [label, response.status()]);
			await desk.waitForFunction(() => window.frappe?.boot && window.frappe?.get_route?.()?.length, undefined, { timeout: 15000 });
			const result = await desk.evaluate(() => ({ route: frappe.get_route(), language: frappe.boot.lang,
				date: frappe.boot.sysdefaults.date_format, currency: frappe.boot.sysdefaults.currency,
				item: __("Item") }));
			assert(!result.route.some((part) => /setup-wizard|not found|permission/i.test(part)), JSON.stringify([label, result]));
			assert.equal(result.language, "ru");
			assert.equal(result.date, "dd.mm.yyyy");
			assert.equal(result.currency, "RUB");
			assert.equal(result.item, "Товар");
			console.log("Desk", label, result.route.join("/"));
		}
		await desk.goto(origin + "/desk/item/" + encodeURIComponent(sku));
		await desk.waitForFunction((code) => window.cur_frm?.doc?.name === code, sku, { timeout: 15000 });
		const field = desk.locator('[data-fieldname="item_code"] .control-label').filter({ hasText: "Артикул" });
		await field.first().waitFor({ state: "attached", timeout: 10000 });
		if (artifacts) await desk.screenshot({ path: artifacts + "/item-form.png", fullPage: true });
		const cashier = await browser.newPage({ locale: "ru-RU", viewport: { width: 1280, height: 850 } });
		await enter(cashier, "cashier1@retail.example.com", "/retail-cashier");
		await cashier.getByRole("heading", { name: "Рабочее место кассира" }).waitFor();
		await cashier.getByText(/Магазин №1 · Смена/).waitFor();
		assert.equal(await cashier.locator("a[href*='/desk']").count(), 0);
		assert.equal((await cashier.request.get(origin + "/api/resource/Item")).status(), 403);
		assert.equal((await cashier.request.get(origin + "/retail-owner")).status(), 403);
		await cashier.getByLabel("Артикул или штрихкод").fill(sku);
		await cashier.getByRole("button", { name: "Найти" }).click();
		await cashier.getByText(/₽ · В наличии:/).waitFor();
		if (artifacts) await cashier.screenshot({ path: artifacts + "/cashier.png", fullPage: true });
		await cashier.getByLabel("Артикул или штрихкод").fill("UNKNOWN-CODE-STAGE03");
		await cashier.getByRole("button", { name: "Найти" }).click();
		await cashier.getByText("Товар не найден или недоступен для продажи.").waitFor();
		for (const [page, email, route] of [
			[cashier, "cashier1@retail.example.com", "/retail-cashier"],
			[owner, "owner@retail.example.com", "/retail-owner"],
		]) {
			await page.getByRole("button", { name: "Выйти" }).click();
			await page.waitForURL("**/login");
			await enter(page, email, route);
		}
		console.log("Russian owner and cashier, authorized sections, lookup and repeat login PASS");
	} finally {
		await browser.close();
	}
}

verify().catch((error) => { console.error(error); process.exitCode = 1; });
