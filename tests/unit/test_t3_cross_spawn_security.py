"""Guard the patched cross-spawn copy bundled with the T3 server."""

import re

from packaging.version import Version

from testlib import repo_path


def t3_install_layer() -> str:
    dockerfile = repo_path("Dockerfile").read_text(encoding="utf-8")
    return dockerfile.split('ARG T3_CODE_VERSION="', maxsplit=1)[1].split(
        "# Expose the installed agent families", maxsplit=1
    )[0]


def test_t3_bundled_cross_spawn_is_replaced_with_a_fixed_verified_release():
    layer = t3_install_layer()
    version = re.search(
        r'^ARG T3_CROSS_SPAWN_VERSION="([^"\n]+)"$', layer, re.MULTILINE
    )

    assert version is not None
    assert Version(version.group(1)) >= Version("7.1.0")
    assert re.search(
        r'^ARG T3_CROSS_SPAWN_SHA512="[0-9a-f]{128}"$', layer, re.MULTILINE
    )
    assert (
        'https://registry.npmjs.org/cross-spawn/-/cross-spawn-${T3_CROSS_SPAWN_VERSION}.tgz'
        in layer
    )
    assert 'require("/opt/t3-code/node_modules/cross-spawn/package.json").version' in layer
    assert (
        'test "$(node -p \'require("/opt/t3-code/node_modules/'
        'cross-spawn/package.json").version\')" = "7.0.6";'
        in layer
    )
    assert 'rm -rf /opt/t3-code/node_modules/cross-spawn' in layer
    assert (
        'tar -xzf /tmp/cross-spawn.tgz -C /opt/t3-code/node_modules/cross-spawn '
        '--strip-components=1 --no-same-owner'
        in layer
    )
    assert layer.index('sha512sum -c -') < layer.index(
        'rm -rf /opt/t3-code/node_modules/cross-spawn'
    )
    assert layer.index('rm /tmp/cross-spawn.tgz') < layer.index(
        'find /opt/t3-code -type f -name "*.map" -delete'
    )
