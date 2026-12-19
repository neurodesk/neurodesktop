"""Jupyter server extension behind the file-browser ASTRA viewer.

The JupyterLab widget factory registered by ``neurodesk-launcher`` cannot run
:func:`neurodesk_astra_view.graph.build_graph` in the browser, so this
extension answers two questions for it over authenticated HTTP:

``GET /neurodesk-astra-view/graph?spec=<path>[&universe_id=<id>][&run=<path>]``
    The complete viewer JSON model for a spec inside the Jupyter server root.
    Paths are workspace-relative; anything absolute, traversing, or resolving
    outside the server root is a 404 before any file is read. Inside the root,
    ``build_graph`` keeps its own confinement (reads stay under the ASTRA
    project root) and turns parse failures into a renderable invalid graph.

``GET /neurodesk-astra-view/asset/(esm|css)``
    The same frontend the anywidget inlines: the self-contained SVG renderer
    in ``static/index.js`` and ``static/style.css``. Serving them from this
    package is what keeps the file-browser viewer and the notebook widget
    pixel-for-pixel the same code with no second copy to drift.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
from pathlib import Path
import re
from typing import Any

from jupyter_server.base.handlers import APIHandler, JupyterHandler
from jupyter_server.utils import url_path_join
from tornado import web

from .graph import build_graph

_STATIC = Path(__file__).with_name("static")
_UNIVERSE_ID_RE = re.compile(r"^[a-z][a-z0-9_]*$")
_RUN_CANDIDATES = (
    "run-manifest.json",
    "manifest.json",
    "status.json",
    "ro-crate-metadata.json",
)


def _json_safe(value: Any) -> Any:
    """Replace non-finite floats so responses are always strict RFC 8259 JSON."""
    if isinstance(value, float):
        if math.isnan(value):
            return "NaN"
        if math.isinf(value):
            return "Infinity" if value > 0 else "-Infinity"
        return value
    if isinstance(value, list):
        return [_json_safe(item) for item in value]
    if isinstance(value, dict):
        return {key: _json_safe(item) for key, item in value.items()}
    return value


def _confine_run_directory(root: Path, run_path: Path) -> None:
    """Reject symlinks inside a confined run directory that escape *root* or *run_path*."""
    root_str = os.path.normpath(os.path.realpath(root))
    dir_str = os.path.normpath(os.path.realpath(run_path))
    if dir_str == root_str:
        safe_dir = root_str
    elif dir_str.startswith(root_str + os.sep):
        safe_dir = dir_str
    else:
        raise ValueError("run directory escapes the workspace")
    if not os.path.isdir(safe_dir):
        return
    for name in _RUN_CANDIDATES:
        candidate = os.path.normpath(os.path.join(safe_dir, name))
        if not candidate.startswith(safe_dir + os.sep):
            raise ValueError(f"run evidence escapes the workspace: {name}")
        if os.path.lexists(candidate):
            resolved = os.path.normpath(os.path.realpath(candidate))
            if not resolved.startswith(root_str + os.sep) or not resolved.startswith(
                safe_dir + os.sep
            ):
                raise ValueError(f"run evidence escapes the workspace: {name}")


def _assets() -> dict[str, tuple[str, str]]:
    """The two frontend assets, read fresh so tests see the shipped files."""
    esm = (_STATIC / "index.js").read_text(encoding="utf-8")
    css = (_STATIC / "style.css").read_text(encoding="utf-8")
    return {
        "esm": ("text/javascript; charset=utf-8", esm),
        "css": ("text/css; charset=utf-8", css),
    }


def resolve_confined(root: Path, raw: str) -> Path:
    """Map a workspace-relative request path to a real path under *root*.

    Raises ``ValueError`` rather than guessing: absolute paths, ``..``
    segments, and symlinks that resolve outside the root are all rejected
    before anything is read. The file itself may not exist yet --
    ``build_graph`` renders that as an invalid graph with the message.
    """
    if not raw:
        raise ValueError("empty path")
    candidate = Path(raw)
    if candidate.is_absolute() or ".." in candidate.parts:
        raise ValueError(f"path escapes the workspace: {raw}")
    root_str = os.path.realpath(root)
    resolved_str = os.path.realpath(os.path.normpath(os.path.join(root_str, raw)))
    if not (resolved_str == root_str or resolved_str.startswith(root_str + os.sep)):
        raise ValueError(f"path escapes the workspace: {raw}")
    return Path(resolved_str)


def validate_universe_id(raw: str) -> str:
    """Validate an ASTRA 0.1 in-file universe identifier (or empty for spec-only)."""
    if raw == "":
        return ""
    if not _UNIVERSE_ID_RE.fullmatch(raw):
        raise ValueError(f"invalid ASTRA universe_id: {raw!r}")
    return raw


class AstraGraphHandler(APIHandler):
    """Build the viewer JSON model for a confined spec/universe/run triple."""

    @web.authenticated
    async def get(self) -> None:
        root = Path(self.settings["server_root_dir"]).expanduser()
        spec = self.get_query_argument("spec")
        has_universe_id = "universe_id" in self.request.query_arguments
        universe_id_raw = self.get_query_argument("universe_id", default=None)
        universe_path_raw = self.get_query_argument("universe", default=None)
        run = self.get_query_argument("run", default=None)
        try:
            spec_path = resolve_confined(root, spec)
            run_path = resolve_confined(root, run) if run else None
            if run_path is not None:
                _confine_run_directory(root, run_path)
            universe: str | None = None
            if has_universe_id:
                universe = validate_universe_id(universe_id_raw or "")
            elif universe_path_raw:
                # Reject escaping legacy path arguments with 404 before build_graph.
                resolve_confined(root, universe_path_raw)
                universe = universe_path_raw
        except ValueError as error:
            raise web.HTTPError(404, reason=str(error)) from error
        loop = asyncio.get_running_loop()
        graph = await loop.run_in_executor(
            None, build_graph, spec_path, universe, run_path
        )
        self.finish(json.dumps(_json_safe(graph), allow_nan=False))


class AstraAssetHandler(JupyterHandler):
    """Serve the packaged viewer frontend to the JupyterLab document widget."""

    @web.authenticated
    def get(self, name: str) -> None:
        content_type, body = _assets()[name]
        self.set_header("Content-Type", content_type)
        self.set_header("Cache-Control", "no-cache")
        self.finish(body)


def _jupyter_server_extension_points() -> list[dict[str, str]]:
    return [{"module": "neurodesk_astra_view.serverext"}]


def _load_jupyter_server_extension(server_app) -> None:
    web_app = server_app.web_app
    base_url = web_app.settings["base_url"]
    web_app.add_handlers(
        ".*$",
        [
            (
                url_path_join(base_url, "neurodesk-astra-view", "graph"),
                AstraGraphHandler,
            ),
            (
                url_path_join(base_url, "neurodesk-astra-view", "asset", "(esm|css)"),
                AstraAssetHandler,
            ),
        ],
    )
