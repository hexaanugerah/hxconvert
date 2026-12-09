/**
 * Pure state model for the visual PDF page manager.
 *
 * A page keeps a stable `id` so selections and drag operations survive
 * reordering. Source pages point at an uploaded file by `sourceUid`; blank
 * pages have no source. The reducer keeps bounded undo/redo snapshots of the
 * page list, which is cheap because unchanged page objects are shared.
 */

export const ORGANIZER_ACCEPTED_EXTENSIONS: string[] = [
  ".pdf",
  ".png",
  ".jpg",
  ".jpeg",
  ".webp",
  ".bmp",
];

export type QuarterTurn = 0 | 90 | 180 | 270;

export interface OrganizerPage {
  id: string;
  /** Uploaded file that owns this page, or null for a blank page. */
  sourceUid: string | null;
  /** 1-based page number inside the source PDF; ignored for blank pages. */
  page: number;
  rotate: QuarterTurn;
  blankWidth?: number;
  blankHeight?: number;
}

export interface OrganizerHistory {
  initial: OrganizerPage[];
  past: OrganizerPage[][];
  present: OrganizerPage[];
  future: OrganizerPage[][];
}

export type OrganizerAction =
  | { type: "init"; pages: OrganizerPage[] }
  | { type: "insert"; pages: OrganizerPage[]; anchorId?: string | null }
  | { type: "remove"; ids: string[] }
  | { type: "rotate"; ids: string[]; delta: 90 | -90 }
  | { type: "move"; id: string; targetId: string; after: boolean }
  | { type: "reverse" }
  | { type: "restore" }
  | { type: "undo" }
  | { type: "redo" };

const HISTORY_LIMIT = 60;

export function initialHistory(pages: OrganizerPage[]): OrganizerHistory {
  return { initial: pages, past: [], present: pages, future: [] };
}

function commit(state: OrganizerHistory, next: OrganizerPage[]): OrganizerHistory {
  if (next === state.present) return state;
  if (
    next.length === state.present.length &&
    next.every((page, index) => page === state.present[index])
  ) {
    return state;
  }
  return {
    initial: state.initial,
    past: [...state.past, state.present].slice(-HISTORY_LIMIT),
    present: next,
    future: [],
  };
}

export function rotatePage(page: OrganizerPage, delta: 90 | -90): OrganizerPage {
  return { ...page, rotate: ((page.rotate + delta + 360) % 360) as QuarterTurn };
}

export function organizerHistoryReducer(
  state: OrganizerHistory,
  action: OrganizerAction,
): OrganizerHistory {
  switch (action.type) {
    case "init":
      return initialHistory(action.pages);

    case "insert": {
      if (action.pages.length === 0) return state;
      const pages = [...state.present];
      let index = pages.length;
      if (action.anchorId) {
        const anchor = pages.findIndex((page) => page.id === action.anchorId);
        if (anchor >= 0) index = anchor + 1;
      }
      pages.splice(index, 0, ...action.pages);
      return commit(state, pages);
    }

    case "remove": {
      if (action.ids.length === 0) return state;
      const ids = new Set(action.ids);
      const pages = state.present.filter((page) => !ids.has(page.id));
      // A PDF must keep at least one page; the UI also disables the action.
      if (pages.length === 0 || pages.length === state.present.length) return state;
      return commit(state, pages);
    }

    case "rotate": {
      if (action.ids.length === 0) return state;
      const ids = new Set(action.ids);
      let changed = false;
      const pages = state.present.map((page) => {
        if (!ids.has(page.id)) return page;
        changed = true;
        return rotatePage(page, action.delta);
      });
      return changed ? commit(state, pages) : state;
    }

    case "move": {
      if (action.id === action.targetId) return state;
      const dragged = state.present.find((page) => page.id === action.id);
      if (!dragged) return state;
      const without = state.present.filter((page) => page.id !== action.id);
      const target = without.findIndex((page) => page.id === action.targetId);
      if (target < 0) return state;
      const index = target + (action.after ? 1 : 0);
      const pages = [...without.slice(0, index), dragged, ...without.slice(index)];
      return commit(state, pages);
    }

    case "reverse": {
      if (state.present.length < 2) return state;
      return commit(state, [...state.present].reverse());
    }

    case "restore": {
      if (state.present === state.initial) return state;
      return commit(state, state.initial);
    }

    case "undo": {
      const previous = state.past[state.past.length - 1];
      if (!previous) return state;
      return {
        initial: state.initial,
        past: state.past.slice(0, -1),
        present: previous,
        future: [state.present, ...state.future].slice(0, HISTORY_LIMIT),
      };
    }

    case "redo": {
      const next = state.future[0];
      if (!next) return state;
      return {
        initial: state.initial,
        past: [...state.past, state.present].slice(-HISTORY_LIMIT),
        present: next,
        future: state.future.slice(1),
      };
    }

    default:
      return state;
  }
}

export interface ManifestEntry {
  source?: number;
  page?: number;
  rotate: number;
  blank?: true;
  width?: number;
  height?: number;
}

/**
 * Build the backend manifest, remapping source UIDs to the positions of the
 * files that will actually be uploaded. Only sources referenced by a page are
 * sent (plus the primary PDF, which the backend requires as the first file).
 */
export function buildManifest(
  pages: OrganizerPage[],
  sourceOrder: string[],
): { entries: ManifestEntry[]; sourceIndices: number[] } {
  const used = new Set(
    pages.map((page) => page.sourceUid).filter((uid): uid is string => Boolean(uid)),
  );
  const included = sourceOrder
    .map((uid, index) => ({ uid, index }))
    .filter(({ uid, index }) => index === 0 || used.has(uid));
  const indexByUid = new Map(included.map(({ uid }, index) => [uid, index]));

  const entries = pages.map<ManifestEntry>((page) => {
    if (!page.sourceUid) {
      return {
        blank: true,
        width: page.blankWidth ?? 595.28,
        height: page.blankHeight ?? 841.89,
        rotate: page.rotate,
      };
    }
    const source = indexByUid.get(page.sourceUid);
    if (source === undefined) {
      throw new Error(
        "Ada halaman yang merujuk berkas yang sudah tidak tersedia. Muat ulang halaman lalu coba lagi.",
      );
    }
    return { source, page: page.page, rotate: page.rotate };
  });

  return { entries, sourceIndices: included.map(({ index }) => index) };
}
