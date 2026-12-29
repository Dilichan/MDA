// Production TSX and store; React itself owns hooks, renders and effect cleanup.
// Only Steam BrowserView, Decky RPC and host timers are controlled interfaces.
const assert = require('node:assert/strict');
const crypto = require('node:crypto');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const ts = require(process.argv[2]);
const React = require(path.join(process.argv[3], 'react'));
const renderer = require(path.join(process.argv[3], 'react-test-renderer'));
const jsx = require(path.join(process.argv[3], 'react/jsx-runtime'));
const sourceDirectory = process.argv[4], roomSource = process.argv[5];
const mode = process.argv[6], shape = process.argv[7];
global.IS_REACT_ACT_ENVIRONMENT = true;
const {act} = React;
const trace = [], views = [], timers = new Map(), requests = [], modules = new Map();
const origins = new Map(), storage = new Map(), rpcMethods = [];
const commands = [];
let activeCommands = 0, maxActiveCommands = 0;
let navigation = [], storageWrites = 0;
let nextTimer = 0, globalComponent, root, plugin;
const nativeControl = name => props => React.createElement('input', {...props, 'data-decky-native': name});
const nativeUi = {SliderField: nativeControl('SliderField'),
  ToggleField: nativeControl('ToggleField'), TextField: nativeControl('TextField')};
const urlA = 'http://127.0.0.1/room/source-a';
const urlB = 'http://127.0.0.1/room/source-b';
const urlLate = 'http://127.0.0.1/room/retired-reply';
const room = url => ({playerUrl: url, visible: true});
const snapshot = url => ({room: room(url), downloads: {items: []}, rooms: [], servers: []});

function timer(fn, repeat, ms) { const id = ++nextTimer; timers.set(id, {fn, repeat, ms}); return id; }
const steam = {
  BrowserWindow: {innerWidth: 1280, innerHeight: 800},
  CreateBrowserView(name) {
    const view = {id: views.length + 1, loads: [], visible: [], destroyed: 0};
    views.push(view); trace.push(['create', view.id, name]);
    const native = {
      LoadURL(url) {
        assert.equal(view.destroyed, 0, 'LoadURL reached an already destroyed native view');
        view.loads.push(url); trace.push(['load', view.id, url]);
      },
      SetBounds(...bounds) {
        assert.equal(view.destroyed, 0, 'SetBounds revived a destroyed native view');
        view.bounds = bounds; trace.push(['bounds', view.id, ...bounds]);
      },
      SetVisible(visible) {
        assert.equal(view.destroyed, 0, 'SetVisible revived a destroyed native view');
        view.visible.push(visible); trace.push(['visible', view.id, visible]);
      },
      Destroy() {
        assert.equal(view.destroyed, 0, 'the same native BrowserView was destroyed twice');
        view.destroyed++; trace.push(['destroy', view.id]);
      },
    };
    if (shape === 'direct') return native;
    // Steam may expose a wrapper plus its separately owned native browser.
    return {GetBrowser() {return native;}, Destroy() {trace.push(['destroy-wrapper', view.id]);}};
  },
};
const window = {
  SteamUIStore: {m_WindowStore: {GamepadUIMainWindowInstance: steam}},
  localStorage: {
    getItem(key) {return storage.has(String(key)) ? storage.get(String(key)) : null;},
    setItem(key, value) {storage.set(String(key), String(value)); storageWrites++;},
  },
  setTimeout(fn, ms) {return timer(fn, false, ms);}, clearTimeout(id) {timers.delete(id);},
  setInterval(fn, ms) {return timer(fn, true, ms);}, clearInterval(id) {timers.delete(id);},
};

function load(filename) {
  const resolved = path.resolve(filename);
  if (modules.has(resolved)) return modules.get(resolved).exports;
  const module = {exports: {}}; modules.set(resolved, module);
  origins.set(resolved, {path: fs.realpathSync(resolved),
    sha256: crypto.createHash('sha256').update(fs.readFileSync(resolved)).digest('hex')});
  const source = ts.transpileModule(fs.readFileSync(resolved, 'utf8'), {compilerOptions: {
    module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX, target: ts.ScriptTarget.ES2020,
  }}).outputText;
  vm.runInNewContext(source, {module, exports: module.exports, window, console,
    require(name) {
      if (name === 'react') return React;
      if (name === 'react/jsx-runtime') return jsx;
      if (name === 'react-icons/fa') return {FaUsers: () => null};
      if (name === '@decky/ui') return {
        findModuleChild() {}, getGamepadNavigationTrees() {return navigation;}, staticClasses: {},
        ButtonItem: 'button', PanelSection: 'section', PanelSectionRow: 'div', ...nativeUi,
      };
      if (name === '@decky/api') return {
        definePlugin: factory => factory,
        routerHook: {
          addGlobalComponent(_name, component) {globalComponent = component;},
          removeGlobalComponent() {globalComponent = undefined;},
        },
        callable: method => (...args) => {
          if (mode.startsWith('native-') && method === 'call') {
            rpcMethods.push(method); activeCommands++;
            maxActiveCommands = Math.max(maxActiveCommands, activeCommands);
            return new Promise((resolve, reject) => commands.push({method: args[0], params: args[1],
              resolve(value) {activeCommands--; resolve(value);},
              reject(error) {activeCommands--; reject(error);}}));
          }
          assert.equal(method, 'status', 'this lifecycle test does not send application commands');
          rpcMethods.push(method);
          return new Promise((resolve, reject) => requests.push({args, resolve, reject}));
        },
      };
      if (name === './roomWindow') return load(roomSource);
      if (name.startsWith('./')) {
        const stem = path.join(path.dirname(resolved), name);
        return load(fs.existsSync(stem + '.ts') ? stem + '.ts' : stem + '.tsx');
      }
      throw Error('unexpected module: ' + name);
    },
  }, {filename: resolved});
  return module.exports;
}

async function mountHost(url) {
  const {RoomWindowHost} = load(roomSource);
  await act(async () => {root = renderer.create(React.createElement(RoomWindowHost, {room: room(url)}));});
}
async function updateHost(value) {
  const {RoomWindowHost} = load(roomSource);
  await act(async () => {root.update(React.createElement(RoomWindowHost, {room: value}));});
}
function pluginTree(qamCount = 0) {
  return React.createElement(React.Fragment, null,
    React.createElement(globalComponent, {key: 'persistent-host'}),
    ...Array.from({length: qamCount}, (_, key) => React.cloneElement(plugin.content, {key: `qam-${key}`})));
}
async function mountPlugin(qamCount = 0) {
  plugin = load(path.join(sourceDirectory, 'index.tsx')).default();
  assert.equal(typeof globalComponent, 'function');
  await act(async () => {root = renderer.create(pluginTree(qamCount));});
  assert.equal(requests.length, 1, 'the real shared store did not own one pending RPC');
}
async function answer(request, url, extra = {}) {
  await act(async () => {request.resolve({...snapshot(url), room: {...room(url), ...extra}});});
}
async function unmount() {
  await act(async () => {
    root?.unmount(); root = undefined;
    plugin?.onDismount(); plugin = undefined;
  });
}
function summary() {return views.map(view => ({...view, loads: [...view.loads], visible: [...view.visible]}));}

async function qamLayout() {
  steam.BrowserWindow = {innerWidth: 854, innerHeight: 534};
  const layoutKey = 'mda.roomWindow.layout', qam = {};
  const buttons = () => root.root.findAllByType('button');
  const text = button => button.children.filter(value => typeof value === 'string').join('');
  const place = () => buttons().find(button => text(button).startsWith('Окно: '));
  const slider = () => root.root.findAllByType('input').find(input => input.props.label === 'Размер окна');
  const bounds = () => [...views.at(-1).bounds];
  const layout = () => JSON.parse(storage.get(layoutKey));
  const controls = () => ({place: place().props.disabled, size: slider().props.disabled});
  const observe = () => ({label: text(place()), size: slider().props.value, bounds: bounds()});
  const click = async button => {await act(async () => {button.props.onClick();});};
  const tickBounds = async () => {await act(async () => {
    for (const timer of [...timers.values()]) if (timer.repeat && timer.ms === 250) timer.fn();
  });};
  const tree = (id, width, height, hidden = false) => ({id,
    m_Root: {m_element: {ownerDocument: {defaultView: {
      outerWidth: width, outerHeight: height, document: {hidden},
    }}}}});
  await mountPlugin(1);
  await answer(requests.shift(), urlA, {inRoom: true});
  assert.equal(views.length, 1);
  // A status already in flight must not overwrite local layout choices.
  const status = load(path.join(sourceDirectory, 'status.ts'));
  let pending;
  await act(async () => {pending = status.refreshStatus(); await Promise.resolve();});
  const oldStatus = requests.shift();
  qam.cycle = [];
  for (let i = 0; i < 4; i++) {
    await click(place()); qam.cycle.push({layout: layout(), bounds: bounds()});
  }
  await act(async () => {slider().props.onChange(50);});
  qam.resized = {layout: layout(), bounds: bounds()};
  for (let i = 0; i < 9 && text(place()) !== 'Окно: вверху слева'; i++) await click(place());
  assert.equal(text(place()), 'Окно: вверху слева');
  await act(async () => {oldStatus.resolve({...snapshot(urlA), room: {...room(urlA), inRoom: true}}); await pending;});
  qam.afterLateStatus = layout();
  // Repeated QAM mounts use the same owner and one status poll.
  for (const count of [0, 1, 0, 2]) await act(async () => {root.update(pluginTree(count));});
  qam.bothQams = buttons().filter(button => text(button).startsWith('Окно: ')).map(text);
  assert.equal(requests.length, 0, 'a QAM remount started a duplicate status RPC');
  assert.equal(views.length, 1, 'a QAM remount replaced the persistent native owner');
  navigation = [tree('MainNavMenuContainer', 100, 534), tree('QuickAccess-NA', 150, 534),
    tree('virtual keyboard', 854, 200)];
  await tickBounds(); qam.panelBounds = bounds();
  await click(buttons().find(button => text(button) === 'Видео на весь экран'));
  qam.fullscreenBounds = bounds(); qam.fullscreenControls = controls();
  navigation[2] = tree('virtual keyboard', 854, 0);
  await tickBounds(); qam.keyboardFallbackBounds = bounds();
  await act(async () => {pending = status.refreshStatus(); await Promise.resolve();});
  const exit = requests.shift();
  await act(async () => {
    exit.resolve({...snapshot(urlA), room: {...room(urlA), inRoom: true, fullscreenExitRevision: 1}});
    await pending;
  });
  qam.exitBounds = bounds(); qam.exitControls = controls();
  navigation = [tree('MainNavMenuContainer', 100, 534, true), tree('QuickAccess-NA', 150, 534, true),
    tree('virtual keyboard', 854, 240, true)];
  await tickBounds(); qam.hiddenPanelBounds = bounds();
  await unmount(); modules.clear(); navigation = [];
  let writes = storageWrites;
  await mountPlugin(1); await answer(requests.shift(), urlA, {inRoom: true});
  qam.reloaded = observe(); qam.reloadWroteStorage = storageWrites !== writes;
  // The old edge record is read in place; the next human choice writes the
  // normalized corner through the same key, retaining its independent size.
  await unmount(); modules.clear();
  storage.set(layoutKey, JSON.stringify({position: 'left', size: 0.55}));
  writes = storageWrites;
  await mountPlugin(1); await answer(requests.shift(), urlA, {inRoom: true});
  qam.reloadWroteStorage ||= storageWrites !== writes;
  qam.migrated = observe();
  await click(place()); qam.afterMigrationClick = layout();
  qam.storageKeys = [...storage.keys()]; qam.rpcMethods = [...rpcMethods];
  return {qam};
}

async function effectOrder() {
  const order = [];
  function Probe({source}) {
    const [flag, setFlag] = React.useState(0);
    order.push(`render:${source}:${flag}`);
    React.useEffect(() => {
      order.push(`setup:first:${source}:${flag}`);
      if (source === 'B') setFlag(1);
      return () => order.push(`cleanup:first:${source}`);
    }, [source]);
    React.useEffect(() => {
      order.push(`setup:second:${source}:${flag}`);
      return () => order.push(`cleanup:second:${source}`);
    }, [source]);
    return null;
  }
  await act(async () => {root = renderer.create(React.createElement(Probe, {source: 'A'}));});
  order.length = 0;
  await act(async () => {root.update(React.createElement(Probe, {source: 'B'}));});
  return {effectOrder: [...order]};
}

function nativeInputs(name) {
  return root.root.findAllByType('input').filter(node => node.props['data-decky-native'] === name);
}
const renderedText = node => typeof node === 'string' ? node
  : node?.children ? node.children.map(renderedText).join('') : '';
const buttonNamed = text => root.root.findAllByType('button').find(node => renderedText(node) === text);
const roomState = (code = 'ROOM-A', volume = 60, extra = {}) =>
  ({...room(urlA), code, inRoom: true, reserved: true, isHost: true, volume, ...extra});
const fullSnapshot = value => ({...snapshot(urlA), room: value});
async function flushAction(fn) {await act(async () => {fn(); await Promise.resolve();});}
async function publishRoom(value) {
  const status = load(path.join(sourceDirectory, 'status.ts'));
  let pending;
  await flushAction(() => {pending = status.refreshStatus();});
  assert.equal(requests.length, 1, 'shared status owner did not keep one physical poll');
  await act(async () => {requests.shift().resolve(fullSnapshot(value)); await pending;});
}
async function finishCommand(command, value, error) {
  await flushAction(() => error ? command.reject(Error('controlled command refusal')) : command.resolve(true));
  // ACK may first retire an already pending poll, then request a fresh one.
  for (let round = 0; round < 4 && requests.length; round++) {
    await act(async () => {requests.shift().resolve(fullSnapshot(value));});
  }
}
async function nativeStart(value) {
  await mountPlugin(1);
  await act(async () => {requests.shift().resolve(fullSnapshot(value));});
}
function volumeControl() {
  // The immutable raw range still receives its real event-shaped callback.
  // This lets ownership journeys expose snapback/concurrency independently
  // of the separate assertion that the new view imports native controls.
  return nativeInputs('SliderField').find(node => node.props.label === 'Громкость')
    || root.root.findAllByType('input').find(node => node.props.type === 'range');
}
async function chooseVolume(value) {
  const control = volumeControl(); assert(control, 'room has no volume control');
  await flushAction(() => control.props.onChange(control.props['data-decky-native']
    ? value : {currentTarget: {value: String(value)}}));
}
function visibleVolume() {return volumeControl()?.props.value;}

async function nativeFields() {
  const outside = {inRoom: false, reserved: false, code: ''};
  await nativeStart(outside);
  assert.equal(nativeInputs('ToggleField').length, 1, 'create privacy is not native ToggleField');
  assert.equal(nativeInputs('TextField').length, 3, 'private/server/download inputs are not native TextField');
  assert.equal(root.root.findAllByType('input').filter(node => !node.props['data-decky-native']).length, 0,
    'raw HTML controls remain outside Steam gamepad components');
  const field = label => nativeInputs('TextField').find(node => node.props.label === label);
  const type = async (label, value) => {
    assert(field(label), `native text field has no accessible label: ${label}`);
    await flushAction(() => field(label).props.onChange({currentTarget: {value}}));
    assert.equal(field(label).props.value, value);
  };
  await flushAction(() => nativeInputs('ToggleField')[0].props.onChange(true));
  await flushAction(() => buttonNamed('Создать комнату').props.onClick());
  assert.equal(commands.at(-1).method, 'room.create'); assert.equal(commands.at(-1).params.private, true);
  await finishCommand(commands.at(-1), outside);
  await type('Пароль комнаты', 'ABCD-123');
  await publishRoom(outside);
  assert.equal(field('Пароль комнаты').props.value, 'ABCD-123', 'poll erased typed private-room code');
  await flushAction(() => buttonNamed('Войти в приватную').props.onClick());
  assert.equal(commands.at(-1).method, 'room.join'); assert.equal(commands.at(-1).params.code, 'ABCD-123');
  await finishCommand(commands.at(-1), outside);
  for (const [placeholder, text, action, parameter] of [
    ['Добавить сервер', 'mda://server/owned', 'server.add', 'link'],
    ['Новая загрузка', 'https://example.invalid/video', 'download.add', 'url'],
  ]) {
    await type(placeholder, text);
    await flushAction(() => buttonNamed(action === 'server.add' ? 'Добавить сервер' : 'Скачать').props.onClick());
    assert.equal(commands.at(-1).method, action); assert.equal(commands.at(-1).params[parameter], text);
    await finishCommand(commands.at(-1), outside);
  }
  await publishRoom(roomState());
  assert.equal(nativeInputs('TextField').length, 3, 'room/server/download inputs must all use native TextField');
  await type('Очередь комнаты', 'https://example.invalid/room-video');
  await flushAction(() => buttonNamed('Добавить в комнату').props.onClick());
  assert.equal(commands.at(-1).method, 'room.add');
  assert.equal(commands.at(-1).params.url, 'https://example.invalid/room-video');
  await finishCommand(commands.at(-1), roomState());
  await flushAction(() => nativeInputs('ToggleField')[0].props.onChange(true));
  assert.equal(commands.at(-1).method, 'room.private'); assert.equal(commands.at(-1).params.private, true);
  await finishCommand(commands.at(-1), roomState('ROOM-A', 60, {private: true}));
  await publishRoom(roomState('ROOM-A', 60, {isHost: false}));
  assert.equal(nativeInputs('ToggleField').length, 0, 'non-host can edit room privacy');
  await publishRoom({inRoom: false, reserved: true, code: 'ROOM-A'});
  assert.equal(nativeInputs('ToggleField').length, 0, 'reserved room shows replacement privacy controls');
  assert.equal(nativeInputs('SliderField').length, 0, 'reserved-only room exposes active room sliders');
  assert(buttonNamed('Отменить ожидание комнаты'));
  assert(!buttonNamed('Создать комнату') && !buttonNamed('Войти в приватную'));
  return {nativeFields: {commands: commands.map(({method, params}) => ({method, params})), typedFields: 4}};
}

async function nativeSliders() {
  await nativeStart(roomState());
  const size = () => nativeInputs('SliderField').find(node => node.props.label === 'Размер окна');
  const volume = () => nativeInputs('SliderField').find(node => node.props.label === 'Громкость');
  assert(size() && volume(), 'size and volume do not share native SliderField');
  for (const control of [size(), volume()]) {
    assert.equal(control.props.step, 1); assert.equal(control.props.minimumDpadGranularity, 5);
    assert.equal(control.props.showValue, true); assert.equal(control.props.valueSuffix, '%');
  }
  assert.deepEqual([size().props.min, size().props.max, size().props.value], [30, 60, 42]);
  assert.deepEqual([volume().props.min, volume().props.max, volume().props.value], [0, 100, 60]);
  await flushAction(() => size().props.onChange(55));
  assert.equal(JSON.parse(storage.get('mda.roomWindow.layout')).size, .55);
  assert.equal(size().props.value, 55);
  for (const value of [0, 100]) {
    await chooseVolume(value);
    assert.equal(commands.at(-1).method, 'room.volume'); assert.equal(commands.at(-1).params.volume, value);
    await finishCommand(commands.at(-1), roomState('ROOM-A', value));
  }
  await flushAction(() => buttonNamed('Видео на весь экран').props.onClick());
  assert.equal(size().props.disabled, true, 'fullscreen no longer fences size');
  assert.equal(Boolean(volume().props.disabled), false, 'fullscreen incorrectly disables personal volume');
  await flushAction(() => buttonNamed('Окно поверх игры').props.onClick());
  assert.equal(size().props.disabled, false);
  return {nativeSliders: {size: size().props.value, volume: volume().props.value,
    maxActiveCommands, persistedSize: JSON.parse(storage.get('mda.roomWindow.layout')).size}};
}

async function nativeLatest() {
  await nativeStart(roomState());
  await chooseVolume(65); await chooseVolume(80); await chooseVolume(70);
  assert.equal(visibleVolume(), 70, 'held command snaps the controlled volume back to old status');
  assert.equal(commands.length, 1, 'slider burst starts overlapping physical RPCs');
  await publishRoom(roomState('ROOM-A', 60));
  assert.equal(visibleVolume(), 70, 'old periodic poll overwrites the newest slider intent');
  for (const count of [0, 2, 1]) await flushAction(() => root.update(pluginTree(count)));
  assert.equal(visibleVolume(), 70, 'QAM remount lost the shared pending volume');
  await finishCommand(commands[0], roomState('ROOM-A', 65));
  assert.equal(commands.length, 2, 'latest pending volume was lost or burst was not coalesced');
  assert.equal(commands[1].params.volume, 70);
  assert.equal(visibleVolume(), 70, 'old RPC ACK/poll rolled back the latest choice');
  assert.equal(maxActiveCommands, 1, 'more than one volume RPC was physically active');
  const status = load(path.join(sourceDirectory, 'status.ts'));
  let beforeAckPoll;
  await flushAction(() => {beforeAckPoll = status.refreshStatus();});
  const oldPoll = requests.shift();
  assert(oldPoll, 'pre-ACK poll was not physically pending');
  await flushAction(() => commands[1].resolve(true));
  assert.equal(visibleVolume(), 70, 'ACK removed preview while a pre-command poll was still held');
  await act(async () => {oldPoll.resolve(fullSnapshot(roomState('ROOM-A', 65))); await beforeAckPoll;});
  assert.equal(visibleVolume(), 70, 'pre-command poll ACK cleared the newest preview');
  assert.equal(requests.length, 1, 'final command did not request one fresh post-ACK state');
  await act(async () => {requests.shift().resolve(fullSnapshot(roomState('ROOM-A', 70)));});
  assert.equal(visibleVolume(), 70);
  await publishRoom(roomState('ROOM-A', 45));
  assert.equal(visibleVolume(), 45, 'settled optimistic overlay hides a later external volume update');
  return {nativeLatest: {volumes: commands.map(command => command.params.volume), maxActiveCommands}};
}

async function nativeFaultScope() {
  await nativeStart(roomState());
  await chooseVolume(75);
  await finishCommand(commands[0], roomState('ROOM-A', 60), true);
  assert.equal(visibleVolume(), 60, 'failed volume command never returns to actual service state');
  assert(/Не удалось изменить громкость|Действие не выполнено/.test(renderedText(root.root)), 'volume failure is hidden');
  await chooseVolume(80); await chooseVolume(90);
  assert.equal(commands.length, 2, 'retry must keep at most one latest deferred value');
  await publishRoom({inRoom: false, reserved: true, code: 'ROOM-A'});
  await publishRoom(roomState('ROOM-B', 20));
  assert.equal(visibleVolume(), 20, 'old room optimistic intent reached a different room');
  await finishCommand(commands[1], roomState('ROOM-B', 20));
  assert.equal(commands.length, 2, 'late ACK launched the retired room pending volume into room B');
  assert.equal(visibleVolume(), 20);
  assert(!/Не удалось изменить громкость|Действие не выполнено/.test(renderedText(root.root)), 'old room error leaked into the next room');
  await chooseVolume(30); await chooseVolume(35);
  assert.equal(commands.length, 3);
  await unmount();
  // The global module still owns the uncancellable call after every React
  // subscriber disappears. A fresh plugin generation cannot overlap it.
  await nativeStart(roomState('ROOM-C', 20));
  await chooseVolume(40);
  assert.equal(commands.length, 3, 'full remount forgot a still-physical volume RPC');
  assert.equal(visibleVolume(), 40, 'new plugin generation lost its own pending preview');
  await finishCommand(commands[2], roomState('ROOM-C', 20));
  assert.equal(commands.length, 4, 'retired ACK did not release the newest valid generation');
  assert.equal(commands[3].params.volume, 40);
  assert.equal(maxActiveCommands, 1, 'new plugin generation overlapped a retired physical call');
  await finishCommand(commands[3], roomState('ROOM-C', 40));
  await chooseVolume(50); await chooseVolume(55);
  assert.equal(commands.length, 5);
  await unmount();
  const before = commands.length;
  await finishCommand(commands[4], roomState('ROOM-C', 50));
  assert.equal(commands.length, before, 'late ACK admitted pending work after full plugin dismount');
  assert.equal(requests.length, 0, 'late ACK revived status polling after dismount');
  return {nativeFaultScope: {maxActiveCommands, commands: commands.map(c => c.params.volume)}};
}

async function scenario() {
  if (mode === 'native-fields') return nativeFields();
  if (mode === 'native-sliders') return nativeSliders();
  if (mode === 'native-latest') return nativeLatest();
  if (mode === 'native-fault-scope') return nativeFaultScope();
  if (mode === 'qam-layout') return qamLayout();
  if (mode === 'effect-order') return effectOrder();
  if (mode === 'stable') {
    await mountHost(urlA);
    assert.deepEqual(views.map(v => v.loads), [[urlA]], 'initial page never loaded');
    await updateHost(room(urlA));
    await updateHost({...room(urlA), visible: false});
    await updateHost(room(urlA));
    return {};
  }
  if (mode === 'rotate') {
    await mountHost(urlA);
    assert.deepEqual(views.map(v => v.loads), [[urlA]], 'initial page never loaded');
    await updateHost(room(urlB));
    return {};
  }
  assert.equal(mode, 'late-status');
  await mountPlugin();
  await answer(requests.shift(), urlA);
  assert.deepEqual(views.map(v => v.loads), [[urlA]], 'initial shared snapshot never loaded');
  const status = load(path.join(sourceDirectory, 'status.ts'));
  const oldPromise = status.refreshStatus();
  await Promise.resolve();
  assert.equal(requests.length, 1);
  const retired = requests.shift();
  await unmount();
  await mountPlugin();
  const beforeLateReply = summary();
  await act(async () => {retired.resolve(snapshot(urlLate)); await oldPromise;});
  const afterLateReply = summary();
  await answer(requests.shift(), urlB);
  return {beforeLateReply, afterLateReply};
}

(async () => {
  let result;
  try {result = await scenario();}
  finally {await unmount();}
  assert.equal(timers.size, 0, 'the host/store leaked timers after unmount');
  process.stdout.write(JSON.stringify({mode, shape, urlA, urlB, ...result, trace,
    views: summary(), remainingTimers: timers.size, reactVersion: React.version,
    origins: [...origins.values()],
    sourceSha256: crypto.createHash('sha256').update(fs.readFileSync(roomSource)).digest('hex')}));
})().catch(error => {console.error(error); process.exitCode = 1;});
