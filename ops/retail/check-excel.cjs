const assert = require("node:assert/strict");
const { readFileSync, mkdirSync } = require("node:fs");
const { join } = require("node:path");
const { chromium } = require("playwright");

async function login(browser, origin, user, route) {
	const context = await browser.newContext({ acceptDownloads: true, locale: "ru-RU",
		viewport: { width: 1366, height: 825 } });
	const page = await context.newPage();
	await page.goto(origin + "/login?redirect-to=" + route);
	await page.locator("#login_email").fill(user.email);
	await page.locator("#login_password").fill(user.password);
	await page.locator(".form-login button[type=submit]").click();
	await page.waitForURL((url) => url.pathname === route);
	return page;
}

async function main() {
	const [origin, credentials, good, bad, dir] = process.argv.slice(2);
	const users = JSON.parse(readFileSync(credentials, "utf8"));
	mkdirSync(dir, { recursive: true });
	const browser = await chromium.launch({ executablePath: process.env.RETAIL_CHROMIUM || "/usr/bin/chromium" });
	try {
		const owner = await login(browser, origin, users.owner, "/retail-owner");
		await owner.getByRole("link", { name: "Импорт и экспорт", exact: true }).click();
		const button = (label) => owner.getByRole("button", { name: label, exact: true });
		const shot = (label, section) => (section ? owner.locator(section) : owner)
			.screenshot({ path: join(dir, label + ".png") });
		const download = async (selector, suffix) => {
			const incoming = owner.waitForEvent("download");
			await selector.click();
			assert.ok((await incoming).suggestedFilename().endsWith(suffix));
		};
		await owner.locator("#excel-template[href]").waitFor();
		await download(owner.getByRole("link", { name: "Скачать шаблон Excel" }), ".xlsx");
		await shot("workspace");
		async function upload(path) {
			await owner.locator('input[type="file"]').setInputFiles(path);
			await button("Загрузить файл").click();
			await owner.locator("#excel-status").getByText("Файл загружен", { exact: false }).waitFor();
		}
		await upload(bad);
		await owner.locator("#excel-mappings details").first().scrollIntoViewIfNeeded();
		await shot("mapping", "#excel-mappings details:first-child");
		await button("Проверить данные").click();
		await owner.getByText("Неверное или пустое число.", { exact: true }).waitFor();
		assert.ok(await button("Подтвердить импорт").isDisabled());
		await owner.locator("#excel-review").scrollIntoViewIfNeeded();
		await shot("errors");
		await download(owner.getByRole("link", { name: "Скачать отчёт об ошибках и предпросмотр" }), ".xlsx");
		await upload(good);
		await button("Проверить данные").click();
		await owner.getByText("Ошибок 0", { exact: false }).waitFor();
		await owner.locator("#excel-review").scrollIntoViewIfNeeded();
		await shot("preview");
		await button("Подтвердить импорт").click();
		await owner.getByRole("dialog").waitFor();
		await button("Провести импорт").click();
		await owner.getByRole("heading", { name: "Сверка после импорта" }).waitFor();
		await owner.locator("#excel-result").scrollIntoViewIfNeeded();
		await shot("reconciliation", "#excel-result");
		await download(owner.getByRole("link", { name: "Скачать сверку XLSX" }), ".xlsx");
		await owner.locator("#excel-history").getByText("Завершён", { exact: false }).first().waitFor();
		await owner.locator("#excel-history").scrollIntoViewIfNeeded();
		await shot("history", "#excel-history .excel-history-entry:first-child");
		await download(button("Скачать XLSX"), ".xlsx");
		const cashier = await login(browser, origin, users.cashier, "/retail-cashier");
		const denied = await cashier.goto(origin + "/retail-excel");
		assert.equal(denied.status(), 403);
		console.log("PASS 29 Chromium: шаблон, загрузка, столбцы, ошибки, предпросмотр, сверка, история и экспорт");
	} finally {
		await browser.close();
	}
}
main().catch((error) => { console.error(error); process.exitCode = 1; });
