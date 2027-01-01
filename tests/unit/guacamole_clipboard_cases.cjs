// Use real DOM capture, focus and paste events. Only the browser clipboard,
// Angular services and Guacamole's tunnel are supplied by the test.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const { JSDOM } = require(process.env.NEURODESKTOP_LAUNCHER_TEST_NODE_MODULES + '/jsdom');

async function run() {
    const { window } = new JSDOM('<textarea id="sink"></textarea><input>', {
        runScripts: 'outside-only',
    });
    const { document, navigator } = window;
    const sink = document.getElementById('sink');
    const remote = [];
    const local = [];
    const listeners = {};
    const client = { sendKeyEvent: (pressed, key) => remote.push([pressed, key]) };
    const services = {
        $rootScope: {
            $on(name, listener) { listeners[name] = listener; },
            $apply(callback) { callback(); },
        },
        ClipboardData: class { constructor(data) { Object.assign(this, data); } },
        clipboardService: { setClipboard: ({ type, data }) => remote.push([type, data]) },
        guacClientManager: { getManagedClients: () => ({ desktop: { client } }) },
    };
    Object.defineProperty(navigator, 'platform', { value: 'MacIntel' });
    navigator.clipboard = { writeText: async (text) => local.push(text) };
    window.angular = { element: () => ({ injector: () => ({ get: name => services[name] }) }) };

    // Advance the bootstrap poll and pending timeouts without wall-clock sleeps.
    const timers = new Set();
    window.setInterval = window.setTimeout = callback => {
        timers.add(callback);
        return callback;
    };
    window.clearInterval = window.clearTimeout = callback => timers.delete(callback);
    window.eval(fs.readFileSync(process.argv[2], 'utf8'));
    for (const callback of [...timers]) callback();

    const forwarded = [];
    document.addEventListener('keydown', event => forwarded.push(event.key));
    const commandV = () => new window.KeyboardEvent('keydown', {
        key: 'v', metaKey: true, bubbles: true, cancelable: true,
    });
    sink.focus();
    assert.ok(sink.dispatchEvent(commandV()), 'the browser must still be allowed to paste');
    assert.deepEqual(forwarded, []);
    const paste = new window.Event('paste', { bubbles: true, cancelable: true });
    paste.clipboardData = { getData: type => type === 'text/plain' ? 'λ\nβ' : '' };
    document.activeElement.dispatchEvent(paste);
    assert.equal(document.activeElement, sink);
    assert.deepEqual(remote, [['text/plain', 'λ\nβ']]);
    for (const callback of [...timers]) callback();
    // X11 protocol order: release both Super keys, then press and release Shift+Insert.
    assert.deepEqual(remote.slice(1), [
        [0, 0xffeb], [0, 0xffec], [1, 0xffe1], [1, 0xff63], [0, 0xff63], [0, 0xffe1],
    ]);

    listeners.guacClipboard({}, { source: 'desktop', type: 'text/plain', data: 'remote copy' });
    assert.deepEqual(local, []);
    sink.dispatchEvent(new window.MouseEvent('mousedown', { bubbles: true }));
    await Promise.resolve();
    sink.dispatchEvent(new window.MouseEvent('mousedown', { bubbles: true }));
    assert.deepEqual(local, ['remote copy']);

    // A visible login field must keep native paste even in a connected session.
    const login = document.querySelector('input');
    login.getBoundingClientRect = () => new window.DOMRect(0, 0, 160, 30);
    login.focus();
    assert.ok(login.dispatchEvent(commandV()));
    assert.equal(document.activeElement, login);
    assert.deepEqual(forwarded, ['v']);
    window.close();
}

run().catch(error => {
    console.error(error);
    process.exitCode = 1;
});
