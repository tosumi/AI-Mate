// 会話の最後の吹き出しが、下に固定した入力欄の裏に入らないことのテスト(スマートフォンの画面)。
// 評価の欄を出す画面と、出さない画面の両方で確かめる。

import { expect, test, type Page } from "@playwright/test";
import { mockApi, normalReply } from "./mockApi";
import { RATINGS_URL } from "./ratings";

const LONG = "長めの返事です。".repeat(12);

async function talk(page: Page) {
  await page.setViewportSize({ width: 390, height: 700 });
  await mockApi(page, () => ({ events: normalReply(LONG) }), { consented: true });
  await page.goto("/chat");
  await page.getByRole("button", { name: "メールでサインイン" }).click();
  for (let i = 1; i <= 4; i += 1) {
    await page.getByRole("textbox", { name: "メッセージ" }).fill(`${i}回目の発言`);
    await page.getByRole("button", { name: "送信" }).click();
    await expect(page.locator(".bubble.character")).toHaveCount(i);
    await expect(page.getByRole("button", { name: "報告" })).toHaveCount(i);
  }
  await expectClear(page);
}

/** 最後の吹き出しの下端と、入力欄の上端の間(負なら、裏に入っている)。 */
async function gap(page: Page) {
  return page.evaluate(() => {
    const last = [...document.querySelectorAll(".bubble")].at(-1)!.getBoundingClientRect();
    return document.querySelector(".chat-input")!.getBoundingClientRect().top - last.bottom;
  });
}
async function expectClear(page: Page) {
  await expect.poll(() => gap(page)).toBeGreaterThanOrEqual(-1);
}

for (const ratings of [false, true]) {
  test.describe(ratings ? "評価の欄あり" : "評価の欄なし", () => {
    if (ratings) test.use({ baseURL: RATINGS_URL });

    test("画面の高さが変わっても(キーボード・ツールバー)、裏に入らない", async ({ page }) => {
      await talk(page);
      await page.getByRole("textbox", { name: "メッセージ" }).blur();
      await page.setViewportSize({ width: 390, height: 560 });
      await expectClear(page);
      await page.setViewportSize({ width: 390, height: 760 });
      await expectClear(page);
    });

    test("報告の欄を開いても、裏に入らない", async ({ page }) => {
      await talk(page);
      await page.getByRole("button", { name: "報告" }).last().click();
      await expect(page.getByRole("button", { name: "報告する" })).toBeVisible();
      await expectClear(page);
    });

    test("ほかのタブから戻っても、裏に入らない", async ({ page }) => {
      await talk(page);
      const nav = page.getByRole("navigation", { name: "画面" });
      await nav.getByRole("button", { name: "記憶" }).click();
      await expect(page.getByRole("region", { name: "記憶" })).toBeVisible();
      await nav.getByRole("button", { name: "会話" }).click();
      await expectClear(page);
    });

    test("上にさかのぼって読んでいるときは、画面の高さが変わっても、下へ送らない", async ({ page }) => {
      await talk(page);
      await page.mouse.move(190, 300);
      await page.mouse.wheel(0, -500);
      await expect.poll(() => gap(page)).toBeLessThan(-100);
      await page.setViewportSize({ width: 390, height: 560 });
      await page.waitForTimeout(300);
      expect(await gap(page)).toBeLessThan(-100);
    });
  });
}

test.describe("評価の欄の表示", () => {
  test("設定がなければ、評価の欄を出さない(報告は出す)", async ({ page }) => {
    await talk(page);
    await expect(page.getByRole("button", { name: /で評価する/ })).toHaveCount(0);
    await expect(page.getByRole("button", { name: "詳しく" })).toHaveCount(0);
  });

  test.describe("評価の期間", () => {
    test.use({ baseURL: RATINGS_URL });
    test("点を付けても、「詳しく」を開いても、裏に入らない", async ({ page }) => {
      await talk(page);
      await page.getByRole("button", { name: "この応答を 4 で評価する" }).last().click();
      await expect(page.getByText("評価しました(4)")).toBeVisible();
      await expectClear(page);
      await page.getByRole("button", { name: "詳しく" }).last().click();
      await expect(page.getByRole("form", { name: "詳しい評価" })).toBeVisible();
      await expectClear(page);
    });
  });
});
