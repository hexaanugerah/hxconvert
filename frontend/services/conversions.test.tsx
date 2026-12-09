import { describe, expect, it, vi } from "vitest";

const { apiFetch } = vi.hoisted(() => ({ apiFetch: vi.fn() }));

vi.mock("@/lib/api", () => ({ apiFetch }));

import { cancelJob } from "./conversions";

describe("cancelJob", () => {
  it("requests cancellation of the given job", async () => {
    apiFetch.mockResolvedValueOnce({ id: "job-1", status: "cancelled" });

    await cancelJob("job-1");

    expect(apiFetch).toHaveBeenCalledWith("/api/v1/conversions/job-1/cancel", {
      method: "POST",
    });
  });
});
