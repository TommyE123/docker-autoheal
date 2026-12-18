import { test, expect } from "@playwright/test";

// THROWAWAY (#485 / #486): fails the first attempt and passes on retry, to show what the
// workflows upload for a flaky pass. Never merge.
test("throwaway flaky check", async ({ page }, testInfo) => {
  await page.goto("./");
  expect(testInfo.retry, "fails on the first attempt only").toBeGreaterThan(0);
});
