import { expect, test, type Page } from "@playwright/test";

const PASSWORD = "example-password";

async function signIn(page: Page, name: string) {
  await page.goto("/");
  await page.getByLabel("Name").fill(name);
  await page.getByLabel("Password").fill(PASSWORD);
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page.getByRole("heading", { name: "Runs" })).toBeVisible();
}

test("an operator watches a run and steers it", async ({ page }) => {
  await signIn(page, "otto");
  await page.getByRole("link", { name: "rebuild app", exact: true }).click();

  // Health strip, with the controller's reason, and the other-jobs line.
  await expect(page.getByRole("status")).toContainText("Holding: CPU 85% on node 2 over the 80% hold limit");
  // The line is read from the (local) target cluster; reading it must work.
  await expect(page.getByText(/^Other jobs: /)).toBeVisible();
  await expect(page.getByText(/^Other jobs: /)).not.toContainText("could not be read");

  // Phase strip and run graph.
  const progress = page.getByLabel("Progress");
  await expect(progress).toContainText("Index rebuilds");
  await expect(progress).toContainText("11 of 20 done");
  await expect(progress).toContainText("4 running · 1 paused · 1 failed · 3 queued");
  const graph = page.getByRole("group", { name: "Run graph" });
  // Each table's tasks share one lane, so orders reads as one row in the huge lane and
  // its dependencies need no arrows.
  await expect(graph.locator("rect.task")).toHaveCount(11);
  await expect(graph.locator("path.edge")).toHaveCount(0);
  await expect(graph).toContainText("small: 11 tasks");
  await expect(graph.locator("rect.task.estimated")).toHaveCount(3);

  // Charts with hold and pause lines and pause/resume markers.
  const cpu = page.locator("figure.chart", { hasText: "CPU" }).first();
  await expect(cpu.locator("path.series")).toHaveCount(3);
  await expect(cpu).toContainText("hold 80%");
  await expect(cpu).toContainText("pause 90%");
  await expect(cpu.locator("g.marker.pause")).toHaveCount(1);
  await expect(cpu.locator("g.marker.resume")).toHaveCount(1);

  // The event log says who and why, with the metrics at that moment.
  const log = page.getByLabel("Event log");
  await expect(log).toContainText("otto asked rebuild items_sku_idx on app.public.items to be paused: hot table during the sale");
  await expect(log.getByRole("row").nth(1)).toContainText("CPU");

  // Hold the run, with a reason.
  await page.getByLabel("Reason").fill("batch window");
  await page.getByRole("button", { name: "Hold (start nothing new)" }).click();
  await expect(page.getByRole("alert")).toHaveText("Asked the run to be held.");
  await expect(page.getByRole("status")).toContainText("Held by otto: batch window");
  await expect(log.getByRole("row").nth(1)).toContainText("otto asked the run to be held: batch window");

  // Open the gate.
  await page.getByRole("button", { name: "Open gate after the orders table" }).click();
  await expect(page.getByLabel("Gates")).toContainText("opened by otto");

  // Pause a running task from the table, then select a task from the graph.
  await page.getByRole("button", { name: "Pause rebuild orders_status_idx on app.public.orders" }).click();
  await expect(page.getByRole("alert")).toContainText("to be paused");
  await graph.getByRole("button", { name: /rebuild orders_total_idx.*estimated/ }).click();
  await expect(page.getByLabel("Selected task")).toContainText("rebuild orders_total_idx on app.public.orders");
});

test("an admin reviews and approves a dry-run plan", async ({ page }) => {
  await signIn(page, "ada");
  await page.getByRole("link", { name: "rebuild app (next schema)" }).click();
  const plan = page.getByLabel("Dry-run plan");
  await expect(page.getByRole("status")).toContainText("Waiting for the dry-run plan to be approved");
  await expect(plan).toContainText("reviews_item_idx is named in a query hint");
  await expect(plan).toContainText("Statistics stay on");
  await expect(plan.locator("pre")).toContainText("Dry-run plan for app");
  await plan.getByRole("button", { name: "Approve plan" }).click();
  await expect(page.getByRole("alert")).toHaveText("Plan approved.");
  await expect(page.getByLabel("Dry-run plan")).toHaveCount(0);
});

test("a viewer watches and cannot steer", async ({ page }) => {
  await signIn(page, "vera");
  await page.getByRole("link", { name: "rebuild app", exact: true }).click();
  await expect(page.getByRole("status")).toBeVisible();
  await expect(page.getByLabel("Run controls")).toHaveCount(0);
  await expect(page.getByRole("button", { name: /^Open gate/ })).toHaveCount(0);
  await expect(page.getByRole("button", { name: /^Pause rebuild/ })).toHaveCount(0);
});

test("a wrong password is refused", async ({ page }) => {
  await page.goto("/");
  await page.getByLabel("Name").fill("otto");
  await page.getByLabel("Password").fill("example-password-wrong");
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page.getByRole("alert")).toHaveText("Wrong name or password.");
});
