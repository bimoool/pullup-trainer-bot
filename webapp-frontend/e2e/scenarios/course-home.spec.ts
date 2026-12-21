import { expect, test, type Page } from "@playwright/test";

import { openAppAs } from "../fixtures/setup";

const add = "Добавить подтягивания в план";

// Backend CI operates in legacy registration mode. Only the access flags are
// simulated. The measurement, questionnaire, catalogue and plan use the real API.
async function enterCourse(page: Page) {
  const id = 7_800_000 + Math.floor(Math.random() * 90_000);
  let granted = true;
  await page.route("**/api/hello", async (route) => {
    const response = await route.fetch();
    const profile = await response.json();
    return route.fulfill({ response, json: {
      ...profile, paid_course: true, course_access: granted && profile.onboarding_step === "done",
    } });
  });
  const errors = await openAppAs(page, id);
  await page.getByLabel("Сколько подтягиваний вышло?").fill("8");
  await page.getByRole("button", { name: "Далее" }).click();
  await page.getByRole("button", { name: "Да", exact: true }).click();
  await page.getByRole("button", { name: "Продолжить" }).click();
  await page.getByRole("button", { name: "Далее" }).click();
  await page.getByRole("button", { name: "Далее" }).click();
  await page.getByLabel("Часовой пояс").selectOption({ label: "Москва (UTC+3)" });
  await page.getByRole("button", { name: "Готово" }).click();
  await expect(page.getByTestId("home-header")).toBeVisible();
  return { errors, expire: () => { granted = false; } };
}

test("После замера добавляем подтягивания одним явным действием и продолжаем тот же план", async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 700 });
  const requests: number[] = [];
  page.on("request", (request) => {
    if (request.method() === "POST" && request.url().endsWith("/api/v2/program-inclusions")) {
      requests.push(request.postDataJSON().program_id);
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
  expect(requests).toHaveLength(1);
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
