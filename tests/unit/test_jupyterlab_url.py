"""The browser-test URL check accepts document routes within the same Lab app."""

import pytest

from testlib import assert_jupyterlab_url


ORIGIN = "http://127.0.0.1:44739"
HUB_LAB = "/user/workspace-test/lab"


@pytest.mark.parametrize("app,route", [
    ("/lab", ""),
    ("/lab", "/"),
    ("/lab", "?token=test"),
    ("/lab/", "tree/a%20report.md"),
    (HUB_LAB, "/tree/report.html#heading"),
    (HUB_LAB, "/workspaces/reports/tree/a%20report.md"),
])
def test_accepts_jupyterlab_routes(app, route):
    assert_jupyterlab_url(ORIGIN + app + route, ORIGIN + app)


@pytest.mark.parametrize("app,destination", [
    ("/lab", ORIGIN + "/home/jovyan/a%20report.md"),
    ("/lab", ORIGIN + "/files/a%20report.md"),
    ("/lab", ORIGIN + "/lab-other/tree/report.md"),
    (HUB_LAB, ORIGIN + "/user/another-user/lab/tree/report.md"),
    (HUB_LAB, ORIGIN + "/lab/tree/report.md"),
    (HUB_LAB, "http://127.0.0.1:44740" + HUB_LAB),
    (HUB_LAB, "https://127.0.0.1:44739" + HUB_LAB),
    (HUB_LAB, "http://example.org:44739" + HUB_LAB),
])
def test_rejects_navigation_outside_jupyterlab(app, destination):
    with pytest.raises(AssertionError):
        assert_jupyterlab_url(destination, ORIGIN + app)
