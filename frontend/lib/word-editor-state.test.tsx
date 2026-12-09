import { describe, expect, it } from "vitest";

import { countWordChanges, pendingAddedTexts } from "./word-editor-state";

describe("Word editor change counting", () => {
  const paragraphs = [{ text: "Paragraf asli" }];

  it("does not count an added paragraph that is still empty", () => {
    expect(countWordChanges(paragraphs, {}, [{ text: "" }, { text: "   " }])).toBe(0);
  });

  it("counts an added paragraph once it has text", () => {
    expect(countWordChanges(paragraphs, {}, [{ text: "Paragraf baru" }])).toBe(1);
  });

  it("counts only paragraphs whose text actually changed", () => {
    expect(countWordChanges(paragraphs, { 0: "Paragraf asli" }, [])).toBe(0);
    expect(countWordChanges(paragraphs, { 0: "Paragraf baru" }, [])).toBe(1);
  });
});

describe("pendingAddedTexts", () => {
  it("drops empty and whitespace-only rows before saving", () => {
    expect(
      pendingAddedTexts([{ text: "" }, { text: "  " }, { text: "Isi" }]),
    ).toEqual(["Isi"]);
  });
});
