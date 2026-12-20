// Synthetic test only. Session cookies and test images arrive on stdin, never in screenshots or logs.
const {chromium} = require("playwright");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const data = JSON.parse(fs.readFileSync(0,"utf8"));
const url = "http://127.0.0.1:8322";
const dir = __dirname + "/../../docs/artifacts/stage15_2";
fs.mkdirSync(dir,{recursive:true});
async function run(browser) {
	const errors = [];
	async function session(sid, path) {
		const page = await browser.newPage({viewport:{width:1440,height:1024},locale:"ru-RU"});
		page.setDefaultTimeout(8000);
		page.on("pageerror", e=>errors.push(e.message));
		await page.context().addCookies([{name:"sid",value:sid,url}]);
		await page.goto(url+path);
		return page;
	}
	const owner = await session(data.owner,"/retail-owner");
	await owner.waitForSelector("#register-outlet option",{state:"attached"});
	await owner.click("#register-assign");
	await owner.waitForSelector("#pos-open:visible, #pos-close:visible");
	await owner.goto(url+"/retail-catalog");
	await owner.fill('[name="query"]',data.model);
	await owner.click("#catalog-apply");
	const row = owner.locator("#catalog-results tr").filter({hasText:data.model}).first();
	async function upload(index) {
		const picker = owner.waitForEvent("filechooser");
		await row.getByText(/Добавить фото|Заменить фото/).click();
		await (await picker).setFiles({name:"sample.png",mimeType:"image/png",buffer:Buffer.from(data.photos[index],"base64")});
		const response = owner.waitForResponse(r=>r.url().endsWith("catalog.photo"));
		await owner.getByText("Сохранить фото",{exact:true}).click();
		assert.equal((await response).status(),200);
		await owner.waitForSelector("dialog[open]",{state:"hidden"});
		await row.locator("img").waitFor();
		return row.locator("img").getAttribute("src");
	}
	owner.on("dialog", d=>d.accept());
	const first = await upload(0);
	assert.notEqual(await upload(1),first);
	await row.getByText("Удалить фото").click();
	await row.getByText("Добавить фото").waitFor();
	await upload(0);
	await owner.screenshot({path:dir+"/catalog.png"});
	console.log("PASS owner register, inline photo upload/replace/delete");
	const page = await session(data.cashier,"/retail-cashier");
	const click = id=>page.click("#pos-"+id);
	const scan = page.locator("#pos-scan");
	async function code(value,key="Enter") {
		await scan.fill(value);
		await scan.press(key);
	}
	await page.waitForSelector("#pos-open:visible, #pos-close:visible");
	if (await page.isVisible("#pos-open")) {
		await click("open");
		await page.getByText("Подтвердить открытие").click();
	}
	await page.waitForFunction(()=>document.activeElement.id==="pos-scan");
	const [a,b,c] = data.codes;
	if(await page.isEnabled("#pos-clear")) {
		await click("clear"); await page.locator("#pos-dialog-actions button").first().click();
	}
	await code("UNKNOWN-152");
	await page.getByText(/Штрихкод неизвестен/).waitFor();
	assert.equal(await page.locator(".pos-line").count(),0);
	await code(a.code); await code(b.code); await code(a.code);
	await page.waitForFunction(()=>document.querySelector("#pos-quantity").innerText==="3 шт.");
	assert.equal(await page.locator(".pos-line").count(),2);
	await page.waitForSelector("#pos-last img");
	await page.selectOption("#pos-suffix","Tab");
	await code(a.code,"Tab");
	await page.waitForFunction(()=>document.querySelector("#pos-quantity").innerText==="4 шт.");
	const count = page.locator(".pos-line .pos-number").first();
	const maximum = await count.getAttribute("max");
	await count.fill(maximum);
	await count.blur();
	await code(a.code);
	await page.getByText(/Доступный остаток/).waitFor();
	assert.equal(await count.inputValue(),maximum);
	await count.fill("2");
	await count.blur();
	await code(a.code);
	await page.waitForFunction(()=>document.querySelector("#pos-quantity").innerText==="4 шт.");
	const price = page.locator(".pos-price").first();
	await price.fill("1300"); await price.blur();
	await page.getByText(/Скидка.*900/).waitFor();
	assert.deepEqual(await page.locator("#pos-payment option").allTextContents(),["Наличные","Карта","СБП","Перевод на карту"]);
	await page.screenshot({path:dir+"/cashier.png"});
	console.log("PASS HID Enter/Tab, quantity, manual price, fallback image");
	await click("checkout");
	await page.locator("#pos-dialog input").fill("5500");
	await page.getByText("Подтвердить продажу").click();
	await page.waitForFunction(()=>document.activeElement.id==="pos-scan" && !document.querySelector("#pos-success").hidden);
	for (const type of ["return","exchange"]) {
		await click(type);
		await page.locator(".pos-matches button").first().click();
		await page.locator("#pos-dialog .pos-number").first().fill("1");
		if (type==="exchange") {
			const input = page.getByLabel(/Новый товар/);
			await input.fill(c.code); await input.press("Enter"); await page.getByText("Убрать").waitFor();
		}
		await page.screenshot({path:dir+"/"+type+".png"});
		await page.getByText("Рассчитать",{exact:true}).click();
		await page.locator("#pos-dialog-content h2").waitFor();
		await page.locator("#pos-dialog-actions button").first().click();
		await page.waitForSelector("#pos-dialog",{state:"hidden"});
	}
	assert.deepEqual(errors,[]);
	console.log("PASS sale, focus, partial refund and exchange from UI");
}
(async()=>{const browser = await chromium.launch({executablePath:process.env.RETAIL_CHROMIUM||"/usr/bin/chromium"});
try {await run(browser);} finally {await browser.close();}})().catch(e=>{console.error(e.message);process.exitCode=1;});
