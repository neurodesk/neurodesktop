const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const ts = require(process.env.NEURODESKTOP_LAUNCHER_TEST_NODE_MODULES + '/typescript');
const { JSDOM } = require(process.env.NEURODESKTOP_LAUNCHER_TEST_NODE_MODULES + '/jsdom');

const srcDir = process.argv[2];
assert.ok(srcDir, 'Expected patched jupyterlab-myst src directory');

// Mirror myst-common's createHtmlId so we execute the real generated TypeScript
// without pulling the full MyST dependency tree into unit tests.
function createHtmlId(identifier) {
  if (!identifier) {
    return undefined;
  }
  return identifier
    .toLowerCase()
    .replace(/[^a-z0-9-]/g, '-')
    .replace(/^([0-9-])/, 'id-$1')
    .replace(/-[-]+/g, '-')
    .replace(/(?:^[-]+)|(?:[-]+$)/g, '');
}

let nextRafId = 1;
const rafQueue = new Map();
function requestAnimationFrameStub(cb) {
  const id = nextRafId++;
  rafQueue.set(id, cb);
  return id;
}
function cancelAnimationFrameStub(id) {
  rafQueue.delete(id);
}

async function flushMicrotasks() {
  for (let i = 0; i < 6; i++) {
    await new Promise(resolve => setImmediate(resolve));
  }
}

async function stepAnimationFrame() {
  await flushMicrotasks();
  const batch = Array.from(rafQueue.entries());
  rafQueue.clear();
  for (const [, cb] of batch) {
    cb(0);
  }
  await flushMicrotasks();
}

async function drainAnimationFrames(maxSteps = 80) {
  await flushMicrotasks();
  for (let i = 0; i < maxSteps && rafQueue.size > 0; i++) {
    await stepAnimationFrame();
  }
}

function loadTsModule(filePath, modules, win) {
  const source = fs.readFileSync(filePath, 'utf8');
  const compiled = ts.transpileModule(source, {
    compilerOptions: {
      module: ts.ModuleKind.CommonJS,
      target: ts.ScriptTarget.ES2019,
      jsx: ts.JsxEmit.React,
    },
  }).outputText;
  const exported = {};
  new Function(
    'exports',
    'require',
    'window',
    'document',
    'Element',
    'HTMLElement',
    'HTMLAnchorElement',
    'CSS',
    'requestAnimationFrame',
    'cancelAnimationFrame',
    compiled
  )(
    exported,
    name => {
      assert.ok(Object.hasOwn(modules, name), `Unexpected import: ${name}`);
      return modules[name];
    },
    win,
    win.document,
    win.Element,
    win.HTMLElement,
    win.HTMLAnchorElement,
    win.CSS,
    requestAnimationFrameStub,
    cancelAnimationFrameStub
  );
  return exported;
}

const dom = new JSDOM(
  `<!doctype html>
  <html><body>
    <div id="nb-a" class="jp-NotebookPanel">
      <div class="jp-WindowedPanel-outer">
        <div class="jp-Cell" data-cell="0">
          <div class="myst">
            <a id="link-jlab" href="#1.-Overview-of-ProtoQC"><span>Overview</span></a>
            <a id="link-encoded" href="#1.%20Overview%20of%20ProtoQC">Encoded</a>
            <a id="link-nodot" href="#1-Overview-of-ProtoQC">No dot</a>
            <a id="link-myst" href="#id-2-load-tools">MyST</a>
            <a id="link-offscreen" href="#7.-Next-steps">Offscreen</a>
            <a id="link-priority" href="#custom-target">Priority</a>
            <a id="link-realign" href="#8.-Shifting-Section">Realign</a>
            <a id="link-wheel" href="#9.-Wheel-Cancel">Wheel</a>
            <a id="link-reject" href="#10.-Rejected-Scroll">Reject</a>
            <a id="link-download" href="#1.-Overview-of-ProtoQC" download>Download</a>
            <a id="link-empty" href="#">Empty</a>
            <a id="link-external" href="https://example.org/#1.-Overview-of-ProtoQC">External</a>
          </div>
        </div>
        <div class="jp-Cell" data-cell="1">
          <details id="sec1-details">
            <summary>Details</summary>
            <h2 id="id-1-overview-of-protoqc" data-jupyter-id="1.-Overview-of-ProtoQC">1. Overview of ProtoQC</h2>
          </details>
        </div>
        <div class="jp-Cell" data-cell="2">
          <h2 id="id-2-load-tools" data-jupyter-id="2.-Load-tools">2. Load tools</h2>
        </div>
      </div>
    </div>
    <div id="nb-b" class="jp-NotebookPanel">
      <div class="jp-WindowedPanel-outer">
        <div class="jp-Cell" data-cell="0">
          <div class="myst">
            <h2 id="id-1-overview-of-protoqc" data-jupyter-id="1.-Overview-of-ProtoQC">
              1. Overview of ProtoQC
              <a id="link-permalink-b" href="#id-1-overview-of-protoqc" aria-label="Link to this Section">¶</a>
            </h2>
          </div>
        </div>
      </div>
    </div>
    <div id="fm-host"><h1><span> 1 </span>Notebook Title</h1></div>
  </body></html>`,
  { url: 'https://notebook.test/lab/tree/protoqc.ipynb' }
);

const navigation = loadTsModule(
  path.join(srcDir, 'navigation.ts'),
  { 'myst-common': { createHtmlId } },
  dom.window
);

let capturedLayoutEffect = null;
const fmHost = dom.window.document.getElementById('fm-host');
const reactStub = {
  createElement: () => null,
  useRef: () => ({ current: fmHost }),
  useLayoutEffect: fn => {
    capturedLayoutEffect = fn;
  },
};
const frontmatter = loadTsModule(
  path.join(srcDir, 'frontmatter.tsx'),
  {
    react: { ...reactStub, default: reactStub },
    '@myst-theme/frontmatter': { FrontmatterBlock: () => null },
    'myst-common': { createHtmlId },
    './navigation': navigation,
  },
  dom.window
);

// 1. getDisplayFrontmatter (PR #301 backport semantics)
assert.equal(frontmatter.getDisplayFrontmatter(undefined), undefined);
const orig = { title: 'Perturbation study', content_includes_title: true, date: '2026-10-02' };
const dropped = frontmatter.getDisplayFrontmatter(orig);
assert.equal(dropped.title, undefined);
assert.equal(dropped.date, '2026-10-02');
assert.equal(orig.title, 'Perturbation study', 'must not mutate input frontmatter');
assert.equal(
  frontmatter.getDisplayFrontmatter({ title: 'Notebook title', content_includes_title: false }).title,
  'Notebook title'
);
assert.equal(
  frontmatter.getDisplayFrontmatter({ title: 'Explicit title' }).title,
  'Explicit title'
);

// 1b. LabFrontmatterBlock stamps title-derived IDs without enumerator span text
frontmatter.LabFrontmatterBlock({ frontmatter: { title: 'Notebook Title' } });
assert.equal(typeof capturedLayoutEffect, 'function');
capturedLayoutEffect();
const fmH1 = fmHost.querySelector('h1');
assert.equal(fmH1.getAttribute('data-jupyter-id'), 'Notebook-Title');
assert.equal(fmH1.id, 'notebook-title');

// 2. extractJupyterHeadingText + createJupyterHeaderId match JupyterLab (including math)
assert.equal(
  navigation.createJupyterHeaderId('1. Overview of ProtoQC'),
  '1.-Overview-of-ProtoQC'
);
assert.equal(
  navigation.createJupyterHeaderId('  2. Load tools  '),
  '2.-Load-tools'
);
const mathHeadingChildren = [
  { type: 'text', value: 'Energy ' },
  { type: 'inlineMath', value: 'E=mc^2' },
  { type: 'text', value: ' and ' },
  { type: 'emphasis', children: [{ type: 'inlineCode', value: 'alpha' }] },
];
assert.equal(
  navigation.createJupyterHeaderId(navigation.extractJupyterHeadingText(mathHeadingChildren)),
  'Energy-$E=mc^2$-and-alpha'
);

// 3. findFragmentTarget resolves data-jupyter-id, URL-encoded, exact id, MyST fallback, and safe escaping
const nbA = dom.window.document.getElementById('nb-a');
const nbB = dom.window.document.getElementById('nb-b');
const h1A = nbA.querySelector('[data-cell="1"] h2');
const h2A = nbA.querySelector('[data-cell="2"] h2');
const h1B = nbB.querySelector('h2');

assert.equal(navigation.findFragmentTarget(nbA, '1.-Overview-of-ProtoQC'), h1A);
assert.equal(navigation.findFragmentTarget(nbA, '#1.%20Overview%20of%20ProtoQC'), h1A);
assert.equal(navigation.findFragmentTarget(nbA, '#1-Overview-of-ProtoQC'), h1A);
assert.equal(navigation.findFragmentTarget(nbA, '#id-2-load-tools'), h2A);
assert.equal(navigation.findFragmentTarget(nbA, '#"quoted\\heading"[0]'), null);
assert.equal(navigation.findFragmentTarget(nbA, '#%E0%A4%A'), null);
assert.notEqual(navigation.findFragmentTarget(nbA, '#1.-Overview-of-ProtoQC'), h1B);

// 4. Async scrolling, delayed full-windowing mount, priority, re-alignment, cancellation, permalink scoping
const scrolledElements = [];
const scrollToItemCalls = [];
const outerA = nbA.querySelector('.jp-WindowedPanel-outer');
outerA.getBoundingClientRect = () => ({ top: 100 });
outerA.scrollTop = 400;
Object.defineProperty(outerA, 'clientHeight', { value: 600, configurable: true });
Object.defineProperty(outerA, 'scrollHeight', { value: 2000, configurable: true });

const outerB = nbB.querySelector('.jp-WindowedPanel-outer');
outerB.getBoundingClientRect = () => ({ top: 100 });
outerB.scrollTop = 0;
Object.defineProperty(outerB, 'clientHeight', { value: 600, configurable: true });
Object.defineProperty(outerB, 'scrollHeight', { value: 1200, configurable: true });

for (const el of dom.window.document.querySelectorAll('h2, h3')) {
  el.getBoundingClientRect = () => ({ top: 106 });
  el.scrollIntoView = opts => scrolledElements.push({ panel: el.closest('.jp-NotebookPanel').id, id: el.id, opts });
}

// Cell 3: unmounted heading that mounts asynchronously 3 frames after scrollToItem (windowingMode: "full")
const offscreenCellNode = dom.window.document.createElement('div');
offscreenCellNode.className = 'jp-Cell';
const offscreenHeading = dom.window.document.createElement('h2');
offscreenHeading.id = 'id-7-next-steps';
offscreenHeading.setAttribute('data-jupyter-id', '7.-Next-steps');
offscreenHeading.getBoundingClientRect = () => ({ top: 106 });
offscreenHeading.scrollIntoView = opts => scrolledElements.push({ panel: 'nb-a', id: offscreenHeading.id, opts });

// Cell 4 (earlier MOUNTED approximate match) vs Cell 5 (later UNMOUNTED explicit (custom-target)= match)
const approxCellNode = dom.window.document.createElement('div');
approxCellNode.className = 'jp-Cell';
const approxHeading = dom.window.document.createElement('h2');
approxHeading.id = 'custom-target';
approxHeading.setAttribute('data-jupyter-id', 'Custom-target');
approxHeading.textContent = 'Custom target';
approxHeading.getBoundingClientRect = () => ({ top: 106 });
approxHeading.scrollIntoView = opts => scrolledElements.push({ panel: 'nb-a', id: 'approx-' + approxHeading.id, opts });
approxCellNode.appendChild(approxHeading);
outerA.appendChild(approxCellNode);

const explicitCellNode = dom.window.document.createElement('div');
explicitCellNode.className = 'jp-Cell';
const explicitHeading = dom.window.document.createElement('h2');
explicitHeading.id = 'custom-target';
explicitHeading.setAttribute('data-jupyter-id', 'Details');
explicitHeading.getBoundingClientRect = () => ({ top: 106 });
explicitHeading.scrollIntoView = opts => scrolledElements.push({ panel: 'nb-a', id: explicitHeading.id, opts });

// Cell 6: heading whose top shifts for 2 frames before settling (tests re-alignment loop)
const realignCellNode = dom.window.document.createElement('div');
realignCellNode.className = 'jp-Cell';
const realignHeading = dom.window.document.createElement('h2');
realignHeading.id = 'id-8-shifting-section';
realignHeading.setAttribute('data-jupyter-id', '8.-Shifting-Section');
let realignReads = 0;
realignHeading.getBoundingClientRect = () => {
  realignReads += 1;
  // First 3 reads report off-target position (content-visibility expanding), then settle at 106.
  return { top: realignReads <= 3 ? 320 : 106, height: 24 };
};
realignHeading.scrollIntoView = opts => scrolledElements.push({ panel: 'nb-a', id: realignHeading.id, opts });
realignCellNode.appendChild(realignHeading);
outerA.appendChild(realignCellNode);

// Cell 7: heading that keeps shifting so wheel event must stop re-alignment
const wheelCellNode = dom.window.document.createElement('div');
wheelCellNode.className = 'jp-Cell';
const wheelHeading = dom.window.document.createElement('h2');
wheelHeading.id = 'id-9-wheel-cancel';
wheelHeading.setAttribute('data-jupyter-id', '9.-Wheel-Cancel');
wheelHeading.getBoundingClientRect = () => ({ top: 350 });
wheelHeading.scrollIntoView = opts => scrolledElements.push({ panel: 'nb-a', id: wheelHeading.id, opts });
wheelCellNode.appendChild(wheelHeading);
outerA.appendChild(wheelCellNode);

// Cell 8: scrollToItem rejects (simulates superseded JupyterLab scroll)
const rejectCellNode = dom.window.document.createElement('div');
rejectCellNode.className = 'jp-Cell';
const rejectHeading = dom.window.document.createElement('h2');
rejectHeading.id = 'id-10-rejected-scroll';
rejectHeading.setAttribute('data-jupyter-id', '10.-Rejected-Scroll');
rejectHeading.getBoundingClientRect = () => ({ top: 106 });
rejectHeading.scrollIntoView = opts => scrolledElements.push({ panel: 'nb-a', id: rejectHeading.id, opts });
rejectCellNode.appendChild(rejectHeading);
outerA.appendChild(rejectCellNode);

const cellsA = [
  { node: nbA.querySelector('[data-cell="0"]'), model: { type: 'markdown', sharedModel: { getSource: () => '## TOC' } } },
  { node: nbA.querySelector('[data-cell="1"]'), model: { type: 'markdown', sharedModel: { getSource: () => '## 1. Overview of ProtoQC' } } },
  { node: nbA.querySelector('[data-cell="2"]'), model: { type: 'markdown', sharedModel: { getSource: () => '## 2. Load tools' } } },
  {
    node: offscreenCellNode,
    model: { type: 'markdown', sharedModel: { getSource: () => '## 7. Next steps\n\nBody.' } },
    getHeadings: async () => [{ text: '7. Next steps', level: 2 }],
  },
  {
    node: approxCellNode,
    model: { type: 'markdown', sharedModel: { getSource: () => '## Custom target' } },
    getHeadings: async () => [{ text: 'Custom target', level: 2 }],
  },
  {
    node: explicitCellNode,
    model: { type: 'markdown', sharedModel: { getSource: () => '(custom-target)=\n## Details' } },
    getHeadings: async () => [{ text: 'Details', level: 2 }],
  },
  {
    node: realignCellNode,
    model: { type: 'markdown', sharedModel: { getSource: () => '## 8. Shifting Section' } },
  },
  {
    node: wheelCellNode,
    model: { type: 'markdown', sharedModel: { getSource: () => '## 9. Wheel Cancel' } },
  },
  {
    node: rejectCellNode,
    model: { type: 'markdown', sharedModel: { getSource: () => '## 10. Rejected Scroll' } },
  },
];

let pendingMountFrames = 0;
const fakePanelA = {
  node: nbA,
  isDisposed: false,
  content: {
    widgets: cellsA,
    outerNode: outerA,
    scrollToItem: async (index, align, margin) => {
      scrollToItemCalls.push({ panel: 'nb-a', index, align, margin });
      if (index === 8) {
        throw new Error('Superseded scrollToItem');
      }
      if (index === 3 && !offscreenCellNode.contains(offscreenHeading)) {
        // Simulate windowingMode="full": source cell 0 unmounts while scrolling
        // away, and target cell 3 mounts its heading 3 animation frames later.
        cellsA[0].node.remove();
        pendingMountFrames = 3;
        outerA.appendChild(offscreenCellNode);
      }
      if (index === 5 && !explicitCellNode.contains(explicitHeading)) {
        explicitCellNode.appendChild(explicitHeading);
        outerA.appendChild(explicitCellNode);
      }
    },
  },
};

const fakePanelB = {
  node: nbB,
  isDisposed: false,
  content: {
    widgets: [
      { node: nbB.querySelector('[data-cell="0"]'), model: { type: 'markdown', sharedModel: { getSource: () => '## 1. Overview of ProtoQC' } } },
    ],
    outerNode: outerB,
    scrollToItem: async (index, align, margin) => {
      scrollToItemCalls.push({ panel: 'nb-b', index, align, margin });
    },
  },
};

navigation.registerNotebookTracker({
  find: predicate => [fakePanelA, fakePanelB].find(predicate),
});

const mystRootA = nbA.querySelector('.myst');
const mystRootB = nbB.querySelector('.myst');
mystRootA.addEventListener('click', navigation.handleMystFragmentClick, true);
mystRootB.addEventListener('click', navigation.handleMystFragmentClick, true);

function fireClick(root, selector, eventInit = {}) {
  const target = root.querySelector(selector);
  let bubbleReached = false;
  const onBubble = event => {
    bubbleReached = true;
    event.preventDefault();
  };
  root.addEventListener('click', onBubble, false);
  const ev = new dom.window.MouseEvent('click', {
    bubbles: true,
    cancelable: true,
    button: 0,
    ...eventInit,
  });
  target.dispatchEvent(ev);
  root.removeEventListener('click', onBubble, false);
  return { defaultPrevented: ev.defaultPrevented, bubbleReached };
}

(async () => {
  // Click inside nested span of #1.-Overview-of-ProtoQC -> opens enclosing <details>, scrolls cell 1 & heading
  const r1 = fireClick(mystRootA, '#link-jlab span');
  await drainAnimationFrames();
  assert.equal(r1.defaultPrevented, true);
  assert.equal(r1.bubbleReached, false, 'capture handler should claim fragment click');
  assert.equal(dom.window.document.getElementById('sec1-details').open, true);
  assert.deepEqual(scrollToItemCalls.at(-1), { panel: 'nb-a', index: 1, align: 'start', margin: 0 });
  assert.equal(scrolledElements.at(-1).id, 'id-1-overview-of-protoqc');

  // Off-screen unrendered cell (#7.-Next-steps) mounting 3 frames AFTER scrollToItem resolves
  const rOff = fireClick(mystRootA, '#link-offscreen');
  assert.equal(rOff.defaultPrevented, true);
  for (let i = 0; i < 6; i++) {
    await stepAnimationFrame();
    if (pendingMountFrames > 0) {
      pendingMountFrames -= 1;
      if (pendingMountFrames === 0) {
        offscreenCellNode.appendChild(offscreenHeading);
      }
    }
  }
  await drainAnimationFrames();
  assert.deepEqual(scrollToItemCalls.at(-1), { panel: 'nb-a', index: 3, align: 'start', margin: 0 });
  assert.equal(scrolledElements.at(-1).id, 'id-7-next-steps');
  // Re-attach cell 0 for subsequent link clicks
  outerA.insertBefore(cellsA[0].node, outerA.firstChild);

  // Explicit (custom-target)= in cell 5 wins over earlier approximate ## Custom target in cell 4
  fireClick(mystRootA, '#link-priority');
  await drainAnimationFrames();
  assert.deepEqual(scrollToItemCalls.at(-1), { panel: 'nb-a', index: 5, align: 'start', margin: 0 });
  assert.equal(scrolledElements.at(-1).id, 'custom-target');

  // Re-alignment loop retries while target.top is off-target, then stops after stabilizing
  const beforeRealign = scrolledElements.length;
  fireClick(mystRootA, '#link-realign');
  await drainAnimationFrames();
  const realignScrolls = scrolledElements.slice(beforeRealign).filter(e => e.id === 'id-8-shifting-section');
  assert.ok(realignScrolls.length >= 2, `expected re-alignment retries, got ${realignScrolls.length}`);

  // User wheel event cancels re-alignment immediately
  const beforeWheel = scrolledElements.length;
  fireClick(mystRootA, '#link-wheel');
  await flushMicrotasks();
  outerA.dispatchEvent(new dom.window.Event('wheel'));
  await drainAnimationFrames();
  const wheelScrolls = scrolledElements.slice(beforeWheel).filter(e => e.id === 'id-9-wheel-cancel');
  assert.equal(wheelScrolls.length, 1, 'wheel event should stop further re-alignment');

  // Transient WindowedList scrollToItem rejection (e.g. colliding with active-cell
  // focus scroll) still falls back to scrolling the target when not cancelled,
  // whereas a rejection accompanied by user scroll aborts without scrolling.
  const beforeTransientReject = scrolledElements.length;
  fireClick(mystRootA, '#link-reject');
  await drainAnimationFrames();
  assert.equal(scrolledElements.at(-1).id, 'id-10-rejected-scroll');
  assert.ok(scrolledElements.length > beforeTransientReject);

  const beforeCancelledReject = scrolledElements.length;
  fireClick(mystRootA, '#link-reject');
  outerA.dispatchEvent(new dom.window.Event('wheel'));
  await drainAnimationFrames();
  assert.equal(
    scrolledElements.length,
    beforeCancelledReject,
    'rejected scrollToItem after user scroll must not continue scrolling'
  );

  // Overlapping click supersedes earlier navigation's re-alignment
  const beforeOverlap = scrolledElements.length;
  fireClick(mystRootA, '#link-wheel');
  await stepAnimationFrame();
  fireClick(mystRootA, '#link-myst');
  await drainAnimationFrames();
  const overlapTail = scrolledElements.slice(beforeOverlap);
  assert.equal(overlapTail.at(-1).id, 'id-2-load-tools');

  // Permalink ¶ in notebook B stays scoped to notebook B and updates URL hash
  let replacedHash = null;
  dom.window.history.replaceState = (_state, _title, url) => {
    replacedHash = url;
  };
  const rPerm = fireClick(mystRootB, '#link-permalink-b');
  await drainAnimationFrames();
  assert.equal(rPerm.defaultPrevented, true);
  assert.equal(rPerm.bubbleReached, false);
  assert.equal(scrolledElements.at(-1).panel, 'nb-b');
  assert.equal(scrolledElements.at(-1).id, 'id-1-overview-of-protoqc');
  assert.equal(replacedHash, '#id-1-overview-of-protoqc');

  // Modified clicks, downloads, empty #, external links must NOT be intercepted
  const countBefore = scrollToItemCalls.length;
  for (const [sel, opts] of [
    ['#link-jlab', { ctrlKey: true }],
    ['#link-jlab', { metaKey: true }],
    ['#link-jlab', { shiftKey: true }],
    ['#link-jlab', { button: 1 }],
    ['#link-download', {}],
    ['#link-empty', {}],
    ['#link-external', {}],
  ]) {
    const res = fireClick(mystRootA, sel, opts);
    await drainAnimationFrames();
    assert.equal(res.bubbleReached, true, `Should not claim ${sel} ${JSON.stringify(opts)}`);
  }
  assert.equal(scrollToItemCalls.length, countBefore);

  // 5. Post-scroll windowed settle watcher: re-aligns across delayed
  // ResizeObserver / viewport transform shifts, recovers from temporary cell
  // eviction, and stops immediately on user pointerdown (e.g. ToC click).
  const resizeObservers = [];
  class FakeResizeObserver {
    constructor(cb) {
      this.cb = cb;
      this.targets = new Set();
      this.disconnected = false;
      resizeObservers.push(this);
    }
    observe(el) {
      this.targets.add(el);
    }
    disconnect() {
      this.disconnected = true;
      this.targets.clear();
    }
    trigger() {
      if (!this.disconnected) {
        this.cb([], this);
      }
    }
  }
  dom.window.ResizeObserver = FakeResizeObserver;

  const winInner = dom.window.document.createElement('div');
  winInner.className = 'jp-WindowedPanel-inner';
  const winViewport = dom.window.document.createElement('div');
  winViewport.className = 'jp-WindowedPanel-viewport';
  winInner.appendChild(winViewport);
  outerA.appendChild(winInner);

  const settleCellNode = dom.window.document.createElement('div');
  settleCellNode.className = 'jp-Cell';
  const settleHeading = dom.window.document.createElement('h3');
  settleHeading.id = 'far-multi-target';
  settleHeading.setAttribute('data-jupyter-id', 'Far-Multi-Target');
  let settleHeadingTop = 106;
  settleHeading.getBoundingClientRect = () => ({ top: settleHeadingTop, height: 20 });
  settleHeading.scrollIntoView = opts => {
    settleHeadingTop = 106;
    scrolledElements.push({ panel: 'nb-a', id: settleHeading.id, opts });
  };
  settleCellNode.appendChild(settleHeading);

  const linkSettle = dom.window.document.createElement('a');
  linkSettle.id = 'link-settle';
  linkSettle.href = '#Far-Multi-Target';
  linkSettle.textContent = 'Far Multi Target';
  mystRootA.appendChild(linkSettle);

  const settleIndex = cellsA.length;
  cellsA.push({
    node: settleCellNode,
    model: { type: 'markdown', sharedModel: { getSource: () => '### Far Multi Target' } },
    isPlaceholder: () => false,
  });
  fakePanelA.content.viewportNode = winViewport;
  const origScrollToItem = fakePanelA.content.scrollToItem;
  fakePanelA.content.scrollToItem = async (index, align, margin) => {
    if (index === settleIndex) {
      scrollToItemCalls.push({ panel: 'nb-a', index, align, margin });
      if (!winViewport.contains(settleCellNode)) {
        winViewport.appendChild(settleCellNode);
      }
      return;
    }
    return origScrollToItem(index, align, margin);
  };

  // Click link -> initially aligns, then delayed ResizeObserver shift moves heading
  // 770px above viewport (simulating idle placeholder measurement shrinking cells above)
  const beforeSettle = scrolledElements.length;
  fireClick(mystRootA, '#link-settle');
  await drainAnimationFrames();
  assert.equal(scrolledElements.slice(beforeSettle).filter(e => e.id === 'far-multi-target').length, 1);
  assert.ok(resizeObservers.length >= 1);
  const activeResizeObs = resizeObservers.at(-1);
  assert.equal(activeResizeObs.disconnected, false);

  settleHeadingTop = -670;
  activeResizeObs.trigger();
  await drainAnimationFrames();
  assert.equal(settleHeadingTop, 106, 'ResizeObserver shift must re-align target');
  assert.equal(scrolledElements.slice(beforeSettle).filter(e => e.id === 'far-multi-target').length, 2);

  // Viewport transform mutation (windowingMode="full" translateY shift) also re-aligns
  settleHeadingTop = -440;
  winViewport.style.transform = 'translateY(2001px)';
  await drainAnimationFrames();
  assert.equal(settleHeadingTop, 106, 'viewport transform mutation must re-align target');
  assert.equal(scrolledElements.slice(beforeSettle).filter(e => e.id === 'far-multi-target').length, 3);

  // Temporary cell eviction under full windowing triggers remount via scrollToItem
  const beforeRemountCalls = scrollToItemCalls.length;
  settleCellNode.remove();
  settleHeadingTop = 450;
  activeResizeObs.trigger();
  await drainAnimationFrames();
  assert.equal(scrollToItemCalls.length, beforeRemountCalls + 1, 'evicted cell must be remounted');
  assert.equal(scrollToItemCalls.at(-1).index, settleIndex);
  assert.equal(settleHeading.isConnected, true);
  assert.equal(settleHeadingTop, 106);

  // User pointerdown anywhere in document (e.g., ToC sidebar click) cancels watcher immediately
  const beforeUserCancel = scrolledElements.length;
  dom.window.document.body.dispatchEvent(new dom.window.Event('pointerdown', { bubbles: true }));
  assert.equal(activeResizeObs.disconnected, true, 'pointerdown must disconnect settle observers');
  settleHeadingTop = -500;
  winViewport.style.transform = 'translateY(1200px)';
  await drainAnimationFrames();
  assert.equal(
    scrolledElements.length,
    beforeUserCancel,
    'cancelled settle watcher must not fight subsequent layout changes'
  );

  // 6. Keyboard capture cancellation (including Lumino stopPropagation on document),
  // bare modifier keys ignored, and activeCellChanged / wheel / touchstart / mousedown
  dom.window.requestAnimationFrame = requestAnimationFrameStub;
  dom.window.cancelAnimationFrame = cancelAnimationFrameStub;

  function makeFakeSignal() {
    const slots = new Set();
    return {
      connect(fn) {
        slots.add(fn);
      },
      disconnect(fn) {
        slots.delete(fn);
      },
      emit(arg) {
        for (const fn of [...slots]) {
          fn(arg);
        }
      },
      size() {
        return slots.size;
      },
    };
  }
  const activeCellChangedSig = makeFakeSignal();
  const panelDisposedSig = makeFakeSignal();
  fakePanelA.content.activeCellChanged = activeCellChangedSig;
  fakePanelA.disposed = panelDisposedSig;

  // Simulate Lumino CommandRegistry.processKeydownEvent stopping propagation on document
  const luminoKeyHandler = ev => {
    if (ev.key === 'j' || ev.key === 'k' || ev.key === 'ArrowDown') {
      ev.stopPropagation();
    }
  };
  dom.window.document.addEventListener('keydown', luminoKeyHandler);
  try {
    fireClick(mystRootA, '#link-settle');
    await drainAnimationFrames();
    const keyObs = resizeObservers.at(-1);
    assert.equal(keyObs.disconnected, false);

    // Bare modifier key must NOT cancel the watcher
    dom.window.document.body.dispatchEvent(
      new dom.window.KeyboardEvent('keydown', { key: 'Shift', bubbles: true })
    );
    assert.equal(keyObs.disconnected, false, 'modifier-only keydown must not cancel watcher');

    // Lumino-intercepted `j` keydown must STILL cancel via window capture phase
    const beforeKeyScroll = scrolledElements.length;
    dom.window.document.body.dispatchEvent(
      new dom.window.KeyboardEvent('keydown', { key: 'j', bubbles: true })
    );
    assert.equal(keyObs.disconnected, true, 'window capture keydown must beat document stopPropagation');
    settleHeadingTop = -300;
    outerA.dispatchEvent(new dom.window.Event('scroll'));
    await drainAnimationFrames();
    assert.equal(scrolledElements.length, beforeKeyScroll, 'watcher must not pull back after j navigation');

    // activeCellChanged cancels watcher even without a keydown/pointer event
    fireClick(mystRootA, '#link-settle');
    await drainAnimationFrames();
    const activeCellObs = resizeObservers.at(-1);
    assert.equal(activeCellObs.disconnected, false);
    assert.equal(activeCellChangedSig.size(), 1);
    activeCellChangedSig.emit(null);
    assert.equal(activeCellObs.disconnected, true, 'activeCellChanged must stop watcher');
    assert.equal(activeCellChangedSig.size(), 0);

    // wheel, touchstart, and mousedown each cancel watcher cleanly
    for (const [targetNode, eventType] of [
      [outerA, 'wheel'],
      [outerA, 'touchstart'],
      [dom.window.document.body, 'mousedown'],
    ]) {
      fireClick(mystRootA, '#link-settle');
      await drainAnimationFrames();
      const obs = resizeObservers.at(-1);
      assert.equal(obs.disconnected, false);
      targetNode.dispatchEvent(new dom.window.Event(eventType, { bubbles: true }));
      assert.equal(obs.disconnected, true, `${eventType} must stop watcher`);
    }
  } finally {
    dom.window.document.removeEventListener('keydown', luminoKeyHandler);
  }

  // 7. In-flight remount scrollToItem cancelled by user wheel before _update() applies
  let resolveDeferredRemount = null;
  const fakeViewModel = { scrollOffset: 200 };
  fakePanelA.content.viewModel = fakeViewModel;
  const prevScrollToItem = fakePanelA.content.scrollToItem;
  let deferNextRemount = false;
  fakePanelA.content.scrollToItem = async (index, align, margin) => {
    if (index === settleIndex && deferNextRemount) {
      deferNextRemount = false;
      scrollToItemCalls.push({ panel: 'nb-a', index, align, margin });
      fakePanelA.content._scrollToItem = [index, align, margin, undefined];
      fakePanelA.content._scrollUpdateWasRequested = true;
      fakeViewModel.scrollOffset = 1800;
      let done = false;
      let resolvePromise;
      const p = new Promise(resolve => {
        resolvePromise = resolve;
      });
      fakePanelA.content._isScrolling = {
        resolve() {
          if (!done) {
            done = true;
            resolvePromise();
          }
        },
      };
      fakePanelA.content._markProgrammaticScrollingDone = () => {
        fakePanelA.content._isScrolling?.resolve();
        fakePanelA.content._isScrolling = null;
      };
      resolveDeferredRemount = () => {
        // Simulate WindowedList._update() applying scroll only if still requested
        if (fakePanelA.content._scrollUpdateWasRequested) {
          outerA.scrollTop = fakeViewModel.scrollOffset;
          fakePanelA.content._scrollUpdateWasRequested = false;
          fakePanelA.content._markProgrammaticScrollingDone();
        }
      };
      return p;
    }
    return prevScrollToItem(index, align, margin);
  };

  fireClick(mystRootA, '#link-settle');
  await drainAnimationFrames();
  const remountCancelObs = resizeObservers.at(-1);
  outerA.scrollTop = 320;
  settleCellNode.remove();
  settleHeadingTop = 450;
  deferNextRemount = true;
  remountCancelObs.trigger();
  await stepAnimationFrame();
  assert.equal(fakePanelA.content._scrollUpdateWasRequested, true);
  assert.deepEqual(fakePanelA.content._scrollToItem.slice(0, 3), [settleIndex, 'start', 0]);

  // User wheels while remount scrollToItem is in flight
  outerA.dispatchEvent(new dom.window.Event('wheel', { bubbles: true }));
  assert.equal(remountCancelObs.disconnected, true);
  assert.equal(fakePanelA.content._scrollToItem, null, 'cancel must clear WindowedList._scrollToItem');
  assert.equal(
    fakePanelA.content._scrollUpdateWasRequested,
    false,
    'cancel must invalidate pending WindowedList scroll update'
  );
  assert.equal(fakeViewModel.scrollOffset, 320, 'cancel must restore viewModel.scrollOffset');
  resolveDeferredRemount();
  await drainAnimationFrames();
  assert.equal(outerA.scrollTop, 320, 'deferred _update() must not move scrollTop after cancel');
  fakePanelA.content.scrollToItem = prevScrollToItem;

  // 8. Panel-wide fallback resolves owning cell instead of decoy candidateCell
  const decoyCellNode = dom.window.document.createElement('div');
  decoyCellNode.className = 'jp-Cell';
  const realFallbackCellNode = dom.window.document.createElement('div');
  realFallbackCellNode.className = 'jp-Cell';
  const realFallbackHeading = dom.window.document.createElement('h3');
  realFallbackHeading.id = 'panel-fallback-target';
  realFallbackHeading.setAttribute('data-jupyter-id', 'Panel-Fallback-Target');
  let fallbackHeadingTop = 106;
  realFallbackHeading.getBoundingClientRect = () => ({ top: fallbackHeadingTop, height: 20 });
  realFallbackHeading.scrollIntoView = opts => {
    fallbackHeadingTop = 106;
    scrolledElements.push({ panel: 'nb-a', id: realFallbackHeading.id, opts });
  };
  realFallbackCellNode.appendChild(realFallbackHeading);
  winViewport.appendChild(realFallbackCellNode);

  const decoyIndex = cellsA.length;
  cellsA.push({
    node: decoyCellNode,
    // Matches explicit id syntax in markdown source, but does NOT render the heading
    model: { type: 'markdown', sharedModel: { getSource: () => '<a id="Panel-Fallback-Target"></a>' } },
    isPlaceholder: () => false,
  });
  const realFallbackIndex = cellsA.length;
  cellsA.push({
    node: realFallbackCellNode,
    model: { type: 'markdown', sharedModel: { getSource: () => 'Other content' } },
    isPlaceholder: () => false,
  });
  const linkFallback = dom.window.document.createElement('a');
  linkFallback.id = 'link-fallback';
  linkFallback.href = '#Panel-Fallback-Target';
  mystRootA.appendChild(linkFallback);

  const prevScrollToItem2 = fakePanelA.content.scrollToItem;
  fakePanelA.content.scrollToItem = async (index, align, margin) => {
    if (index === decoyIndex || index === realFallbackIndex) {
      scrollToItemCalls.push({ panel: 'nb-a', index, align, margin });
      if (index === realFallbackIndex && !winViewport.contains(realFallbackCellNode)) {
        winViewport.appendChild(realFallbackCellNode);
      }
      return;
    }
    return prevScrollToItem2(index, align, margin);
  };

  fireClick(mystRootA, '#link-fallback');
  await drainAnimationFrames(100);
  const fallbackObs = resizeObservers.at(-1);
  assert.equal(fallbackObs.disconnected, false);
  // Evict realFallbackCellNode -> watcher MUST remount realFallbackIndex, NOT decoyIndex
  const beforeFallbackRemount = scrollToItemCalls.length;
  realFallbackCellNode.remove();
  fallbackHeadingTop = 400;
  fallbackObs.trigger();
  await drainAnimationFrames();
  assert.equal(scrollToItemCalls.length, beforeFallbackRemount + 1);
  assert.equal(
    scrollToItemCalls.at(-1).index,
    realFallbackIndex,
    'eviction after panel-wide fallback must remount target owning cell, not decoy candidateCell'
  );
  assert.equal(realFallbackHeading.isConnected, true);
  dom.window.document.body.dispatchEvent(new dom.window.Event('pointerdown', { bubbles: true }));
  fakePanelA.content.scrollToItem = prevScrollToItem2;

  // 9. Quick hide + reveal and panel disposal cancel queued rAF and observers immediately
  fireClick(mystRootA, '#link-settle');
  await drainAnimationFrames();
  const hideObs = resizeObservers.at(-1);
  assert.equal(hideObs.disconnected, false);
  // Queue a check, then hide and reveal in the same tick
  settleHeadingTop = -350;
  hideObs.trigger();
  assert.ok(rafQueue.size > 0, 'expected pending rAF');
  fakePanelA.node.classList.add('lm-mod-hidden');
  fakePanelA.node.classList.remove('lm-mod-hidden');
  await flushMicrotasks();
  assert.equal(hideObs.disconnected, true, 'same-tick hide+reveal must disconnect watcher');
  assert.equal(rafQueue.size, 0, 'stop() must cancel queued rAF');

  // Panel disposal signal immediately disconnects watcher
  fireClick(mystRootA, '#link-settle');
  await drainAnimationFrames();
  const disposeObs = resizeObservers.at(-1);
  assert.equal(disposeObs.disconnected, false);
  assert.equal(panelDisposedSig.size(), 1);
  panelDisposedSig.emit(null);
  assert.equal(disposeObs.disconnected, true, 'panel.disposed must disconnect watcher immediately');
  assert.equal(panelDisposedSig.size(), 0);

  // 10. Realign budget cap enforced across BOTH normal realign AND remount paths
  let forceDrift = false;
  const origSettleScroll = settleHeading.scrollIntoView;
  settleHeading.scrollIntoView = opts => {
    settleHeadingTop = forceDrift ? -300 : 106;
    scrolledElements.push({ panel: 'nb-a', id: settleHeading.id, opts });
  };
  fireClick(mystRootA, '#link-settle');
  await drainAnimationFrames();
  const capObs = resizeObservers.at(-1);
  const beforeCap = scrolledElements.length;
  forceDrift = true;
  // Exhaust all 40 realigns
  for (let i = 0; i < 40; i++) {
    settleHeadingTop = -300;
    capObs.trigger();
    await stepAnimationFrame();
  }
  assert.equal(
    scrolledElements.slice(beforeCap).filter(e => e.id === 'far-multi-target').length,
    40
  );
  // Now evict cell -> remount path MUST NOT perform a 41st realign
  const remountCallsBeforeCap = scrollToItemCalls.length;
  settleCellNode.remove();
  capObs.trigger();
  await drainAnimationFrames();
  assert.equal(capObs.disconnected, true, 'exhausted realign budget must stop watcher on remount');
  assert.equal(
    scrollToItemCalls.length,
    remountCallsBeforeCap,
    'exhausted realign budget must not start a remount'
  );
  assert.equal(
    scrolledElements.slice(beforeCap).filter(e => e.id === 'far-multi-target').length,
    40,
    'realign count must never exceed MAX_SETTLE_REALIGNS'
  );
  forceDrift = false;
  settleHeading.scrollIntoView = origSettleScroll;
  winViewport.appendChild(settleCellNode);
  settleHeadingTop = 106;

  // 11. Zero-height empty anchor inside a laid-out visible cell counts as aligned
  const emptyCellNode = dom.window.document.createElement('div');
  emptyCellNode.className = 'jp-Cell';
  emptyCellNode.getBoundingClientRect = () => ({ top: 100, bottom: 260, height: 160 });
  emptyCellNode.scrollIntoView = () => {};
  const emptyAnchor = dom.window.document.createElement('div');
  emptyAnchor.id = 'empty-block-anchor';
  emptyAnchor.getBoundingClientRect = () => ({ top: 106, bottom: 106, width: 400, height: 0 });
  let emptyScrollCount = 0;
  emptyAnchor.scrollIntoView = () => {
    emptyScrollCount += 1;
  };
  emptyCellNode.appendChild(emptyAnchor);
  winViewport.appendChild(emptyCellNode);
  const emptyIndex = cellsA.length;
  cellsA.push({
    node: emptyCellNode,
    model: { type: 'markdown', sharedModel: { getSource: () => '<div id="empty-block-anchor"></div>' } },
    isPlaceholder: () => false,
  });
  const linkEmptyAnchor = dom.window.document.createElement('a');
  linkEmptyAnchor.id = 'link-empty-anchor';
  linkEmptyAnchor.href = '#empty-block-anchor';
  mystRootA.appendChild(linkEmptyAnchor);

  const prevScrollToItem3 = fakePanelA.content.scrollToItem;
  fakePanelA.content.scrollToItem = async (index, align, margin) => {
    if (index === emptyIndex) {
      return;
    }
    return prevScrollToItem3(index, align, margin);
  };
  fireClick(mystRootA, '#link-empty-anchor');
  await drainAnimationFrames();
  const emptyObs = resizeObservers.at(-1);
  assert.equal(emptyScrollCount, 1, 'empty block anchor in visible cell must count as aligned on first check');
  emptyObs.trigger();
  await drainAnimationFrames();
  assert.equal(emptyScrollCount, 1, 'empty block anchor must not cause realignment loops');
  dom.window.document.body.dispatchEvent(new dom.window.Event('pointerdown', { bubbles: true }));
  fakePanelA.content.scrollToItem = prevScrollToItem3;

  // 12. Quiet timer (1000ms) and max timer (5000ms) stop watcher cleanly
  const fakeTimers = new Map();
  let nextTimerId = 1;
  const origSetTimeout = dom.window.setTimeout;
  const origClearTimeout = dom.window.clearTimeout;
  dom.window.setTimeout = (fn, delay) => {
    const id = nextTimerId++;
    fakeTimers.set(id, { fn, delay });
    return id;
  };
  dom.window.clearTimeout = id => {
    fakeTimers.delete(id);
  };
  try {
    // 12a: Quiet timer stops watcher when no placeholders are pending
    fireClick(mystRootA, '#link-settle');
    await drainAnimationFrames();
    const quietObs = resizeObservers.at(-1);
    assert.equal(quietObs.disconnected, false);
    const quietEntry = [...fakeTimers.entries()].find(([, t]) => t.delay === 1000);
    assert.ok(quietEntry, 'expected 1000ms quiet timer');
    fakeTimers.delete(quietEntry[0]);
    quietEntry[1].fn();
    assert.equal(quietObs.disconnected, true, 'quiet timer must stop watcher when aligned and settled');
    assert.equal(fakeTimers.size, 0, 'stopping watcher must clear max timer too');

    // 12b: Quiet timer stays alive while placeholder is pending; 5000ms max timer stops it
    const origIsPlaceholder = cellsA[settleIndex].isPlaceholder;
    cellsA[settleIndex].isPlaceholder = () => true;
    try {
      fireClick(mystRootA, '#link-settle');
      await drainAnimationFrames();
      const maxObs = resizeObservers.at(-1);
      assert.equal(maxObs.disconnected, false);
      const qEntry = [...fakeTimers.entries()].find(([, t]) => t.delay === 1000);
      assert.ok(qEntry, 'expected 1000ms quiet timer');
      fakeTimers.delete(qEntry[0]);
      qEntry[1].fn();
      assert.equal(maxObs.disconnected, false, 'quiet timer must keep watching while placeholders remain');

      const maxEntry = [...fakeTimers.entries()].find(([, t]) => t.delay === 5000);
      assert.ok(maxEntry, 'expected 5000ms max timer');
      fakeTimers.delete(maxEntry[0]);
      maxEntry[1].fn();
      assert.equal(maxObs.disconnected, true, '5000ms max timer must unconditionally stop watcher');
      assert.equal(fakeTimers.size, 0, 'max timer stop must clear re-armed quiet timer');
    } finally {
      cellsA[settleIndex].isPlaceholder = origIsPlaceholder;
    }
  } finally {
    dom.window.setTimeout = origSetTimeout;
    dom.window.clearTimeout = origClearTimeout;
  }

  dom.window.close();
})().catch(error => {
  console.error(error);
  process.exit(1);
});
