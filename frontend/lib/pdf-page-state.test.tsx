import { describe, expect, it } from "vitest";

import {
  buildManifest,
  initialHistory,
  ORGANIZER_ACCEPTED_EXTENSIONS,
  organizerHistoryReducer,
  type OrganizerPage,
} from "./pdf-page-state";

function page(id: string, overrides: Partial<OrganizerPage> = {}): OrganizerPage {
  return { id, sourceUid: "s0", page: Number(id.replace(/\D/g, "")) || 1, rotate: 0, ...overrides };
}

function ids(pages: OrganizerPage[]): string[] {
  return pages.map((item) => item.id);
}

const THREE = initialHistory([page("p1"), page("p2"), page("p3")]);

describe("organizer accepted formats", () => {
  it("advertises only formats the browser can render as thumbnails", () => {
    expect(ORGANIZER_ACCEPTED_EXTENSIONS).toContain(".pdf");
    expect(ORGANIZER_ACCEPTED_EXTENSIONS).toContain(".png");
    // Chrome and Firefox cannot decode TIFF, so accepting it showed a broken
    // thumbnail and an "unreadable file" toast instead of a usable page.
    expect(ORGANIZER_ACCEPTED_EXTENSIONS).not.toContain(".tif");
    expect(ORGANIZER_ACCEPTED_EXTENSIONS).not.toContain(".tiff");
  });
});

describe("organizerHistoryReducer", () => {
  it("deletes selected pages and supports undo/redo", () => {
    const removed = organizerHistoryReducer(THREE, { type: "remove", ids: ["p2"] });
    expect(ids(removed.present)).toEqual(["p1", "p3"]);

    const undone = organizerHistoryReducer(removed, { type: "undo" });
    expect(ids(undone.present)).toEqual(["p1", "p2", "p3"]);

    const redone = organizerHistoryReducer(undone, { type: "redo" });
    expect(ids(redone.present)).toEqual(["p1", "p3"]);
  });

  it("refuses to delete every page", () => {
    const result = organizerHistoryReducer(THREE, {
      type: "remove",
      ids: ["p1", "p2", "p3"],
    });
    expect(result).toBe(THREE);
  });

  it("moves a page before or after another page", () => {
    const before = organizerHistoryReducer(THREE, {
      type: "move",
      id: "p3",
      targetId: "p1",
      after: false,
    });
    expect(ids(before.present)).toEqual(["p3", "p1", "p2"]);

    const after = organizerHistoryReducer(THREE, {
      type: "move",
      id: "p1",
      targetId: "p3",
      after: true,
    });
    expect(ids(after.present)).toEqual(["p2", "p3", "p1"]);
  });

  it("inserts pages after the anchor or at the end", () => {
    const inserted = organizerHistoryReducer(THREE, {
      type: "insert",
      pages: [page("b1")],
      anchorId: "p2",
    });
    expect(ids(inserted.present)).toEqual(["p1", "p2", "b1", "p3"]);

    const appended = organizerHistoryReducer(THREE, {
      type: "insert",
      pages: [page("b1")],
      anchorId: "missing",
    });
    expect(ids(appended.present)).toEqual(["p1", "p2", "p3", "b1"]);
  });

  it("rotates by quarter turns and wraps around", () => {
    let state = organizerHistoryReducer(THREE, { type: "rotate", ids: ["p1"], delta: -90 });
    expect(state.present[0].rotate).toBe(270);
    state = organizerHistoryReducer(state, { type: "rotate", ids: ["p1"], delta: 90 });
    expect(state.present[0].rotate).toBe(0);

    state = organizerHistoryReducer(state, { type: "rotate", ids: ["p1", "p2"], delta: 90 });
    expect(state.present.map((item) => item.rotate)).toEqual([90, 90, 0]);
  });

  it("reverses and restores the original order", () => {
    const reversed = organizerHistoryReducer(THREE, { type: "reverse" });
    expect(ids(reversed.present)).toEqual(["p3", "p2", "p1"]);

    const restored = organizerHistoryReducer(reversed, { type: "restore" });
    expect(ids(restored.present)).toEqual(["p1", "p2", "p3"]);
    expect(ids(restored.initial)).toEqual(["p1", "p2", "p3"]);
  });

  it("does not record no-op actions in history", () => {
    const result = organizerHistoryReducer(THREE, {
      type: "move",
      id: "p1",
      targetId: "p1",
      after: false,
    });
    expect(result).toBe(THREE);
    expect(result.past).toHaveLength(0);
  });
});

describe("buildManifest", () => {
  it("maps page order, rotation, and blank pages to the backend contract", () => {
    const pages: OrganizerPage[] = [
      page("p1", { sourceUid: "doc-a", page: 3, rotate: 90 }),
      page("b1", { sourceUid: null, blankWidth: 300, blankHeight: 400, rotate: 180 }),
      page("p2", { sourceUid: "doc-b", page: 1, rotate: 0 }),
      page("p3", { sourceUid: "doc-a", page: 1, rotate: 270 }),
    ];
    const result = buildManifest(pages, ["doc-a", "unused", "doc-b"]);
    expect(result.sourceIndices).toEqual([0, 2]);
    expect(result.entries).toEqual([
      { source: 0, page: 3, rotate: 90 },
      { blank: true, width: 300, height: 400, rotate: 180 },
      { source: 1, page: 1, rotate: 0 },
      { source: 0, page: 1, rotate: 270 },
    ]);
  });

  it("always keeps the primary PDF even when all its pages were removed", () => {
    const pages = [page("p1", { sourceUid: "image-b", page: 1 })];
    const result = buildManifest(pages, ["primary", "image-b"]);
    expect(result.sourceIndices).toEqual([0, 1]);
    expect(result.entries).toEqual([{ source: 1, page: 1, rotate: 0 }]);
  });

  it("rejects a page whose source is not uploaded", () => {
    expect(() => buildManifest([page("p1", { sourceUid: "missing" })], ["primary"])).toThrow(
      /tidak tersedia/i,
    );
  });
});
