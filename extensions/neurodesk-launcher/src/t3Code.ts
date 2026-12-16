/** Open the Jupyter-owned T3 web application without exposing another port. */
import { JupyterFrontEnd, JupyterFrontEndPlugin } from '@jupyterlab/application';
import { MainAreaWidget } from '@jupyterlab/apputils';
import { URLExt } from '@jupyterlab/coreutils';
import { IDocumentManager } from '@jupyterlab/docmanager';
import { bindWorkspaceLinkFrame } from './workspaceLinks';
import { ILauncher } from '@jupyterlab/launcher';
import { ServerConnection } from '@jupyterlab/services';
import { codeIcon } from '@jupyterlab/ui-components';
import { Widget } from '@lumino/widgets';
import { createConnectPanel } from './t3Connect';

const POLL_INTERVAL_MS = 500;
const MAX_PAIR_FAILURES = 6;
const MAX_TRANSIENT_ERRORS = 10;
const MAX_STOPPED_AFTER_START_POLLS = 10;

interface T3PanelController {
  panel: MainAreaWidget<Widget>;
  checkAlive: () => void;
}

function createT3Panel(
  app: JupyterFrontEnd,
  docManager: IDocumentManager,
  openConnect: () => void
): T3PanelController {
  const settings = ServerConnection.makeSettings();
  const statusUrl = URLExt.join(settings.baseUrl, 'neurodesk-t3-status');
  const startUrl = URLExt.join(settings.baseUrl, 'neurodesk-t3-start');
  const retryUrl = URLExt.join(settings.baseUrl, 'neurodesk-t3-retry');
  const sessionUrl = URLExt.join(settings.baseUrl, 'neurodesk-t3', '_session');
  const frameUrl = URLExt.join(settings.baseUrl, 'neurodesk-t3') + '/';

  const container = document.createElement('div');
  container.style.cssText = 'display:flex;flex-direction:column;height:100%';

  const connect = document.createElement('button');
  connect.className = 'jp-mod-styled';
  connect.textContent = 'Setup T3 connect';
  connect.style.cssText =
    'align-self:flex-end;flex-shrink:0;height:22px;min-height:0;margin:2px 6px;padding:0 8px;font-size:11px;line-height:20px';
  connect.onclick = openConnect;

  const statusView = document.createElement('div');
  statusView.style.cssText =
    'flex:1;min-height:0;padding:28px;max-width:640px;color:var(--jp-ui-font-color1)';

  const heading = document.createElement('h2');
  heading.textContent = 'scigent.ai';

  const statusText = document.createElement('p');
  statusText.setAttribute('role', 'status');
  statusText.setAttribute('aria-live', 'polite');
  statusText.textContent = 'Starting scigent.ai…';

  const actions = document.createElement('div');
  actions.style.cssText = 'display:flex;gap:12px;margin-top:16px';

  const retryButton = document.createElement('button');
  retryButton.className = 'jp-mod-styled';
  retryButton.textContent = 'Retry SciGent';
  retryButton.hidden = true;

  const checkButton = document.createElement('button');
  checkButton.className = 'jp-mod-styled';
  checkButton.textContent = 'Check status';
  checkButton.hidden = true;

  actions.append(retryButton, checkButton);
  statusView.append(heading, statusText, actions);
  container.append(connect, statusView);

  const content = new Widget({ node: container });
  const panel = new MainAreaWidget({ content });
  panel.id = 'neurodesk-t3-code';
  panel.title.label = 'scigent.ai';
  panel.title.icon = codeIcon;
  panel.title.closable = true;

  let disposed = false;
  let timer: ReturnType<typeof setTimeout> | undefined;
  let inFlight = false;
  let rechecking = false;
  let pairFailures = 0;
  let transientErrors = 0;
  let stoppedAfterStart = 0;
  let frame: HTMLIFrameElement | null = null;
  let disposeFileLinks: (() => void) | null = null;
  let onMessage: ((event: MessageEvent) => void) | null = null;

  function clearTimer(): void {
    if (timer !== undefined) {
      clearTimeout(timer);
      timer = undefined;
    }
  }

  function unmountFrame(restoreStatus: boolean): void {
    if (onMessage) {
      window.removeEventListener('message', onMessage);
      onMessage = null;
    }
    if (disposeFileLinks) {
      disposeFileLinks();
      disposeFileLinks = null;
    }
    if (frame) {
      frame.remove();
      frame = null;
    }
    if (restoreStatus && !statusView.isConnected) {
      container.append(statusView);
    }
  }

  function showStatus(
    message: string,
    { showRetry = false, showCheck = false }: { showRetry?: boolean; showCheck?: boolean } = {}
  ): void {
    statusText.textContent = message;
    retryButton.hidden = !showRetry;
    retryButton.disabled = false;
    checkButton.hidden = !showCheck;
    checkButton.disabled = false;
  }

  function schedulePoll(delayMs = POLL_INTERVAL_MS): void {
    clearTimer();
    if (!disposed) {
      timer = setTimeout(() => {
        timer = undefined;
        void poll();
      }, delayMs);
    }
  }

  function mountFrame(): void {
    if (disposed || frame) return;
    statusView.remove();
    const iframe = document.createElement('iframe');
    iframe.title = 'scigent.ai';
    iframe.src = frameUrl;
    iframe.style.cssText = 'width:100%;height:100%;border:0;display:block;flex:1;min-height:0';
    iframe.allow = 'clipboard-read; clipboard-write';
    const disposeLinks = bindWorkspaceLinkFrame(iframe, app, docManager);
    const messageHandler = (event: MessageEvent) => {
      if (
        event.origin === window.location.origin &&
        event.source === iframe.contentWindow &&
        event.data?.type === 'neurodesk-t3-connect'
      ) {
        openConnect();
      }
    };
    window.addEventListener('message', messageHandler);
    frame = iframe;
    disposeFileLinks = disposeLinks;
    onMessage = messageHandler;
    container.append(iframe);
  }

  async function pairAndMount(): Promise<boolean> {
    const session = await ServerConnection.makeRequest(sessionUrl, { method: 'POST' }, settings);
    if (disposed) return true;
    if (!session.ok) {
      pairFailures += 1;
      if (session.status === 401 || session.status === 403 || pairFailures >= MAX_PAIR_FAILURES) {
        showStatus(
          'Could not connect to scigent.ai. Wait a moment and choose Check status.',
          { showCheck: true }
        );
        return true;
      }
      showStatus('Connecting to scigent.ai…');
      schedulePoll(Math.min(POLL_INTERVAL_MS * 2 ** (pairFailures - 1), 4000));
      return true;
    }
    pairFailures = 0;
    mountFrame();
    return true;
  }

  async function poll(): Promise<void> {
    if (disposed || inFlight || frame) return;
    inFlight = true;
    clearTimer();
    try {
      const response = await ServerConnection.makeRequest(statusUrl, {}, settings);
      if (disposed) return;
      if (!response.ok) {
        showStatus('The scigent.ai server extension is unavailable. Check the Jupyter server log.', {
          showCheck: true
        });
        return;
      }
      transientErrors = 0;
      let { state } = (await response.json()) as { state?: string };
      if (disposed) return;

      if (state === 'stopped') {
        showStatus('Starting scigent.ai…');
        const startResponse = await ServerConnection.makeRequest(
          startUrl,
          { method: 'POST' },
          settings
        );
        if (disposed) return;
        if (!startResponse.ok) {
          showStatus('Could not start scigent.ai. Check the Jupyter server log.', {
            showCheck: true
          });
          return;
        }
        const started = (await startResponse.json()) as { state?: string };
        if (disposed) return;
        state = started.state;
        if (state === 'stopped') {
          stoppedAfterStart += 1;
          if (stoppedAfterStart < MAX_STOPPED_AFTER_START_POLLS) {
            showStatus('Starting scigent.ai…');
            schedulePoll();
            return;
          }
          showStatus('Could not start scigent.ai. Wait a moment and choose Check status.', {
            showCheck: true
          });
          return;
        }
      }
      stoppedAfterStart = 0;

      if (state === 'ready') {
        await pairAndMount();
        return;
      }
      pairFailures = 0;

      if (state === 'parked') {
        showStatus(
          'SciGent did not start after several attempts. Retry SciGent restarts only SciGent; ' +
            'your Jupyter kernels and terminals keep running.',
          { showRetry: true }
        );
        return;
      }

      if (state === 'starting' || state === 'backing-off') {
        showStatus(
          state === 'backing-off'
            ? 'Starting scigent.ai (retrying)…'
            : 'Starting scigent.ai…'
        );
        schedulePoll();
        return;
      }

      showStatus('The scigent.ai server extension is unavailable. Check the Jupyter server log.', {
        showCheck: true
      });
    } catch {
      if (!disposed) {
        transientErrors += 1;
        if (transientErrors >= MAX_TRANSIENT_ERRORS) {
          showStatus(
            'Could not reach scigent.ai. Check your connection and choose Check status.',
            { showCheck: true }
          );
        } else {
          showStatus('Waiting for scigent.ai…');
          schedulePoll(Math.min(POLL_INTERVAL_MS * 2 ** (transientErrors - 1), 4000));
        }
      }
    } finally {
      inFlight = false;
    }
  }

  retryButton.onclick = () => {
    void (async () => {
      if (disposed || inFlight) return;
      inFlight = true;
      retryButton.disabled = true;
      clearTimer();
      try {
        const response = await ServerConnection.makeRequest(
          retryUrl,
          { method: 'POST' },
          settings
        );
        if (disposed) return;
        if (!response.ok) {
          showStatus('Could not restart SciGent. Check the Jupyter server log.', {
            showRetry: true
          });
          return;
        }
        showStatus('SciGent is restarting…');
        schedulePoll();
      } catch {
        if (!disposed) {
          showStatus('Could not restart SciGent. Check the Jupyter server log.', {
            showRetry: true
          });
        }
      } finally {
        inFlight = false;
      }
    })();
  };

  checkButton.onclick = () => {
    pairFailures = 0;
    transientErrors = 0;
    stoppedAfterStart = 0;
    showStatus('Checking scigent.ai…');
    void poll();
  };

  function checkAlive(): void {
    if (disposed || rechecking || inFlight) return;
    if (!frame) {
      if (timer === undefined) {
        pairFailures = 0;
        transientErrors = 0;
        stoppedAfterStart = 0;
        void poll();
      }
      return;
    }
    rechecking = true;
    void (async () => {
      try {
        const response = await ServerConnection.makeRequest(statusUrl, {}, settings);
        if (disposed || !frame || !response.ok) return;
        const { state } = (await response.json()) as { state?: string };
        if (disposed || !frame || state === 'ready') return;
        unmountFrame(true);
        pairFailures = 0;
        transientErrors = 0;
        stoppedAfterStart = 0;
        showStatus('Starting scigent.ai…');
        void poll();
      } catch {
        // Leave the live iframe untouched on transient network errors.
      } finally {
        rechecking = false;
      }
    })();
  }

  const cleanup = () => {
    if (disposed) return;
    disposed = true;
    clearTimer();
    unmountFrame(false);
  };
  content.disposed.connect(cleanup);
  panel.disposed.connect(cleanup);

  app.shell.add(panel, 'main');
  app.shell.activateById(panel.id);
  void poll();

  return { panel, checkAlive };
}

const plugin: JupyterFrontEndPlugin<void> = {
  id: 'neurodesk-launcher:t3-code',
  autoStart: true,
  requires: [ILauncher, IDocumentManager],
  activate: (app: JupyterFrontEnd, launcher: ILauncher, docManager: IDocumentManager) => {
    let controller: T3PanelController | null = null;
    let connectPanel: MainAreaWidget<Widget> | null = null;
    const openConnect = () => {
      if (connectPanel && !connectPanel.isDisposed) app.shell.activateById(connectPanel.id);
      else connectPanel = createConnectPanel(app);
    };
    app.commands.addCommand('neurodesk-launcher:t3-connect', {
      label: 'Setup T3 connect',
      icon: codeIcon,
      execute: openConnect
    });
    const command = 'neurodesk-launcher:open-t3-code';
    app.commands.addCommand(command, {
      label: 'scigent.ai',
      caption: 'Open scigent.ai in JupyterLab',
      icon: codeIcon,
      execute: () => {
        if (controller && !controller.panel.isDisposed) {
          app.shell.activateById(controller.panel.id);
          controller.checkAlive();
          return;
        }
        controller = createT3Panel(app, docManager, openConnect);
      }
    });
    launcher.add({ command, category: 'Neurodesk', rank: 5 });
  }
};

export default plugin;
