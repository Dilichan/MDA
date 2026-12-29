/**
 * Where the MDA room window stands in Steam Gaming Mode.
 *
 * Coordinates are those of the Steam main window (CSS pixels of
 * GamepadUIMainWindowInstance.BrowserWindow), the space BrowserView.SetBounds
 * uses. On a Steam Deck it is 854×534 at the default 1.5 UI scale; an
 * external display gives other numbers, so nothing here is hardcoded to them.
 */

export type Rect = { x: number; y: number; width: number; height: number };

/** Steam panels the window must not cover, or null when the panel is closed. */
export type Obstacles = {
  nav: Rect | null;
  qam: Rect | null;
  keyboard: Rect | null;
};

export const MARGIN = 20;
/** Share of the screen width a picture-in-picture window takes by default. */
export const PICTURE_SHARE = 0.42;
export const MIN_PICTURE_SHARE = 0.3;
export const MAX_PICTURE_SHARE = 0.6;
export const MIN_PICTURE_WIDTH = 240;

/** Where the picture stands inside the part of the screen Steam leaves free. */
export const POSITIONS = [
  "bottom-right", "bottom-left", "top-left", "top-right",
] as const;
export type Position = typeof POSITIONS[number];
// Earlier versions offered edge centres too. Keep their nearest corner and
// the existing size; ties follow the former default bottom/right anchor.
const LEGACY_CORNERS = new Map<string, Position>([
  ["top", "top-right"], ["bottom", "bottom-right"],
  ["left", "bottom-left"], ["right", "bottom-right"],
]);

/** The person's choice in the Quick Access panel. */
export type Layout = { position: Position; size: number };
export const DEFAULT_LAYOUT: Layout = { position: "bottom-right", size: PICTURE_SHARE };

/** A stored or received layout, limited to known positions and sizes. */
export function cleanLayout(value: unknown): Layout {
  const raw = (value ?? {}) as Partial<Record<keyof Layout, unknown>>;
  const position = POSITIONS.includes(raw.position as Position)
    ? raw.position as Position
    : (typeof raw.position === "string" ? LEGACY_CORNERS.get(raw.position) : undefined)
      ?? DEFAULT_LAYOUT.position;
  const size = typeof raw.size === "number" && Number.isFinite(raw.size)
    ? Math.min(MAX_PICTURE_SHARE, Math.max(MIN_PICTURE_SHARE, raw.size))
    : DEFAULT_LAYOUT.size;
  return { position, size };
}

/** The next position for the button that cycles through them. */
export function nextPosition(position: Position): Position {
  return POSITIONS[(POSITIONS.indexOf(position) + 1) % POSITIONS.length];
}

/**
 * The part of the screen no open Steam panel covers.
 *
 * The main menu opens on the left, the Quick Access menu on the right and the
 * on-screen keyboard at the bottom, so each one only trims its own side.
 * Covering them would leave the menus unusable: BrowserView is drawn above
 * Steam's own UI.
 */
export function freeArea(screen: Rect, obstacles: Obstacles): Rect {
  let left = screen.x;
  let right = screen.x + screen.width;
  let bottom = screen.y + screen.height;
  if (obstacles.nav) left = Math.max(left, obstacles.nav.x + obstacles.nav.width);
  if (obstacles.qam) right = Math.min(right, obstacles.qam.x);
  if (obstacles.keyboard) bottom = Math.min(bottom, obstacles.keyboard.y);
  return {
    x: left,
    y: screen.y,
    width: Math.max(0, right - left),
    height: Math.max(0, bottom - screen.y),
  };
}

/**
 * Bounds of the room window: the whole free area in full-screen mode,
 * otherwise a 16:9 picture at the chosen place of the free area.
 *
 * The picture size follows the screen, not the free area: an open Quick
 * Access menu used to shrink a bottom-anchored picture, and its top slid
 * down. Now a panel only moves the picture aside; it shrinks, keeping 16:9,
 * only when the free area is smaller than the picture itself. The same
 * approach as decky-pip, whose window keeps its size and position setting.
 */
export function roomWindowBounds(
  screen: Rect, obstacles: Obstacles, fullscreen: boolean, layout: Layout = DEFAULT_LAYOUT,
): Rect {
  const free = freeArea(screen, obstacles);
  if (fullscreen) return free;
  const inner = {
    x: free.x + MARGIN,
    y: free.y + MARGIN,
    width: Math.max(0, free.width - MARGIN * 2),
    height: Math.max(0, free.height - MARGIN * 2),
  };
  let width = Math.max(MIN_PICTURE_WIDTH, Math.round(screen.width * cleanLayout(layout).size));
  let height = Math.round(width * 9 / 16);
  if (width > inner.width) {
    width = inner.width;
    height = Math.round(width * 9 / 16);
  }
  if (height > inner.height) {
    height = inner.height;
    width = Math.round(height * 16 / 9);
  }
  const position = cleanLayout(layout).position;
  const across = position.endsWith("left") ? 0 : position.endsWith("right") ? 1 : 0.5;
  const down = position.startsWith("top") ? 0 : position.startsWith("bottom") ? 1 : 0.5;
  return {
    x: inner.x + Math.round((inner.width - width) * across),
    y: inner.y + Math.round((inner.height - height) * down),
    width,
    height,
  };
}
