import { expect, type Page } from "./test";

/** Inspect without submitting. Callers verify the original submission and destination. */
export async function inspectComposer(page: Page, action: string, placeholder: string, hint: string) {
  const original = page.viewportSize()!;
  const bar = page.locator(".chat-input-bar");
  const input = bar.locator("textarea");
  const submit = bar.getByRole("button", { name: action, exact: true });
  const details = bar.getByRole("button", { name: "Send action details" });
  const tooltip = bar.getByRole("tooltip");
  await expect(submit).toHaveAttribute("title", hint);
  for (const width of [320, 720]) {
    await page.setViewportSize({ width, height: 844 });
    await page.mouse.move(0, 0);
    for (const text of ["", "A follow-up", ""]) {
      await input.fill(text);
      await expect(input).toHaveAttribute("placeholder", placeholder);
      expect(await input.evaluate(node => node.matches(":placeholder-shown"))).toBe(!text);
      await expect(submit).toBeEnabled({ enabled: !!text });
      await expect(bar.getByText(hint, { exact: true })).toHaveCount(0);
      const bounds = await bar.evaluate(node => {
        const box = node.getBoundingClientRect();
        const field = node.querySelector("textarea")!.getBoundingClientRect();
        return {
          gap: field.top - box.top - parseFloat(getComputedStyle(node).paddingTop),
          overflow: [node, ...node.querySelectorAll("div")].some(div => div.scrollWidth > div.clientWidth),
        };
      });
      expect(bounds.gap).toBeLessThanOrEqual(1); // composer border only
      expect(bounds.overflow).toBe(false);
      await expect(submit).toBeInViewport({ ratio: 1 });
      if (width === 320) await details.tap();
      else {
        // Tabbing passes Attach, the optional context meter and Stop.
        for (let i = 0; i < 4 && !await details.evaluate(node => node === document.activeElement); i++) {
          await page.keyboard.press("Tab");
        }
        await expect(details).toBeFocused();
        await expect(tooltip).toHaveText(hint);
        await page.keyboard.press("Escape");
        await expect(tooltip).toHaveCount(0);
        await page.keyboard.press(text ? "Enter" : "Space");
      }
      await expect(tooltip).toHaveText(hint);
      await expect(details).toHaveAccessibleDescription(hint);
      await expect(tooltip).toBeInViewport({ ratio: 1 });
      await expect(input).toHaveValue(text);
      await page.keyboard.press("Escape");
      await expect(tooltip).toHaveCount(0);
    }
  }
  await page.setViewportSize(original);
  await input.focus();
}
