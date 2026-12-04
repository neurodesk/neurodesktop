"""Build-time contract and JS/DOM behavior tests for patch_jupyterlab_myst.py.

The upstream source fixtures mirror the patched sections of jupyterlab-myst
v2.7.0 so the unit suite exercises the patcher and its generated TypeScript
without network access; the real upstream drift check runs during the Docker
image build against the cloned jupyterlab-myst tag.
"""

from __future__ import annotations

import os
from pathlib import Path
import subprocess

import pytest

from testlib import load_source_module


UPSTREAM_WIDGET_TSX = """import { IRenderMime } from '@jupyterlab/rendermime-interfaces';
import { ISignal, Signal } from '@lumino/signaling';
import { FrontmatterBlock } from '@myst-theme/frontmatter';
import { ISanitizer, VDomModel, VDomRenderer } from '@jupyterlab/apputils';
import { IRenderMimeRegistry } from '@jupyterlab/rendermime';
import { References } from 'myst-common';
import type { FrontmatterParts } from 'myst-common';
import type { SiteAction, SiteExport } from 'myst-config';
import { PageFrontmatter } from 'myst-frontmatter';
import { SourceFileKind } from 'myst-spec-ext';
import {
  ArticleProvider,
  TabStateProvider,
  Theme,
  ThemeProvider
} from '@myst-theme/providers';
import { MyST } from 'myst-to-react';
import React from 'react';
import {
  UserExpressionsProvider,
  ITaskItemChange,
  ITaskItemController,
  TaskItemControllerProvider,
  SanitizerProvider
} from './providers';
import { renderers } from './renderers';
import { IUserExpressionMetadata } from './userExpressions';
import { linkFactory } from './transforms';

type Frontmatter = Omit<PageFrontmatter, 'parts' | 'downloads'> & {
  parts?: FrontmatterParts;
  downloads?: SiteAction[];
  exports?: SiteExport[];
};

export class MySTWidget extends VDomRenderer<any> {
  private _trusted?: boolean = false;
  set trusted(value: boolean | undefined) {
    this._trusted = value;
    this.update();
  }

  protected render(): React.JSX.Element {
    const { references, frontmatter, mdast, expressions } = this.model;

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
                  )}
                  <MyST ast={mdast}></MyST>
                </ArticleProvider>
              </TabStateProvider>
            </UserExpressionsProvider>
          </SanitizerProvider>
        </ThemeProvider>
      </TaskItemControllerProvider>
    );
  }
}
"""

UPSTREAM_RENDERERS_TSX = """import { DEFAULT_RENDERERS } from 'myst-to-react';
import { MermaidNodeRenderer } from '@myst-theme/diagrams';
import { mergeRenderers } from '@myst-theme/providers';
import type { NodeRenderers } from '@myst-theme/providers';
import { InlineExpression, ListItem } from './components';
import { useSanitizer } from './providers';

const labRenderers: NodeRenderers = {
  mermaid: MermaidNodeRenderer,
};

export const renderers = mergeRenderers([DEFAULT_RENDERERS, labRenderers]);
"""

UPSTREAM_LINKS_TSX = """import React from 'react';

export const linkFactory = (resolver: any, linkHandler: any) =>
  (props: any): JSX.Element => {
    const ref = React.useRef<HTMLAnchorElement>(null);
    const { to: url } = props;
    React.useEffect(() => {
      if (!ref || !ref.current || !resolver) {
        return;
      }
      handleAnchor(ref.current, resolver, linkHandler);
    }, [ref, url]);
    return (
      <a href={url} ref={ref} className={props.className}>
        {props.children}
      </a>
    );
  };
"""

UPSTREAM_INDEX_TS = """import { mystMarkdownRendererFactory } from './mime';

const executorPlugin = {
  id: 'jupyterlab-myst:executor',
  activate: (app: JupyterFrontEnd, tracker: INotebookTracker) => {
    console.log('Using jupyterlab-myst:executor');
  }
};
"""


def load_patcher_module():
    return load_source_module(
        "jupyterlab_myst_patch",
        "/opt/neurodesktop/patch_jupyterlab_myst.py",
        "config/jupyter/patch_jupyterlab_myst.py",
    )


def seed_upstream_myst_tree(root: Path) -> Path:
    src = root / "src"
    (src / "transforms").mkdir(parents=True)
    (src / "widget.tsx").write_text(UPSTREAM_WIDGET_TSX, encoding="utf-8")
    (src / "renderers.tsx").write_text(UPSTREAM_RENDERERS_TSX, encoding="utf-8")
    (src / "transforms" / "links.tsx").write_text(UPSTREAM_LINKS_TSX, encoding="utf-8")
    (src / "index.ts").write_text(UPSTREAM_INDEX_TS, encoding="utf-8")
    return root


def test_patch_applies_cleanly_and_is_idempotent(tmp_path: Path) -> None:
    patcher = load_patcher_module()
    repo_dir = seed_upstream_myst_tree(tmp_path / "myst")

    assert patcher.patch_source_tree(repo_dir) is True
    assert patcher.patch_source_tree(repo_dir) is False

    src = repo_dir / "src"
    assert (src / "frontmatter.tsx").is_file()
    assert (src / "navigation.ts").is_file()
    assert "getDisplayFrontmatter(frontmatter)" in (src / "widget.tsx").read_text(
        encoding="utf-8"
    )
    assert "'data-jupyter-id': jupyterId" in (src / "renderers.tsx").read_text(
        encoding="utf-8"
    )
    assert "registerNotebookTracker(tracker);" in (src / "index.ts").read_text(
        encoding="utf-8"
    )
    assert "target={isFragmentLink ? '_self' : undefined}" in (
        src / "transforms" / "links.tsx"
    ).read_text(encoding="utf-8")


def test_patch_refuses_upstream_pr301_frontmatter_file(tmp_path: Path) -> None:
    """Fail loudly when a newer upstream MyST release already includes PR #301."""
    patcher = load_patcher_module()
    repo_dir = seed_upstream_myst_tree(tmp_path / "myst")
    (repo_dir / "src" / "frontmatter.ts").write_text(
        "export function getDisplayFrontmatter() {}\n", encoding="utf-8"
    )

    with pytest.raises(ValueError, match="retire the PR #301 backport"):
        patcher.patch_source_tree(repo_dir)

    assert not (repo_dir / "src" / "navigation.ts").exists()
    assert (repo_dir / "src" / "widget.tsx").read_text(
        encoding="utf-8"
    ) == UPSTREAM_WIDGET_TSX


def test_patch_fails_atomically_on_anchor_drift(tmp_path: Path) -> None:
    """An anchor mismatch in any file must fail without modifying other files."""
    patcher = load_patcher_module()
    repo_dir = seed_upstream_myst_tree(tmp_path / "myst")
    (repo_dir / "src" / "index.ts").write_text("// upstream changed\n", encoding="utf-8")

    with pytest.raises(ValueError, match="index.ts"):
        patcher.patch_source_tree(repo_dir)

    assert not (repo_dir / "src" / "frontmatter.tsx").exists()
    assert not (repo_dir / "src" / "navigation.ts").exists()
    assert (repo_dir / "src" / "widget.tsx").read_text(
        encoding="utf-8"
    ) == UPSTREAM_WIDGET_TSX


def test_patched_frontmatter_and_navigation_dom_behavior(tmp_path: Path) -> None:
    """Execute the generated TypeScript modules in jsdom to verify behavior."""
    if not os.environ.get("NEURODESKTOP_LAUNCHER_TEST_NODE_MODULES"):
        pytest.fail(
            "Set NEURODESKTOP_LAUNCHER_TEST_NODE_MODULES as described in docs/testing.md"
        )
    patcher = load_patcher_module()
    repo_dir = seed_upstream_myst_tree(tmp_path / "myst")
    assert patcher.patch_source_tree(repo_dir) is True

    result = subprocess.run(
        [
            "node",
            str(Path(__file__).with_name("myst_patch_cases.cjs")),
            str(repo_dir / "src"),
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
