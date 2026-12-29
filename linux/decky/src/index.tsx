import { ButtonItem, PanelSection, PanelSectionRow, SliderField, TextField, ToggleField, staticClasses } from "@decky/ui";
import { definePlugin, routerHook } from "@decky/api";
import { useState } from "react";
import { FaUsers } from "react-icons/fa";
import { MAX_PICTURE_SHARE, MIN_PICTURE_SHARE, nextPosition, Position } from "./geometry";
import { closeRoomWindow, RoomWindowHost, roomWindowError, setRoomFullScreen, setRoomLayout, useRoomWindowState } from "./roomWindow";
import { callAction, PageName, refreshStatus, setRoomVolume, setStatusPage, stopStatus, useStatus } from "./status";

const POSITION_LABELS: Record<Position, string> = {
  "bottom-right": "внизу справа",
  "bottom-left": "внизу слева",
  "top-left": "вверху слева",
  "top-right": "вверху справа",
};

const dangerText = { color: "var(--gpColor-Red, #e34b4b)" };

function Content() {
  const state = useStatus();
  const [roomCode, setRoomCode] = useState("");
  const [serverLink, setServerLink] = useState("");
  const [roomLink, setRoomLink] = useState("");
  const [downloadLink, setDownloadLink] = useState("");
  const { fullscreen, layout } = useRoomWindowState();
  const [createPrivate, setCreatePrivate] = useState(false);
  const [removingServer, setRemovingServer] = useState("");
  const [actionError, setActionError] = useState("");

  const refresh = refreshStatus;
  const act = async (method: string, params: Record<string, unknown> = {}): Promise<boolean> => {
    let succeeded = false;
    try {
      await callAction(method, params);
      setActionError("");
      succeeded = true;
    } catch (_error) {
      setActionError("Действие не выполнено. Попробуйте ещё раз.");
    }
    await refresh();
    return succeeded;
  };

  const room = state.room ?? {};
  const roomReserved = Boolean(room.reserved || room.code);
  // RoomWindowHost alone applies playback snapshots. A QAM render can still
  // contain the old fullscreen value after a double-tap/Esc/B exit event.

  const pager = (name: PageName) => {
    const page = state.paging?.[name];
    if (!page || page.total <= page.limit) return null;
    return <PanelSectionRow><div>
      <small>{`${page.offset + 1}–${Math.min(page.total, page.offset + page.limit)} из ${page.total}`}</small>
      <ButtonItem layout="below" disabled={page.offset === 0} onClick={() => setStatusPage(name, page.offset - page.limit)}><span style={dangerText}>Назад</span></ButtonItem>
      <ButtonItem layout="below" disabled={page.offset + page.limit >= page.total} onClick={() => setStatusPage(name, page.offset + page.limit)}>Далее</ButtonItem>
    </div></PanelSectionRow>;
  };

  if (state.error) return <PanelSection title="MDA"><PanelSectionRow>{state.error}</PanelSectionRow></PanelSection>;
  return <>
    <PanelSection title={`MDA ${state.version ?? ""}`}>
      {state.notice?.text && <PanelSectionRow>{state.notice.text}</PanelSectionRow>}
      {actionError && <PanelSectionRow>{actionError}</PanelSectionRow>}
      {state.volumeError && <PanelSectionRow>{state.volumeError}</PanelSectionRow>}
      {roomWindowError() && <PanelSectionRow>{roomWindowError()}</PanelSectionRow>}
    </PanelSection>

    <PanelSection title={`Комнаты · ${state.paging?.rooms?.total ?? state.rooms?.length ?? 0}`}>
      <PanelSectionRow>{room.inRoom ? `${room.private ? `Приватная · пароль ${room.code}` : "Публичная комната"} · участников: ${room.members?.length ?? 0}` : roomReserved ? "Возвращаемся в комнату..." : (room.status ?? "Не подключено")}</PanelSectionRow>
      {!room.inRoom && !roomReserved && <>
        <PanelSectionRow><ButtonItem layout="below" onClick={() => act("rooms.refresh")}>Обновить список</ButtonItem></PanelSectionRow>
        {(state.rooms ?? []).map(item => <PanelSectionRow key={item.key ?? `${item.serverId}:${item.code}`}>
          <ButtonItem layout="below" disabled={Boolean(item.full)} onClick={() => act("room.join_public", { server: item.serverId, code: item.code })}>
            {item.name || "Комната"}<br/><small>{item.serverName} · {item.participantText} · {item.storageText}{item.title ? ` · ${item.title}` : ""}</small>
          </ButtonItem>
        </PanelSectionRow>)}
        {pager("rooms")}
        <PanelSectionRow><ToggleField label="Приватная комната" checked={createPrivate} onChange={setCreatePrivate} /></PanelSectionRow>
        <PanelSectionRow><ButtonItem layout="below" onClick={() => act("room.create", { private: createPrivate })}>Создать комнату</ButtonItem></PanelSectionRow>
        <PanelSectionRow><TextField label="Пароль комнаты" value={roomCode} onChange={e => setRoomCode(e.currentTarget.value)} /></PanelSectionRow>
        <PanelSectionRow><ButtonItem layout="below" onClick={() => act("room.join", { code: roomCode })}>Войти в приватную</ButtonItem></PanelSectionRow>
      </>}
      {!room.inRoom && roomReserved &&
        <PanelSectionRow><ButtonItem layout="below" onClick={() => act("room.leave")}><span style={dangerText}>Отменить ожидание комнаты</span></ButtonItem></PanelSectionRow>}
      {room.inRoom && <>
        {room.isHost && <PanelSectionRow><ToggleField label="Приватная комната" checked={Boolean(room.private)} onChange={value => { void act("room.private", { private: value }); }} /></PanelSectionRow>}
        <PanelSectionRow><ButtonItem layout="below" disabled={!room.canControl} onClick={() => act("room.toggle")}>{room.playing ? "Пауза" : "Играть"}</ButtonItem></PanelSectionRow>
        {room.canStartAnyway && <PanelSectionRow><ButtonItem layout="below" onClick={() => act("room.start_anyway")}>Продолжить без ожидания</ButtonItem></PanelSectionRow>}
        <PanelSectionRow><ButtonItem layout="below" onClick={() => setRoomFullScreen(!fullscreen)}>{fullscreen ? "Окно поверх игры" : "Видео на весь экран"}</ButtonItem></PanelSectionRow>
        {/* Кнопка по кругу, а не выпадающий список: окно видео рисуется
            поверх меню Steam и закрыло бы открытый список. */}
        <PanelSectionRow><ButtonItem layout="below" disabled={fullscreen} onClick={() => setRoomLayout({ ...layout, position: nextPosition(layout.position) })}>{`Окно: ${POSITION_LABELS[layout.position]}`}</ButtonItem></PanelSectionRow>
        <PanelSectionRow><SliderField label="Размер окна" value={Math.round(layout.size * 100)} min={MIN_PICTURE_SHARE * 100} max={MAX_PICTURE_SHARE * 100} step={1} minimumDpadGranularity={5} showValue valueSuffix="%" disabled={fullscreen} onChange={size => setRoomLayout({ ...layout, size: size / 100 })} /></PanelSectionRow>
        <PanelSectionRow><SliderField label="Громкость" value={room.volume ?? 60} min={0} max={100} step={1} minimumDpadGranularity={5} showValue valueSuffix="%" onChange={setRoomVolume} /></PanelSectionRow>
        <PanelSectionRow><TextField label="Очередь комнаты" value={roomLink} onChange={e => setRoomLink(e.currentTarget.value)} /></PanelSectionRow>
        <PanelSectionRow><ButtonItem layout="below" onClick={() => act("room.add", { url: roomLink })}>Добавить в комнату</ButtonItem></PanelSectionRow>
        <PanelSectionRow><ButtonItem layout="below" onClick={() => act("room.leave")}><span style={dangerText}>Выйти из комнаты</span></ButtonItem></PanelSectionRow>
      </>}
    </PanelSection>

    <PanelSection title={`Серверы · ${state.paging?.servers?.total ?? state.servers?.length ?? 0}`}>
      {state.selectedServer?.id && !state.servers?.some(server => server.id === state.selectedServer?.id) &&
        <PanelSectionRow>{`✓ ${state.selectedServer.name || state.selectedServer.url}`}</PanelSectionRow>}
      <PanelSectionRow><TextField label="Добавить сервер" value={serverLink} onChange={e => setServerLink(e.currentTarget.value)} /></PanelSectionRow>
      <PanelSectionRow><ButtonItem layout="below" onClick={() => act("server.add", { link: serverLink })}>Добавить сервер</ButtonItem></PanelSectionRow>
      {(state.servers ?? []).map(server => <PanelSectionRow key={server.id}>
        <div style={{ width: "100%" }}>
          <ButtonItem layout="below" onClick={() => act("server.select", { id: server.id })}>{server.current ? "✓ " : ""}{server.name || server.url}</ButtonItem>
          {removingServer === server.id ? <>
            <ButtonItem layout="below" onClick={async () => { if (await act("server.remove", { id: server.id })) setRemovingServer(""); }}>Подтвердить удаление из приложения</ButtonItem>
            <ButtonItem layout="below" onClick={() => setRemovingServer("")}><span style={dangerText}>Отмена</span></ButtonItem>
          </> : <ButtonItem layout="below" onClick={() => setRemovingServer(server.id)}>Убрать из приложения</ButtonItem>}
        </div>
      </PanelSectionRow>)}
      {pager("servers")}
    </PanelSection>

    <PanelSection title={`Загрузки · ${state.downloads?.active ?? 0}`}>
      <PanelSectionRow><TextField label="Новая загрузка" value={downloadLink} onChange={e => setDownloadLink(e.currentTarget.value)} /></PanelSectionRow>
      <PanelSectionRow><ButtonItem layout="below" onClick={() => act("download.add", { url: downloadLink })}>Скачать</ButtonItem></PanelSectionRow>
      {(state.downloads?.items ?? []).map(item => <PanelSectionRow key={item.id}>
        <div>{item.title || "Загрузка"}<br/><small>{[item.statusLabel, item.stageLabel, Number.isFinite(item.progress) ? `${Math.round(item.progress)}%` : "", item.speedText, item.etaText].filter(Boolean).join(" · ")}</small></div>
      </PanelSectionRow>)}
      {pager("downloads")}
    </PanelSection>
  </>;
}

function RoomPlayer() {
  const state = useStatus();
  return <RoomWindowHost room={state.room} unavailable={Boolean(state.error)} />;
}

export default definePlugin(() => {
  routerHook.addGlobalComponent("MDA-RoomPlayer", () =>
    <RoomPlayer />);
  return {
    name: "MDA",
    titleView: <div className={staticClasses.Title}>MDA</div>,
    content: <Content />,
    icon: <FaUsers />,
    onDismount() {
      stopStatus();
      closeRoomWindow();
      routerHook.removeGlobalComponent("MDA-RoomPlayer");
    }
  };
});
