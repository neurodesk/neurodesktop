const assert = require('node:assert/strict');
const fs = require('node:fs');
const ts = require(process.env.NEURODESKTOP_LAUNCHER_TEST_NODE_MODULES + '/typescript');
const { JSDOM } = require(process.env.NEURODESKTOP_LAUNCHER_TEST_NODE_MODULES + '/jsdom');
const dom = new JSDOM('', { url: 'https://notebook.test/user/alice/lab' });

let state = 'stopped';
let startOk = true;
let retryOk = true;
let sessionOk = true;
let sessionGate = null;
const requests = [];
const panels = [];
const timers = new Map();
let nextTimerId = 1;

const fakeSetTimeout = (fn) => {
  const id = nextTimerId++;
  timers.set(id, fn);
  return id;
};
const fakeClearTimeout = (id) => {
  timers.delete(id);
};
const flushMicrotasks = async () => {
  for (let i = 0; i < 8; i++) await Promise.resolve();
};
const tickTimers = async () => {
  const pending = [...timers.entries()];
  timers.clear();
  for (const [, fn] of pending) fn();
  await flushMicrotasks();
};

const compiled = ts.transpileModule(fs.readFileSync(process.argv[2], 'utf8'), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2019 }
}).outputText;

const json = body => ({ ok: true, json: async () => body });

class Signal {
  constructor() { this.listeners = []; }
  connect(fn) { this.listeners.push(fn); }
  emit() { for (const fn of [...this.listeners]) fn(); }
}

const modules = {
  '@jupyterlab/application': {},
  '@jupyterlab/apputils': {
    MainAreaWidget: class {
      constructor({ content }) {
        this.content = content;
        this.title = {};
        this.isDisposed = false;
        this.disposed = new Signal();
      }
      dispose() {
        if (this.isDisposed) return;
        this.isDisposed = true;
        this.content.dispose();
        this.disposed.emit();
      }
    }
  },
  '@jupyterlab/coreutils': { URLExt: { join: (...parts) => parts.join('/').replace(/\/+/g, '/') } },
  '@jupyterlab/docmanager': { IDocumentManager: {} },
  '@jupyterlab/launcher': { ILauncher: {} },
  '@jupyterlab/services': { ServerConnection: {
    makeSettings: () => ({ baseUrl: '/user/alice/' }),
    makeRequest: async (url, init) => {
      requests.push([url, init.method ?? 'GET']);
      if (url.endsWith('neurodesk-t3-status')) return json({ state });
      if (url.endsWith('neurodesk-t3-start')) {
        if (startOk === true && state === 'stopped') state = 'starting';
        return startOk ? json({ state }) : { ok: false };
      }
      if (url.endsWith('neurodesk-t3-retry')) {
        if (retryOk && state === 'parked') state = 'starting';
        return retryOk ? json({ state }) : { ok: false };
      }
      if (url.endsWith('neurodesk-t3/_session')) {
        if (sessionGate) await sessionGate;
        return { ok: sessionOk };
      }
      return { ok: true };
    }
  } },
  '@jupyterlab/ui-components': { codeIcon: {} },
  '@lumino/widgets': {
    Widget: class {
      constructor({ node }) {
        this.node = node;
        this.isDisposed = false;
        this.disposed = new Signal();
      }
      dispose() {
        if (this.isDisposed) return;
        this.isDisposed = true;
        this.disposed.emit();
      }
    }
  },
  './workspaceLinks': { bindWorkspaceLinkFrame: () => () => {} },
  './t3Connect': { createConnectPanel: () => ({ id: 'neurodesk-t3-connect', isDisposed: false }) }
};

const exported = {};
new Function('exports', 'require', 'window', 'document', 'setTimeout', 'clearTimeout', compiled)(
  exported,
  name => {
    assert.ok(Object.hasOwn(modules, name), name);
    return modules[name];
  },
  dom.window,
  dom.window.document,
  fakeSetTimeout,
  fakeClearTimeout
);

const commands = new Map();
const launcherItems = [];
const activations = [];
exported.default.activate(
  {
    commands: { addCommand: (id, spec) => commands.set(id, spec) },
    shell: {
      add: panel => {
        panels.push(panel);
        dom.window.document.body.append(panel.content.node);
      },
      activateById: id => activations.push(id)
    }
  },
  { add: item => launcherItems.push(item) },
  {}
);

const open = () => commands.get('neurodesk-launcher:open-t3-code').execute();
const reset = () => {
  requests.length = 0;
  activations.length = 0;
  timers.clear();
  sessionGate = null;
  startOk = true;
  retryOk = true;
  sessionOk = true;
};

(async () => {
  assert.deepEqual(launcherItems.map(item => item.command), ['neurodesk-launcher:open-t3-code']);

  // 1. Cold start: double-clicking opens one panel synchronously, triggers one start,
  //    polls until ready, pairs once, and mounts one iframe.
  state = 'stopped';
  open();
  open();
  await flushMicrotasks();
  assert.equal(panels.length, 1, 'rapid double click must create only one panel');
  const firstPanel = panels[0];
  assert.deepEqual(requests, [
    ['/user/alice/neurodesk-t3-status', 'GET'],
    ['/user/alice/neurodesk-t3-start', 'POST']
  ]);
  assert.match(firstPanel.content.node.querySelector('[role=status]').textContent, /Starting scigent\.ai/);
  assert.equal(firstPanel.content.node.querySelector('iframe'), null);
  assert.equal(timers.size, 1);

  state = 'ready';
  await tickTimers();
  assert.deepEqual(requests.slice(-2), [
    ['/user/alice/neurodesk-t3-status', 'GET'],
    ['/user/alice/neurodesk-t3/_session', 'POST']
  ]);
  assert.equal(firstPanel.content.node.querySelectorAll('iframe[title="scigent.ai"]').length, 1);
  assert.equal(timers.size, 0, 'polling stops once iframe is mounted');

  // 2. Clicking launcher while panel is live and ready keeps the existing iframe untouched.
  reset();
  open();
  await flushMicrotasks();
  assert.deepEqual(requests, [['/user/alice/neurodesk-t3-status', 'GET']]);
  assert.equal(firstPanel.content.node.querySelectorAll('iframe[title="scigent.ai"]').length, 1);

  // 3. Surviving tab after pod restart: status is stopped -> unmounts stale iframe,
  //    starts sidecar, and mounts a fresh iframe when ready.
  reset();
  state = 'stopped';
  open();
  await flushMicrotasks();
  assert.equal(firstPanel.content.node.querySelector('iframe'), null);
  assert.deepEqual(requests, [
    ['/user/alice/neurodesk-t3-status', 'GET'],
    ['/user/alice/neurodesk-t3-status', 'GET'],
    ['/user/alice/neurodesk-t3-start', 'POST']
  ]);
  state = 'ready';
  await tickTimers();
  assert.equal(firstPanel.content.node.querySelectorAll('iframe[title="scigent.ai"]').length, 1);
  firstPanel.dispose();

  // 4. Parked sidecar shows Retry SciGent inline without auto-restarting; clicking Retry restarts.
  reset();
  state = 'parked';
  open();
  await flushMicrotasks();
  const parkedPanel = panels.at(-1);
  assert.deepEqual(requests, [['/user/alice/neurodesk-t3-status', 'GET']]);
  assert.equal(timers.size, 0, 'parked state stops polling until user retries');
  const retryButton = [...parkedPanel.content.node.querySelectorAll('button')]
    .find(button => button.textContent === 'Retry SciGent');
  assert.ok(retryButton && !retryButton.hidden, 'Retry SciGent button must be visible');
  assert.match(parkedPanel.content.node.querySelector('[role=status]').textContent,
    /kernels and terminals keep running/);

  retryOk = false;
  retryButton.click();
  await flushMicrotasks();
  assert.match(parkedPanel.content.node.querySelector('[role=status]').textContent,
    /Could not restart SciGent/);
  assert.equal(retryButton.hidden, false);

  retryOk = true;
  retryButton.click();
  await flushMicrotasks();
  assert.equal(requests.at(-1)[0], '/user/alice/neurodesk-t3-retry');
  assert.equal(retryButton.hidden, true);
  assert.equal(timers.size, 1);
  state = 'ready';
  await tickTimers();
  assert.equal(parkedPanel.content.node.querySelectorAll('iframe[title="scigent.ai"]').length, 1);
  parkedPanel.dispose();

  // 5. Disposing the panel while pairing is in flight cancels timers and mounts no iframe.
  reset();
  state = 'ready';
  let releaseSession;
  sessionGate = new Promise(resolve => { releaseSession = resolve; });
  open();
  await flushMicrotasks();
  const closingPanel = panels.at(-1);
  closingPanel.dispose();
  releaseSession();
  await flushMicrotasks();
  assert.equal(closingPanel.content.node.querySelector('iframe'), null);
  assert.equal(timers.size, 0);

  // 6. Persistent session pairing failures stop after a bounded retry budget
  //    and expose Check status (reopening recovers once pairing works again).
  reset();
  state = 'ready';
  sessionOk = false;
  open();
  await flushMicrotasks();
  const pairFailPanel = panels.at(-1);
  for (let i = 0; i < 10 && timers.size > 0; i++) {
    await tickTimers();
  }
  const sessionPosts = requests.filter(([url]) => url.endsWith('neurodesk-t3/_session'));
  assert.equal(sessionPosts.length, 6, 'pairing failures must stop at bounded retry cap');
  assert.equal(timers.size, 0, 'polling must stop once retry budget is exhausted');
  assert.match(pairFailPanel.content.node.querySelector('[role=status]').textContent,
    /Could not connect to scigent\.ai/);
  sessionOk = true;
  open();
  await flushMicrotasks();
  assert.equal(pairFailPanel.content.node.querySelectorAll('iframe[title="scigent.ai"]').length, 1,
    'reopening a stopped error panel must re-poll and mount the iframe');
  pairFailPanel.dispose();

  // 7. A transient `stopped` returned by POST /neurodesk-t3-start (during Connect restart)
  //    keeps polling instead of showing an unavailable error.
  reset();
  state = 'stopped';
  const origStartOk = startOk;
  startOk = 'stay-stopped';
  open();
  await flushMicrotasks();
  const restartPanel = panels.at(-1);
  assert.match(restartPanel.content.node.querySelector('[role=status]').textContent,
    /Starting scigent\.ai/);
  assert.equal(timers.size, 1, 'transient stopped during restart keeps polling');
  startOk = origStartOk;
  state = 'ready';
  await tickTimers();
  assert.equal(restartPanel.content.node.querySelectorAll('iframe[title="scigent.ai"]').length, 1);
  restartPanel.dispose();
})().catch(error => {
  console.error(error);
  process.exit(1);
});
