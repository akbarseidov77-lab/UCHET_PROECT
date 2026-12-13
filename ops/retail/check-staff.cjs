const { chromium } = require("playwright");
const assert = require("node:assert/strict");
const { randomBytes } = require("node:crypto");
const { readFileSync } = require("node:fs");

async function run() {
	const [origin, logins, artifacts] = process.argv.slice(2);
	const credentials = JSON.parse(readFileSync(logins, "utf8"));
	const browser = await chromium.launch({ executablePath: process.env.RETAIL_CHROMIUM || "/usr/bin/chromium" });
	const ownerEmail = "owner@retail.example.com";
	const techEmail = "tech@retail.example.com";
	const nonce = randomBytes(5).toString("hex");
	const email = `browser-${nonce}@retail.example.com`;
	const password = "Aa9!" + randomBytes(24).toString("base64url");
	const newPassword = "Bb8!" + randomBytes(24).toString("base64url");
	const viewport = { width: 1440, height: 950 };

	async function enter(page, login, secret, route) {
		await page.goto(origin + "/login" + (route ? "?redirect-to=" + route : ""));
		await page.locator("#login_email").fill(login);
		await page.locator("#login_password").fill(secret);
		await page.locator(".form-login button[type=submit]").click();
		if (route) await page.waitForURL("**" + route, { timeout: 15000 });
	}

	try {
		const owner = await browser.newPage({ locale: "ru-RU", viewport });
		await enter(owner, ownerEmail, credentials[ownerEmail], "/retail-owner");
		await owner.getByRole("link", { name: "Управление сотрудниками" }).click();
		await owner.getByRole("heading", { name: "Сотрудники", exact: true }).waitFor();
		await owner.getByRole("button", { name: "Добавить сотрудника" }).click();
		const form = owner.locator("#staff-form");
		await form.getByLabel("Имя", { exact: true }).fill("Проверочный");
		await form.getByLabel("Фамилия").fill("Кассир");
		await form.getByLabel("Электронная почта").fill(email);
		await form.getByLabel("Торговая точка").selectOption("Магазин №1");
		await form.getByLabel("Новый пароль").fill(password);
		await form.getByRole("button", { name: "Сохранить" }).click();
		await owner.locator("#staff-editor").waitFor({ state: "hidden" });
		await owner.getByLabel("Имя, фамилия или почта").fill(email);
		const row = owner.getByRole("row").filter({ hasText: email });
		await row.getByText("Магазин №1 · Кассир").waitFor();
		if (artifacts) await owner.screenshot({ path: artifacts + "/staff.png", fullPage: true });
		const cashier = await browser.newPage({ locale: "ru-RU", viewport });
		await enter(cashier, email, password, "/retail-cashier");
		await cashier.getByText(/Магазин №1 · Смена/).waitFor();
		assert.equal((await cashier.request.get(origin + "/retail-staff")).status(), 403);
		if (artifacts) await cashier.screenshot({ path: artifacts + "/cashier.png", fullPage: true });
		owner.on("dialog", (dialog) => dialog.accept());
		await row.getByRole("button", { name: "Назначить торговую точку" }).click();
		await form.getByLabel("Торговая точка").selectOption("Магазин №2");
		await form.getByRole("button", { name: "Сохранить" }).click();
		await row.getByText("Магазин №2 · Кассир").waitFor();
		assert([401, 403].includes((await cashier.request.get(origin + "/api/method/retail_management.cashier.context")).status()));
		await row.getByRole("button", { name: "Сбросить пароль" }).click();
		await form.getByLabel("Новый пароль").fill(newPassword);
		await form.getByRole("button", { name: "Сохранить" }).click();
		await owner.locator("#staff-editor").waitFor({ state: "hidden" });
		await enter(cashier, email, newPassword, "/retail-cashier");
		await cashier.getByText(/Магазин №2 · Смена/).waitFor();
		await row.getByRole("button", { name: "Заблокировать доступ" }).click();
		await row.getByText(/Заблокирован ·/).waitFor();
		await row.getByRole("button", { name: "Активировать" }).click();
		await row.getByText(/Активен ·/).waitFor();
		await row.getByRole("button", { name: "История действий" }).click();
		for (const label of ["Создана учётная запись", "Изменена торговая точка", "Пароль сброшен", "Доступ заблокирован", "Доступ активирован"]) {
			await owner.locator("#staff-history").getByText(label, { exact: false }).waitFor();
		}
		const technician = await browser.newPage({ locale: "ru-RU", viewport });
		await enter(technician, techEmail, credentials[techEmail], "/desk");
		await technician.waitForFunction(() => window.frappe?.boot?.user);
		assert((await technician.request.get(origin + "/api/resource/System%20Settings/System%20Settings")).ok());
		assert.equal((await technician.request.get(origin + "/retail-staff")).status(), 403);
		if (artifacts) {
			await technician.waitForURL("**/desk/home", { timeout: 15000 });
			await technician.goto(origin + "/desk/user");
			await technician.locator(".list-row-container").first().waitFor({ timeout: 15000 });
			await technician.screenshot({ path: artifacts + "/technical-desk.png", fullPage: true });
		}
		console.log("Staff UI, transfer, password reset, suspension, reactivation, history and three roles PASS");
	} finally {
		await browser.close();
	}
}

run().catch((error) => { console.error(error); process.exitCode = 1; });
