import subprocess
import os
from pathlib import Path
import hashlib
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
import sys
import pytest


NOTEBOOK_SUDOERS_PATH = "/etc/sudoers.d/notebook"


def test_python_dependencies_are_consistent():
    result = subprocess.run(
        [sys.executable, "-m", "pip", "check"],
        capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def run_cmd(cmd):
    """Utility to run a shell command and return its exit code and output."""
    process = subprocess.run(
        cmd, shell=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
    )
    return process.returncode, process.stdout.strip()

def test_cvmfs_runtime_packages():
    """Verify the final image keeps the CVMFS runtime packages and helpers."""
    packages = ["cvmfs", "autofs", "uuid-dev"]
    states = subprocess.run(
        ["dpkg-query", "-W", "-f=${Package} ${db:Status-Status}\\n", *packages],
        capture_output=True, text=True, check=True, timeout=30,
    ).stdout.splitlines()
    assert set(states) == {f"{package} installed" for package in packages}

    assert os.path.exists("/etc/init.d/autofs"), "autofs init script missing"

    code, output = run_cmd("command -v cvmfs_config")
    assert code == 0, f"cvmfs_config not found in PATH: {output}"


def test_guacamole_loads_the_shipped_clipboard_shim_by_content_hash():
    """Changing the shim must also invalidate the browser's cached script."""
    root = Path("/usr/local/tomcat/webapps/ROOT")
    shim = root / "mac-clipboard-shim.js"
    digest = hashlib.sha256(shim.read_bytes()).hexdigest()[:10]
    scripts = []

    class ScriptSources(HTMLParser):
        def handle_starttag(self, tag, attrs):
            if tag == "script":
                src = dict(attrs).get("src")
                if src and src.split("?")[0] == shim.name:
                    scripts.append(src)

    parser = ScriptSources()
    parser.feed((root / "index.html").read_text())
    parser.close()
    assert scripts == [f"{shim.name}?v={digest}"]


def test_rdp_clipboard_selection_sync():
    """A remote copy on CLIPBOARD must be available to a terminal pasting PRIMARY."""
    # Source the same hook as xrdp on a private display. Closing Xvfb also
    # stops the autocutsel processes, keeping the user's clipboard isolated.
    client = """
import time
import tkinter

root = tkinter.Tk()
root.withdraw()
root.clipboard_clear()
root.clipboard_append("remote clipboard text")
deadline = time.monotonic() + 10
while time.monotonic() < deadline:
    root.update()
    try:
        if root.selection_get(selection="PRIMARY") == "remote clipboard text":
            break
    except tkinter.TclError:
        pass  # PRIMARY can have no owner until the synchronizer starts.
    time.sleep(0.05)
else:
    raise AssertionError("CLIPBOARD text did not reach PRIMARY")
root.destroy()
"""
    subprocess.run(
        ["xvfb-run", "-a", "bash", "-ec",
         '. /etc/X11/Xsession.d/75neurodesk-clipboard-sync; exec "$1" -c "$2"',
         "bash", sys.executable, client],
        check=True, timeout=30,
    )


def test_tomcat_http_connector_and_guacamole_session_cookies():
    """Only settings on the active connector and session cookie take effect."""
    tomcat = Path("/usr/local/tomcat")
    server = ET.parse(tomcat / "conf/server.xml")
    connector, = server.findall("./Service/Connector[@protocol='HTTP/1.1']")
    assert int(connector.attrib["maxHttpRequestHeaderSize"]) >= 65536

    context = ET.parse(tomcat / "conf/context.xml").getroot()
    assert context.attrib["sessionCookiePath"] == "/"
    processor, = context.findall("CookieProcessor")
    assert processor.attrib["className"] == "org.apache.tomcat.util.http.Rfc6265CookieProcessor"
    assert processor.attrib["sameSiteCookies"] == "Lax"

    webapp = ET.parse(tomcat / "webapps/ROOT/WEB-INF/web.xml")
    cookie, = webapp.findall("./{*}session-config/{*}cookie-config")
    assert 0 < int(cookie.findtext("{*}max-age")) <= 86400
    assert cookie.findtext("{*}http-only") == "true"


def test_build_toolchain_removed():
    """Verify the broad build-only toolchain is not retained in the runtime image."""
    code, output = run_cmd("dpkg-query -W -f='${Status}' build-essential 2>/dev/null")
    assert code != 0, (
        "build-essential should be removed after build-only packages are purged. "
        f"Found: {output}"
    )


def test_grant_sudo_no():
    """Verify GRANT_SUDO=no removes Neurodesktop's managed passwordless sudo rule."""
    nb_user = os.environ.get("NB_USER", "jovyan")
    grant_sudo = os.environ.get("GRANT_SUDO", "").lower()

    if grant_sudo not in {"no", "n", "false", "0"}:
        pytest.skip("This assertion only applies when the container starts with GRANT_SUDO=no")

    assert not os.path.exists(NOTEBOOK_SUDOERS_PATH), (
        "GRANT_SUDO=no should remove Neurodesktop's managed passwordless sudo "
        f"rule for {nb_user}, but {NOTEBOOK_SUDOERS_PATH} still exists."
    )

    code, current_user = run_cmd("id -un")
    assert code == 0, f"Failed to determine current user: {current_user}"

    if os.geteuid() == 0:
        code, output = run_cmd(f"su -s /bin/bash -c 'sudo -n true' {nb_user}")
    elif current_user == nb_user:
        code, output = run_cmd("sudo -n true")
    else:
        pytest.skip(
            f"Test requires root or NB_USER ({nb_user}); current user is {current_user}"
        )

    assert code != 0, (
        "GRANT_SUDO=no should leave passwordless sudo unavailable unless the "
        f"runtime grants it separately. Output: {output}"
    )
