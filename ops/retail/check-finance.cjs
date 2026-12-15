const assert = require("node:assert/strict");
const { readFileSync, mkdirSync } = require("node:fs");
const { join } = require("node:path");
const { chromium } = require("playwright");

async function login(browser, origin, account, pagePath) {
	const context = await browser.newContext({ locale: "ru-RU", viewport: { width: 1366, height: 960 } });
	const page = await context.newPage();
	await page.goto(origin + "/login?redirect-to=" + pagePath);
	await page.locator("#login_email").fill(account.email);
	await page.locator("#login_password").fill(account.password);
	await page.locator(".form-login button[type=submit]").click();
	await page.waitForURL((url) => url.pathname === pagePath);
	return page;
}

async function chooseFirst(form, name, predicate = (text) => Boolean(text)) {
	const select = form.locator('select[name="' + name + '"]');
	const values = await select.locator("option").evaluateAll((entries) =>
		entries.map((entry) => [entry.value, entry.textContent]));
	const matching = values.find(([value, text]) => value && predicate(text));
	assert.ok(matching, name);
	await select.selectOption(matching[0]);
	return matching[0];
}

async function main() {
	const [origin, fixture, output] = process.argv.slice(2);
	const users = JSON.parse(readFileSync(fixture, "utf8"));
	mkdirSync(output, { recursive: true });
	const browser = await chromium.launch({ executablePath: process.env.RETAIL_CHROMIUM || "/usr/bin/chromium" });
	try {
		const owner = await login(browser, origin, users.owner, "/retail-owner");
		await owner.getByRole("link", { name: "Финансы", exact: true }).click();
		const action = (label) => owner.getByRole("button", { name: label, exact: true });
		const editor = owner.locator("#finance-dialog");
		await owner.getByRole("link", { name: "Скачать отчёт CSV" }).waitFor();
		await owner.locator("#finance-profit").screenshot({ path: join(output, "profit.png") });
		await owner.locator("#finance-cash").scrollIntoViewIfNeeded();
		await owner.screenshot({ path: join(output, "cash-flow.png") });

		await action("Добавить расход").click();
		await chooseFirst(editor, "category", (label) => label.startsWith("Operating"));
		await chooseFirst(editor, "supplier");
		await chooseFirst(editor, "item");
		await editor.locator('input[name="amount"]').fill("375");
		await editor.locator('input[name="basis"]').fill("Учебный документ проверки Chromium");
		await editor.locator('input[type="file"]').setInputFiles({
			name: "Учебный документ.png", mimeType: "image/png",
			buffer: Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMB/6XlWQAAAABJRU5ErkJggg==", "base64"),
		});
		await action("Предварительный просмотр").click();
		await editor.getByRole("cell", { name: "375", exact: true }).waitFor();
		await editor.screenshot({ path: join(output, "expense-preview.png") });
		await action("Сохранить черновик").click();
		await editor.waitFor({ state: "hidden" });
		await owner.waitForFunction(() => Boolean(document.querySelector("#finance-expense-rows tbody button")));
		const name = await owner.locator("#finance-expense-rows tbody tr").filter({ hasText: "375" })
			.first().locator("td").first().innerText();
		const expense = owner.locator("#finance-expense-rows tbody tr").filter({ hasText: name });
		await expense.getByRole("button", { name: "Провести черновик" }).click();
		await action("Провести расход").click();
		await editor.waitFor({ state: "hidden" });
		await expense.getByRole("button", { name: "Зарегистрировать оплату" }).click();
		await chooseFirst(editor, "mode", (label) => label.startsWith("Наличные"));
		await action("Провести оплату").click();
		await editor.waitFor({ state: "hidden" });
		await expense.getByText("Оплачен", { exact: true }).waitFor();
		await expense.getByRole("button", { name, exact: true }).click();
		await editor.getByText("Учебный документ проверки Chromium", { exact: false }).waitFor();
		const attachment = editor.getByRole("link", { name: "Учебный документ.png" });
		const attachmentRoute = await attachment.getAttribute("href");
		assert.equal((await owner.request.get(origin + attachmentRoute)).status(), 200);
		await editor.screenshot({ path: join(output, "expense-detail.png") });
		await action("Закрыть").click();

		for (const [operation, source, target] of [
			["Внести средства", "Вложения", null],
			["Изъять средства", null, "Вложения"],
		]) {
			await action(operation).click();
			await chooseFirst(editor, "source", (label) => source ? label.startsWith(source) : true);
			await chooseFirst(editor, "target", (label) => target ? label.startsWith(target) : true);
			await editor.locator('input[name="amount"]').fill("20");
			await editor.locator('input[name="basis"]').fill("Учебная денежная операция Chromium");
			await action("Провести операцию").click();
			await editor.waitFor({ state: "hidden" });
		}
		await action("Распределить закупочные расходы").click();
		await chooseFirst(editor, "invoice");
		await chooseFirst(editor, "receipt");
		await editor.locator('input[name="amount"]').fill("1");
		await action("Предварительный просмотр").click();
		await editor.getByText("Доступно к распределению", { exact: false }).waitFor();
		await editor.screenshot({ path: join(output, "landed-cost.png") });
		await action("Провести распределение").click();
		await editor.waitFor({ state: "hidden" });

		const company = await owner.locator('#finance-filters select[name="company"]').inputValue();
		const cashier = await login(browser, origin, users.cashier, "/retail-cashier");
		const denied = await cashier.goto(origin + "/retail-finance");
		assert.ok([403, 404].includes(denied.status()), denied.status());
		await cashier.screenshot({ path: join(output, "cashier-denied.png") });
		const scope = new URLSearchParams({ company, store: "", from_date: "2026-01-01", to_date: "2026-01-01" });
		for (const endpoint of [
			"/api/method/retail_management.finance_operations.options?company=" + encodeURIComponent(company),
			"/api/method/retail_management.finance.export?" + scope,
			"/api/resource/Purchase%20Invoice/" + encodeURIComponent(name),
			"/api/resource/GL%20Entry",
			"/api/method/frappe.desk.query_report.run?report_name=General+Ledger",
			"/printview?doctype=Purchase+Invoice&name=" + encodeURIComponent(name),
			attachmentRoute,
		]) {
			const response = await cashier.request.get(origin + endpoint);
			assert.equal(response.status(), 403, endpoint);
		}
		console.log("PASS Chromium: expense, payment, detail, profit, cash, owner funds and cashier boundary");
	} finally {
		await browser.close();
	}
}

main().catch((error) => {
	console.error(error);
	process.exitCode = 1;
});
