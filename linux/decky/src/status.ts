import { callable } from "@decky/api";
import { useEffect, useState } from "react";

export type Row = Record<string, any>;
export type RoomSnapshot = {
  connected?: boolean; status?: string; code?: string; inRoom?: boolean; reserved?: boolean; isHost?: boolean; private?: boolean;
  canControl?: boolean; canStartAnyway?: boolean; members?: Row[]; queue?: Row[]; playing?: boolean; ready?: boolean;
  position?: number; duration?: number; volume?: number; downloading?: boolean;
  downloadProgress?: number; downloadText?: string; playerUrl?: string; visible?: boolean;
  fullscreenExitRevision?: number;
};
export type PageName = "downloads" | "servers" | "rooms";
type Page = { offset: number; limit: number; total: number };
export type Snapshot = {
  error?: string; version?: string; notice?: { text?: string; kind?: string };
  volumeError?: string;
  servers?: Row[]; rooms?: Row[]; selectedServer?: Row;
  downloads?: { active?: number; paused?: boolean; speed?: string; items?: Row[] };
  paging?: Partial<Record<PageName, Page>>; room?: RoomSnapshot;
};

const status = callable<[params: Record<string, number>], Snapshot>("status");
const invoke = callable<[method: string, params: Record<string, unknown>], unknown>("call");
const listeners = new Set<(value: Snapshot) => void>();
let current: Snapshot = {};
let pages: Record<string, number> = {};
let epoch = 0;
let pageRevision = 0;
let timer: ReturnType<typeof window.setTimeout> | undefined;
let pending: Promise<Snapshot> | undefined;
let volumeGeneration = 0;
let volumeWanted: number | undefined;
let volumePending: { value: number; generation: number; room: string } | undefined;
let volumeBusy = false;
let volumeError = "";

function roomIdentity(): string {
  return current.room?.inRoom
    ? JSON.stringify([current.selectedServer?.id ?? "", current.room.code ?? ""])
    : "";
}

function view(): Snapshot {
  return {
    ...current, volumeError,
    room: volumeWanted === undefined ? current.room : { ...current.room, volume: volumeWanted },
  };
}

function notify(): void {
  const value = view();
  for (const listener of listeners) listener(value);
}

function invalidateVolume(): void {
  volumeGeneration += 1;
  volumeWanted = undefined;
  volumePending = undefined;
  volumeError = "";
  // An uncancellable Decky call retains its flight until the physical ACK.
  // Remounting QAM must not start a second call beside the retired one.
}

function publish(value: Snapshot): void {
  const room = roomIdentity();
  current = value;
  if (room !== roomIdentity()) invalidateVolume();
  notify();
}

export function callAction(method: string, params: Record<string, unknown> = {}): Promise<unknown> {
  if (["room.leave", "room.create", "room.join", "room.join_public", "server.select"].includes(method)
      || (method === "server.remove" && params.id === current.selectedServer?.id)) {
    invalidateVolume();
    notify();
  }
  return invoke(method, params);
}

/** Immediate shared preview, one physical call and one latest user intent. */
export function setRoomVolume(value: number): void {
  const room = roomIdentity();
  if (!room || listeners.size === 0 || !Number.isFinite(value)) return;
  value = Math.min(100, Math.max(0, Math.round(value)));
  if (value === volumeWanted) return;
  volumeWanted = value;
  volumePending = { value, generation: volumeGeneration, room };
  volumeError = "";
  notify();
  void sendVolume();
}

async function sendVolume(): Promise<void> {
  if (volumeBusy) return;
  volumeBusy = true;
  try {
    while (volumePending) {
      const command = volumePending;
      volumePending = undefined;
      const applicable = () => command.generation === volumeGeneration
        && command.room === roomIdentity() && listeners.size > 0;
      if (!applicable()) continue;
      try {
        await invoke("room.volume", { volume: command.value });
        if (!applicable() || volumePending) continue;
        // A poll already in flight when the command ACK arrived can still
        // contain the old value. Keep preview until a post-ACK read completes.
        if (pending) await pending;
        if (!applicable() || volumePending) continue;
        await refreshStatus();
        if (!applicable() || volumePending) continue;
        volumeWanted = undefined;
        notify();
      } catch (_error) {
        if (applicable() && !volumePending) {
          volumeWanted = undefined;
          volumeError = "Не удалось изменить громкость. Попробуйте ещё раз.";
          notify();
        }
      }
    }
  } finally {
    volumeBusy = false;
  }
}

/** One request and one timer for the persistent host and every QAM mount. */
export function refreshStatus(): Promise<Snapshot> {
  if (listeners.size === 0) return Promise.resolve(current);
  if (pending) return pending;
  const startedEpoch = epoch;
  const revision = pageRevision;
  const params = { ...pages };
  const applicable = () => startedEpoch === epoch && revision === pageRevision && listeners.size > 0;
  const request = Promise.resolve().then(() => status(params)).then(next => {
    if (!next || next.error || !next.room || typeof next.room !== "object" || Array.isArray(next.room)) {
      throw new Error(next?.error || "Нет связи со службой MDA. Попробуйте снова.");
    }
    if (applicable()) publish(next);
    return next;
  }).catch(() => {
    const next = { ...current, error: "Нет связи со службой MDA. Попробуйте снова." };
    if (applicable()) publish(next);
    return next;
  }).finally(() => {
    if (pending !== request) return;
    pending = undefined;
    if (startedEpoch === epoch && listeners.size > 0 && revision !== pageRevision) void refreshStatus();
  });
  pending = request;
  return request;
}

function schedule(): void {
  const startedEpoch = epoch;
  void refreshStatus().finally(() => {
    if (startedEpoch !== epoch || listeners.size === 0) return;
    timer = window.setTimeout(schedule, 1000);
  });
}

export function useStatus(): Snapshot {
  const [value, setValue] = useState(view);
  useEffect(() => {
    const first = listeners.size === 0;
    listeners.add(setValue);
    setValue(view());
    if (first) schedule();
    return () => {
      listeners.delete(setValue);
      if (listeners.size === 0) stopStatus();
    };
  }, []);
  return value;
}

export function setStatusPage(name: PageName, offset: number): void {
  pages = { ...pages, [`${name}Offset`]: Math.max(0, Math.floor(offset)) };
  pageRevision += 1;
  void refreshStatus();
}

export function stopStatus(): void {
  epoch += 1;
  invalidateVolume();
  if (timer !== undefined) window.clearTimeout(timer);
  timer = undefined;
  pending = undefined;
  listeners.clear();
  current = {};
  pages = {};
}
