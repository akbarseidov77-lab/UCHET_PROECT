const assert = require("node:assert/strict");
const fs = require("node:fs");
const { chromium } = require("playwright");

const fixture = JSON.parse(fs.readFileSync(0, "utf8"));
const origin = "http://127.0.0.1:8322";

async function run(browser) {
  const errors = [];
  async function session(sid, path) {
    const page = await browser.newPage({
      viewport: { width: 1440, height: 1050 },
      locale: "ru-RU",
    });
    page.setDefaultTimeout(8000);
    page.on("pageerror", (error) => errors.push(error.message));
    await page.context().addCookies([{ name: "sid", value: sid, url: origin }]);
    await page.goto(origin + path);
    return page;
  }
  async function waitValue(input, value, page) {
    const id = await input.getAttribute("id");
    await page.waitForFunction(
      ([name, expected]) => document.getElementById(name)?.value === expected,
      [id, value]
    );
  }
  const cashier = await session(fixture.cashier, "/retail-cashier");
  const counter = cashier.locator("#attendance-pos");
  await cashier.waitForSelector("#pos-open:visible, #pos-close:visible");
  if (await cashier.isVisible("#pos-open")) {
    await cashier.locator("#pos-open").click();
    await cashier.getByText("Подтвердить открытие").click();
  }
  const plus = counter.getByRole("button", {
    name: "Увеличить · Посетители",
    exact: true,
  });
  const minus = counter.getByRole("button", {
    name: "Уменьшить · Посетители",
    exact: true,
  });
  const visitorCount = counter.getByLabel("Посетители", { exact: true });
  await plus.click();
  await counter
    .getByRole("status")
    .getByText(/Сохранено/)
    .waitFor();
  await waitValue(visitorCount, "11", cashier);
  await minus.click();
  await waitValue(visitorCount, "10", cashier);
  await visitorCount.fill("21");
  await visitorCount.press("Enter");
  await counter
    .getByRole("status")
    .getByText(/Сохранено/)
    .waitFor();
  await cashier.reload();
  await waitValue(visitorCount, "21", cashier);
  assert.equal(
    await counter.getByLabel("Покупатели", { exact: true }).inputValue(),
    "6"
  );
  // The POS proceeds through native sale confirmation without changing the attendance snapshot.
  await cashier.locator("#pos-scan").fill(fixture.sku);
  await cashier.locator("#pos-scan").press("Enter");
  await cashier.locator(".pos-line").waitFor();
  await cashier.locator("#pos-scan").fill(fixture.sku);
  await cashier.locator("#pos-scan").press("Enter");
  await cashier.getByText("2 шт.", { exact: true }).first().waitFor();
  await cashier
    .getByRole("button", { name: "Проверить и оплатить", exact: true })
    .click();
  await cashier.getByLabel("Получено наличными").fill("5000");
  await cashier
    .getByRole("button", { name: "Подтвердить продажу", exact: true })
    .click();
  await cashier.getByRole("button", { name: "Чек", exact: true }).waitFor();
  await cashier.reload();
  await waitValue(visitorCount, "21", cashier);
  assert.equal(
    await counter.getByLabel("Покупатели", { exact: true }).inputValue(),
    "6"
  );
  console.log(
    "PASS Chromium counters, manual save, reload and purchase count independent of checkout"
  );

  const owner = await session(fixture.owner, "/retail-owner");
  await owner.getByRole("link", { name: "Посещаемость и конверсия" }).click();
  const results = owner.locator("#attendance-results");
  await results.getByText("Средний чек", { exact: true }).first().waitFor();
  await results.getByLabel("Показатель графика").selectOption("purchase_rate");
  assert.equal(await results.locator(".attendance-chart").count(), 2);
  assert.equal(
    await results.getByText("Дни недели", { exact: true }).count(),
    1
  );
  assert.equal(
    await results.getByText("Торговые точки", { exact: true }).count(),
    1
  );
  const correction = owner.locator("#attendance-correction");
  await correction.locator("select").selectOption(fixture.store);
  await correction.getByRole("button", { name: "Открыть день" }).click();
  const day = owner.locator("#attendance-day");
  await day.getByLabel("Посетители", { exact: true }).fill("22");
  await day.getByLabel("Причина исправления").fill("Проверка в браузере");
  await day.getByRole("button", { name: "Сохранить исправление" }).click();
  await day.getByText("Проверка в браузере", { exact: true }).waitFor();
  await cashier.reload();
  await waitValue(visitorCount, "22", cashier);

  const importer = owner.locator("#attendance-import");
  await importer.locator("select").selectOption(fixture.store);
  await importer
    .locator('input[type="file"]')
    .setInputFiles({
      name: "sample.xlsx",
      mimeType:
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
      buffer: Buffer.from(fixture.book, "base64"),
    });
  await importer.getByRole("button", { name: "Прочитать книгу" }).click();
  const plan = owner.locator("#attendance-import-plan");
  await plan.getByRole("button", { name: "Проверить строки" }).click();
  await plan.getByText("К импорту", { exact: true }).waitFor();
  await plan.getByRole("button", { name: "Импортировать итоги" }).click();
  await owner
    .locator("#attendance-import-status")
    .getByText(/Добавлено 1/)
    .waitFor();
  assert.deepEqual(errors, []);
  console.log(
    "PASS Chromium owner report, charts, corrections, audit and Excel"
  );
}

(async () => {
  const browser = await chromium.launch({
    executablePath: process.env.RETAIL_CHROMIUM || "/usr/bin/chromium",
  });
  try {
    await run(browser);
  } finally {
    await browser.close();
  }
})().catch((error) => {
  console.error(error.message);
  process.exitCode = 1;
});
