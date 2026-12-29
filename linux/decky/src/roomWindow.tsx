import { findModuleChild, getGamepadNavigationTrees } from "@decky/ui";
import { ComponentType, useEffect, useRef, useState } from "react";
import { cleanLayout, DEFAULT_LAYOUT, Layout, Obstacles, Rect, roomWindowBounds } from "./geometry";
import type { RoomSnapshot } from "./status";

type RoomWindowState = {
  url: string;
  visible: boolean;
  fullscreen: boolean;
  layout: Layout;
};

type BrowserContainerProps = {
  browser: any;
  className?: string;
  visible?: boolean;
  hideForModals?: boolean;
  external?: boolean;
  displayURLBar?: boolean;
  autoFocus?: boolean;
};

type BrowserSession = {
  url: string;
  created: any;
  internal: any;
  native?: any;
};

type RoomWindowHostProps = {
  room?: RoomSnapshot;
  unavailable?: boolean;
};

enum UIComposition {
  Notification = 1,
}

const listeners = new Set<(state: RoomWindowState) => void>();
// The person's place and size of the window outlive Steam and plugin
// restarts: Decky's shared JS context keeps its localStorage.
const LAYOUT_KEY = "mda.roomWindow.layout";

function loadLayout(): Layout {
  try {
    return cleanLayout(JSON.parse(window.localStorage.getItem(LAYOUT_KEY) ?? "null"));
  } catch (_error) {
    return DEFAULT_LAYOUT;
  }
}

let current: RoomWindowState = { url: "", visible: false, fullscreen: false, layout: loadLayout() };
let lastError = "";

function mainWindow(): any {
  const global = window as any;
  return global.Router?.WindowStore?.GamepadUIMainWindowInstance
    ?? global.SteamUIStore?.Router?.WindowStore?.GamepadUIMainWindowInstance
    ?? global.SteamUIStore?.m_WindowStore?.GamepadUIMainWindowInstance;
}

/**
 * Size of the Steam main window: the coordinate space of BrowserView.SetBounds.
 * The plugin's own `window` is Decky's shared JS context, not the screen.
 */
function screenRect(): Rect {
  const view = mainWindow()?.BrowserWindow;
  return {
    x: 0,
    y: 0,
    width: Number(view?.innerWidth) || 854,
    height: Number(view?.innerHeight) || 534,
  };
}

function panelWindow(id: string): any {
  try {
    const tree = (getGamepadNavigationTrees() ?? []).find((item: any) => item?.id === id);
    return tree?.m_Root?.m_element?.ownerDocument?.defaultView ?? null;
  } catch (_error) {
    return null;
  }
}

/**
 * Open Steam panels. Same source decky-pip uses: the gamepad navigation trees
 * of the main menu, the Quick Access menu and the on-screen keyboard. Only
 * their widths and heights matter — each panel always sits at its own edge.
 */
function readObstacles(screen: Rect): Obstacles {
  const nav = panelWindow("MainNavMenuContainer");
  const qam = panelWindow("QuickAccess-NA");
  const keyboard = panelWindow("virtual keyboard");
  const navWidth = nav && !nav.document?.hidden ? Number(nav.outerWidth) || 0 : 0;
  const qamWidth = qam && !qam.document?.hidden ? Number(qam.outerWidth) || 0 : 0;
  // The keyboard window does not report a usable height everywhere; without
  // one, assume it takes the lower 45% of the screen, as on a Steam Deck.
  const keyboardHeight = keyboard && !keyboard.document?.hidden
    ? (Number(keyboard.outerHeight) || Math.round(screen.height * 0.45))
    : 0;
  return {
    nav: navWidth ? { x: 0, y: 0, width: navWidth, height: screen.height } : null,
    qam: qamWidth ? { x: screen.width - qamWidth, y: 0, width: qamWidth, height: screen.height } : null,
    keyboard: keyboardHeight
      ? { x: 0, y: screen.height - keyboardHeight, width: screen.width, height: keyboardHeight }
      : null,
  };
}

function sameRect(a: Rect, b: Rect): boolean {
  return a.x === b.x && a.y === b.y && a.width === b.width && a.height === b.height;
}

/** Where the window should stand; polled only while it is shown. */
function useRoomBounds(active: boolean, fullscreen: boolean, layout: Layout): Rect {
  const measure = () => {
    const screen = screenRect();
    return roomWindowBounds(screen, readObstacles(screen), fullscreen, layout);
  };
  const [bounds, setBounds] = useState<Rect>(measure);
  useEffect(() => {
    setBounds(previous => { const next = measure(); return sameRect(previous, next) ? previous : next; });
    if (!active) return;
    const timer = window.setInterval(() => {
      setBounds(previous => { const next = measure(); return sameRect(previous, next) ? previous : next; });
    }, 250);
    return () => window.clearInterval(timer);
  }, [active, fullscreen, layout.position, layout.size]);
  return bounds;
}

function findBrowserContainer(): ComponentType<BrowserContainerProps> | undefined {
  try {
    return findModuleChild((module: any) => {
      if (!module || typeof module !== "object") return undefined;
      for (const key of Object.keys(module)) {
        const candidate = module[key];
        if (typeof candidate !== "function") continue;
        const source = candidate.toString();
        if (source.includes("displayURLBar") && source.includes("BExternalTriggeredLoad()")) {
          return candidate;
        }
      }
      return undefined;
    }) as ComponentType<BrowserContainerProps> | undefined;
  } catch (_error) {
    return undefined;
  }
}

function findCompositionHook(): ((composition: UIComposition) => unknown) | undefined {
  try {
    return findModuleChild((module: any) => {
      if (!module || typeof module !== "object") return undefined;
      for (const key of Object.keys(module)) {
        const candidate = module[key];
        if (typeof candidate !== "function") continue;
        const source = candidate.toString();
        if (source.includes("AddMinimumCompositionStateRequest")
          && source.includes("RemoveMinimumCompositionStateRequest")
          && !source.includes("m_mapCompositionStateRequests")) return candidate;
      }
      return undefined;
    }) as ((composition: UIComposition) => unknown) | undefined;
  } catch (_error) {
    return undefined;
  }
}

const BrowserContainer = findBrowserContainer();
const useUIComposition = findCompositionHook();

function publish(next: RoomWindowState): void {
  if (next.url === current.url
    && next.visible === current.visible
    && next.fullscreen === current.fullscreen
    && next.layout.position === current.layout.position
    && next.layout.size === current.layout.size) return;
  current = next;
  listeners.forEach(listener => listener(current));
}

function syncPlayback(url: string, visible: boolean): void {
  publish({ ...current, url, visible: Boolean(visible && url),
    fullscreen: url ? current.fullscreen : false });
}

export function setRoomFullScreen(fullscreen: boolean): void {
  publish({ ...current, fullscreen });
}

export function setRoomWindow(url: string, visible: boolean, fullscreen: boolean): string {
  if (url && !mainWindow()?.CreateBrowserView) {
    return "Steam не предоставил BrowserView";
  }
  publish({ ...current, url, visible: Boolean(visible && url), fullscreen });
  return lastError;
}

export function roomWindowError(): string {
  return lastError;
}

export function closeRoomWindow(): void {
  publish({ ...current, url: "", visible: false, fullscreen: false });
}

/** Remember the place and size the person chose in the Quick Access panel. */
export function setRoomLayout(layout: Layout): void {
  const clean = cleanLayout(layout);
  try {
    window.localStorage.setItem(LAYOUT_KEY, JSON.stringify(clean));
  } catch (_error) {
    // Without storage the choice still lasts until Steam restarts.
  }
  publish({ ...current, layout: clean });
}

export function useRoomWindowState(): RoomWindowState {
  const [state, setState] = useState(current);
  useEffect(() => {
    listeners.add(setState);
    return () => { listeners.delete(setState); };
  }, []);
  return state;
}

function destroySession(session: BrowserSession | null): void {
  if (!session) return;
  try { session.native?.SetVisible?.(false); } catch (_error) { /* Steam is closing. */ }
  try { session.internal?.Destroy?.(); } catch (_error) { /* Steam is closing. */ }
  if (session.created !== session.internal) {
    try { session.created?.Destroy?.(); } catch (_error) { /* Steam is closing. */ }
  }
}

function CompositionRequest() {
  // The lookup result is fixed for the lifetime of the injected frontend, so
  // this conditional does not change hook order between renders.
  if (useUIComposition) useUIComposition(UIComposition.Notification);
  return null;
}

/** Persistent player surface. It stays mounted when the QAM panel is closed. */
export function RoomWindowHost({ room, unavailable }: RoomWindowHostProps) {
  const state = useRoomWindowState();
  const [session, setSession] = useState<BrowserSession | null>(null);
  const lastExit = useRef({ url: "", revision: 0 });
  const shown = Boolean(state.visible && state.url);
  const bounds = useRoomBounds(shown, state.fullscreen, state.layout);

  // Missing/error snapshots preserve the last-good window and decoder.
  // Only a successful empty room is an instruction to clear the surface.
  useEffect(() => {
    if (!room || unavailable) return;
    const url = room.playerUrl ?? "";
    const revision = Number(room.fullscreenExitRevision ?? 0);
    if (url !== lastExit.current.url) {
      // Ротация token меняет URL той же страницы, но номер события
      // у BrowserPlayer сохраняется: старый выход не воспроизводим.
      lastExit.current = { url, revision };
    }
    if (Number.isSafeInteger(revision) && revision > lastExit.current.revision) {
      lastExit.current.revision = revision;
      setRoomFullScreen(false);
    }
    syncPlayback(url, Boolean(room.visible));
  }, [room, unavailable]);

  useEffect(() => {
    if (!state.url || session) return;
    let created: any;
    try {
      const root = mainWindow();
      if (!root?.CreateBrowserView) throw new Error("Steam не предоставил BrowserView");
      created = root.CreateBrowserView("mda-room");
      const internal = typeof created?.LoadURL === "function"
        ? created
        : created?.GetBrowser?.();
      if (!internal || typeof internal.LoadURL !== "function") {
        throw new Error("Steam вернул несовместимый BrowserView");
      }
      const candidates = [created?.GetBrowser?.(), internal?.m_browserView, internal, created];
      const native = candidates.find(candidate =>
        typeof candidate?.SetBounds === "function"
        && typeof candidate?.SetVisible === "function");
      if (!native && !BrowserContainer) {
        throw new Error("Эта версия Steam не умеет показать окно MDA");
      }
      lastError = "";
      setSession({ url: state.url, created, internal, native });
    } catch (error) {
      try { created?.Destroy?.(); } catch (_destroyError) { /* Nothing else to release. */ }
      lastError = `Окно видео недоступно: ${String(error)}`;
    }
  }, [state.url, session]);

  useEffect(() => {
    // После сна URL меняется. Принадлежность документа хранит сама сессия:
    // следующие effects этого render ещё видят старый session и не должны
    // загрузить в него новый URL перед отложенным setSession(null).
    if (!session || session.url === state.url) return;
    setSession(null);
  }, [session, state.url]);

  useEffect(() => () => destroySession(session), [session]);

  useEffect(() => {
    if (!session || session.url !== state.url) return;
    try {
      session.internal.LoadURL(session.url);
      lastError = "";
    } catch (error) {
      lastError = `Видео не открылось: ${String(error)}`;
    }
  }, [session, state.url]);

  useEffect(() => {
    if (!session?.native || session.url !== state.url) return;
    try {
      session.native.SetBounds(bounds.x, bounds.y, bounds.width, bounds.height);
      session.native.SetVisible(shown);
      lastError = "";
    } catch (error) {
      lastError = `Окно видео недоступно: ${String(error)}`;
    }
  }, [session, state.url, shown, bounds.x, bounds.y, bounds.width, bounds.height]);

  // Without a composition request gamescope stops showing Steam's layer once
  // a game runs, and the window is visible only over Steam's own menus. The
  // request lives exactly as long as the window is shown, in both branches.
  const composition = shown ? <CompositionRequest /> : null;
  if (!session || session.url !== state.url || session.native || !BrowserContainer) return composition;
  return <div style={{
    position: "fixed",
    left: bounds.x,
    top: bounds.y,
    width: bounds.width,
    height: bounds.height,
    zIndex: 2147483000,
    background: "#000",
    display: shown ? "block" : "none",
    pointerEvents: shown ? "auto" : "none",
  }}>
    {composition}
    <BrowserContainer
      browser={session.internal}
      visible={shown}
      hideForModals={false}
      external={true}
      displayURLBar={false}
      autoFocus={false}
    />
  </div>;
}
