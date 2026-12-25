"""Widget browser clicks reach their target or name what stopped them."""

from urllib.parse import quote

import pytest

from test_widget_compatibility_image import (
    _click_dom_element,
    _start_firefox_with_webgl_probe,
)

TARGET = "document.querySelector('#target')"
CLICKED = "window.clicked.join(',')"
PAGE = """<!doctype html><style>
    #target {position:absolute;left:40px;top:60px;width:180px;height:40px}
    .tour-scrim {position:fixed;inset:0;z-index:10}
    </style><button id="target"><span id="label">Run</span></button><script>
    window.clicked = [];
    document.addEventListener('click', event => clicked.push(event.target.id));
    window.cover = () => {
        const scrim = document.createElement('div');
        scrim.className = 'tour-scrim';
        document.body.append(scrim);
        return scrim;
    };
    </script>"""


@pytest.fixture
def page(tmp_path):
    browser = _start_firefox_with_webgl_probe(tmp_path, attempts=1)
    try:
        browser.bidi.request("browsingContext.navigate", {
            "context": browser.context, "url": "data:text/html," + quote(PAGE),
            "wait": "complete",
        })
        yield browser.bidi, browser.context
    finally:
        browser.close()


def test_click_reaches_an_exposed_target_through_its_child(page):
    bidi, context = page

    _click_dom_element(bidi, context, TARGET)

    assert bidi.evaluate(context, CLICKED) == "label"


def test_click_waits_for_a_brief_cover(page):
    bidi, context = page
    bidi.evaluate(context, "const scrim = cover(); setTimeout(() => scrim.remove(), 1000)")

    _click_dom_element(bidi, context, TARGET)

    assert bidi.evaluate(context, CLICKED) == "label"


def test_click_names_the_element_covering_its_target(page):
    bidi, context = page
    bidi.evaluate(context, "cover(); true")

    with pytest.raises(AssertionError, match="tour-scrim") as failure:
        _click_dom_element(bidi, context, TARGET, timeout=1)

    assert TARGET in str(failure.value)
    assert bidi.evaluate(context, "window.clicked.length") == 0


def test_click_names_a_missing_target(page):
    bidi, context = page
    missing = "document.querySelector('#missing')"

    with pytest.raises(AssertionError) as failure:
        _click_dom_element(bidi, context, missing, timeout=1)

    assert missing in str(failure.value)
    assert bidi.evaluate(context, "window.clicked.length") == 0
