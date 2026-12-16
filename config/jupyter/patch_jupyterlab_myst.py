#!/usr/bin/env python3
"""Patch jupyterlab-myst 2.7.0 during Neurodesktop's from-source rebuild.

Applies two scoped fixes to the cloned ``jupyterlab-myst`` source tree before
TypeScript compilation and labextension bundling:

1. Backport upstream PR jupyter-book/jupyterlab-myst#301
   (``getDisplayFrontmatter``): stop rendering ``frontmatter.title`` as a
   duplicate H1 above the body when ``myst-transforms`` kept the original
   heading in the content (``content_includes_title === true``).
2. Restore JupyterLab 4.6 notebook and Markdown Preview navigation
   (jupyterlab/jupyterlab#18489, neurodesk/neurodesktop#1427):
   - Emit JupyterLab's ``data-jupyter-id`` on MyST headings and lifted
     frontmatter H1 titles while preserving MyST's own ``id`` and labels.
   - Intercept unmodified ``#fragment`` link clicks inside ``.myst`` widgets
     to resolve both ``data-jupyter-id`` (e.g. ``#1.-Overview-of-ProtoQC``)
     and MyST ``id`` targets (e.g. ``#id-1-overview-of-protoqc``), scrolling
     off-screen notebook cells into view via ``INotebookTracker`` first.

Every edit uses exact single-match anchors so a future upstream release that
incorporates these changes fails the image build loudly instead of silently
misapplying the patch.
"""

from __future__ import annotations

from pathlib import Path
import sys


PATCH_MARKER = "neurodesktop-myst-heading-navigation"

FRONTMATTER_TSX = f"""// {PATCH_MARKER}
import React from 'react';
import {{ FrontmatterBlock }} from '@myst-theme/frontmatter';
import {{ createHtmlId }} from 'myst-common';
import type {{ FrontmatterParts }} from 'myst-common';
import type {{ SiteAction, SiteExport }} from 'myst-config';
import type {{ PageFrontmatter }} from 'myst-frontmatter';
import {{ createJupyterHeaderId }} from './navigation';

export type Frontmatter = Omit<PageFrontmatter, 'parts' | 'downloads'> & {{
  parts?: FrontmatterParts;
  downloads?: SiteAction[];
  exports?: SiteExport[];
}};

/**
 * The frontmatter to show in the frontmatter block above the content.
 *
 * `getFrontmatter` from `myst-transforms`, called in `./myst`, copies the first
 * heading it finds into `title`, at any depth and anywhere in the document. It
 * removes that heading from the content only when it is a leading H1; otherwise
 * it sets `content_includes_title`. Showing `title` in that case renders the
 * heading a second time, always as an H1 whatever its original level.
 */
export function getDisplayFrontmatter(
  frontmatter: Frontmatter | undefined
): Frontmatter | undefined {{
  if (!frontmatter?.content_includes_title) {{
    return frontmatter;
  }}
  return {{ ...frontmatter, title: undefined }};
}}

/**
 * Render FrontmatterBlock and stamp JupyterLab-compatible heading identifiers
 * onto a lifted H1 title so the Table of Contents and fragment links can target
 * it.
 */
export function LabFrontmatterBlock({{
  frontmatter
}}: {{
  frontmatter: Frontmatter;
}}): React.JSX.Element {{
  const ref = React.useRef<HTMLDivElement>(null);

  React.useLayoutEffect(() => {{
    const title = frontmatter.title;
    if (!title || !ref.current) {{
      return;
    }}
    const heading = ref.current.querySelector('h1');
    if (!heading) {{
      return;
    }}
    const jupyterId = createJupyterHeaderId(title);
    if (jupyterId) {{
      heading.setAttribute('data-jupyter-id', jupyterId);
    }}
    if (!heading.id) {{
      const htmlId = createHtmlId(title);
      if (htmlId) {{
        heading.id = htmlId;
      }}
    }}
  }}, [frontmatter.title]);

  return (
    <div ref={{ref}} style={{{{ display: 'contents' }}}}>
      <FrontmatterBlock frontmatter={{frontmatter}} />
    </div>
  );
}}
"""

NAVIGATION_TS = f"""// {PATCH_MARKER}
import type {{ INotebookTracker, NotebookPanel }} from '@jupyterlab/notebook';
import {{ createHtmlId }} from 'myst-common';

const HEADING_SCROLL_OFFSET_PX = 6;
const MOUNT_POLL_MAX_FRAMES = 60;
const REALIGN_MAX_FRAMES = 8;
const SETTLE_QUIET_MS = 1000;
const SETTLE_MAX_MS = 5000;
const MAX_SETTLE_REALIGNS = 40;
const MAX_REMOUNT_ATTEMPTS = 3;
const MAX_CANDIDATE_CELLS = 3;
const MODIFIER_KEYS = new Set([
  'Shift',
  'Control',
  'Alt',
  'Meta',
  'CapsLock',
  'NumLock',
  'ScrollLock'
]);

function isUserTakeoverKey(ev: KeyboardEvent): boolean {{
  return Boolean(ev.key) && !MODIFIER_KEYS.has(ev.key);
}}

function cancelPendingWindowedScroll(
  panel: NotebookPanel,
  outer: HTMLElement | null | undefined,
  expectedIndex: number | null
): void {{
  const list = panel.content as any;
  if (!list) {{
    return;
  }}
  const matchesTarget =
    expectedIndex === null ||
    !Array.isArray(list._scrollToItem) ||
    list._scrollToItem[0] === expectedIndex;
  if (!matchesTarget) {{
    return;
  }}
  if (Array.isArray(list._scrollToItem)) {{
    list._scrollToItem = null;
  }}
  if (list._scrollUpdateWasRequested) {{
    list._scrollUpdateWasRequested = false;
    if (outer && list.viewModel && typeof outer.scrollTop === 'number') {{
      list.viewModel.scrollOffset = outer.scrollTop;
    }}
  }}
  if (typeof list._markProgrammaticScrollingDone === 'function') {{
    list._markProgrammaticScrollingDone();
  }} else if (list._isScrolling) {{
    try {{
      list._isScrolling.resolve?.();
    }} catch {{
      // Ignore already-settled promise delegates.
    }}
    list._isScrolling = null;
  }}
}}

type MatchPriority = 0 | 1 | 2 | 3;

let activeNotebookTracker: INotebookTracker | undefined;
let navigationGeneration = 0;
let activeSettleCleanup: (() => void) | null = null;

function clearActiveSettle(): void {{
  const cleanup = activeSettleCleanup;
  activeSettleCleanup = null;
  cleanup?.();
}}

export function registerNotebookTracker(tracker: INotebookTracker): void {{
  activeNotebookTracker = tracker;
}}

/**
 * Match @jupyterlab/rendermime's `renderMarkdown.createHeaderId`.
 */
export function createJupyterHeaderId(text: string): string {{
  return text.trim().replace(/ /g, '-');
}}

/**
 * Extract heading text from a MyST MDAST node while preserving `$...$` math
 * delimiters so `data-jupyter-id` matches JupyterLab's `renderMarkdown` and
 * Table of Contents heading lookup (which runs `replaceMath` before
 * `headerAnchors`).
 */
export function extractJupyterHeadingText(node: any): string {{
  if (!node) {{
    return '';
  }}
  if (Array.isArray(node)) {{
    return node.map(extractJupyterHeadingText).join('');
  }}
  if (node.type === 'inlineMath') {{
    return typeof node.value === 'string' ? `$${{node.value}}$` : '';
  }}
  if (node.type === 'math') {{
    return typeof node.value === 'string' ? `$$${{node.value}}$$` : '';
  }}
  if (node.type === 'break') {{
    return ' ';
  }}
  if (Array.isArray(node.children)) {{
    return node.children.map(extractJupyterHeadingText).join('');
  }}
  if (typeof node.value === 'string') {{
    return node.value;
  }}
  if (typeof node.alt === 'string') {{
    return node.alt;
  }}
  return '';
}}

function escapeCssString(value: string): string {{
  return value
    .replace(/\\\\/g, '\\\\\\\\')
    .replace(/"/g, '\\\\"')
    .replace(/\\n/g, '\\\\a ')
    .replace(/\\r/g, '\\\\d ')
    .replace(/\\f/g, '\\\\c ')
    .replace(/\\0/g, '\\\\0 ');
}}

function safeDecodeURIComponent(value: string): string {{
  try {{
    return decodeURIComponent(value);
  }} catch {{
    return value;
  }}
}}

function openEnclosingDetails(el: HTMLElement | null): void {{
  let current: HTMLElement | null = el;
  while (current) {{
    if (current.nodeName === 'DETAILS') {{
      (current as HTMLDetailsElement).open = true;
    }}
    current = current.parentElement;
  }}
}}

/**
 * Locate a heading or anchor target inside `container` using either
 * JupyterLab's `data-jupyter-id`, an exact `id`, or MyST's normalized HTML id.
 */
export function findFragmentTarget(
  container: ParentNode,
  rawFragment: string
): HTMLElement | null {{
  const fragment = rawFragment.replace(/^#/, '');
  if (!fragment) {{
    return null;
  }}
  const decoded = safeDecodeURIComponent(fragment);
  const candidates: string[] = [fragment];
  if (decoded !== fragment) {{
    candidates.push(decoded);
  }}
  const jupyterFromDecoded = createJupyterHeaderId(decoded);
  if (jupyterFromDecoded && !candidates.includes(jupyterFromDecoded)) {{
    candidates.push(jupyterFromDecoded);
  }}

  for (const candidate of candidates) {{
    const escaped = escapeCssString(candidate);
    const byJupyterId = container.querySelector<HTMLElement>(
      `[data-jupyter-id="${{escaped}}"]`
    );
    if (byJupyterId) {{
      return byJupyterId;
    }}
  }}

  for (const candidate of candidates) {{
    const escaped = escapeCssString(candidate);
    const byId = container.querySelector<HTMLElement>(`[id="${{escaped}}"]`);
    if (byId) {{
      return byId;
    }}
  }}

  const normalizedMystId = createHtmlId(decoded);
  if (normalizedMystId && !candidates.includes(normalizedMystId)) {{
    const escaped = escapeCssString(normalizedMystId);
    const byMystId = container.querySelector<HTMLElement>(`[id="${{escaped}}"]`);
    if (byMystId) {{
      return byMystId;
    }}
  }}

  return null;
}}

function classifyHeadingText(
  headingText: string,
  candidates: Set<string>,
  mystCandidate: string | undefined
): MatchPriority {{
  const trimmed = headingText.trim();
  if (!trimmed) {{
    return 0;
  }}
  const jupyterId = createJupyterHeaderId(trimmed);
  if (candidates.has(jupyterId) || candidates.has(trimmed)) {{
    return 2;
  }}
  const mystId = createHtmlId(trimmed);
  if (
    mystId &&
    (candidates.has(mystId) || (mystCandidate && mystId === mystCandidate))
  ) {{
    return 1;
  }}
  return 0;
}}

function classifyRawMarkdownCell(
  source: string,
  candidates: Set<string>,
  mystCandidate: string | undefined
): MatchPriority {{
  const lines = source.split(/\\r?\\n/);
  let inFence = false;
  let fenceChar = '';
  let fenceLen = 0;
  let best: MatchPriority = 0;

  for (let i = 0; i < lines.length; i++) {{
    const line = lines[i];
    const fenceMatch = line.match(/^\\s*(`{{3,}}|~{{3,}})/);
    if (fenceMatch) {{
      const token = fenceMatch[1];
      if (!inFence) {{
        inFence = true;
        fenceChar = token[0];
        fenceLen = token.length;
      }} else if (token[0] === fenceChar && token.length >= fenceLen) {{
        inFence = false;
      }}
      continue;
    }}
    if (inFence) {{
      continue;
    }}

    const targetMatch = line.match(/^ {{0,3}}\\(([^)]+)\\)=\\s*$/);
    if (targetMatch) {{
      const label = targetMatch[1].trim();
      const labelId = createHtmlId(label);
      if (
        candidates.has(label) ||
        (labelId &&
          (candidates.has(labelId) ||
            (mystCandidate && labelId === mystCandidate)))
      ) {{
        return 3;
      }}
    }}

    const htmlIdRegex = /\\bid=["']([^"']+)["']/gi;
    let htmlIdMatch: RegExpExecArray | null;
    while ((htmlIdMatch = htmlIdRegex.exec(line)) !== null) {{
      if (candidates.has(htmlIdMatch[1])) {{
        return 3;
      }}
    }}

    const atxMatch = line.match(/^ {{0,3}}#{{1,6}}\\s+(.+?)(?:\\s+#+\\s*)?$/);
    if (atxMatch) {{
      const priority = classifyHeadingText(atxMatch[1], candidates, mystCandidate);
      if (priority > best) {{
        best = priority;
      }}
      continue;
    }}

    if (i > 0 && /^ {{0,3}}(?:=+|-+)\\s*$/.test(line)) {{
      const prevLine = lines[i - 1].trim();
      if (prevLine && prevLine !== '---') {{
        const priority = classifyHeadingText(prevLine, candidates, mystCandidate);
        if (priority > best) {{
          best = priority;
        }}
      }}
    }}
  }}
  return best;
}}

async function findCandidateCellsForFragment(
  panel: NotebookPanel,
  rawFragment: string
): Promise<any[]> {{
  const fragment = rawFragment.replace(/^#/, '');
  const decoded = safeDecodeURIComponent(fragment);
  const candidates = new Set<string>([fragment, decoded]);
  const jupyterCandidate = createJupyterHeaderId(decoded);
  if (jupyterCandidate) {{
    candidates.add(jupyterCandidate);
  }}
  const mystCandidate = createHtmlId(decoded);
  if (mystCandidate) {{
    candidates.add(mystCandidate);
  }}

  const existing = findFragmentTarget(panel.node, rawFragment);
  const mountedCell = existing
    ? panel.content.widgets.find(cell => cell.node.contains(existing))
    : undefined;

  const explicitCells: any[] = [];
  const exactCells: any[] = [];
  const approxCells: any[] = [];
  const cells = panel.content.widgets;
  for (let i = 0; i < cells.length; i++) {{
    const cell = cells[i];
    if (cell.model.type !== 'markdown') {{
      continue;
    }}
    const source = cell.model.sharedModel.getSource();
    let priority: MatchPriority = classifyRawMarkdownCell(
      source,
      candidates,
      mystCandidate
    );
    if (priority < 2 && typeof cell.getHeadings === 'function') {{
      try {{
        const headings = await cell.getHeadings();
        for (const heading of headings) {{
          const headingPriority = classifyHeadingText(
            heading.text,
            candidates,
            mystCandidate
          );
          if (headingPriority > priority) {{
            priority = headingPriority;
          }}
          if (priority >= 2) {{
            break;
          }}
        }}
      }} catch {{
        // Keep raw source priority.
      }}
    }}
    if (priority === 3) {{
      explicitCells.push(cell);
    }} else if (priority === 2) {{
      exactCells.push(cell);
    }} else if (priority === 1) {{
      approxCells.push(cell);
    }}
  }}

  const ordered: any[] = [];
  const pushUnique = (cell: any) => {{
    if (cell && !ordered.includes(cell)) {{
      ordered.push(cell);
    }}
  }};
  for (const cell of explicitCells) {{
    pushUnique(cell);
  }}
  for (const cell of exactCells) {{
    pushUnique(cell);
  }}
  if (mountedCell && !approxCells.includes(mountedCell)) {{
    pushUnique(mountedCell);
  }}
  for (const cell of approxCells) {{
    pushUnique(cell);
  }}
  if (mountedCell) {{
    pushUnique(mountedCell);
  }}
  return ordered.slice(0, MAX_CANDIDATE_CELLS);
}}

function scrollTargetIntoView(
  el: HTMLElement,
  scrollContainer: HTMLElement | null
): void {{
  openEnclosingDetails(el);
  // In Firefox, descendants of an off-screen `content-visibility: auto` cell
  // have an empty rect and ignore `scrollIntoView` until the cell itself enters
  // the viewport.
  if (el.getBoundingClientRect().height === 0) {{
    const cellNode = el.closest('.jp-Cell');
    if (
      cellNode instanceof HTMLElement &&
      typeof cellNode.scrollIntoView === 'function'
    ) {{
      try {{
        cellNode.scrollIntoView({{ block: 'start', behavior: 'auto' }});
      }} catch {{
        cellNode.scrollIntoView(true);
      }}
    }}
  }}
  try {{
    el.scrollIntoView({{ block: 'start', behavior: 'auto' }});
  }} catch {{
    el.scrollIntoView(true);
  }}
  if (scrollContainer) {{
    const elTop = el.getBoundingClientRect().top;
    const containerTop = scrollContainer.getBoundingClientRect().top;
    if (Math.abs(elTop - containerTop) <= HEADING_SCROLL_OFFSET_PX) {{
      scrollContainer.scrollTop = Math.max(
        0,
        scrollContainer.scrollTop - HEADING_SCROLL_OFFSET_PX
      );
    }}
  }}
}}

function nextAnimationFrame(): Promise<void> {{
  if (typeof requestAnimationFrame === 'function') {{
    return new Promise(resolve => requestAnimationFrame(() => resolve()));
  }}
  return Promise.resolve();
}}

function updateUrlHash(win: Window | null | undefined, fragment: string): void {{
  try {{
    win?.history?.replaceState?.(undefined, '', `#${{fragment}}`);
  }} catch {{
    // Ignore history restrictions in sandboxed/embedded frames.
  }}
}}

async function waitForCellFragmentTarget(
  cell: any,
  panel: NotebookPanel,
  fragment: string,
  isCancelled: () => boolean
): Promise<HTMLElement | null> {{
  for (let frame = 0; frame <= MOUNT_POLL_MAX_FRAMES; frame++) {{
    if (isCancelled() || !panel.content.widgets.includes(cell)) {{
      return null;
    }}
    const target = findFragmentTarget(cell.node, fragment);
    if (target) {{
      return target;
    }}
    if (frame < MOUNT_POLL_MAX_FRAMES) {{
      await nextAnimationFrame();
    }}
  }}
  return null;
}}

function isTargetAligned(target: HTMLElement, outer: HTMLElement): boolean {{
  const targetRect = target.getBoundingClientRect();
  const outerRect = outer.getBoundingClientRect();
  if (typeof targetRect.height === 'number' && targetRect.height <= 0) {{
    const cellNode = target.closest('.jp-Cell');
    const cellRect = cellNode?.getBoundingClientRect();
    if (
      !cellRect ||
      (typeof cellRect.height === 'number' && cellRect.height <= 0)
    ) {{
      return false;
    }}
    const outerBottom =
      typeof outerRect.bottom === 'number' && outerRect.bottom > outerRect.top
        ? outerRect.bottom
        : outerRect.top + (outer.clientHeight || 0);
    const cellBottom =
      typeof cellRect.bottom === 'number' && cellRect.bottom > cellRect.top
        ? cellRect.bottom
        : cellRect.top + cellRect.height;
    if (
      outerBottom > outerRect.top &&
      (cellBottom <= outerRect.top || cellRect.top >= outerBottom)
    ) {{
      return false;
    }}
  }}
  const delta = targetRect.top - outerRect.top;
  if (Math.abs(delta - HEADING_SCROLL_OFFSET_PX) <= 16) {{
    return true;
  }}
  const atBottom =
    outer.scrollTop + outer.clientHeight >= outer.scrollHeight - 2;
  const maxVisibleDelta =
    outer.clientHeight > 0 ? Math.max(16, outer.clientHeight - 16) : Infinity;
  return atBottom && delta >= 0 && delta <= maxVisibleDelta;
}}

function hasPendingWindowingWork(
  panel: NotebookPanel,
  candidateCell: any
): boolean {{
  const widgets = panel.content.widgets;
  const targetIndex = widgets.indexOf(candidateCell);
  const limit = targetIndex >= 0 ? targetIndex : widgets.length - 1;
  for (let i = 0; i <= limit; i++) {{
    const cell = widgets[i] as any;
    if (typeof cell?.isPlaceholder === 'function' && cell.isPlaceholder()) {{
      return true;
    }}
  }}
  const viewport = (panel.content as any).viewportNode as
    | HTMLElement
    | undefined;
  return viewport?.dataset?.isScrolling === 'true';
}}

function watchTargetAlignment(
  panel: NotebookPanel,
  candidateCell: any,
  initialTarget: HTMLElement,
  fragment: string,
  outer: HTMLElement,
  ownerWindow: Window | null | undefined,
  generation: number
): void {{
  const ownerDoc = outer.ownerDocument;
  const viewport =
    ((panel.content as any).viewportNode as HTMLElement | undefined) ??
    outer.querySelector<HTMLElement>('.jp-WindowedPanel-viewport') ??
    undefined;
  const inner =
    viewport?.parentElement ??
    outer.querySelector<HTMLElement>('.jp-WindowedPanel-inner') ??
    undefined;
  const ResizeObserverCtor =
    (ownerWindow as any)?.ResizeObserver ??
    (typeof ResizeObserver === 'function' ? ResizeObserver : undefined);
  const MutationObserverCtor =
    (ownerWindow as any)?.MutationObserver ??
    (typeof MutationObserver === 'function' ? MutationObserver : undefined);

  // Skip the post-scroll settle watcher only for non-windowed containers
  // (e.g. minimal harnesses or panels without a WindowedList viewport/inner
  // wrapper and with no pending placeholder cells).
  if (!viewport && !inner && !hasPendingWindowingWork(panel, candidateCell)) {{
    return;
  }}

  const scheduleTimeout =
    ownerWindow?.setTimeout?.bind(ownerWindow) ?? setTimeout;
  const cancelTimeout =
    ownerWindow?.clearTimeout?.bind(ownerWindow) ?? clearTimeout;
  const scheduleRaf =
    ownerWindow?.requestAnimationFrame?.bind(ownerWindow) ??
    (typeof requestAnimationFrame === 'function'
      ? requestAnimationFrame
      : undefined);
  const cancelRaf =
    ownerWindow?.cancelAnimationFrame?.bind(ownerWindow) ??
    (typeof cancelAnimationFrame === 'function'
      ? cancelAnimationFrame
      : undefined);

  let disposed = false;
  let currentTarget = initialTarget;
  let scheduled = false;
  let pendingRafId: number | undefined;
  let realignCount = 0;
  let remountCount = 0;
  let remountInFlight = false;
  let pendingRemountIndex: number | null = null;
  let quietTimer: ReturnType<typeof setTimeout> | undefined;
  let maxTimer: ReturnType<typeof setTimeout> | undefined;
  let resizeObserver: ResizeObserver | undefined;
  let mutationObserver: MutationObserver | undefined;
  let panelVisibilityObserver: MutationObserver | undefined;

  const isPanelHidden = (): boolean =>
    Boolean((panel as any).isHidden) ||
    panel.node.classList.contains('lm-mod-hidden') ||
    panel.node.classList.contains('p-mod-hidden');

  const isStale = (): boolean =>
    disposed ||
    generation !== navigationGeneration ||
    Boolean((panel as any).isDisposed) ||
    isPanelHidden() ||
    !panel.node.isConnected;

  const stop = (): void => {{
    if (disposed) {{
      return;
    }}
    disposed = true;
    if (activeSettleCleanup === stop) {{
      activeSettleCleanup = null;
    }}
    if (remountInFlight) {{
      cancelPendingWindowedScroll(panel, outer, pendingRemountIndex);
    }}
    if (pendingRafId !== undefined) {{
      cancelRaf?.(pendingRafId);
      pendingRafId = undefined;
    }}
    scheduled = false;
    if (quietTimer !== undefined) {{
      cancelTimeout(quietTimer);
      quietTimer = undefined;
    }}
    if (maxTimer !== undefined) {{
      cancelTimeout(maxTimer);
      maxTimer = undefined;
    }}
    resizeObserver?.disconnect();
    mutationObserver?.disconnect();
    panelVisibilityObserver?.disconnect();
    (panel as any).disposed?.disconnect?.(stop);
    (panel.content as any).activeCellChanged?.disconnect?.(stop);
    outer.removeEventListener('wheel', stop);
    outer.removeEventListener('touchstart', stop);
    ownerDoc?.removeEventListener('pointerdown', stop, true);
    ownerDoc?.removeEventListener('mousedown', stop, true);
    ownerWindow?.removeEventListener('keydown', onKeyDown, true);
  }};

  const onKeyDown = (ev: KeyboardEvent): void => {{
    if (isUserTakeoverKey(ev)) {{
      stop();
    }}
  }};

  const armQuietTimer = (): void => {{
    if (disposed) {{
      return;
    }}
    if (quietTimer !== undefined) {{
      cancelTimeout(quietTimer);
    }}
    quietTimer = scheduleTimeout(() => {{
      quietTimer = undefined;
      if (isStale()) {{
        stop();
        return;
      }}
      if (!remountInFlight && !hasPendingWindowingWork(panel, candidateCell)) {{
        stop();
        return;
      }}
      if (!remountInFlight) {{
        scheduleCheck();
      }}
      armQuietTimer();
    }}, SETTLE_QUIET_MS);
  }};

  const runCheck = (): void => {{
    scheduled = false;
    if (isStale()) {{
      stop();
      return;
    }}
    if (remountInFlight) {{
      return;
    }}
    if (!currentTarget.isConnected) {{
      const refreshed = findFragmentTarget(candidateCell.node, fragment);
      if (refreshed && refreshed.isConnected) {{
        currentTarget = refreshed;
      }} else {{
        const idx = panel.content.widgets.indexOf(candidateCell);
        if (
          idx < 0 ||
          remountCount >= MAX_REMOUNT_ATTEMPTS ||
          realignCount >= MAX_SETTLE_REALIGNS
        ) {{
          stop();
          return;
        }}
        remountInFlight = true;
        pendingRemountIndex = idx;
        remountCount += 1;
        void (async () => {{
          try {{
            try {{
              await panel.content.scrollToItem(idx, 'start', 0);
            }} catch {{
              if (isStale()) {{
                return;
              }}
            }}
            if (isStale()) {{
              return;
            }}
            const remounted = await waitForCellFragmentTarget(
              candidateCell,
              panel,
              fragment,
              isStale
            );
            if (!remounted || isStale() || !remounted.isConnected) {{
              return;
            }}
            currentTarget = remounted;
            if (!isTargetAligned(currentTarget, outer)) {{
              if (realignCount >= MAX_SETTLE_REALIGNS) {{
                stop();
                return;
              }}
              realignCount += 1;
              scrollTargetIntoView(currentTarget, outer);
            }}
          }} finally {{
            remountInFlight = false;
            pendingRemountIndex = null;
            if (!isStale()) {{
              armQuietTimer();
            }}
          }}
        }})();
        return;
      }}
    }}

    if (!isTargetAligned(currentTarget, outer)) {{
      if (realignCount >= MAX_SETTLE_REALIGNS) {{
        stop();
        return;
      }}
      realignCount += 1;
      scrollTargetIntoView(currentTarget, outer);
      armQuietTimer();
    }}
  }};

  const scheduleCheck = (): void => {{
    if (disposed || scheduled) {{
      return;
    }}
    scheduled = true;
    if (scheduleRaf) {{
      pendingRafId = scheduleRaf(() => {{
        pendingRafId = undefined;
        runCheck();
      }});
    }} else {{
      void Promise.resolve().then(runCheck);
    }}
  }};

  activeSettleCleanup = stop;
  (panel as any).disposed?.connect?.(stop);
  (panel.content as any).activeCellChanged?.connect?.(stop);
  outer.addEventListener('wheel', stop, {{ passive: true }});
  outer.addEventListener('touchstart', stop, {{ passive: true }});
  ownerDoc?.addEventListener('pointerdown', stop, {{
    capture: true,
    passive: true
  }});
  ownerDoc?.addEventListener('mousedown', stop, {{
    capture: true,
    passive: true
  }});
  ownerWindow?.addEventListener('keydown', onKeyDown, {{
    capture: true,
    passive: true
  }});

  if (typeof ResizeObserverCtor === 'function') {{
    const observer: ResizeObserver = new ResizeObserverCtor(() => {{
      if (isStale()) {{
        stop();
        return;
      }}
      scheduleCheck();
      armQuietTimer();
    }});
    resizeObserver = observer;
    if (inner) {{
      observer.observe(inner);
    }}
    if (viewport && viewport !== inner) {{
      observer.observe(viewport);
    }}
  }}

  if (typeof MutationObserverCtor === 'function' && viewport) {{
    const observer: MutationObserver = new MutationObserverCtor(() => {{
      if (isStale()) {{
        stop();
        return;
      }}
      scheduleCheck();
      armQuietTimer();
    }});
    mutationObserver = observer;
    observer.observe(viewport, {{
      attributes: true,
      attributeFilter: ['style', 'data-is-scrolling']
    }});
  }}

  if (typeof MutationObserverCtor === 'function') {{
    const observer: MutationObserver = new MutationObserverCtor(
      (records: MutationRecord[]) => {{
        const sawHiddenClass = records.some(
          (record: MutationRecord) =>
            record.attributeName === 'class' &&
            Boolean(
              record.oldValue?.includes('lm-mod-hidden') ||
                record.oldValue?.includes('p-mod-hidden')
            )
        );
        if (sawHiddenClass || isStale()) {{
          stop();
        }}
      }}
    );
    panelVisibilityObserver = observer;
    observer.observe(panel.node, {{
      attributes: true,
      attributeFilter: ['class', 'style'],
      attributeOldValue: true
    }});
  }}

  if (!currentTarget.isConnected || !isTargetAligned(currentTarget, outer)) {{
    scheduleCheck();
  }}
  armQuietTimer();
  maxTimer = scheduleTimeout(stop, SETTLE_MAX_MS);
}}

/**
 * Scroll the active notebook (or Markdown/RISE document) to a `#fragment`
 * target, bringing off-screen or virtualized notebook cells into view first.
 */
export async function navigateToFragment(
  anchor: HTMLAnchorElement,
  rawFragment: string,
  options?: {{ updateHistory?: boolean }}
): Promise<boolean> {{
  const fragment = rawFragment.replace(/^#/, '');
  if (!fragment) {{
    return false;
  }}
  const generation = ++navigationGeneration;
  clearActiveSettle();

  const panel = activeNotebookTracker?.find(candidate =>
    candidate.node.contains(anchor)
  );
  if (panel) {{
    let userInteracted = false;
    let pendingScrollIndex: number | null = null;
    const outer = panel.content.outerNode;
    const ownerDoc = anchor.ownerDocument;
    const ownerWindow = ownerDoc?.defaultView;
    const onUserScroll = () => {{
      userInteracted = true;
      if (pendingScrollIndex !== null) {{
        cancelPendingWindowedScroll(panel, outer, pendingScrollIndex);
      }}
    }};
    const onKeyDown = (ev: KeyboardEvent) => {{
      if (isUserTakeoverKey(ev)) {{
        onUserScroll();
      }}
    }};
    outer?.addEventListener('wheel', onUserScroll, {{ passive: true }});
    outer?.addEventListener('touchstart', onUserScroll, {{ passive: true }});
    ownerDoc?.addEventListener('pointerdown', onUserScroll, {{
      capture: true,
      passive: true
    }});
    ownerDoc?.addEventListener('mousedown', onUserScroll, {{
      capture: true,
      passive: true
    }});
    ownerWindow?.addEventListener('keydown', onKeyDown, {{
      capture: true,
      passive: true
    }});

    const isCancelled = (): boolean =>
      generation !== navigationGeneration ||
      userInteracted ||
      Boolean((panel as any).isDisposed) ||
      Boolean((panel as any).isHidden) ||
      panel.node.classList.contains('lm-mod-hidden') ||
      panel.node.classList.contains('p-mod-hidden') ||
      !panel.node.isConnected;

    try {{
      const candidateCells = await findCandidateCellsForFragment(
        panel,
        fragment
      );
      for (const candidateCell of candidateCells) {{
        if (isCancelled()) {{
          return false;
        }}
        const currentIndex = panel.content.widgets.indexOf(candidateCell);
        if (currentIndex < 0) {{
          continue;
        }}
        pendingScrollIndex = currentIndex;
        try {{
          await panel.content.scrollToItem(currentIndex, 'start', 0);
        }} catch {{
          // WindowedList rejects when JupyterLab's own focus/active-cell scroll
          // collides with our click; abort only if this navigation was actually
          // cancelled by a newer click, user scroll, or panel disposal.
          if (isCancelled()) {{
            return false;
          }}
        }} finally {{
          pendingScrollIndex = null;
        }}
        if (isCancelled()) {{
          return false;
        }}
        const target =
          (await waitForCellFragmentTarget(
            candidateCell,
            panel,
            fragment,
            isCancelled
          )) ??
          (!isCancelled() ? findFragmentTarget(panel.node, fragment) : null);
        if (!target || isCancelled() || !target.isConnected) {{
          if (isCancelled()) {{
            return false;
          }}
          continue;
        }}
        const targetCell =
          panel.content.widgets.find(cell => cell.node.contains(target)) ??
          candidateCell;

        scrollTargetIntoView(target, outer);
        if (options?.updateHistory) {{
          updateUrlHash(ownerWindow, fragment);
        }}
        // Re-align while content-visibility / ResizeObserver settles
        // intervening cells, stopping on stability, container bottom, or
        // user takeover / newer navigation.
        let currentTarget = target;
        let stableFrames = 0;
        for (let frame = 0; frame < REALIGN_MAX_FRAMES; frame++) {{
          await nextAnimationFrame();
          if (isCancelled()) {{
            return true;
          }}
          if (!currentTarget.isConnected) {{
            const refreshed = findFragmentTarget(targetCell.node, fragment);
            if (!refreshed || !refreshed.isConnected) {{
              break;
            }}
            currentTarget = refreshed;
          }}
          if (isTargetAligned(currentTarget, outer)) {{
            stableFrames += 1;
            if (stableFrames >= 2) {{
              break;
            }}
          }} else {{
            stableFrames = 0;
            scrollTargetIntoView(currentTarget, outer);
          }}
        }}
        if (!isCancelled() && outer) {{
          watchTargetAlignment(
            panel,
            targetCell,
            currentTarget,
            fragment,
            outer,
            ownerWindow,
            generation
          );
        }}
        return true;
      }}
    }} finally {{
      outer?.removeEventListener('wheel', onUserScroll);
      outer?.removeEventListener('touchstart', onUserScroll);
      ownerDoc?.removeEventListener('pointerdown', onUserScroll, true);
      ownerDoc?.removeEventListener('mousedown', onUserScroll, true);
      ownerWindow?.removeEventListener('keydown', onKeyDown, true);
    }}
  }}

  if (generation !== navigationGeneration || !anchor.isConnected) {{
    return false;
  }}
  const scope =
    anchor.closest('.jp-NotebookPanel, .jp-MarkdownViewer, .reveal') ??
    anchor.ownerDocument;
  const target = findFragmentTarget(scope, fragment);
  if (!target) {{
    console.debug('jupyterlab-myst: fragment target not found:', fragment);
    return false;
  }}
  scrollTargetIntoView(target, null);
  if (options?.updateHistory) {{
    updateUrlHash(anchor.ownerDocument?.defaultView, fragment);
  }}
  return true;
}}

/**
 * Capture-phase click handler for `#fragment` links rendered inside a MyST
 * widget (both `linkFactory` links, `CrossReferenceHover` anchors, and
 * heading `¶` permalinks so permalinks stay scoped to the active notebook).
 */
export function handleMystFragmentClick(event: MouseEvent): void {{
  if (
    event.defaultPrevented ||
    event.button !== 0 ||
    event.metaKey ||
    event.ctrlKey ||
    event.shiftKey ||
    event.altKey
  ) {{
    return;
  }}
  const rawTarget = event.target;
  if (!(rawTarget instanceof Element)) {{
    return;
  }}
  const anchor = rawTarget.closest('a[href^="#"]');
  if (!(anchor instanceof HTMLAnchorElement)) {{
    return;
  }}
  if (anchor.hasAttribute('download')) {{
    return;
  }}
  const href = anchor.getAttribute('href') || '';
  if (href.length <= 1 || !href.startsWith('#')) {{
    return;
  }}
  const ariaLabel = anchor.getAttribute('aria-label') || '';
  const isPermalink = ariaLabel.startsWith('Link to this ');
  event.preventDefault();
  event.stopPropagation();
  void navigateToFragment(anchor, href.slice(1), {{
    updateHistory: isPermalink
  }});
}}
"""

WIDGET_IMPORTS_BEFORE = """import { FrontmatterBlock } from '@myst-theme/frontmatter';
import { ISanitizer, VDomModel, VDomRenderer } from '@jupyterlab/apputils';
import { IRenderMimeRegistry } from '@jupyterlab/rendermime';
import { References } from 'myst-common';
import type { FrontmatterParts } from 'myst-common';
import type { SiteAction, SiteExport } from 'myst-config';
import { PageFrontmatter } from 'myst-frontmatter';"""

WIDGET_IMPORTS_AFTER = f"""// {PATCH_MARKER}
import {{ ISanitizer, VDomModel, VDomRenderer }} from '@jupyterlab/apputils';
import {{ IRenderMimeRegistry }} from '@jupyterlab/rendermime';
import {{ References }} from 'myst-common';"""

WIDGET_LINK_IMPORT_BEFORE = "import { linkFactory } from './transforms';\n"
WIDGET_LINK_IMPORT_AFTER = (
    "import { linkFactory } from './transforms';\n"
    "import {\n"
    "  Frontmatter,\n"
    "  getDisplayFrontmatter,\n"
    "  LabFrontmatterBlock\n"
    "} from './frontmatter';\n"
    "import { handleMystFragmentClick } from './navigation';\n"
)

WIDGET_TYPE_BEFORE = """type Frontmatter = Omit<PageFrontmatter, 'parts' | 'downloads'> & {
  parts?: FrontmatterParts;
  downloads?: SiteAction[];
  exports?: SiteExport[];
};

"""

WIDGET_LIFECYCLE_BEFORE = """  set trusted(value: boolean | undefined) {
    this._trusted = value;
    this.update();
  }

  protected render(): React.JSX.Element {"""

WIDGET_LIFECYCLE_AFTER = """  set trusted(value: boolean | undefined) {
    this._trusted = value;
    this.update();
  }

  protected onAfterAttach(msg: any): void {
    super.onAfterAttach(msg);
    this.node.addEventListener('click', handleMystFragmentClick, true);
  }

  protected onBeforeDetach(msg: any): void {
    this.node.removeEventListener('click', handleMystFragmentClick, true);
    super.onBeforeDetach(msg);
  }

  protected render(): React.JSX.Element {"""

WIDGET_RENDER_BEFORE = """    const { references, frontmatter, mdast, expressions } = this.model;

    return (
      <TaskItemControllerProvider controller={this._taskItemController}>
        <ThemeProvider
          theme={getJupyterTheme()}
          Link={linkFactory(this._resolver, this._linkHandler)}
          renderers={renderers}
          setTheme={setTheme}
        >
          <SanitizerProvider sanitizer={this._sanitizer}>
            <UserExpressionsProvider
              expressions={expressions}
              rendermime={this._rendermime}
              trusted={this._trusted}
            >
              <TabStateProvider>
                <ArticleProvider
                  kind={SourceFileKind.Article}
                  references={references}
                  frontmatter={frontmatter}
                >
                  {frontmatter && (
                    <FrontmatterBlock frontmatter={frontmatter} />
                  )}"""

WIDGET_RENDER_AFTER = """    const { references, frontmatter, mdast, expressions } = this.model;
    const displayFrontmatter = getDisplayFrontmatter(frontmatter);

    return (
      <TaskItemControllerProvider controller={this._taskItemController}>
        <ThemeProvider
          theme={getJupyterTheme()}
          Link={linkFactory(this._resolver, this._linkHandler)}
          renderers={renderers}
          setTheme={setTheme}
        >
          <SanitizerProvider sanitizer={this._sanitizer}>
            <UserExpressionsProvider
              expressions={expressions}
              rendermime={this._rendermime}
              trusted={this._trusted}
            >
              <TabStateProvider>
                <ArticleProvider
                  kind={SourceFileKind.Article}
                  references={references}
                  frontmatter={frontmatter}
                >
                  {displayFrontmatter && (
                    <LabFrontmatterBlock frontmatter={displayFrontmatter} />
                  )}"""

RENDERERS_BEFORE = """import { DEFAULT_RENDERERS } from 'myst-to-react';
import { MermaidNodeRenderer } from '@myst-theme/diagrams';
import { mergeRenderers } from '@myst-theme/providers';
import type { NodeRenderers } from '@myst-theme/providers';
import { InlineExpression, ListItem } from './components';
import { useSanitizer } from './providers';

const labRenderers: NodeRenderers = {
  mermaid: MermaidNodeRenderer,"""

RENDERERS_AFTER = f"""// {PATCH_MARKER}
import React from 'react';
import {{ DEFAULT_RENDERERS }} from 'myst-to-react';
import {{ MermaidNodeRenderer }} from '@myst-theme/diagrams';
import {{ mergeRenderers }} from '@myst-theme/providers';
import type {{ NodeRenderer, NodeRenderers }} from '@myst-theme/providers';
import {{ InlineExpression, ListItem }} from './components';
import {{ useSanitizer }} from './providers';
import {{
  createJupyterHeaderId,
  extractJupyterHeadingText
}} from './navigation';

const defaultHeadingRenderer: NodeRenderer =
  typeof DEFAULT_RENDERERS.heading === 'function'
    ? DEFAULT_RENDERERS.heading
    : DEFAULT_RENDERERS.heading.base;

const labRenderers: NodeRenderers = {{
  heading: props => {{
    const rendered = defaultHeadingRenderer(props);
    const jupyterId = createJupyterHeaderId(
      extractJupyterHeadingText(props.node.children)
    );
    if (React.isValidElement(rendered) && jupyterId) {{
      return React.cloneElement(rendered as React.ReactElement<any>, {{
        'data-jupyter-id': jupyterId
      }});
    }}
    return rendered;
  }},
  mermaid: MermaidNodeRenderer,"""

LINKS_BEFORE = """    React.useEffect(() => {
      if (!ref || !ref.current || !resolver) {
        return;
      }
      handleAnchor(ref.current, resolver, linkHandler);
    }, [ref, url]);
    return (
      <a href={url} ref={ref} className={props.className}>
        {props.children}
      </a>
    );"""

LINKS_AFTER = f"""    // {PATCH_MARKER}
    const isFragmentLink = typeof url === 'string' && url.startsWith('#');
    React.useEffect(() => {{
      if (!ref || !ref.current) {{
        return;
      }}
      if (isFragmentLink) {{
        ref.current.target = '_self';
        return;
      }}
      if (!resolver) {{
        return;
      }}
      handleAnchor(ref.current, resolver, linkHandler);
    }}, [ref, url, isFragmentLink]);
    return (
      <a
        href={{url}}
        ref={{ref}}
        target={{isFragmentLink ? '_self' : undefined}}
        className={{props.className}}
      >
        {{props.children}}
      </a>
    );"""

INDEX_IMPORT_BEFORE = "import { mystMarkdownRendererFactory } from './mime';\n"
INDEX_IMPORT_AFTER = (
    f"// {PATCH_MARKER}\n"
    "import { mystMarkdownRendererFactory } from './mime';\n"
    "import { registerNotebookTracker } from './navigation';\n"
)

INDEX_ACTIVATE_BEFORE = """  activate: (app: JupyterFrontEnd, tracker: INotebookTracker) => {
    console.log('Using jupyterlab-myst:executor');"""

INDEX_ACTIVATE_AFTER = """  activate: (app: JupyterFrontEnd, tracker: INotebookTracker) => {
    console.log('Using jupyterlab-myst:executor');
    registerNotebookTracker(tracker);"""


def _replace_once(text: str, before: str, after: str, label: str) -> str:
    if text.count(before) != 1:
        raise ValueError(
            f"jupyterlab-myst anchor did not match exactly once ({label}); "
            "reassess the Neurodesktop MyST heading/navigation patch"
        )
    return text.replace(before, after, 1)


def patch_source_tree(repo_dir: Path) -> bool:
    """Apply the anchored heading and navigation patches to a MyST source checkout."""
    src_dir = Path(repo_dir) / "src"
    widget_path = src_dir / "widget.tsx"
    renderers_path = src_dir / "renderers.tsx"
    links_path = src_dir / "transforms" / "links.tsx"
    index_path = src_dir / "index.ts"
    frontmatter_path = src_dir / "frontmatter.tsx"
    upstream_frontmatter_ts = src_dir / "frontmatter.ts"
    navigation_path = src_dir / "navigation.ts"

    if upstream_frontmatter_ts.exists():
        raise ValueError(
            "upstream src/frontmatter.ts already exists; retire the PR #301 backport"
        )

    widget_text = widget_path.read_text(encoding="utf-8")
    renderers_text = renderers_path.read_text(encoding="utf-8")
    links_text = links_path.read_text(encoding="utf-8")
    index_text = index_path.read_text(encoding="utf-8")

    markers = [
        PATCH_MARKER in widget_text,
        PATCH_MARKER in renderers_text,
        PATCH_MARKER in links_text,
        PATCH_MARKER in index_text,
        frontmatter_path.exists()
        and PATCH_MARKER in frontmatter_path.read_text(encoding="utf-8"),
        navigation_path.exists()
        and PATCH_MARKER in navigation_path.read_text(encoding="utf-8"),
    ]
    if all(markers):
        return False
    if any(markers):
        raise ValueError(
            "jupyterlab-myst source tree is partially patched; expected clean upstream tree"
        )

    if frontmatter_path.exists() or navigation_path.exists():
        raise ValueError(
            "target MyST helper file already exists without Neurodesktop patch marker"
        )

    patched_widget = _replace_once(
        widget_text, WIDGET_IMPORTS_BEFORE, WIDGET_IMPORTS_AFTER, "widget.tsx imports"
    )
    patched_widget = _replace_once(
        patched_widget,
        WIDGET_LINK_IMPORT_BEFORE,
        WIDGET_LINK_IMPORT_AFTER,
        "widget.tsx linkFactory import",
    )
    patched_widget = _replace_once(
        patched_widget, WIDGET_TYPE_BEFORE, "", "widget.tsx Frontmatter type"
    )
    patched_widget = _replace_once(
        patched_widget,
        WIDGET_LIFECYCLE_BEFORE,
        WIDGET_LIFECYCLE_AFTER,
        "widget.tsx lifecycle hooks",
    )
    patched_widget = _replace_once(
        patched_widget,
        WIDGET_RENDER_BEFORE,
        WIDGET_RENDER_AFTER,
        "widget.tsx FrontmatterBlock render",
    )

    patched_renderers = _replace_once(
        renderers_text, RENDERERS_BEFORE, RENDERERS_AFTER, "renderers.tsx heading"
    )
    patched_links = _replace_once(
        links_text, LINKS_BEFORE, LINKS_AFTER, "transforms/links.tsx linkFactory"
    )
    patched_index = _replace_once(
        index_text, INDEX_IMPORT_BEFORE, INDEX_IMPORT_AFTER, "index.ts import"
    )
    patched_index = _replace_once(
        patched_index,
        INDEX_ACTIVATE_BEFORE,
        INDEX_ACTIVATE_AFTER,
        "index.ts executor activate",
    )

    # All anchors validated before writing any file.
    frontmatter_path.write_text(FRONTMATTER_TSX, encoding="utf-8")
    navigation_path.write_text(NAVIGATION_TS, encoding="utf-8")
    widget_path.write_text(patched_widget, encoding="utf-8")
    renderers_path.write_text(patched_renderers, encoding="utf-8")
    links_path.write_text(patched_links, encoding="utf-8")
    index_path.write_text(patched_index, encoding="utf-8")
    return True


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        print(f"Usage: {Path(sys.argv[0]).name} <myst-source-dir>", file=sys.stderr)
        return 2
    try:
        changed = patch_source_tree(Path(args[0]))
    except (OSError, ValueError) as exc:
        print(f"ERROR: failed to patch jupyterlab-myst: {exc}", file=sys.stderr)
        return 1

    state = "applied" if changed else "already present"
    print(f"jupyterlab-myst heading and navigation patch {state}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
