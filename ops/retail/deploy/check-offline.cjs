const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { chromium } = require("playwright");

async function main() {
	const [origin, fixturePath, screenshot, tlsPin] = process.argv.slice(2);
	const users = JSON.parse(readFileSync(fixturePath, "utf8"));
	const browser = await chromium.launch({
		executablePath: process.env.RETAIL_CHROMIUM || "/usr/bin/chromium",
		args: ["--ignore-certificate-errors-spki-list=" + tlsPin],
	});
	const redirects = new Set();
	async function client(user, landing) {
		const context = await browser.newContext({ acceptDownloads: true, locale: "ru-RU" });
		await context.route("**/*", async (request) => {
			if (new URL(request.request().url()).origin === origin) await request.continue();
			else {
				redirects.add(new URL(request.request().url()).hostname);
				await request.abort("internetdisconnected");
			}
		});
		const page = await context.newPage();
		await page.goto(origin + "/login?redirect-to=" + landing);
		await page.locator("#login_email").fill(user.email);
		await page.locator("#login_password").fill(user.password);
		await page.locator(".form-login button[type=submit]").click();
		await page.waitForURL(origin + landing);
		const cookies = await context.cookies(origin);
		assert.ok(cookies.some((cookie) => cookie.name === "sid" && cookie.secure && cookie.httpOnly));
		return page;
	}
	try {
		const [owner, cashier] = await Promise.all([
			client(users.owner, "/retail-owner"), client(users.cashier, "/retail-cashier"),
		]);
		await owner.locator("body").getByText("Импорт и экспорт", { exact: true }).first().waitFor();
		assert.match(await cashier.title(), /кассир/i);
		for (const path of ["/retail-catalog", "/retail-purchases", "/retail-inventory", "/retail-finance", "/retail-excel"]) {
			const response = await owner.goto(origin + path);
			assert.equal(response.status(), 200, path);
		}
		await owner.locator("#excel-template[href]").waitFor();
		const spreadsheet = owner.waitForEvent("download");
		await owner.getByRole("link", { name: "Скачать шаблон Excel" }).click();
		assert.ok((await spreadsheet).suggestedFilename().endsWith(".xlsx"));
		await owner.screenshot({ path: screenshot });
		assert.equal((await cashier.goto(origin + "/retail-excel")).status(), 403);
		console.log(JSON.stringify({ status: "PASS", clients: 2, outsideHostsBlocked: [...redirects] }));
	} finally {
		await browser.close();
	}
}

main().catch((error) => { console.error(error); process.exitCode = 1; });
