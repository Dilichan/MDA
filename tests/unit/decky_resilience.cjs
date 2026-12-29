// Execute actual TS modules and render their JSX. Only React/Steam hosting and
// clocks are controlled: state, subscriptions, callbacks and DTO are production.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const ts = require(process.argv[2]);
const directory = process.argv[3], mode = process.argv[4];
const dto = JSON.parse(fs.readFileSync(0, 'utf8'));
const modules = new Map(), roots = new Map(), fibers = new Map(), timers = new Map();
const requests = [], actions = [], calls = {created: 0, loads: [], destroyed: 0, visible: []};
const unhandled = [];
process.on('unhandledRejection', error => unhandled.push(error));
let issued = 0, inFlight = 0, maxInFlight = 0;
let currentFiber, nextTimer = 1, globalComponent, dirty = false, alive = true;
const same = (a, b) => Array.isArray(a) && Array.isArray(b) && a.length === b.length && a.every((v, i) => Object.is(v, b[i]));
let sequence = 0;
const identities = new WeakMap();
function identity(fn) { if (!identities.has(fn)) identities.set(fn, ++sequence); return identities.get(fn); }
function changed() { if (!dirty && alive) { dirty = true; queueMicrotask(render); } }
const react = {
  useState(initial) {
    const fiber = currentFiber, index = fiber.index++;
    if (!(index in fiber.slots)) fiber.slots[index] = typeof initial === 'function' ? initial() : initial;
    return [fiber.slots[index], next => {
      const value = typeof next === 'function' ? next(fiber.slots[index]) : next;
      if (!Object.is(value, fiber.slots[index])) { fiber.slots[index] = value; changed(); }
    }];
  },
  useRef(initial) {
    const fiber = currentFiber, index = fiber.index++;
    if (!(index in fiber.slots)) fiber.slots[index] = {current: initial};
    return fiber.slots[index];
  },
  useEffect(callback, deps) {
    const fiber = currentFiber, index = fiber.index++, old = fiber.effects[index];
    if (!old || !same(deps, old.deps)) fiber.pending.push(() => {
      old?.cleanup?.();
      fiber.effects[index] = {deps, cleanup: callback()};
    });
  },
};
const jsx = (type, props, key) => ({type, props: props || {}, key});
function ui(name) { const fn = () => {}; fn.uiName = name; return fn; }
const steam = {BrowserWindow: {innerWidth: 1280, innerHeight: 800}, CreateBrowserView() {
  calls.created++;
  return {LoadURL(url) {calls.loads.push(url);}, SetBounds() {},
    SetVisible(value) {calls.visible.push(value);}, Destroy() {calls.destroyed++;}};
}};
const window = {
  Router: {WindowStore: {GamepadUIMainWindowInstance: steam}},
  localStorage: {getItem() {return null;}, setItem() {}},
  setTimeout(fn, delay) {const id = nextTimer++; timers.set(id, {fn, delay, repeat: false}); return id;},
  clearTimeout(id) {timers.delete(id);},
  setInterval(fn, delay) {const id = nextTimer++; timers.set(id, {fn, delay, repeat: true}); return id;},
  clearInterval(id) {timers.delete(id);},
};
function load(name) {
  const filename = path.resolve(directory, name);
  if (modules.has(filename)) return modules.get(filename).exports;
  const module = {exports: {}}; modules.set(filename, module);
  const result = ts.transpileModule(fs.readFileSync(filename, 'utf8'), {compilerOptions: {
    module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX, target: ts.ScriptTarget.ES2020,
  }});
  vm.runInNewContext(result.outputText, {module, exports: module.exports, console, window,
    setTimeout: window.setTimeout, clearTimeout: window.clearTimeout,
    require(dependency) {
      if (dependency === 'react') return react;
      if (dependency === 'react/jsx-runtime') return {jsx, jsxs: jsx, Fragment: 'fragment'};
      if (dependency === 'react-icons/fa') return {FaUsers: ui('icon')};
      if (dependency === '@decky/ui') return {
        ButtonItem: ui('button'), PanelSection: ui('section'), PanelSectionRow: ui('row'),
        SliderField: ui('slider'), ToggleField: ui('toggle'), TextField: ui('textfield'),
        staticClasses: {Title: 'title'},
        findModuleChild() {}, getGamepadNavigationTrees() {return [];},
      };
      if (dependency === '@decky/api') return {
        definePlugin: fn => fn,
        routerHook: {addGlobalComponent(_name, component) {globalComponent = component;},
          removeGlobalComponent() {globalComponent = undefined;}},
        callable: method => (...args) => {
          if (method === 'call') {
            actions.push(args);
            return mode === 'action' ? Promise.reject(Error('owned command refusal')) : Promise.resolve(true);
          }
          issued++; inFlight++; maxInFlight = Math.max(maxInFlight, inFlight);
          return new Promise((resolve, reject) => requests.push({params: args[0] || {},
            resolve(value) {inFlight--; resolve(value);}, reject(error) {inFlight--; reject(error);}}));
        },
      };
      if (dependency.startsWith('./')) {
        const stem = dependency.slice(2);
        return load(fs.existsSync(path.join(directory, stem + '.ts')) ? stem + '.ts' : stem + '.tsx');
      }
      throw Error('Unexpected dependency: ' + dependency);
    },
  }, {filename});
  return module.exports;
}
function node(value, location, seen) {
  if (value == null || typeof value === 'boolean') return null;
  if (Array.isArray(value)) return value.map((child, i) => node(child, location + '/' + i, seen));
  if (typeof value !== 'object') return value;
  if (typeof value.type === 'function' && !value.type.uiName) {
    const key = location + ':' + identity(value.type);
    let fiber = fibers.get(key);
    if (!fiber) {fiber = {slots: [], effects: [], pending: [], index: 0}; fibers.set(key, fiber);}
    seen.add(key); fiber.index = 0;
    const before = currentFiber; currentFiber = fiber;
    const child = value.type(value.props); currentFiber = before;
    return node(child, key, seen);
  }
  return {...value, type: value.type.uiName || value.type,
    children: node(value.props.children, location + '/children', seen)};
}
function render() {
  dirty = false;
  const seen = new Set();
  for (const [name, root] of roots) root.tree = node(root.element, name, seen);
  for (const [key, fiber] of fibers) if (!seen.has(key)) {
    for (const effect of fiber.effects) effect?.cleanup?.(); fibers.delete(key);
  }
  for (const fiber of fibers.values()) for (const callback of fiber.pending.splice(0)) callback();
}
function mount(name, element) {roots.set(name, {element}); render();}
function unmount(name) {roots.delete(name); render();}
const flush = async () => {for (let i = 0; i < 8; i++) await new Promise(resolve => setImmediate(resolve));};
async function tick() {
  for (const [id, task] of [...timers]) {
    if (!timers.has(id)) continue;
    if (!task.repeat) timers.delete(id);
    task.fn();
  }
  await flush();
}
function resolvePending(value) {for (const request of requests.splice(0)) request.resolve(value);}
function text(value) {
  if (value == null || typeof value === 'boolean') return '';
  if (Array.isArray(value)) return value.map(text).join(' ');
  return typeof value === 'object' ? text(value.children) : String(value);
}
function all(value, predicate, found = []) {
  if (Array.isArray(value)) for (const child of value) all(child, predicate, found);
  else if (value && typeof value === 'object') {
    if (predicate(value)) found.push(value);
    all(value.children, predicate, found);
  }
  return found;
}
const snapshot = (url = 'http://127.0.0.1/room/one') => ({...dto,
  room: {...dto.room, playerUrl: url, visible: true,
    ...(mode === 'action' ? {inRoom: true, canControl: true, playing: false} : {})},
  paging: {downloads: {offset: 0, limit: 6, total: 24}, servers: {offset: 0, limit: 10, total: 35}, rooms: {offset: 0, limit: 20, total: 75}},
});
async function start() {
  const plugin = load('index.tsx').default();
  if (mode !== 'poll-panel') mount('host', jsx(globalComponent, {}));
  if (mode !== 'poll-host') mount('panel', plugin.content);
  await flush();
  return plugin;
}
async function run() {
  let plugin = await start();
  if (mode.startsWith('poll-')) {
    for (let i = 0; i < 10; i++) await tick();
    const whileHung = {calls: issued, maxInFlight};
    resolvePending({...dto, room: {}}); await flush();
    const intervals = [...timers.values()].map(timer => timer.delay);
    await tick(); const afterAnswer = issued;
    for (const request of requests.splice(0)) request.reject(Error('owned offline'));
    await flush(); await tick(); const afterFailure = issued;
    unmount('panel'); unmount('host'); plugin.onDismount(); await flush();
    const before = issued; await tick(); const afterCleanup = issued - before;
    resolvePending({...dto, room: {}}); await flush();
    assert.equal(unhandled.length, 0, 'status failure left an unhandled rejection');
    assert.equal(timers.size, 0, 'unmounted poller retained a timer');
    alive = false;
    process.stdout.write(JSON.stringify({intervals, whileHung, afterAnswer, afterFailure,
      maxInFlight, afterCleanup, unhandled: unhandled.map(String)}));
    return;
  }
  if (mode === 'offline') {
    for (const request of requests.splice(0)) request.reject(Error('owned initial service refusal'));
    await flush();
    assert(text(roots.get('panel').tree).includes('Нет связи'), 'offline QAM status was hidden');
    await tick(); resolvePending(snapshot()); await flush();
  } else {
    const count = requests.length;
    resolvePending(snapshot()); await flush();
    if (mode === 'sharing') assert.equal(count, 1, 'QAM and persistent host requested duplicate full snapshots');
  }
  assert.equal(calls.created, 1, 'host did not create one BrowserView');
  assert.equal(calls.loads.length, 1, 'host did not load the current room');
  if (mode === 'transient') {
    const before = {...calls};
    await tick(); resolvePending({error: 'owned transient reconnect'}); await flush();
    assert.equal(calls.destroyed, before.destroyed, 'transient {error} destroyed last-good BrowserView');
    assert.equal(calls.loads.length, 1, 'transient {error} recreated the decoder');
    assert.equal(calls.visible.at(-1), true, 'transient {error} hid last-good video');
    await tick(); resolvePending({...snapshot(), room: {}}); await flush();
    assert.equal(calls.destroyed, before.destroyed + 1, 'successful empty room did not clear old video');
  } else if (mode === 'labels') {
    const rendered = text(roots.get('panel').tree);
    for (const label of ['STATUS', 'STAGE', '43%', 'SPEED', 'ETA'])
      assert(rendered.includes(label), 'QAM JSX did not render task field ' + label);
  } else if (mode === 'action') {
    const button = all(roots.get('panel').tree,
      value => value.type === 'button' && text(value) === 'Играть')[0];
    assert(button, 'actual QAM room action was not rendered');
    const action = button.props.onClick(); await flush();
    resolvePending({error: 'owned offline'}); await action; await flush();
    assert(text(roots.get('panel').tree).includes('Нет связи'), 'action refresh failure was hidden');
    await tick(); resolvePending(snapshot()); await flush();
    assert(text(roots.get('panel').tree).includes('Действие не выполнено'), 'rejected QAM command was lost');
  } else if (mode === 'sharing') {
    await tick(); assert.equal(requests.length, 1, 'one poll interval issued more than one status');
    for (let i = 0; i < 10; i++) await tick();
    assert.equal(requests.length, 1, 'ticks queued more status calls behind a hung service');
    const stale = requests.shift();
    const sections = all(roots.get('panel').tree, value => value.type === 'section');
    for (const title of ['Комнаты', 'Серверы']) {
      const section = sections.find(value => String(value.props.title).startsWith(title));
      const next = all(section, value => value.type === 'button' && text(value) === 'Далее')[0];
      assert(next, 'missing accessible next-page control for ' + title);
      next.props.onClick();
    }
    await flush(); assert.equal(requests.length, 0, 'page change duplicated an in-flight status');
    stale.resolve(snapshot('http://127.0.0.1/room/stale-page')); await flush();
    assert.equal(calls.loads.length, 1, 'stale page result replaced last-good player');
    assert.equal(requests.length, 1, 'changed pages were not requested after in-flight reply');
    assert.equal(requests[0].params.roomsOffset, 20);
    assert.equal(requests[0].params.serversOffset, 10);
    const paged = snapshot();
    paged.paging.rooms.offset = 20;
    paged.paging.servers.offset = 10;
    resolvePending(paged); await flush();
    const pageText = text(roots.get('panel').tree);
    assert(pageText.includes('21–40') && pageText.includes('11–20'), 'rendered page counters did not follow the latest reply');
    if (dto.selectedServer?.id) assert(pageText.includes(dto.selectedServer.name), 'selected server disappeared on another page');
    unmount('panel'); await tick();
    assert.equal(requests.length, 1, 'closing QAM stopped or duplicated persistent host polling');
    const old = requests.shift();
    unmount('host'); plugin.onDismount(); await flush();
    const loads = calls.loads.length;
    plugin = await start();
    assert.equal(requests.length, 1, 'remount did not own exactly one new request');
    old.resolve(snapshot('http://127.0.0.1/room/stale-epoch')); await flush();
    assert.equal(calls.loads.length, loads, 'unmounted epoch modified the new plugin');
    resolvePending(snapshot('http://127.0.0.1/room/new-epoch')); await flush();
    assert.equal(calls.loads.at(-1), 'http://127.0.0.1/room/new-epoch');
  }
  unmount('panel'); unmount('host'); plugin.onDismount(); await flush();
  alive = false;
  assert.equal(fibers.size, 0, 'React host leaked mounted effects');
  assert.equal(timers.size, 0, 'unmounted plugin retained a timer');
  assert.equal(unhandled.length, 0, 'callback rejection was not handled');
}
run().catch(error => {console.error(error); process.exitCode = 1;});
