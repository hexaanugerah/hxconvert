import { expect, test } from "@playwright/test";
import path from "node:path";

import { mockApi } from "./mock-api";

const FIXTURE = path.join(__dirname, "fixtures", "two-pages.pdf");

test.describe("tombol Batalkan", () => {
  test("converter membatalkan pekerjaan yang sedang berjalan", async ({ page }) => {
    const api = await mockApi(page);

    await page.goto("/convert/pdf-to-word");
    await expect(page.getByRole("heading", { name: "PDF ke Word" })).toBeVisible();

    await page.getByLabel("Pilih berkas untuk diunggah").setInputFiles(FIXTURE);
    await page.getByRole("button", { name: /Konversi PDF ke Word/ }).click();

    const cancelButton = page.getByRole("button", { name: "Batalkan" });
    await expect(cancelButton).toBeVisible();
    await cancelButton.click();

    await expect(
      page.getByText("Proses dibatalkan. Berkas pilihan Anda masih ada di halaman ini."),
    ).toBeVisible();
    expect(api.cancelCalls).toEqual(["job-1"]);
    await expect(page.getByRole("button", { name: "Batalkan" })).toHaveCount(0);
  });

  test("page manager membatalkan penyusunan PDF", async ({ page }) => {
    const api = await mockApi(page);

    await page.goto("/convert/organize-pdf");
    await page.getByLabel("Pilih berkas untuk diunggah").setInputFiles(FIXTURE);
    await expect(page.getByText(/2 halaman · 1\/10 berkas/)).toBeVisible();

    await page.getByRole("button", { name: "Simpan PDF" }).first().click();

    const cancelButton = page.getByRole("button", { name: "Batalkan" });
    await expect(cancelButton).toBeVisible();
    await cancelButton.click();

    await expect(
      page.getByText("Penyusunan PDF dibatalkan. Halaman Anda masih ada di sini."),
    ).toBeVisible();
    expect(api.cancelCalls).toEqual(["job-1"]);
    await expect(page.getByRole("button", { name: "Batalkan" })).toHaveCount(0);
  });
});
