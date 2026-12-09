import { describe, expect, it } from "vitest";

import { isTerminalStatus } from "./job-status";

describe("isTerminalStatus", () => {
  it("treats a cancelled job as finished", () => {
    expect(isTerminalStatus("cancelled")).toBe(true);
  });

  it("treats the other final states as finished", () => {
    expect(isTerminalStatus("completed")).toBe(true);
    expect(isTerminalStatus("failed")).toBe(true);
    expect(isTerminalStatus("expired")).toBe(true);
  });

  it("keeps polling queued, processing and unknown jobs", () => {
    expect(isTerminalStatus("queued")).toBe(false);
    expect(isTerminalStatus("processing")).toBe(false);
    expect(isTerminalStatus(undefined)).toBe(false);
  });
});
