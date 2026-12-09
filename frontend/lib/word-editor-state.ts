export interface WordParagraphLike {
  text: string;
}

export interface AddedParagraphLike {
  text: string;
}

/**
 * Text of newly added paragraphs, ignoring rows the user added but never typed
 * into. Sending empty strings would make the backend append blank paragraphs
 * and report a change that does not exist.
 */
export function pendingAddedTexts(additions: AddedParagraphLike[]): string[] {
  return additions.map((item) => item.text).filter((text) => text.trim().length > 0);
}

/**
 * Number of edits that will actually change the document. Edited paragraphs
 * only count when their text differs, and empty new paragraphs are ignored.
 */
export function countWordChanges(
  paragraphs: WordParagraphLike[] | undefined,
  changes: Record<number, string>,
  additions: AddedParagraphLike[],
): number {
  const edited = Object.keys(changes).filter((key) => {
    const paragraph = paragraphs?.[Number(key)];
    return paragraph !== undefined && changes[Number(key)] !== paragraph.text;
  }).length;
  return edited + pendingAddedTexts(additions).length;
}
