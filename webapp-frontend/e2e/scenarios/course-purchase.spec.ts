import { expect, test, type Locator, type Page } from "@playwright/test";
import { openAppAs } from "../fixtures/setup";
import { emitNativeTelegramEvent } from "../fixtures/telegramMock";

const invoiceUrl = "https://t.me/$test_invoice";

async function openOffer(page: Page, { native = false, late = false } = {}) {
  let granted = false;
  let invoices = 0;
  const deadline = late ? null : "2030-07-14T12:00:00Z";
  await page.route("**/api/hello", (route) => route.fulfill({ json: {
    name: "Test", onboarding_step: granted ? "baseline" : "not_registered", is_admin: false,
    paid_course: true, purchase_required: !granted,
    activation_deadline_at: granted ? deadline : null,
  } }));
  await page.route("**/api/subscription", (route) => route.fulfill({ json: {
    is_onboarded: false, paid_course: true, can_purchase: !granted, baseline_required: true,
    can_apply_grant: !granted, bot_url: "https://t.me/course_test_bot",
    course_seller: "Тестовый продавец", course_offer_url: "https://docs.example.org/course.pdf",
    course_privacy_url: "https://docs.example.org/privacy.pdf",
    price_stars: 500, days: 30, has_access: false, expires_at: granted ? "2030-08-13" : null,
    activation_deadline_at: granted ? deadline : null, status: granted ? "active" : null,
  } }));
  await page.route("**/api/subscription/stars", (route) => {
    expect(route.request().method()).toBe("POST");
    expect(route.request().headers()["x-telegram-init-data"]).toBeTruthy();
    invoices++;
    return route.fulfill({ json: { payment_url: invoiceUrl } });
  });
  await page.route("**/api/profile/timezone-options", (route) => route.fulfill({ json: { options: [] } }));
  await openAppAs(page, 900001, { backButton: native });
  await expect(page.getByText(/⭐/)).toHaveCount(0);
  await page.getByRole("button", { name: "Условия оплаты" }).click();
  const buy = page.getByRole("button", { name: "Купить за 500 ⭐" });
  await expect(buy).toBeVisible();
  await expect(page.getByText(/Продление вручную/)).toBeVisible();
  await expect(page.getByText(/Открыть текст оферты/)).toHaveCount(0);
  await expect(page.getByRole("link", { name: "Оферта и возврат" })).toHaveAttribute("href", "https://docs.example.org/course.pdf");
  await expect(page.getByRole("link", { name: "Обработка данных" })).toHaveAttribute("href", "https://docs.example.org/privacy.pdf");
  await expect(page.getByLabel("Сколько подтягиваний вышло?")).toHaveCount(0);
  const closeInvoice = await openInvoice(page, buy, native);
  return { buy, grant: () => { granted = true; }, invoices: () => invoices, closeInvoice };
}

async function openInvoice(page: Page, buy: Locator, native: boolean) {
  await page.evaluate((useSdk) => {
    const client = window as unknown as {
      Telegram: { WebApp: { openInvoice: (url: string, callback: (status: string) => void) => void } };
      TelegramWebviewProxy: { postEvent: (type: string, data: string) => void };
      invoiceUrl: string;
      invoiceClosed: (status: string) => void;
    };
    if (useSdk) {
      const previous = client.TelegramWebviewProxy.postEvent;
      client.TelegramWebviewProxy.postEvent = (type, data) => {
        if (type === "web_app_open_invoice") client.invoiceUrl = JSON.parse(data).slug;
        else previous(type, data);
      };
      return;
    }
    client.Telegram.WebApp.openInvoice = (url, callback) => {
      client.invoiceUrl = url;
      client.invoiceClosed = callback;
    };
  }, native);
  await buy.click();
  await expect.poll(() => page.evaluate(() => Reflect.get(window, "invoiceUrl"))).toBe(native ? "test_invoice" : invoiceUrl);
  return (status: string) => native
    ? emitNativeTelegramEvent(page, "invoice_closed", { slug: "test_invoice", status })
    : page.evaluate((value) => Reflect.get(window, "invoiceClosed")(value), status);
}

test("После оплаты открывается только подтверждённый сервером замер", async ({ page }) => {
  const checkout = await openOffer(page);
  await checkout.closeInvoice("paid");
  await expect(page.getByText("Проверяем оплату…")).toBeVisible();
  await expect(page.getByLabel("Сколько подтягиваний вышло?")).toHaveCount(0);
  checkout.grant();
  await expect(page.getByLabel("Сколько подтягиваний вышло?")).toBeVisible();
  await expect(page.getByText(/14 июля 2030/)).toBeVisible();
  expect(checkout.invoices()).toBe(1);
});

test("Нативный invoice_closed со статусом pending требует того же серверного подтверждения", async ({ page }) => {
  const checkout = await openOffer(page, { native: true });
  await checkout.closeInvoice("pending");
  await expect(page.getByText("Проверяем оплату…")).toBeVisible();
  await expect(checkout.buy).toBeDisabled();
  checkout.grant();
  await expect(page.getByLabel("Сколько подтягиваний вышло?")).toBeVisible();
  expect(checkout.invoices()).toBe(1);
});

test("Отмена счёта сохраняет предложение, выдача из бота открывает замер без второго счёта", async ({ page }) => {
  const checkout = await openOffer(page, { late: true });
  await checkout.closeInvoice("cancelled");
  await expect(checkout.buy).toBeEnabled();
  await expect(page.getByLabel("Сколько подтягиваний вышло?")).toHaveCount(0);
  checkout.grant();
  await page.getByRole("button", { name: "Проверить доступ" }).click();
  await expect(page.getByLabel("Сколько подтягиваний вышло?")).toBeVisible();
  await expect(page.getByText(/Отсчёт уже начался/)).toBeVisible();
  expect(checkout.invoices()).toBe(1);
});

async function openMemberSubscription(page: Page, legacyPaused = false, openScreen = true) {
  await page.route("**/api/hello", (route) => route.fulfill({ json: {
    name: "Test", onboarding_step: "done", is_admin: false, paid_course: !legacyPaused,
    legacy_sales_paused: legacyPaused, purchase_required: false,
  } }));
  for (const [path, json] of Object.entries({
    "v2/sessions/live/active": { session: null },
    "v2/plan": { plan: null },
    "v2/programs": { programs: [] },
    "v2/workouts": { workouts: [] },
    "v2/workouts/catalog": { workouts: [] },
    "v2/collections": { collections: [] },
    "v2/favorites": { favorites: [] },
    "profile/prefs": { weight_unit: "kg", height_unit: "cm", theme: "system" },
  })) {
    await page.route("**/api/" + path, (route) => route.fulfill({ json }));
  }
  await openAppAs(page, 900003);
  await expect(page.getByText("Привет, Test!")).toBeVisible();
  await page.evaluate((openScreen) => window.dispatchEvent(new CustomEvent("pullup:subscription-required", {
    detail: { message: null, openScreen },
  })), openScreen);
}

test("При закрытом прежнем тарифе подсказка не предлагает платить", async ({ page }) => {
  await openMemberSubscription(page, true, false);
  const notice = page.getByTestId("subscription-required-sheet");
  await expect(notice).toBeVisible();
  await expect(notice).not.toContainText(/после оплаты|после продления/i);
  await expect(notice.getByRole("button", { name: "Открыть подписку" })).toBeVisible();
  await expect(notice).toContainText("Данные в форме сохранятся");
});

test("Участник без перерыва сохраняет доступ без предложений оплаты", async ({ page }) => {
  await page.route("**/api/subscription", (route) => route.fulfill({ json: {
    is_onboarded: true, paid_course: true, retained_access: true, has_access: true, can_purchase: false,
  } }));
  await openMemberSubscription(page);
  await expect(page.getByRole("heading", { name: "Бесплатный доступ" })).toBeVisible();
  await expect(page.getByText(/без ограничения срока/)).toBeVisible();
  await expect(page.getByText(/⭐|Купить|Продлить|Настроить сообщения/)).toHaveCount(0);
});

test("После паузы видны условия возврата и сохранение истории", async ({ page }) => {
  await page.route("**/api/subscription", (route) => route.fulfill({ json: {
    is_onboarded: true, paid_course: true, returning_member: true, has_access: false, can_purchase: true,
    price_stars: 500, days: 30, status: "expired", status_label: "Срок истёк", baseline_required: false,
  } }));
  await openMemberSubscription(page);
  await expect(page.getByText(/история сохранена/)).toBeVisible();
  await expect(page.getByText(/⭐/)).toHaveCount(0);
  await page.getByRole("button", { name: "Условия оплаты" }).click();
  await expect(page.getByRole("button", { name: "Купить за 500 ⭐" })).toBeVisible();
  await expect(page.getByText(/На первый замер/)).toHaveCount(0);
});

test("Продление через экран подписки ждёт нового срока, даже если исходный доступ активен", async ({ page }) => {
  let expires = "2030-07-14";
  await page.route("**/api/subscription", (route) => route.fulfill({ json: {
    is_onboarded: true, paid_course: true, can_purchase: true, baseline_required: false,
    price_stars: 500, days: 30, has_access: true, expires_at: expires, status_label: "До " + expires,
  } }));
  await page.route("**/api/subscription/stars", (route) => route.fulfill({ json: { payment_url: invoiceUrl } }));
  await openMemberSubscription(page);
  await expect(page.getByText(/⭐/)).toHaveCount(0);
  await page.getByRole("button", { name: "Условия оплаты" }).click();
  const renew = page.getByRole("button", { name: "Продлить за 500 ⭐" });
  await expect(page.getByText(/Новые дни добавятся/)).toBeVisible();
  await expect(page.getByText(/На первый замер/)).toHaveCount(0);
  const closeInvoice = await openInvoice(page, renew, false);
  await closeInvoice("paid");
  await expect(page.getByText("Проверяем оплату…")).toBeVisible();
  await expect(page.getByText("До 2030-07-14")).toBeVisible();
  expires = "2030-08-13";
  await expect(page.getByText("До 2030-08-13")).toBeVisible();
  await expect(page.getByText("Доступ подтверждён.")).toBeVisible();
});

test("После пропущенного первого месяца повторная покупка не обещает отсрочку", async ({ page }) => {
  await page.route("**/api/hello", (route) => route.fulfill({ json: {
    name: "Test", onboarding_step: "baseline", is_admin: false, paid_course: true, purchase_required: true,
  } }));
  await page.route("**/api/subscription", (route) => route.fulfill({ json: {
    is_onboarded: false, paid_course: true, can_purchase: true, baseline_required: true,
    price_stars: 500, days: 30, has_access: false, expires_at: null,
    activation_deadline_at: null, status: "expired", status_label: "Срок истёк",
  } }));
  await openAppAs(page, 900003);
  await expect(page.getByText(/⭐/)).toHaveCount(0);
  await page.getByRole("button", { name: "Условия оплаты" }).click();
  await expect(page.getByRole("button", { name: "Продлить за 500 ⭐" })).toBeVisible();
  await expect(page.getByText(/Срок начнётся сразу после оплаты/)).toBeVisible();
  await expect(page.getByText(/На первый замер есть 14 дней/)).toHaveCount(0);
});

test("Открытый заказ показывает статус вместо повторной продажи", async ({ page }) => {
  await page.route("**/api/subscription", (route) => route.fulfill({ json: {
    is_onboarded: true, paid_course: true, payment_pending: true, can_purchase: false,
    has_access: false, price_stars: null, days: 30, status: "expired", status_label: "Срок истёк",
  } }));
  await openMemberSubscription(page);
  await expect(page.getByText(/не плати повторно/)).toBeVisible();
  await expect(page.getByRole("button", { name: "Проверить доступ" })).toBeVisible();
  await expect(page.getByText(/⭐|Условия оплаты|Покупка временно недоступна/)).toHaveCount(0);
});

test("Участник вне пилота сохраняет доступ без старой кассы и прежней оферты", async ({ page }) => {
  await page.route("**/api/subscription", (route) => route.fulfill({ json: {
    is_onboarded: true, paid_course: false, has_access: true, price_rub: null, days: 0,
    robokassa_available: false, status_label: "Действующая подписка",
    pricing_text_html: "Помощь с оплатой — /paysupport",
  } }));
  await openMemberSubscription(page, true);
  await expect(page.getByText("Действующая подписка", {exact: true})).toBeVisible();
  await expect(page.getByText(/paysupport/)).toBeVisible();
  await expect(page.getByRole("button", { name: /Оплатить|Открыть текст оферты/ })).toHaveCount(0);
  await expect(page.getByText(/Оплата картой|₽|⭐/)).toHaveCount(0);
});

test("Сервер определяет срок, грант и часовой пояс даже без замера", async ({ page }) => {
  await page.route("**/api/subscription", (route) => route.fulfill({ json: {
    is_onboarded: true, paid_course: true, can_purchase: true, has_access: false, status: "none",
    first_pass_eligible: false, baseline_required: true, can_apply_grant: true,
    bot_url: "https://t.me/course_test_bot", price_stars: 500, days: 30,
    sales_timezone: "Екатеринбург (UTC+5)", sales_messages_enabled: false,
  } }));
  await openMemberSubscription(page);
  await expect(page.getByText(/Срок начнётся сразу после оплаты/)).toBeVisible();
  await expect(page.getByText(/14 дней/)).toHaveCount(0);
  await expect(page.getByText(/выключены.*Екатеринбург/)).toBeVisible();
  await expect(page.getByRole("button", { name: "Подать заявку на грант" })).toBeVisible();
});

test("При неясном результате Stars повторная покупка недоступна до сверки", async ({ page }) => {
  const checkout = await openOffer(page);
  // An invoice is already open and grant applications are suppressed.
  await expect(page.getByRole("button", { name: "Подать заявку на грант" })).toHaveCount(0);
  await checkout.closeInvoice("failed");
  await expect(page.getByText(/Telegram не подтвердил оплату/)).toBeVisible();
  await expect(checkout.buy).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Подать заявку на грант" })).toHaveCount(0);
  checkout.grant();
  await page.getByRole("button", { name: "Проверить доступ" }).click();
  await expect(page.getByLabel("Сколько подтягиваний вышло?")).toBeVisible();
  expect(checkout.invoices()).toBe(1);
});
