import { readFileSync } from "node:fs";
import { expect, test } from "@playwright/test";

const html = readFileSync(new URL("../../../app/web/shop.html", import.meta.url), "utf8")
  .replaceAll("__PRICE__", "990")
  .replaceAll("__BOT__", "course_test_bot")
  .replace("<!-- documents -->", 'Продавец — Тестовый продавец. <a href="https://docs.example.org/course.pdf">Оферта, чек и возврат</a> · <a href="https://docs.example.org/privacy.pdf">Обработка данных</a>');
const site = "https://shop.example.org";

test("Неоднозначный номер заказа не подменяется последним даже после обновления", async ({ page }) => {
  const calls: string[] = [];
  await page.route("**/*", (route) => {
    const url = new URL(route.request().url());
    if (url.hostname === "telegram.org") {
      return route.fulfill({ contentType: "text/javascript", body: "signedIn({id: 42});" });
    }
    if (url.origin === site && url.pathname === "/return") {
      return route.fulfill({ contentType: "text/html", body: html });
    }
    if (route.request().method() === "POST") {
      calls.push(url.pathname);
      return route.fulfill({ json: { state: "confirmed" } });
    }
    return route.abort();
  });
  for (const query of ["InvId=78&invID=77", "INVID=", "invId=bad", "InvId=0", "InvId=9223372036854775808"]) {
    await page.goto(site + "/return?" + query);
    await expect(page).toHaveURL(site + "/return");
    await page.reload();
    await expect(page.getByRole("status")).toContainText("Не удалось определить номер заказа");
    await expect(page.getByRole("link", { name: "Открыть тренировки" })).toHaveCount(0);
    await expect(page.getByRole("link", { name: "Помощь с оплатой" })).toBeVisible();
    expect(calls).toEqual([]);
  }
});

for (const [query, invoice] of [["InvId=77", "77"], ["invid=9223372036854775807", "9223372036854775807"], ["", null]] as const) {
  test(`Возврат с кассы проверяет тот же заказ после перезагрузки (${query || "последний"})`, async ({ page }) => {
    const invoices: (string | null)[] = [];
    let paid = false;
    await page.setViewportSize({ width: 320, height: 700 });
    await page.route("**/*", (route) => {
      const url = new URL(route.request().url());
      if (url.hostname === "telegram.org") {
        return route.fulfill({ contentType: "text/javascript", body: "signedIn({id: 42});" });
      }
      if (url.origin === site && url.pathname === "/return") {
        return route.fulfill({ contentType: "text/html", body: html });
      }
      if (url.origin === site && url.pathname === "/status") {
        invoices.push(route.request().postDataJSON().invoice);
        return route.fulfill({ json: { state: paid ? "confirmed" : "pending" } });
      }
      return route.abort();
    });
    await page.goto(site + "/return" + (query ? "?" + query + "&success=1" : ""));
    await expect(page.getByText(/Ждём подтверждения/)).toBeVisible();
    await expect(page.getByRole("link", { name: "Открыть тренировки" })).toHaveCount(0);
    await expect(page.getByRole("button", { name: /Оплатить/ })).toHaveCount(0);
    await expect(page).toHaveURL(site + "/return");
    await page.reload();
    await expect(page.getByText(/Ждём подтверждения/)).toBeVisible();
    paid = true;
    await page.getByRole("button", { name: "Проверить оплату" }).click();
    await expect(page.getByRole("link", { name: "Открыть тренировки" })).toHaveAttribute(
      "href", "https://t.me/course_test_bot?start=course"
    );
    expect(invoices).toEqual([invoice, invoice, invoice]);
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(320);
  });
}

test("После истечения входа повторно проверяется тот же заказ без новой оплаты", async ({ page }) => {
  const calls: unknown[] = [];
  await page.route("**/*", (route) => {
    const url = new URL(route.request().url());
    if (url.hostname === "telegram.org") {
      return route.fulfill({ contentType: "text/javascript", body: `
        let count = 0;
        const loginButton = document.createElement('button');
        loginButton.textContent = 'Войти в Telegram';
        loginButton.onclick = () => signedIn({ id: 42, auth_date: ++count });
        document.getElementById('login').append(loginButton);
      ` });
    }
    if (url.origin === site && url.pathname === "/return") {
      return route.fulfill({ contentType: "text/html", body: html });
    }
    if (url.origin === site && route.request().method() === "POST") {
      const { login, invoice } = route.request().postDataJSON();
      calls.push([url.pathname, login.auth_date, invoice]);
      if (calls.length === 2) return route.fulfill({ status: 401 });
      return route.fulfill({ json: { state: calls.length === 1 ? "pending" : "confirmed" } });
    }
    return route.abort();
  });
  await page.goto(site + "/return?InvId=77");
  const signIn = page.getByRole("button", { name: "Войти в Telegram" });
  await signIn.click();
  await page.getByRole("button", { name: "Проверить оплату" }).click();
  await expect(signIn).toBeVisible({ timeout: 3000 });
  await signIn.click();
  await expect(page.getByRole("link", { name: "Открыть тренировки" })).toBeVisible();
  expect(calls).toEqual([["/status", 1, "77"], ["/status", 1, "77"], ["/status", 2, "77"]]);
});

for (const retained of [true, false]) {
  test(retained ? "Бесплатной группе после входа не показывается цена" : "На телефоне видны персональные условия и кнопка оплаты", async ({ page }) => {
    await page.setViewportSize({ width: 375, height: 667 });
    await page.route("**/*", (route) => {
      const url = new URL(route.request().url());
      if (url.hostname === "telegram.org") {
        return route.fulfill({ contentType: "text/javascript", body: "signedIn({id: 42});" });
      }
      if (url.origin === site && url.pathname === "/") {
        return route.fulfill({ contentType: "text/html", body: html });
      }
      if (url.origin === site && url.pathname === "/checkout") {
        const terms = retained ? "У тебя бессрочный бесплатный доступ. Оплата не нужна."
          : "30 дней начнутся с первого замера или через 14 суток после оплаты, что наступит раньше.";
        return route.fulfill({ json: { terms, action: retained ? null : "first", url: null } });
      }
      return route.abort();
    });
    await page.goto(site + "/");
    if (retained) {
      await expect(page.getByText(/бессрочный бесплатный доступ/)).toBeVisible();
      await expect(page.getByText(/990 ₽/).first()).toBeHidden({ timeout: 2000 });
      await expect(page.getByRole("button", { name: /Оплатить/ })).toHaveCount(0);
    } else {
      await expect(page.getByText(/30 дней начнутся/)).toBeVisible();
      await expect(page.getByRole("button", { name: "Оплатить 990 ₽" })).toBeInViewport({ ratio: 1, timeout: 2000 });
    }
  });
}

test("Вход виден без прокрутки на небольшом телефоне", async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 568 });
  await page.route("**/*", (route) => {
    const url = new URL(route.request().url());
    if (url.hostname === "telegram.org") {
      return route.fulfill({ contentType: "text/javascript", body:
        "document.getElementById('login').innerHTML = '<div style=\"height:40px\">Войти</div>';" });
    }
    if (url.origin === site && url.pathname === "/") {
      return route.fulfill({ contentType: "text/html", body: html });
    }
    return route.abort();
  });
  await page.goto(site + "/");
  await expect(page.getByText("Войти", { exact: true })).toBeInViewport({ ratio: 1 });
  await expect(page.getByRole("button", { name: /Оплатить/ })).toHaveCount(0);
});

test("Другой аккаунт проверяет тот же заказ, возврат к условиям возможен только после отказа", async ({ page }) => {
  const calls: unknown[] = [];
  await page.route("**/*", (route) => {
    const url = new URL(route.request().url());
    if (url.hostname === "telegram.org") {
      return route.fulfill({ contentType: "text/javascript", body: `
        let account = 0;
        const login = document.createElement('button');
        login.textContent = 'Войти в Telegram';
        login.onclick = () => signedIn({ id: ++account });
        document.getElementById('login').append(login);
      ` });
    }
    if (url.origin === site && url.pathname === "/return") {
      return route.fulfill({ contentType: "text/html", body: html });
    }
    if (url.origin === site && route.request().method() === "POST") {
      const { login, invoice } = route.request().postDataJSON();
      calls.push([url.pathname, login.id, invoice]);
      return route.fulfill({ json: { state: login.id === 1 ? "unknown" : "failed" } });
    }
    return route.abort();
  });
  await page.goto(site + "/return?InvId=77");
  const signIn = page.getByRole("button", { name: "Войти в Telegram" });
  await signIn.click();
  const back = page.getByRole("link", { name: /К условиям курса/ });
  await expect(page.getByText(/не нашли заказ/i)).toBeVisible();
  await expect(back).toHaveCount(0);
  await page.getByRole("button", { name: "Войти с другим аккаунтом" }).click();
  await signIn.click();
  await expect(back).toHaveAttribute("href", "/");
  await expect(page.getByRole("button", { name: /Оплатить/ })).toHaveCount(0);
  expect(calls).toEqual([["/status", 1, "77"], ["/status", 2, "77"]]);
});
