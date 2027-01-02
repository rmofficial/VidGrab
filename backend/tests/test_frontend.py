"""Static regression checks for the bundled WebView frontend."""

from pathlib import Path
import re


ROOT = Path(__file__).resolve().parents[2]
APP_JS = ROOT / "android" / "app" / "src" / "main" / "assets" / "www" / "js" / "app.js"
STYLES = ROOT / "android" / "app" / "src" / "main" / "assets" / "www" / "css" / "styles.css"


def _function_body(source: str, name: str) -> str:
    start = source.index(f"function {name}(")
    brace = source.index("{", start)
    depth = 0
    for pos in range(brace, len(source)):
        if source[pos] == "{":
            depth += 1
        elif source[pos] == "}":
            depth -= 1
            if depth == 0:
                return source[start : pos + 1]
    raise AssertionError(f"unterminated function {name}")


def test_failed_fetch_does_not_restore_previous_preview():
    source = APP_JS.read_text(encoding="utf-8")
    body = _function_body(source, "handleAnalyze")
    assert "Remember the previous preview" not in body
    assert "previous.expiresAt" not in body
    assert "state.analysisError = analyzeErrorInfo(err);" in body


def test_render_analyze_error_scrolls_card_into_view():
    source = APP_JS.read_text(encoding="utf-8")
    body = _function_body(source, "renderAnalyzeError")
    assert "els.analyzeError.hidden = false;" in body
    assert re.search(
        r"setTimeout\(.*els\.analyzeError\.scrollIntoView\(\{ behavior: 'smooth', block: 'center' \}\)",
        body,
        re.S,
    )


def test_notice_keeps_scroll_margins_clear_of_bottom_nav():
    css = STYLES.read_text(encoding="utf-8")
    match = re.search(r"\n\.notice\s*\{([^}]*)\}", css, re.S)
    assert match, "missing .notice rule"
    rule = match.group(1)
    assert "scroll-margin-top: 16px" in rule
    assert "scroll-margin-bottom: calc(var(--nav-space) + 16px)" in rule


def test_tab_switch_animates_only_changed_view_directionally():
    source = APP_JS.read_text(encoding="utf-8")
    body = _function_body(source, "switchTab")
    assert "is-tab-entering" in body
    assert "from-right" in body and "from-left" in body and "from-up" in body
    assert "const changed = previous !== tab;" in body
    assert "if (activeView && (first || changed))" in body
    assert "window.scrollTo({ top: 0, behavior: 'auto' })" in body


def test_view_switch_suppresses_child_entrance_restarts():
    css = STYLES.read_text(encoding="utf-8")
    assert re.search(r"\.view\s*\{\s*animation:\s*none;\s*\}", css)
    for name in ("viewOpen", "viewEnterRight", "viewEnterLeft"):
        assert f"@keyframes {name}" in css
        assert f"animation: {name}" in css
    assert ".view.is-tab-entering .result," in css
    assert "animation: none !important;" in css
    assert ".option-row:active" in css
    assert "opacity: 0.78;" in css
    assert ".radio .icon" in css and "transform: scale(0.55)" in css
