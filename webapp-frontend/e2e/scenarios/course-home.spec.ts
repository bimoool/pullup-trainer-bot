import { expect, test, type Page } from "@playwright/test";

import { openAppAs } from "../fixtures/setup";

const add = "Добавить подтягивания в план";

// Backend CI operates in legacy registration mode. Only the access flags are
// simulated. The measurement, questionnaire, catalogue and plan use the real API.
async function openMember(page: Page, id: number) {
  let granted = true;
  await page.route("**/api/hello", async (route) => {
    const response = await route.fetch();
    const profile = await response.json();
    return route.fulfill({ response, json: {
      ...profile, paid_course: true, course_access: granted && profile.onboarding_step === "done",
    } });
  });
  const errors = await openAppAs(page, id);
  return { errors, expire: () => { granted = false; } };
}

async function enterCourse(page: Page) {
  const id = 7_800_000 + Math.floor(Math.random() * 90_000);
  const member = await openMember(page, id);
  await page.getByLabel("Сколько подтягиваний вышло?").fill("8");
  await page.getByRole("button", { name: "Далее" }).click();
  await page.getByRole("button", { name: "Да", exact: true }).click();
  await page.getByRole("button", { name: "Продолжить" }).click();
  await page.getByRole("button", { name: "Далее" }).click();
  await page.getByRole("button", { name: "Далее" }).click();
  await page.getByLabel("Часовой пояс").selectOption({ label: "Москва (UTC+3)" });
  await page.getByRole("button", { name: "Готово" }).click();
  await expect(page.getByTestId("home-header")).toBeVisible();
  return { ...member, id };
}

test("После замера добавляем подтягивания одним явным действием и продолжаем тот же план", async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 700 });
  const requests: unknown[] = [];
  page.on("request", (request) => {
    if (request.method() === "POST" && request.url().endsWith("/api/v2/program-inclusions")) {
      requests.push(request.postDataJSON());
    }
  });
  const { errors } = await enterCourse(page);
  const connect = page.getByRole("button", { name: add });
  await expect(connect).toBeInViewport({ ratio: 1 });
  expect(requests).toEqual([]);
  await connect.click();
  const resume = page.getByRole("button", { name: "Продолжить подтягивания" });
  await expect(resume).toBeVisible();
  await expect(connect).toHaveCount(0);
  await page.reload();
  await expect(resume).toBeVisible();
  await resume.click();
  await expect(page.getByTestId("course-setup-required")).toContainText("начинается с помощью");
  expect(requests).toEqual([{ program_id: expect.any(Number), if_absent: true }]);
  expect(errors.apiFailures).toEqual([]);
});

test("Ссылка из бота открывает Планы, а посторонний tab не меняет стартовый экран", async ({ page }) => {
  const { expire } = await enterCourse(page);
  await page.goto("/?tab=plans");
  await expect(page.getByRole("navigation").getByRole("button", { name: "Планы" })).toHaveAttribute("aria-current", "page");
  await expect(page.getByTestId("plans-now-open-home")).toBeVisible();
  expire();
  await page.goto("/?tab=dashboardV2");
  await expect(page.getByRole("navigation").getByRole("button", { name: "Главная" })).toHaveAttribute("aria-current", "page");
  await expect(page.locator(".program-card-button").filter({ hasText: "Подтягивания" }).first()).toBeVisible();
  await expect(page.getByRole("button", { name: add })).toHaveCount(0);
});

test("После потери ответа на добавление курс сверяется с планом без второй записи", async ({ page }) => {
  await enterCourse(page);
  let writes = 0;
  await page.route("**/api/v2/program-inclusions", async (route) => {
    writes++;
    const response = await route.fetch();
    expect(response.ok()).toBe(true);
    await route.abort("connectionreset");
  });
  const button = page.getByRole("button", { name: add });
  await button.click();
  await expect(page.getByRole("button", { name: "Продолжить подтягивания" })).toBeVisible();
  await expect(button).toHaveCount(0);
  await expect(page.getByRole("alert")).toHaveCount(0);
  expect(writes).toBe(1);
});

test("Два устройства добавляют подтягивания в один и тот же план без повторного подключения", async ({ page, context }) => {
  const { id } = await enterCourse(page);
  const other = await context.newPage();
  await openMember(other, id);
  const devices = [page, other];
  const buttons = devices.map((device) => device.getByRole("button", { name: add }));
  await Promise.all(buttons.map((button) => expect(button).toBeVisible()));
  const responses = devices.map((device) => device.waitForResponse("**/api/v2/program-inclusions"));
  await Promise.all(buttons.map((button) => button.click()));
  const ids = await Promise.all(responses.map(async (response) => {
    const result = await response;
    expect(result.status()).toBe(200);
    return (await result.json()).id;
  }));
  expect(ids[0]).toEqual(expect.any(Number));
  expect(ids[1]).toEqual(ids[0]);
  for (const device of devices) {
    await expect(device.getByRole("button", { name: "Продолжить подтягивания" })).toBeVisible();
  }
  await page.getByRole("navigation").getByRole("button", { name: "Планы" }).click();
  await expect(page.getByTestId("plans-now-inclusion")).toHaveCount(1);
  await expect(page.getByTestId("plan-week-progress").first()).toHaveText(/Текущая неделя · 0 из 2/);
});

test("Ручное подключение в карточке курса сохраняет прежний запрос", async ({ page }) => {
  await enterCourse(page);
  await page.locator(".program-card-button").filter({ hasText: "Подтягивания" }).first().click();
  const response = page.waitForResponse("**/api/v2/program-inclusions");
  await page.getByRole("button", { name: "Добавить в план", exact: true }).click();
  const result = await response;
  expect(result.status()).toBe(200);
  expect(result.request().postDataJSON()).toEqual({ program_id: expect.any(Number) });
  await expect(page.getByRole("button", { name: "В плане", exact: true })).toBeVisible();
});
