"""Installed-image browser regression tests for jupyterlab-myst headings and navigation."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import time
import urllib.request

import nbformat
import pytest

from test_rise_slides_image import (
    _BidiSession,
    _stop,
    _unused_port,
    _wait_for_server,
)
from testlib import run_cmd


MYST_LABEXTENSION = Path("/opt/conda/share/jupyter/labextensions/jupyterlab-myst")


def _evaluate(bidi: _BidiSession, context: str, expression: str):
    result = bidi.request(
        "script.evaluate",
        {
            "expression": expression,
            "target": {"context": context},
            "awaitPromise": True,
        },
    )
    assert result["type"] == "success", result
    return result.get("result", {}).get("value")


def _main_widget_expr(path: str) -> str:
    """Return a JS expression selecting a main-area document widget by path."""
    return (
        f"Array.from(window.jupyterapp.shell.widgets('main'))"
        f".find(w => w.context?.path === {json.dumps(path)})"
    )


def _open_doc(
    bidi: _BidiSession, context: str, path: str, factory: str | None = None
) -> None:
    opts = {"path": path}
    if factory is not None:
        opts["factory"] = factory
    _evaluate(
        bidi,
        context,
        f"""(async () => {{
            const w = await window.jupyterapp.commands.execute('docmanager:open', {json.dumps(opts)});
            window.jupyterapp.shell.activateById(w.id);
            return true;
        }})()""",
    )


def _dismiss_dialogs(bidi: _BidiSession, context: str) -> None:
    """Dismiss any visible JupyterLab modal (such as Select Kernel) before pointer clicks."""
    _evaluate(
        bidi,
        context,
        """(async () => {
            for (let i = 0; i < 5; i++) {
                const openDialogs = Array.from(document.querySelectorAll('.jp-Dialog')).filter(
                    d => {
                        const r = d.getBoundingClientRect();
                        return r.width > 0 && r.height > 0;
                    }
                );
                if (!openDialogs.length) break;
                const dlg = openDialogs[openDialogs.length - 1];
                const btn =
                    dlg.querySelector('button.jp-mod-accept, button.jp-mod-reject, .jp-Dialog-button') ||
                    dlg.querySelector('button');
                if (btn) {
                    btn.click();
                }
                await new Promise(resolve => setTimeout(resolve, 100));
            }
            return true;
        })()""",
    )


def _wait_for_js(
    bidi: _BidiSession,
    context: str,
    expression: str,
    description: str,
    timeout: float = 30.0,
) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if _evaluate(bidi, context, f"Boolean({expression})"):
            return
        time.sleep(0.2)
    diag = _evaluate(
        bidi,
        context,
        """JSON.stringify({
            url: location.href,
            path: window.jupyterapp?.shell?.currentWidget?.context?.path ?? null,
            scrollTop: window.jupyterapp?.shell?.currentWidget?.node?.querySelector('.jp-WindowedPanel-outer')?.scrollTop ?? null,
            activeCell: window.jupyterapp?.shell?.currentWidget?.content?.activeCellIndex ?? null,
            dialogs: Array.from(document.querySelectorAll('.jp-Dialog')).map(d => d.innerText.trim()),
            links: Array.from(document.querySelectorAll('.myst a')).slice(0, 30).map(a => [a.getAttribute('href'), a.textContent.trim()]),
            headings: Array.from(document.querySelectorAll('.myst h1, .myst h2, .myst h3, .myst h4')).map(h => [h.tagName, h.id, h.getAttribute('data-jupyter-id')]),
        })""",
    )
    body_excerpt = str(_evaluate(bidi, context, "document.body.innerText"))[-1500:]
    pytest.fail(
        f"Timed out waiting for {description}; diag={diag}; "
        f"body excerpt:\n{body_excerpt}"
    )


def _click_element_js(bidi: _BidiSession, context: str, selector_expr: str) -> None:
    target = bidi.request(
        "script.evaluate",
        {
            "expression": f"""(async () => {{
                const deadline = performance.now() + 15000;
                let previous = null;
                let stableFrames = 0;
                let lastReason = 'element not found';
                let dialogAttempts = 0;
                while (performance.now() < deadline) {{
                    const openDialogs = Array.from(document.querySelectorAll('.jp-Dialog')).filter(
                        d => {{
                            const r = d.getBoundingClientRect();
                            return r.width > 0 && r.height > 0;
                        }}
                    );
                    if (openDialogs.length > 0) {{
                        const dlg = openDialogs[openDialogs.length - 1];
                        const dialogBtn =
                            dialogAttempts % 2 === 0
                                ? dlg.querySelector('button.jp-mod-accept, button.jp-mod-reject, .jp-Dialog-button')
                                : dlg.querySelector('button.jp-mod-reject, button.jp-mod-accept, button');
                        dialogAttempts += 1;
                        lastReason = 'dialog open: ' + (dialogBtn?.textContent || dlg.textContent || '').trim().slice(0, 80);
                        if (dialogBtn) {{
                            dialogBtn.click();
                        }}
                        await new Promise(resolve => setTimeout(resolve, 150));
                        continue;
                    }}
                    const node = {selector_expr};
                    if (!node) {{
                        lastReason = 'element not found';
                        await new Promise(resolve => setTimeout(resolve, 50));
                        continue;
                    }}
                    let rect = node.getBoundingClientRect();
                    if (
                        rect.width <= 0 ||
                        rect.height <= 0 ||
                        rect.top < 40 ||
                        rect.bottom > window.innerHeight - 40
                    ) {{
                        node.scrollIntoView({{ block: 'center', behavior: 'instant' }});
                    }}
                    await new Promise(resolve => setTimeout(resolve, 50));
                    rect = node.getBoundingClientRect();
                    if (rect.width <= 0 || rect.height <= 0) {{
                        lastReason = 'empty bounding rect';
                        continue;
                    }}
                    const cx = rect.left + rect.width / 2;
                    const cy = rect.top + rect.height / 2;
                    const hit = document.elementFromPoint(cx, cy);
                    const unobscured = Boolean(hit && (node.contains(hit) || hit.contains(node)));
                    if (!unobscured) {{
                        lastReason = `obscured at (${{Math.round(cx)}},${{Math.round(cy)}}) by ${{hit?.tagName}}.${{hit?.className}}`;
                    }}
                    const geometry = JSON.stringify([Math.round(rect.x), Math.round(rect.y), Math.round(rect.width), Math.round(rect.height)]);
                    if (unobscured && geometry !== previous) {{
                        lastReason = `geometry unstable (${{previous}} -> ${{geometry}})`;
                    }}
                    stableFrames = unobscured && geometry === previous ? stableFrames + 1 : 0;
                    if (stableFrames >= 2) {{
                        return node;
                    }}
                    previous = geometry;
                }}
                throw new Error('Target element did not become stable and unobscured: ' + lastReason);
            }})()""",
            "target": {"context": context},
            "awaitPromise": True,
        },
    )
    assert target["type"] == "success", (
        f"{selector_expr}: {target.get('exceptionDetails', {}).get('text', target)}"
    )
    origin = {"type": "element", "element": {"sharedId": target["result"]["sharedId"]}}
    bidi.request(
        "input.performActions",
        {
            "context": context,
            "actions": [
                {
                    "type": "pointer",
                    "id": "myst-mouse",
                    "parameters": {"pointerType": "mouse"},
                    "actions": [
                        {
                            "type": "pointerMove",
                            "duration": 0,
                            "origin": origin,
                            "x": 0,
                            "y": 0,
                        },
                        {"type": "pointerDown", "button": 0},
                        {"type": "pointerUp", "button": 0},
                    ],
                }
            ],
        },
    )


def test_myst_labextension_is_enabled_and_carries_navigation_patch() -> None:
    code, output = run_cmd("jupyter labextension list --verbose", timeout=60)
    assert code == 0, output
    myst_lines = [line for line in output.splitlines() if "jupyterlab-myst" in line]
    assert myst_lines, output
    for line in myst_lines:
        assert "enabled" in line and "OK" in line, line
        assert "not compatible" not in line, line

    bundle = "\n".join(
        path.read_text(encoding="utf-8", errors="ignore")
        for path in (MYST_LABEXTENSION / "static").glob("*.js")
    )
    assert "data-jupyter-id" in bundle
    assert ".jp-NotebookPanel, .jp-MarkdownViewer, .reveal" in bundle


def test_myst_headings_toc_fragment_links_and_rise_directives(tmp_path: Path) -> None:
    """Verify single headings, ToC navigation, both anchor styles, Markdown Preview, and RISE."""
    kernelspec_meta = {
        "kernelspec": {
            "name": "python3",
            "display_name": "Python 3 (ipykernel)",
            "language": "python",
        }
    }
    filler_cells = [
        nbformat.v4.new_markdown_cell(
            f"## {i}. Filler Section {i}\n\n"
            + ("Filler paragraph line for scroll distance.\n\n" * 6)
        )
        for i in range(2, 7)
    ]
    nav_notebook = nbformat.v4.new_notebook(
        metadata=kernelspec_meta,
        cells=[
            nbformat.v4.new_markdown_cell("# Neurodesk MyST Navigation Test\n\nIntro."),
            nbformat.v4.new_markdown_cell(
                "### Citation and Resources\n\n"
                + ("Resource notes line.\n\n" * 6)
                + "#### Dataset\n\nDataset details."
            ),
            nbformat.v4.new_markdown_cell(
                "## Table of contents\n"
                "1. [Overview (JLab)](#1.-Overview-$E=mc^2$)\n"
                "2. [Next steps (JLab)](#7.-Next-steps)\n"
                "3. [Overview (MyST)](#id-1-overview-e-mc-2)\n"
                "4. [Next steps (MyST)](#id-7-next-steps)\n"
                "5. [Custom label](#custom-target)\n"
            ),
            nbformat.v4.new_markdown_cell(
                "## 1. Overview $E=mc^2$\n\n"
                ":::{tip}\nMyST directive rendered cleanly.\n:::\n"
            ),
            *filler_cells,
            nbformat.v4.new_markdown_cell(
                "## 7. Next steps\n\n"
                + ("Target section body.\n\n" * 28)
            ),
            nbformat.v4.new_markdown_cell(
                "(custom-target)=\n"
                "## 8. Custom Section\n\n"
                + ("Custom label target body.\n\n" * 28)
            ),
        ]
    )
    nbformat.write(nav_notebook, tmp_path / "nav.ipynb")
    nbformat.write(nav_notebook, tmp_path / "nav_copy.ipynb")

    full_windowing_nb = nbformat.v4.new_notebook(
        metadata=kernelspec_meta,
        cells=[
            nbformat.v4.new_markdown_cell(
                "# Full Windowing Navigation\n\n"
                "[Jump to far section](#Far-Multi-Target)\n"
            ),
            *[
                nbformat.v4.new_markdown_cell(
                    f"## Filler {i}\n\n" + ("Windowing spacer paragraph.\n\n" * 10)
                )
                for i in range(1, 22)
            ],
            nbformat.v4.new_markdown_cell(
                "## Far Cell Intro\n\n"
                + ("Spacer before second heading.\n\n" * 10)
                + "### Far Multi Target\n\n"
                + ("Bottom spacer.\n\n" * 20)
            ),
        ]
    )
    nbformat.write(full_windowing_nb, tmp_path / "full_windowing.ipynb")

    h2_first = nbformat.v4.new_notebook(
        metadata=kernelspec_meta,
        cells=[
            nbformat.v4.new_markdown_cell(
                "Intro text before heading.\n\n## Perturbation study\n\nBody."
            ),
            nbformat.v4.new_markdown_cell("## Second section\n\nMore text."),
        ]
    )
    nbformat.write(h2_first, tmp_path / "heading_inside_first_cell.ipynb")

    explicit_title = nbformat.v4.new_notebook(
        metadata=kernelspec_meta,
        cells=[
            nbformat.v4.new_markdown_cell(
                "---\ntitle: Explicit title\n---\n\n## First section\n\nBody."
            ),
        ]
    )
    nbformat.write(explicit_title, tmp_path / "explicit_title.ipynb")

    (tmp_path / "preview.md").write_text(
        "Intro text.\n\n## 1. First Section\n\n"
        "[Jump to bottom](#2.-Bottom-Section)\n\n"
        + ("\n\nMarkdown preview filler paragraph.\n" * 45)
        + "\n\n## 2. Bottom Section\n\nReached bottom.\n",
        encoding="utf-8",
    )

    rise_notebook = nbformat.v4.new_notebook(
        metadata=kernelspec_meta,
        cells=[
            nbformat.v4.new_markdown_cell(
                "## RISE MyST Slide\n\n"
                "[Jump to slide anchor](#RISE-Target)\n\n"
                ":::{tip}\nRISE admonition body\n:::\n\n"
                "### RISE Target\n\nTarget body.\n",
                metadata={"slideshow": {"slide_type": "slide"}},
            )
        ]
    )
    nbformat.write(rise_notebook, tmp_path / "rise_myst.ipynb")

    server_port, browser_port = _unused_port(), _unused_port()
    token = "myst-browser-regression"
    prefix = f"http://127.0.0.1:{server_port}/"
    env = {
        **os.environ,
        "HOME": str(tmp_path),
        "NBI_TOUR_CONFIG_PATH": "/opt/jovyan_defaults/.jupyter/nbi/tour_config.json",
    }
    server_config = tmp_path / "jupyter_server_config.py"
    server_config.write_text(
        'c = get_config()\n'
        'c.SlurmCommandPaths.squeue_path = "/usr/bin/true"\n'
        'c.ServerApp.kernel_spec_manager_class = "jupyter_client.kernelspec.KernelSpecManager"\n',
        encoding="utf-8",
    )
    settings_dir = (
        tmp_path
        / ".jupyter"
        / "lab"
        / "user-settings"
        / "@jupyterlab"
        / "notebook-extension"
    )
    settings_dir.mkdir(parents=True)
    (settings_dir / "tracker.jupyterlab-settings").write_text(
        json.dumps({"autoStartDefaultKernel": True}),
        encoding="utf-8",
    )
    profile = tmp_path / "firefox-profile"
    profile.mkdir()
    log_path = tmp_path / "jupyter.log"

    with (
        log_path.open("w", encoding="utf-8") as log,
        (tmp_path / "firefox.log").open("w", encoding="utf-8") as browser_log,
    ):
        server = subprocess.Popen(
            [
                "/opt/conda/bin/jupyter",
                "lab",
                "--no-browser",
                "--ServerApp.allow_root=True",
                f"--config={server_config}",
                "--LabApp.expose_app_in_browser=True",
                f"--ServerApp.port={server_port}",
                "--ServerApp.port_retries=0",
                f"--ServerApp.root_dir={tmp_path}",
                f"--FileContentsManager.preferred_dir={tmp_path}",
                f"--IdentityProvider.token={token}",
                '--ServerApp.jpserver_extensions={"jupyterlab":True,"jupyterlab_rise":True,"neurodesk_t3_code":False}',
            ],
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
            text=True,
        )
        browser = None
        bidi = None
        try:
            browser = subprocess.Popen(
                [
                    "/usr/bin/firefox",
                    "--headless",
                    "--profile",
                    str(profile),
                    f"--remote-debugging-port={browser_port}",
                    "about:blank",
                ],
                env=env,
                stdout=browser_log,
                stderr=subprocess.STDOUT,
                text=True,
            )
            _wait_for_server(prefix + f"api/status?token={token}", server, log_path)
            with urllib.request.urlopen(
                prefix + f"api/kernelspecs?token={token}", timeout=10
            ) as resp:
                default_kernel = json.load(resp).get("default") or "python3"
            if default_kernel != "python3":
                for nb_file in tmp_path.glob("*.ipynb"):
                    nb_obj = nbformat.read(nb_file, as_version=4)
                    nb_obj.metadata["kernelspec"] = {
                        "name": default_kernel,
                        "display_name": default_kernel,
                        "language": "python",
                    }
                    nbformat.write(nb_obj, nb_file)
            bidi = _BidiSession(f"ws://127.0.0.1:{browser_port}/session", browser)
            bidi.request("session.new", {"capabilities": {}})
            context = bidi.request("browsingContext.create", {"type": "tab"})["context"]
            bidi.request(
                "browsingContext.setViewport",
                {"context": context, "viewport": {"width": 1280, "height": 720}},
            )

            # 1. Open nav.ipynb in JupyterLab and verify headings, directive, links, and ToC
            bidi.request(
                "browsingContext.navigate",
                {
                    "context": context,
                    "url": prefix + f"lab/tree/nav.ipynb?token={token}",
                    "wait": "interactive",
                },
            )
            _wait_for_js(
                bidi,
                context,
                "Boolean(window.jupyterapp?.started)",
                "JupyterLab application object",
                timeout=45.0,
            )
            _evaluate(bidi, context, "window.jupyterapp.started.then(() => true)")
            _evaluate(
                bidi,
                context,
                "window.jupyterapp.activatePlugin('jupyterlab-myst:executor').then(() => true)",
            )
            _dismiss_dialogs(bidi, context)
            _wait_for_js(
                bidi,
                context,
                "document.querySelector('.myst h2[data-jupyter-id=\"1.-Overview-$E=mc^2$\"]')",
                "nav.ipynb MyST headings with data-jupyter-id",
                timeout=45.0,
            )

            headings_json = _evaluate(
                bidi,
                context,
                """JSON.stringify(
                    Array.from(
                        window.jupyterapp.shell.currentWidget.node.querySelectorAll(
                            '.myst h1, .myst h2, .myst h3, .myst h4'
                        )
                    ).map(h => ({
                        tag: h.tagName,
                        id: h.id,
                        djid: h.getAttribute('data-jupyter-id'),
                        text: h.textContent.trim(),
                    }))
                )""",
            )
            headings = json.loads(headings_json)
            assert sum(1 for h in headings if "Neurodesk MyST Navigation Test" in h["text"]) == 1, headings
            assert sum(1 for h in headings if "1. Overview" in h["text"]) == 1, headings
            assert any(h["djid"] == "1.-Overview-$E=mc^2$" for h in headings), headings
            assert sum(1 for h in headings if h["tag"] == "H1") == 1, headings
            h1 = next(h for h in headings if h["tag"] == "H1")
            assert h1["djid"] == "Neurodesk-MyST-Navigation-Test", h1
            assert h1["id"] == "neurodesk-myst-navigation-test", h1

            nb_text = _evaluate(
                bidi,
                context,
                "Array.from(window.jupyterapp.shell.currentWidget.node.querySelectorAll('.myst')).map(el => el.textContent).join('\\n')",
            )
            assert "MyST directive rendered cleanly." in nb_text
            assert ":::{tip}" not in nb_text

            # Verify JupyterLab-style (#7.-Next-steps), MyST-style (#id-7-next-steps),
            # and explicit MyST label (#custom-target), checking relative to outer scroll container
            for link_text, target_selector in (
                ("Next steps (JLab)", 'h2[data-jupyter-id="7.-Next-steps"]'),
                ("Next steps (MyST)", 'h2[data-jupyter-id="7.-Next-steps"]'),
                ("Custom label", '[id="custom-target"]'),
            ):
                _evaluate(
                    bidi,
                    context,
                    """(async () => {
                        const content = window.jupyterapp.shell.currentWidget.content;
                        const outer = content.outerNode;
                        outer.dispatchEvent(new WheelEvent('wheel', { deltaY: -100 }));
                        try { await content.scrollToItem(0, 'start', 0); } catch {}
                        outer.scrollTop = 0;
                        return true;
                    })()""",
                )
                _wait_for_js(
                    bidi,
                    context,
                    "window.jupyterapp.shell.currentWidget.node.querySelector('.jp-WindowedPanel-outer').scrollTop <= 2",
                    "notebook scroll reset to top",
                    timeout=10.0,
                )
                before_delta = _evaluate(
                    bidi,
                    context,
                    f"""(() => {{
                        const root = window.jupyterapp.shell.currentWidget.node;
                        const outer = root.querySelector('.jp-WindowedPanel-outer');
                        const el = root.querySelector({json.dumps(target_selector)});
                        if (!el) return 9999;
                        const box = (el.closest('.jp-Cell') || el).getBoundingClientRect();
                        return box.top - outer.getBoundingClientRect().top;
                    }})()""",
                )
                assert before_delta > 300, f"Expected target off-screen before click, got {before_delta}"
                _click_element_js(
                    bidi,
                    context,
                    f"Array.from(window.jupyterapp.shell.currentWidget.node.querySelectorAll('.myst a')).find(a => a.textContent.trim() === {json.dumps(link_text)})",
                )
                _wait_for_js(
                    bidi,
                    context,
                    f"""(() => {{
                        const root = window.jupyterapp.shell.currentWidget.node;
                        const outer = root.querySelector('.jp-WindowedPanel-outer');
                        const el = root.querySelector({json.dumps(target_selector)});
                        if (!el || !outer) return false;
                        const r = el.getBoundingClientRect();
                        if (r.height <= 0) return false;
                        const delta = r.top - outer.getBoundingClientRect().top;
                        return delta >= -8 && delta <= 120;
                    }})()""",
                    f"link {link_text!r} scrolling target into view",
                    timeout=10.0,
                )

            # Verify Table of Contents sidebar navigation (multi-heading cell + off-screen heading + math heading)
            _evaluate(
                bidi,
                context,
                "window.jupyterapp.commands.execute('toc:show-panel').then(() => true)",
            )
            _wait_for_js(
                bidi,
                context,
                "document.querySelector('.jp-TableOfContents-content')?.textContent?.includes('7. Next steps')",
                "Table of Contents entries",
                timeout=15.0,
            )
            nav_doc = _main_widget_expr("nav.ipynb")
            _evaluate(
                bidi,
                context,
                f"""(async () => {{
                    const content = {nav_doc}.content;
                    const outer = content.outerNode;
                    outer.dispatchEvent(new WheelEvent('wheel', {{ deltaY: -100 }}));
                    try {{ await content.scrollToItem(0, 'start', 0); }} catch {{}}
                    outer.scrollTop = 0;
                    return true;
                }})()""",
            )
            _wait_for_js(
                bidi,
                context,
                f"{nav_doc}?.node.querySelector('.jp-WindowedPanel-outer').scrollTop <= 2",
                "notebook scroll reset before ToC click",
                timeout=10.0,
            )
            _click_element_js(
                bidi,
                context,
                "Array.from(document.querySelectorAll('.jp-TableOfContents-content span')).find(el => el.textContent.trim() === 'Dataset') || Array.from(document.querySelectorAll('.jp-TableOfContents-content li')).find(el => el.textContent.trim() === 'Dataset')",
            )
            _wait_for_js(
                bidi,
                context,
                f"""(() => {{
                    const root = {nav_doc}?.node;
                    if (!root) return false;
                    const outer = root.querySelector('.jp-WindowedPanel-outer');
                    const el = root.querySelector('h4[data-jupyter-id="Dataset"]');
                    if (!el || !outer) return false;
                    const delta = el.getBoundingClientRect().top - outer.getBoundingClientRect().top;
                    return delta >= -8 && delta <= 120;
                }})()""",
                "ToC click scrolling Dataset heading inside multi-heading cell",
                timeout=10.0,
            )

            _click_element_js(
                bidi,
                context,
                "Array.from(document.querySelectorAll('.jp-TableOfContents-content span')).find(el => el.textContent.trim() === '7. Next steps') || Array.from(document.querySelectorAll('.jp-TableOfContents-content li')).find(el => el.textContent.trim() === '7. Next steps')",
            )
            _wait_for_js(
                bidi,
                context,
                f"""(() => {{
                    const root = {nav_doc}?.node;
                    if (!root) return false;
                    const outer = root.querySelector('.jp-WindowedPanel-outer');
                    const el = root.querySelector('h2[data-jupyter-id="7.-Next-steps"]');
                    if (!el || !outer) return false;
                    const delta = el.getBoundingClientRect().top - outer.getBoundingClientRect().top;
                    return delta >= -8 && delta <= 120;
                }})()""",
                "ToC click scrolling 7. Next steps into view",
                timeout=10.0,
            )

            # 1b. Second open notebook with identical heading IDs: fragment + permalink stay scoped
            _open_doc(bidi, context, "nav_copy.ipynb")
            nav_copy = _main_widget_expr("nav_copy.ipynb")
            _wait_for_js(
                bidi,
                context,
                f"Array.from({nav_copy}?.node?.querySelectorAll('.myst a') || []).some(a => a.textContent.trim() === 'Next steps (MyST)')",
                "nav_copy.ipynb Next steps (MyST) link ready",
                timeout=45.0,
            )
            _evaluate(
                bidi,
                context,
                f"(() => {{ const w = {nav_copy}; if (w) window.jupyterapp.shell.activateById(w.id); return true; }})()",
            )
            _click_element_js(
                bidi,
                context,
                f"Array.from({nav_copy}.node.querySelectorAll('.myst a')).find(a => a.textContent.trim() === 'Next steps (MyST)')",
            )
            _wait_for_js(
                bidi,
                context,
                f"""(() => {{
                    const root = {nav_copy}?.node;
                    if (!root) return false;
                    const outer = root.querySelector('.jp-WindowedPanel-outer');
                    const el = root.querySelector('h2[data-jupyter-id="7.-Next-steps"]');
                    if (!el || !outer) return false;
                    const r = el.getBoundingClientRect();
                    if (r.height <= 0) return false;
                    const delta = r.top - outer.getBoundingClientRect().top;
                    return delta >= -8 && delta <= 120;
                }})()""",
                "nav_copy.ipynb fragment navigation scoped to second notebook",
                timeout=15.0,
            )

            # 2. Heading inside first cell: no duplicate H1
            _open_doc(bidi, context, "heading_inside_first_cell.ipynb")
            h2_doc = _main_widget_expr("heading_inside_first_cell.ipynb")
            _wait_for_js(
                bidi,
                context,
                f"{h2_doc}?.node.querySelector('.myst h2[data-jupyter-id=\"Perturbation-study\"]')",
                "heading_inside_first_cell.ipynb",
                timeout=45.0,
            )
            h2_headings = json.loads(
                _evaluate(
                    bidi,
                    context,
                    f"JSON.stringify(Array.from({h2_doc}.node.querySelectorAll('.myst h1, .myst h2')).map(h => [h.tagName, h.textContent.trim()]))",
                )
            )
            assert all(tag != "H1" for tag, _ in h2_headings), h2_headings
            assert sum(1 for _, text in h2_headings if "Perturbation study" in text) == 1, h2_headings

            # 3. Explicit YAML frontmatter title preserved alongside H2
            _open_doc(bidi, context, "explicit_title.ipynb")
            fm_doc = _main_widget_expr("explicit_title.ipynb")
            _wait_for_js(
                bidi,
                context,
                f"{fm_doc}?.node.querySelector('.myst h2[data-jupyter-id=\"First-section\"]')",
                "explicit_title.ipynb",
                timeout=45.0,
            )
            fm_headings = json.loads(
                _evaluate(
                    bidi,
                    context,
                    f"JSON.stringify(Array.from({fm_doc}.node.querySelectorAll('.myst h1, .myst h2')).map(h => [h.tagName, h.getAttribute('data-jupyter-id'), h.textContent.trim()]))",
                )
            )
            assert any(tag == "H1" and djid == "Explicit-title" for tag, djid, _ in fm_headings), fm_headings
            assert any(tag == "H2" and djid == "First-section" for tag, djid, _ in fm_headings), fm_headings

            # 4. Markdown Preview (.md via RenderedMySTMarkdown): no duplicate H1 + fragment link
            _open_doc(bidi, context, "preview.md", factory="Markdown Preview")
            _wait_for_js(
                bidi,
                context,
                "document.querySelector('.jp-MarkdownViewer .myst h2[data-jupyter-id=\"1.-First-Section\"]')",
                "Markdown Preview headings",
                timeout=45.0,
            )
            md_headings = json.loads(
                _evaluate(
                    bidi,
                    context,
                    "JSON.stringify(Array.from(document.querySelectorAll('.jp-MarkdownViewer .myst h1, .jp-MarkdownViewer .myst h2')).map(h => [h.tagName, h.getAttribute('data-jupyter-id'), h.textContent.trim()]))",
                )
            )
            assert all(tag != "H1" for tag, _, _ in md_headings), md_headings
            _click_element_js(
                bidi,
                context,
                "Array.from(document.querySelectorAll('.jp-MarkdownViewer a')).find(a => a.textContent.trim() === 'Jump to bottom')",
            )
            _wait_for_js(
                bidi,
                context,
                "(() => { const el = document.querySelector('.jp-MarkdownViewer h2[data-jupyter-id=\"2.-Bottom-Section\"]'); if (!el) return false; const r = el.getBoundingClientRect(); return r.top >= 0 && r.top <= 700; })()",
                "Markdown Preview fragment navigation",
                timeout=10.0,
            )

            # 4b. windowingMode: "full" -> fresh JupyterLab load with saved setting,
            # verifying navigation to a genuinely unmounted multi-heading cell
            _evaluate(
                bidi,
                context,
                """(async () => {
                    await window.jupyterapp.serviceManager.settings.save(
                        '@jupyterlab/notebook-extension:tracker',
                        JSON.stringify({ autoStartDefaultKernel: true, windowingMode: 'full' })
                    );
                    await window.jupyterapp.commands.execute('application:close-all');
                    return true;
                })()""",
            )
            bidi.request(
                "browsingContext.navigate",
                {
                    "context": context,
                    "url": prefix + f"lab/tree/full_windowing.ipynb?reset&token={token}",
                    "wait": "interactive",
                },
            )
            _wait_for_js(
                bidi,
                context,
                "Boolean(window.jupyterapp?.started)",
                "JupyterLab application object after windowingMode=full reload",
                timeout=45.0,
            )
            _evaluate(bidi, context, "window.jupyterapp.started.then(() => true)")
            _evaluate(
                bidi,
                context,
                "window.jupyterapp.activatePlugin('jupyterlab-myst:executor').then(() => true)",
            )
            full_doc = _main_widget_expr("full_windowing.ipynb")
            _wait_for_js(
                bidi,
                context,
                f"{full_doc}?.node.querySelector('.myst a[href=\"#Far-Multi-Target\"]')",
                "full_windowing.ipynb initial render under windowingMode=full",
                timeout=45.0,
            )
            _evaluate(
                bidi,
                context,
                f"(() => {{ const w = {full_doc}; if (w) window.jupyterapp.shell.activateById(w.id); return true; }})()",
            )
            assert _evaluate(
                bidi,
                context,
                f"{full_doc}.node.querySelector('h3[data-jupyter-id=\"Far-Multi-Target\"]') === null",
            ), "Expected Far Multi Target to start unmounted under windowingMode=full"
            _click_element_js(
                bidi,
                context,
                f"{full_doc}.node.querySelector('.myst a[href=\"#Far-Multi-Target\"]')",
            )
            _wait_for_js(
                bidi,
                context,
                f"""(() => {{
                    const w = {full_doc};
                    const root = w?.node;
                    if (!root) return false;
                    const c = w.content;
                    if (c?.widgets?.some(cell => cell.isPlaceholder?.())) return false;
                    if (c?.viewportNode?.dataset?.isScrolling === 'true') return false;
                    const outer = root.querySelector('.jp-WindowedPanel-outer');
                    const el = root.querySelector('h3[data-jupyter-id="Far-Multi-Target"]');
                    if (!el || !outer) return false;
                    const r = el.getBoundingClientRect();
                    if (r.height <= 0) return false;
                    const delta = r.top - outer.getBoundingClientRect().top;
                    return delta >= -8 && delta <= 140;
                }})()""",
                "windowingMode=full mounting and aligning Far Multi Target",
                timeout=15.0,
            )

            # 5. Standalone RISE slide with MyST directive and H2 heading
            bidi.request(
                "browsingContext.navigate",
                {
                    "context": context,
                    "url": prefix + f"rise/rise_myst.ipynb?token={token}",
                    "wait": "complete",
                },
            )
            _wait_for_js(
                bidi,
                context,
                "document.querySelector('.myst h2[data-jupyter-id=\"RISE-MyST-Slide\"]')",
                "RISE MyST slide heading",
                timeout=30.0,
            )
            rise_headings = json.loads(
                _evaluate(
                    bidi,
                    context,
                    "JSON.stringify(Array.from(document.querySelectorAll('.myst h1, .myst h2')).map(h => [h.tagName, h.textContent.trim()]))",
                )
            )
            assert all(tag != "H1" for tag, _ in rise_headings), rise_headings
            assert sum(1 for _, text in rise_headings if "RISE MyST Slide" in text) == 1, rise_headings
            rise_body = _evaluate(
                bidi,
                context,
                "Array.from(document.querySelectorAll('.myst')).map(el => el.textContent).join('\\n')",
            )
            assert "RISE admonition body" in rise_body
            assert ":::{tip}" not in rise_body
            _click_element_js(
                bidi,
                context,
                "Array.from(document.querySelectorAll('.myst a')).find(a => a.textContent.trim() === 'Jump to slide anchor')",
            )
            _wait_for_js(
                bidi,
                context,
                "(() => { const el = document.querySelector('.myst h3[data-jupyter-id=\"RISE-Target\"]'); if (!el) return false; const r = el.getBoundingClientRect(); return r.top >= 0 && r.bottom <= window.innerHeight; })()",
                "RISE slide fragment anchor target visible",
                timeout=10.0,
            )
        finally:
            if bidi is not None:
                bidi.close()
            if browser is not None:
                _stop(browser)
            _stop(server)
