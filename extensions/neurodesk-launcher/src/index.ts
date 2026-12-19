import {
  JupyterFrontEnd,
  JupyterFrontEndPlugin
} from '@jupyterlab/application';

import workspaceLinksPlugin from './workspaceLinks';

import astraViewerPlugin from './astraViewer';
import t3CodePlugin from './t3Code';
import { applyWebappsAppearance } from './webappsAppearance';

import { Notification } from '@jupyterlab/apputils';

import { ILauncher } from '@jupyterlab/launcher';

import { LabIcon, notebookIcon } from '@jupyterlab/ui-components';

import { ServerConnection } from '@jupyterlab/services';

import { PageConfig, URLExt } from '@jupyterlab/coreutils';

interface ILauncherEntry {
  enabled: boolean;
  title: string;
  path_info: string;
  category: string;
  url?: string;
}

interface IServerProcess {
  name: string;
  launcher_entry: ILauncherEntry;
  new_browser_tab: boolean;
}

interface IServersInfoResponse {
  server_processes: IServerProcess[];
}

const GETTING_STARTED_BOOK_URL =
  'https://raw.githubusercontent.com/neurodesk/neurodeskedu/main/books';
const GETTING_STARTED_NOTEBOOK_URL = `${GETTING_STARTED_BOOK_URL}/tutorials/about_neurodesk/accessing_neurodesk_tools.ipynb`;
const GETTING_STARTED_DIRECTORY = 'neurodesk-getting-started';
const GETTING_STARTED_PATH = `${GETTING_STARTED_DIRECTORY}/accessing_neurodesk_tools.ipynb`;

const DONATION_URL = 'https://neurodesk.org/overview/donate/';
const DONATION_MESSAGE =
  'Neurodesk relies on your support. Please consider donating through https://neurodesk.org/overview/donate/ - Thank you!';
const SUPPORTER_MARKER_PATH = '.config/neurodesk_supporter';
const SUPPORTER_PAGE_CONFIG_OPTION = 'neurodeskSupporter';

const BYTES_PER_GB = 1024 ** 3;
const MEMORY_SEGMENT_REGEX =
  /(Mem:\s*)(\d+(?:\.\d+)?)(?:\s*\/\s*(\d+(?:\.\d+)?))?\s*(B|KB|MB|GB|TB)\b/;
const UNIT_TO_GB_FACTOR: Record<string, number> = {
  B: 1 / BYTES_PER_GB,
  KB: 1024 / BYTES_PER_GB,
  MB: (1024 ** 2) / BYTES_PER_GB,
  GB: 1,
  TB: 1024
};
const RESOURCE_USAGE_SELECTOR = '[title="Current resource usage"]';

function donationNotificationSuppressedFromPageConfig(): boolean {
  return (
    PageConfig.getOption(SUPPORTER_PAGE_CONFIG_OPTION).toLowerCase() === 'true'
  );
}

function isNotFound(error: unknown): boolean {
  return (
    error instanceof ServerConnection.ResponseError &&
    error.response.status === 404
  );
}

async function supporterMarkerExists(
  app: JupyterFrontEnd
): Promise<boolean> {
  try {
    const model = await app.serviceManager.contents.get(SUPPORTER_MARKER_PATH, {
      content: false
    });
    return model.type === 'file';
  } catch (error) {
    if (isNotFound(error)) {
      return false;
    }

    console.warn(
      'neurodesk-launcher: failed to check supporter marker file',
      error
    );
    return false;
  }
}

async function contentsExist(
  app: JupyterFrontEnd,
  path: string
): Promise<boolean> {
  try {
    await app.serviceManager.contents.get(path, { content: false });
    return true;
  } catch (error) {
    if (isNotFound(error)) {
      return false;
    }
    throw error;
  }
}

interface INotebookCell {
  cell_type: string;
  source: string | string[];
}

// The book resolves root-relative image paths such as /static/... against its
// books/ directory; a copy in the workspace would resolve them against the
// Jupyter server instead, so point them at the published book files.
function resolveBookImages(notebook: { cells: INotebookCell[] }): void {
  for (const cell of notebook.cells) {
    if (cell.cell_type !== 'markdown') {
      continue;
    }
    const source = Array.isArray(cell.source)
      ? cell.source.join('')
      : cell.source;
    cell.source = source
      .replace(/(!\[[^\]]*\]\()\/(?!\/)/g, `$1${GETTING_STARTED_BOOK_URL}/`)
      .replace(
        /(<img\b[^>]*\bsrc=["'])\/(?!\/)/gi,
        `$1${GETTING_STARTED_BOOK_URL}/`
      );
  }
}

// An existing copy holds the user's progress, so it is opened, never replaced.
async function openGettingStarted(app: JupyterFrontEnd): Promise<void> {
  const { contents } = app.serviceManager;
  if (!(await contentsExist(app, GETTING_STARTED_PATH))) {
    const response = await fetch(GETTING_STARTED_NOTEBOOK_URL);
    if (!response.ok) {
      throw new Error(
        `Downloading the tutorial failed with HTTP ${response.status}`
      );
    }
    const notebook = await response.json();
    resolveBookImages(notebook);
    if (!(await contentsExist(app, GETTING_STARTED_DIRECTORY))) {
      await contents.save(GETTING_STARTED_DIRECTORY, { type: 'directory' });
    }
    await contents.save(GETTING_STARTED_PATH, {
      type: 'notebook',
      format: 'json',
      content: notebook
    });
  }
  await app.commands.execute('docmanager:open', { path: GETTING_STARTED_PATH });
}

async function showDonationNotificationOnStartup(
  app: JupyterFrontEnd
): Promise<void> {
  if (typeof window === 'undefined') {
    return;
  }

  if (donationNotificationSuppressedFromPageConfig()) {
    return;
  }

  if (await supporterMarkerExists(app)) {
    return;
  }

  Notification.info(DONATION_MESSAGE, {
    autoClose: false,
    actions: [
      {
        label: 'Open donation page',
        caption: 'Open the Neurodesk donations page in a new tab.',
        displayType: 'link',
        callback: (_event: MouseEvent) => {
          window.open(DONATION_URL, '_blank', 'noopener,noreferrer');
        }
      }
    ]
  });
}

function normalizeMemorySegmentToGb(text: string): string {
  const match = text.match(MEMORY_SEGMENT_REGEX);
  if (!match) {
    return text;
  }

  const [fullMatch, prefix, currentRaw, limitRaw, unitRaw] = match;
  const factor = UNIT_TO_GB_FACTOR[unitRaw.toUpperCase()];
  if (!factor) {
    return text;
  }

  const current = Number.parseFloat(currentRaw);
  if (Number.isNaN(current)) {
    return text;
  }

  const currentGb = (current * factor).toFixed(2);
  let replacement = `${prefix}${currentGb} GB`;

  if (limitRaw !== undefined) {
    const limit = Number.parseFloat(limitRaw);
    if (!Number.isNaN(limit)) {
      replacement = `${prefix}${currentGb} / ${(limit * factor).toFixed(2)} GB`;
    }
  }

  return text.replace(fullMatch, replacement);
}

function updateResourceUsageElement(el: HTMLElement): void {
  const text = el.textContent;
  if (!text || !text.includes('Mem:')) {
    return;
  }

  const normalized = normalizeMemorySegmentToGb(text);
  if (normalized !== text) {
    el.textContent = normalized;
  }
}

function resourceUsageElementsFromNode(node: Node): HTMLElement[] {
  if (!(node instanceof Element)) {
    return [];
  }

  const elements: HTMLElement[] = [];
  if (node.matches(RESOURCE_USAGE_SELECTOR)) {
    elements.push(node as HTMLElement);
  }

  elements.push(
    ...Array.from(node.querySelectorAll<HTMLElement>(RESOURCE_USAGE_SELECTOR))
  );
  return elements;
}

function updateResourceUsageUnits(root: ParentNode = document): void {
  root
    .querySelectorAll<HTMLElement>(RESOURCE_USAGE_SELECTOR)
    .forEach(updateResourceUsageElement);
}

function resourceUsageNodeIsTargetOrInside(node: Node): boolean {
  if (node instanceof Element) {
    return (
      node.matches(RESOURCE_USAGE_SELECTOR) ||
      Boolean(node.closest(RESOURCE_USAGE_SELECTOR))
    );
  }

  const parent = node.parentElement;
  return parent ? Boolean(parent.closest(RESOURCE_USAGE_SELECTOR)) : false;
}

function startResourceUsageUnitOverride(): void {
  updateResourceUsageUnits();

  let resourceUsageFrame: number | null = null;
  const pendingElements = new Set<HTMLElement>();
  const scheduleResourceUsageUpdate = (elements: HTMLElement[]) => {
    elements.forEach(el => pendingElements.add(el));

    if (pendingElements.size === 0 || resourceUsageFrame !== null) {
      return;
    }

    resourceUsageFrame = requestAnimationFrame(() => {
      resourceUsageFrame = null;
      const elementsToUpdate = [...pendingElements];
      pendingElements.clear();
      elementsToUpdate.forEach(updateResourceUsageElement);
    });
  };

  const observer = new MutationObserver(mutationRecords => {
    const elements = new Set<HTMLElement>();

    for (const record of mutationRecords) {
      if (resourceUsageNodeIsTargetOrInside(record.target)) {
        const target =
          record.target instanceof Element
            ? record.target
            : record.target.parentElement;
        const resourceUsageElement =
          target?.closest<HTMLElement>(RESOURCE_USAGE_SELECTOR) ?? null;
        if (resourceUsageElement) {
          elements.add(resourceUsageElement);
        }
      }

      record.addedNodes.forEach(node => {
        resourceUsageElementsFromNode(node).forEach(el => elements.add(el));
      });
    }

    scheduleResourceUsageUpdate([...elements]);
  });

  observer.observe(document.body, {
    characterData: true,
    childList: true,
    subtree: true
  });
}

function escapeXmlAttribute(value: string): string {
  return value
    .replace(/&/g, '&amp;')
    .replace(/"/g, '&quot;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;');
}

function readBlobAsDataUrl(blob: Blob): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onerror = () =>
      reject(reader.error ?? new Error('Failed to read icon blob'));
    reader.onload = () => {
      if (typeof reader.result === 'string') {
        resolve(reader.result);
        return;
      }
      reject(new Error('Icon blob did not produce a data URL'));
    };
    reader.readAsDataURL(blob);
  });
}

function looksLikeRasterImage(blob: Blob, header: Uint8Array): boolean {
  if (blob.type.startsWith('image/')) {
    return true;
  }

  return (
    (header[0] === 0x89 &&
      header[1] === 0x50 &&
      header[2] === 0x4e &&
      header[3] === 0x47) ||
    (header[0] === 0xff && header[1] === 0xd8) ||
    (header[0] === 0x47 &&
      header[1] === 0x49 &&
      header[2] === 0x46) ||
    (header[0] === 0x52 &&
      header[1] === 0x49 &&
      header[2] === 0x46 &&
      header[3] === 0x46 &&
      header[8] === 0x57 &&
      header[9] === 0x45 &&
      header[10] === 0x42 &&
      header[11] === 0x50)
  );
}

function wrapRasterIconDataUrl(name: string, dataUrl: string): string {
  const background =
    name === 'sct'
      ? '<rect width="128" height="128" rx="16" fill="#111827"/>'
      : '';

  return `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 128 128" role="img" aria-label="${escapeXmlAttribute(name)} launcher icon">${background}<image href="${escapeXmlAttribute(dataUrl)}" x="8" y="8" width="112" height="112" preserveAspectRatio="xMidYMid meet"/></svg>`;
}

async function fetchIconSvgText(
  name: string,
  url: string,
  settings: ServerConnection.ISettings
): Promise<string | null> {
  try {
    const response = await ServerConnection.makeRequest(url, {}, settings);
    if (!response.ok) {
      return null;
    }

    const contentType = response.headers.get('content-type') ?? '';
    if (
      contentType.includes('svg') ||
      contentType.includes('xml') ||
      contentType.startsWith('text/')
    ) {
      const text = await response.text();
      return text.includes('<svg') ? text : null;
    }

    const blob = await response.blob();
    const header = new Uint8Array(await blob.slice(0, 16).arrayBuffer());

    if (looksLikeRasterImage(blob, header)) {
      const dataUrl = await readBlobAsDataUrl(blob);
      return wrapRasterIconDataUrl(name, dataUrl);
    }

    const text = await blob.text();
    if (text.includes('<svg')) {
      return text;
    }

    return null;
  } catch {
    return null;
  }
}

const iconSvgTextCache = new Map<string, Promise<string | null>>();

function fetchCachedIconSvgText(
  name: string,
  url: string,
  settings: ServerConnection.ISettings
): Promise<string | null> {
  const cached = iconSvgTextCache.get(url);
  if (cached) {
    return cached;
  }

  const request = fetchIconSvgText(name, url, settings);
  iconSvgTextCache.set(url, request);
  return request;
}

/**
 * Category ordering via CSS flexbox order property.
 * Lower numbers appear first. Categories not listed get order 100.
 */
const CATEGORY_ORDER: Record<string, number> = {
  'Neurodesk': 1,
  'Webapps': 2
};
const DEFAULT_ORDER = 100;

/** Categories to hide from the launcher. */
const HIDDEN_CATEGORIES = new Set(['HPC Tools']);

/**
 * Apply CSS order to launcher category sections, hide unwanted categories,
 * and override section-header icons where configured.
 * Uses flexbox order instead of DOM moves so React doesn't undo it.
 */
function applyLauncherOrder(): void {
  // DOM structure: .jp-Launcher-body > .jp-Launcher-content > .jp-Launcher-section
  document.querySelectorAll('.jp-Launcher-content').forEach(content => {
    const el = content as HTMLElement;
    el.style.display = 'flex';
    el.style.flexDirection = 'column';

    content.querySelectorAll(':scope > .jp-Launcher-section').forEach(child => {
      const section = child as HTMLElement;
      const titleEl = section.querySelector('.jp-Launcher-sectionTitle');
      const name = titleEl?.textContent?.trim() || '';

      if (HIDDEN_CATEGORIES.has(name)) {
        section.style.display = 'none';
        return;
      }

      section.style.order = String(CATEGORY_ORDER[name] ?? DEFAULT_ORDER);

      if (name === 'Webapps') {
        applyWebappsAppearance(section);
      }
    });
  });
}

function launcherNodeIsLauncherOrInside(node: Node): boolean {
  if (node instanceof Element) {
    return (
      node.matches('.jp-Launcher-content, .jp-Launcher-section') ||
      Boolean(node.closest('.jp-Launcher-content'))
    );
  }

  return false;
}

function launcherNodeContainsLauncher(node: Node): boolean {
  if (launcherNodeIsLauncherOrInside(node)) {
    return true;
  }

  if (node instanceof DocumentFragment) {
    return Boolean(
      node.querySelector('.jp-Launcher-content, .jp-Launcher-section')
    );
  }

  return (
    node instanceof Element &&
    Boolean(node.querySelector('.jp-Launcher-content, .jp-Launcher-section'))
  );
}

function launcherMutationRecordsTouchLauncher(
  records: MutationRecord[]
): boolean {
  return records.some(record => {
    if (launcherNodeIsLauncherOrInside(record.target)) {
      return true;
    }

    return [...record.addedNodes, ...record.removedNodes].some(node =>
      launcherNodeContainsLauncher(node)
    );
  });
}

let launcherOrderFrame: number | null = null;

function scheduleLauncherOrderApply(): void {
  if (launcherOrderFrame !== null) {
    return;
  }

  launcherOrderFrame = requestAnimationFrame(() => {
    launcherOrderFrame = null;
    applyLauncherOrder();
  });
}

const plugin: JupyterFrontEndPlugin<void> = {
  id: 'neurodesk-launcher:plugin',
  description: 'Neurodesk launcher with proper icons for custom categories',
  autoStart: true,
  requires: [ILauncher],
  activate: async (app: JupyterFrontEnd, launcher: ILauncher) => {
    void showDonationNotificationOnStartup(app);
    startResourceUsageUnitOverride();

    // Registered before servers-info so onboarding survives a proxy failure.
    app.commands.addCommand('neurodesk-launcher:getting-started', {
      label: 'Getting started',
      caption: 'Open the Neurodesk getting started tutorial notebook',
      icon: notebookIcon,
      execute: async () => {
        try {
          await openGettingStarted(app);
        } catch (error) {
          console.error('neurodesk-launcher: getting started failed', error);
          Notification.error(
            `Could not open the getting started notebook: ${String(error)}`
          );
        }
      }
    });
    launcher.add({
      command: 'neurodesk-launcher:getting-started',
      category: 'Neurodesk',
      rank: 1
    });

    const settings = ServerConnection.makeSettings();
    const infoUrl = URLExt.join(
      settings.baseUrl,
      'server-proxy',
      'servers-info'
    );

    let data: IServersInfoResponse;
    try {
      const resp = await ServerConnection.makeRequest(infoUrl, {}, settings);
      if (!resp.ok) {
        console.error(
          'neurodesk-launcher: /server-proxy/servers-info returned',
          resp.status
        );
        return;
      }
      data = await resp.json();
    } catch (err) {
      console.error('neurodesk-launcher: failed to fetch servers-info', err);
      return;
    }

    const serverProcesses = data.server_processes || [];

    const enabledServerProcesses = serverProcesses.filter(
      sp => sp.launcher_entry.enabled
    );
    const iconPromises = new Map(
      enabledServerProcesses.map(sp => [
        sp.name,
        fetchCachedIconSvgText(
          sp.name,
          URLExt.join(settings.baseUrl, 'server-proxy', 'icon', sp.name),
          settings
        )
      ])
    );

    const launcherProcesses = await Promise.all(
      enabledServerProcesses.map(async sp => ({
        process: sp,
        iconSvg: await iconPromises.get(sp.name)
      }))
    );

    for (const { process: sp, iconSvg } of launcherProcesses) {
      const { launcher_entry: entry, name, new_browser_tab: newTab } = sp;
      const title = entry.title || name;
      const category = entry.category || 'Other';
      const pathInfo = entry.path_info || name;
      const url = entry.url || URLExt.join(settings.baseUrl, pathInfo) + '/';

      let icon: LabIcon | undefined;
      if (iconSvg) {
        icon = new LabIcon({
          name: `neurodesk-launcher:${name}`,
          svgstr: iconSvg
        });
      }

      // Register a unique command for this server
      const commandId = `neurodesk-launcher:open-${name}`;
      app.commands.addCommand(commandId, {
        label: title,
        icon: icon,
        execute: () => {
          const parsed = new URL(url, window.location.href);
          if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') {
            return;
          }
          if (newTab) {
            window.open(url, '_blank', 'noopener,noreferrer');
          } else {
            window.open(url, '_self');
          }
        }
      });

      launcher.add({
        command: commandId,
        category: category,
        // Keep the external catalog after the local application tiles.
        rank: name === 'more-webapps' ? Infinity : 0
      });
    }

    // Add built-in tools to the Neurodesk category
    launcher.add({
      command: 'terminal:create-new',
      category: 'Neurodesk',
      rank: 2
    });
    launcher.add({
      command: 'scheduling:list-jobs-from-launcher',
      category: 'Neurodesk',
      rank: 3
    });
    launcher.add({
      command: 'jupyterlab-slurm:open',
      category: 'Neurodesk',
      rank: 4
    });

    // Apply category ordering via CSS flexbox order property.
    // MutationObserver ensures ordering is applied whenever the launcher re-renders.
    const observer = new MutationObserver(mutationRecords => {
      if (!launcherMutationRecordsTouchLauncher(mutationRecords)) {
        return;
      }

      scheduleLauncherOrderApply();
    });
    observer.observe(document.body, { childList: true, subtree: true });
    scheduleLauncherOrderApply();
  }
};

export default [plugin, workspaceLinksPlugin, astraViewerPlugin, t3CodePlugin];
