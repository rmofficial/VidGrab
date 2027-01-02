"""Static regression checks for the bundled WebView frontend."""

from pathlib import Path
import re


ROOT = Path(__file__).resolve().parents[2]
APP_JS = ROOT / "android" / "app" / "src" / "main" / "assets" / "www" / "js" / "app.js"
STYLES = ROOT / "android" / "app" / "src" / "main" / "assets" / "www" / "css" / "styles.css"
ANDROID_MAIN = ROOT / "android" / "app" / "src" / "main" / "java" / "com" / "vidgrab" / "app" / "MainActivity.kt"
SPLASH_VIEW = ROOT / "android" / "app" / "src" / "main" / "java" / "com" / "vidgrab" / "app" / "SplashOverlayView.kt"
ANDROID_RES = ROOT / "android" / "app" / "src" / "main" / "res"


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


def test_tab_switch_animates_only_changed_view_without_timer_cut():
    source = APP_JS.read_text(encoding="utf-8")
    body = _function_body(source, "switchTab")
    assert "is-tab-entering" in body
    assert "const changed = previous !== tab;" in body
    assert "if (activeView && (first || changed) && !prefersReducedMotion())" in body
    assert "addEventListener('animationend', onTabEnterEnd)" in body
    assert "setTimeout(endTabEnter, 450)" in body
    assert "window.scrollTo({ top: 0, behavior: 'auto' })" in body
    assert "from-right" not in body and "from-left" not in body
    assert "TAB_ORDER" not in source


def test_view_switch_uses_non_clipping_fade_without_child_replays():
    css = STYLES.read_text(encoding="utf-8")
    assert re.search(r"\.view\s*\{\s*animation:\s*none;\s*\}", css)
    assert "@keyframes viewOpen" in css
    assert "animation: viewOpen" in css
    assert "from-right" not in css and "from-left" not in css
    assert "translate3d(18px" not in css and "translate3d(-18px" not in css
    view_keyframes = css[css.index("@keyframes viewOpen"): css.index("@keyframes fadeIn")]
    assert "translate3d(0, 4px, 0)" in view_keyframes
    assert "translate3d(0, 0, 0)" in view_keyframes
    # Start partially visible: unhiding a display:none view from opacity 0
    # showed a blank white frame before the fade began.
    assert re.search(r"from\s*\{\s*opacity:\s*0\.45;", view_keyframes)
    assert "from { opacity: 0;" not in view_keyframes
    assert "translate3d(0, 6px, 0)" not in css
    assert "is-tab-entering .result" not in css
    # Children inside tab views must not carry static entrance animations;
    # otherwise they replay whenever display:none is toggled on tab switch.
    for selector in (".notice", ".loading-card", ".result", ".dl-card", ".empty-card", ".status-box"):
        rules = re.findall(r"\n" + re.escape(selector) + r"\s*\{([^}]*)\}", css)
        assert rules, f"missing {selector} rule"
        assert all("animation:" not in rule for rule in rules), f"{selector} still animates statically"
    assert re.search(r"\.enter-fade\s*\{[^}]*animation: fadeUp", css, re.S)
    assert "@keyframes fadeUp" in css
    assert ".option-row:active" in css
    assert "opacity: 0.78;" in css
    assert ".radio .icon" in css and "transform: scale(0.55)" in css


def test_dynamic_reveals_animate_once_and_clean_up():
    source = APP_JS.read_text(encoding="utf-8")
    helper = _function_body(source, "animateIn")
    assert "classList.remove('enter-fade')" in helper
    assert "classList.add('enter-fade')" in helper
    assert "addEventListener('animationend', cleanup)" in helper
    assert "addEventListener('animationcancel', cleanup)" in helper
    assert "event.target !== el" in helper
    assert "prefersReducedMotion()" in helper
    for name in ("renderAnalyzeError", "setAnalyzing", "renderResult"):
        assert f"animateIn(els." in _function_body(source, name)


def test_reduced_motion_skips_view_and_custom_entrances():
    css = STYLES.read_text(encoding="utf-8")
    blocks = re.findall(r"@media \(prefers-reduced-motion: reduce\) \{(.*?)\n\}", css, re.S)
    assert any(
        ".view.is-tab-entering" in block
        and ".enter-fade" in block
        and "animation: none !important;" in block
        for block in blocks
    ), "missing reduced-motion rule for view/child entrances"
    source = APP_JS.read_text(encoding="utf-8")
    helper = _function_body(source, "prefersReducedMotion")
    assert "prefers-reduced-motion: reduce" in helper


def test_native_splash_waits_for_first_ui_frame():
    source = APP_JS.read_text(encoding="utf-8")
    helper = _function_body(source, "notifyNativeUiReady")
    assert "window.requestAnimationFrame(() => window.requestAnimationFrame(send))" in helper
    assert "window.VidGrabNative.notifyUiReady()" in helper
    init_body = _function_body(source, "init")
    assert "notifyNativeUiReady();" in init_body
    assert "setTimeout(startDeferredStartup, 1400);" in init_body
    assert "setTimeout(startDeferredStartup, 40);" in init_body
    assert init_body.index("notifyNativeUiReady();") < init_body.index("startDeferredStartup")
    events_body = _function_body(source, "bindEvents")
    assert "window.VidGrabOnSplashHidden = function () {" in events_body
    assert "startDeferredStartup();" in events_body
    deferred = _function_body(source, "startDeferredStartup")
    assert "checkHealth();" in deferred
    assert "loadSites();" in deferred
    assert "checkHealth();" not in init_body
    assert "loadSites();" not in init_body
    activity = ANDROID_MAIN.read_text(encoding="utf-8")
    assert "fun notifyUiReady()" in activity
    assert "setOnExitAnimationListener" in activity
    assert "SPLASH_MAX_WAIT_MS" in activity
    assert "SPLASH_MIN_VISIBLE_MS = 300L" in activity
    assert "SPLASH_REVEAL_MS = 190L" in activity
    assert "systemSplashHandled" in activity
    assert "webViewReady" in activity
    assert "splashView.remove()" in activity
    assert "SYSTEM_SPLASH_FADE_MS" not in activity
    assert "kickBackendAutoStartAfterSplash()" in activity
    assert "if (coldStartUiReady) maybeAutoStartBackendOnResume()" in activity
    assert "window.VidGrabOnSplashHidden && window.VidGrabOnSplashHidden();" in activity
    create_body = activity[
        activity.index("override fun onCreate(savedInstanceState: Bundle?)") : activity.index("// ------------------------------------------------------------ WebView setup")
    ]
    assert "WebView(this)" not in create_body
    assert "loadUrl(" not in create_body
    assert "scheduleWebViewInit(root)" in create_body
    assert "private fun initializeWebView()" in activity
    assert "OnPreDrawListener" in activity
    assert "root.postOnAnimation(runnable)" in activity
    assert "cancelScheduledWebViewInit()" in activity
    application = (ANDROID_MAIN.parent / "VidGrabApplication.kt").read_text(encoding="utf-8")
    assert "EmbeddedBackend.ensureStarted" not in application
    overlay = SPLASH_VIEW.read_text(encoding="utf-8")
    assert "fun beginIntro()" in overlay
    assert "ValueAnimator.areAnimatorsEnabled()" in overlay


def test_native_splash_matches_system_splash():
    colors = (ANDROID_RES / "values" / "colors.xml").read_text(encoding="utf-8")
    assert '<color name="splash_background">#08070F</color>' in colors
    themes = (ANDROID_RES / "values" / "themes.xml").read_text(encoding="utf-8")
    assert "@drawable/splash_window_background" in themes
    v31_themes = (ANDROID_RES / "values-v31" / "themes.xml").read_text(encoding="utf-8")
    assert "@color/splash_background" in v31_themes
    assert "@drawable/ic_splash_logo" in v31_themes
    window_bg = (ANDROID_RES / "drawable" / "splash_window_background.xml").read_text(encoding="utf-8")
    assert "@color/splash_background" in window_bg
    assert "@drawable/ic_splash_logo" in window_bg
    overlay = SPLASH_VIEW.read_text(encoding="utf-8")
    assert 'SPLASH_BACKGROUND = "#08070F"' in overlay
    assert "drawBitmap(logo" in overlay
