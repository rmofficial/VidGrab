package com.vidgrab.app

import android.Manifest
import android.animation.ValueAnimator
import android.annotation.SuppressLint
import android.app.Activity
import android.app.DownloadManager
import android.content.ActivityNotFoundException
import android.content.BroadcastReceiver
import android.content.ClipData
import android.content.ClipboardManager
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.content.pm.PackageManager
import android.graphics.Color
import android.graphics.drawable.ColorDrawable
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.CountDownTimer
import android.os.Environment
import android.os.Looper
import android.os.SystemClock
import android.provider.OpenableColumns
import android.provider.Settings
import android.util.Log
import android.view.View
import android.view.ViewTreeObserver
import android.view.ViewGroup
import android.view.animation.DecelerateInterpolator
import android.webkit.ConsoleMessage
import android.webkit.JavascriptInterface
import android.webkit.WebChromeClient
import android.webkit.WebResourceError
import android.webkit.WebResourceRequest
import android.webkit.WebResourceResponse
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.FrameLayout
import android.widget.Toast
import androidx.core.content.ContextCompat
import androidx.core.content.FileProvider
import androidx.core.view.ViewCompat
import androidx.core.view.WindowCompat
import androidx.core.view.WindowInsetsCompat
import androidx.core.view.WindowInsetsControllerCompat
import androidx.webkit.WebViewAssetLoader
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.net.HttpURLConnection
import java.net.URL
import java.net.URLDecoder
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicReference

/**
 * Single-activity host for the VidGrab web UI.
 *
 * The UI is a local web app served from `assets/www` through WebViewAssetLoader.
 * This activity exposes a small, deliberately narrow JavaScript bridge for things
 * the web layer cannot do on its own: clipboard access, haptics-free toasts,
 * system bar styling, opening links and handing finished files to the
 * foreground [DownloadService] (with legacy DownloadManager support for files
 * saved before v1.3) in the public Downloads/VidGrab folder.
 */
class MainActivity : Activity() {

    private var webView: WebView? = null
    private var rootView: FrameLayout? = null
    private var webContainer: FrameLayout? = null
    private var assetLoader: WebViewAssetLoader? = null
    private var webViewInitRunnable: Runnable? = null
    private var webViewInitPreDrawListener: ViewTreeObserver.OnPreDrawListener? = null
    private var currentBgColor = Color.parseColor("#08070F")
    private var splashOverlay: SplashOverlayView? = null
    private var splashIntroStarted = false
    private var splashRevealStarted = false
    private var splashUiReady = false
    private var splashIntroStartedAt = 0L
    private var splashReadyRunnable: Runnable? = null
    private var splashTimeoutRunnable: Runnable? = null
    private var coldStartUiReady = false
    private var appDark = true
    private var pageLoaded = false
    private var webViewPaused = false
    private var activityResumed = false
    private var lastJsResumeAt = 0L
    private var pendingShareText: String? = null
    private var legacyReceiverRegistered = false
    private var serviceReceiverRegistered = false
    private val backendAutoStartLock = Any()
    private var backendAutoStartBusy = false
    private var backendAutoStartStatus = "idle"
    private var backendAutoStartMessage = ""
    private var backendAutoStartUrl = ""
    private var backendAutoStartPort = 0
    private var backendAutoStartLastAttemptAt = 0L

    private val prefs by lazy { getSharedPreferences("vidgrab_native", Context.MODE_PRIVATE) }
    private val trackedLock = Any()
    private val trackedJobs = LinkedHashMap<String, TrackedDownload>()
    private val pendingSaveLock = Any()

    private data class TrackedDownload(
        val downloadId: Long,
        val jobId: String,
        val fileName: String,
        val mimeType: String,
    )

    private data class PendingSave(
        val fileUrl: String,
        val fileName: String,
        val mimeType: String,
        val jobId: String,
        val apiKey: String,
    )

    // ------------------------------------------------------------------ lifecycle
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)

        WindowCompat.setDecorFitsSystemWindows(window, false)
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.P) {
            window.attributes = window.attributes.apply {
                layoutInDisplayCutoutMode = android.view.WindowManager.LayoutParams.LAYOUT_IN_DISPLAY_CUTOUT_MODE_SHORT_EDGES
            }
        }

        val dark = prefs.getBoolean(KEY_LAST_DARK, true)
        val bgHex = prefs.getString(KEY_LAST_BG, null) ?: if (dark) "#08070F" else "#F5F3FB"
        val initialBg = parseColorOr(bgHex, if (dark) Color.parseColor("#08070F") else Color.parseColor("#F5F3FB"))
        currentBgColor = initialBg

        val root = FrameLayout(this)
        root.setBackgroundColor(initialBg)
        // The web content stays inside the system-bar/IME padding, while the
        // splash overlay is a sibling that draws edge-to-edge behind the
        // transparent status and navigation bars. The WebView is added to this
        // container only after the first frame has been presented, so its
        // Chromium initialisation never delays the cold-start window.
        val content = FrameLayout(this)
        rootView = root
        webContainer = content
        root.addView(
            content,
            FrameLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT),
        )
        val splash = SplashOverlayView(this)
        root.addView(
            splash,
            FrameLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT),
        )
        splashOverlay = splash
        setContentView(root)

        appDark = dark
        applySystemBars(dark, bgHex, persist = false)
        ViewCompat.setOnApplyWindowInsetsListener(root) { _, insets ->
            val bars = insets.getInsets(
                WindowInsetsCompat.Type.systemBars() or WindowInsetsCompat.Type.displayCutout()
            )
            val ime = insets.getInsets(WindowInsetsCompat.Type.ime())
            content.setPadding(bars.left, bars.top, bars.right, maxOf(bars.bottom, ime.bottom))
            insets
        }
        ViewCompat.requestApplyInsets(root)

        scheduleSplashIntroFallback()
        scheduleSplashRevealTimeout()
        scheduleWebViewInit(root)

        loadTrackedDownloads()
        registerDownloadReceiver()

        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            registerBackCallback()
        }

        // A share from another app can start (or re-deliver to) this activity.
        handleShareIntent(intent)
    }

    // ------------------------------------------------------------ WebView setup
    private fun scheduleWebViewInit(root: FrameLayout) {
        if (webView != null || webViewInitPreDrawListener != null) return
        val listener = object : ViewTreeObserver.OnPreDrawListener {
            override fun onPreDraw(): Boolean {
                if (webViewInitPreDrawListener === this) {
                    webViewInitPreDrawListener = null
                    if (root.viewTreeObserver.isAlive) {
                        root.viewTreeObserver.removeOnPreDrawListener(this)
                    }
                    // Run after the first frame is presented. Creating a WebView
                    // initialises Chromium on the main thread and can take a few
                    // hundred milliseconds; doing that before the first frame
                    // makes cold start feel slow.
                    val runnable = Runnable { initializeWebView() }
                    webViewInitRunnable = runnable
                    root.postOnAnimation(runnable)
                }
                return true
            }
        }
        webViewInitPreDrawListener = listener
        root.viewTreeObserver.addOnPreDrawListener(listener)
    }

    private fun initializeWebView() {
        webViewInitRunnable = null
        if (webView != null || isFinishing || isDestroyed || rootView == null) return
        val container = webContainer ?: return
        val web = WebView(this)
        webView = web
        web.setBackgroundColor(currentBgColor)
        container.addView(
            web,
            FrameLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT),
        )
        assetLoader = WebViewAssetLoader.Builder()
            .addPathHandler("/assets/", WebViewAssetLoader.AssetsPathHandler(this))
            .build()
        configureWebView(web)
        web.addJavascriptInterface(VidGrabBridge(), "VidGrabNative")
        if (!activityResumed) {
            webViewPaused = true
            try {
                web.pauseTimers()
            } catch (_: Exception) {
            }
        }
        web.loadUrl(ASSETS_URL)
        // Chromium has finished initialising now; mirror a normal onResume for
        // focus/timers and begin the branded intro so its animation runs
        // without a main-thread stall.
        if (activityResumed) {
            resumeWebView(notifyJs = false)
            startSplashIntro()
        }
    }

    private fun cancelScheduledWebViewInit() {
        webViewInitPreDrawListener?.let { listener ->
            val root = rootView
            if (root != null && root.viewTreeObserver.isAlive) {
                root.viewTreeObserver.removeOnPreDrawListener(listener)
            }
        }
        webViewInitPreDrawListener = null
        webViewInitRunnable?.let { runnable ->
            rootView?.removeCallbacks(runnable)
        }
        webViewInitRunnable = null
    }

    // -------------------------------------------------------------- splash handoff
    private fun scheduleSplashIntroFallback() {
        val root = rootView ?: return
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            installSystemSplashExitAnimation()
            // Safety net when a launcher/system build does not deliver the
            // exit callback (or no system splash was shown). The intro still
            // waits for initializeWebView() unless the reveal timeout fires.
            root.postDelayed({ startSplashIntro() }, SPLASH_EXIT_FALLBACK_MS)
        }
    }

    private fun scheduleSplashRevealTimeout() {
        val root = rootView ?: return
        val timeout = Runnable {
            splashTimeoutRunnable = null
            if (splashOverlay != null && !splashRevealStarted) {
                // Never trap the user behind the splash if the web layer fails
                // to report readiness.
                if (!splashIntroStarted) startSplashIntro(force = true)
                splashUiReady = true
                revealSplash()
            }
        }
        splashTimeoutRunnable = timeout
        root.postDelayed(timeout, SPLASH_MAX_WAIT_MS)
    }

    @androidx.annotation.RequiresApi(Build.VERSION_CODES.S)
    private fun installSystemSplashExitAnimation() {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.S) return
        try {
            splashScreen.setOnExitAnimationListener { splashView: android.window.SplashScreenView ->
                if (splashRevealStarted) {
                    splashView.remove()
                } else if (webView == null) {
                    // The in-app SplashOverlayView starts on the exact same
                    // flat background + centred logo, so drop the system splash
                    // instantly and let initializeWebView() begin the intro
                    // once Chromium has finished initialising.
                    splashView.remove()
                } else {
                    startSplashIntro()
                    if (!ValueAnimator.areAnimatorsEnabled()) {
                        splashView.remove()
                    } else {
                        splashView.animate()
                            .alpha(0f)
                            .setDuration(SYSTEM_SPLASH_FADE_MS)
                            .setInterpolator(DecelerateInterpolator(1.8f))
                            .withEndAction { splashView.remove() }
                            .start()
                    }
                }
            }
        } catch (err: Exception) {
            Log.w(TAG, "Could not attach splash exit animation: ${err.message}")
        }
    }

    private fun startSplashIntro(force: Boolean = false) {
        if (splashIntroStarted || splashRevealStarted) return
        if (!force && webView == null) return
        splashIntroStarted = true
        splashIntroStartedAt = SystemClock.uptimeMillis()
        splashOverlay?.beginIntro()
        maybeRevealSplash()
    }

    private fun maybeRevealSplash() {
        if (splashRevealStarted || !splashUiReady || !splashIntroStarted) return
        val elapsed = SystemClock.uptimeMillis() - splashIntroStartedAt
        val remaining = SPLASH_MIN_VISIBLE_MS - elapsed
        if (remaining > 0L) {
            if (splashReadyRunnable == null) {
                val runnable = Runnable {
                    splashReadyRunnable = null
                    maybeRevealSplash()
                }
                splashReadyRunnable = runnable
                rootView?.postDelayed(runnable, remaining)
            }
            return
        }
        revealSplash()
    }

    private fun onWebUiReady() {
        if (splashOverlay == null) {
            // A page reload happened after the splash had already gone.
            kickBackendAutoStartAfterSplash()
            dispatchJs("window.VidGrabOnSplashHidden && window.VidGrabOnSplashHidden();")
            return
        }
        if (splashRevealStarted) return
        splashUiReady = true
        maybeRevealSplash()
    }

    private fun kickBackendAutoStartAfterSplash() {
        if (coldStartUiReady) return
        coldStartUiReady = true
        maybeAutoStartBackendOnResume()
    }

    private fun onSplashHidden() {
        if (rootView == null) return
        kickBackendAutoStartAfterSplash()
        // Let the web layer start health checks and background job
        // reconciliation only after the splash animation is completely done.
        dispatchJs("window.VidGrabOnSplashHidden && window.VidGrabOnSplashHidden();")
    }

    private fun revealSplash() {
        val overlay = splashOverlay ?: return
        if (splashRevealStarted) return
        splashRevealStarted = true
        clearSplashCallbacks()
        // Switch status/navigation icons back to the app's stored theme before
        // the dark splash fades away to the (possibly light) web UI.
        applySystemBarIconAppearance(appDark)
        if (!ValueAnimator.areAnimatorsEnabled()) {
            rootView?.removeView(overlay)
            if (splashOverlay === overlay) splashOverlay = null
            onSplashHidden()
            return
        }
        overlay.animate()
            .alpha(0f)
            .scaleX(1.03f)
            .scaleY(1.03f)
            .setDuration(SPLASH_REVEAL_MS)
            .setInterpolator(DecelerateInterpolator(1.6f))
            .withEndAction {
                rootView?.removeView(overlay)
                if (splashOverlay === overlay) splashOverlay = null
                onSplashHidden()
            }
            .start()
    }

    private fun clearSplashCallbacks() {
        val root = rootView ?: return
        splashReadyRunnable?.let { root.removeCallbacks(it) }
        splashReadyRunnable = null
        splashTimeoutRunnable?.let { root.removeCallbacks(it) }
        splashTimeoutRunnable = null
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        setIntent(intent)
        handleShareIntent(intent)
    }

    override fun onStart() {
        super.onStart()
        resumeWebView()
        splashOverlay?.resumeTicker()
    }

    override fun onPause() {
        activityResumed = false
        super.onPause()
    }

    override fun onResume() {
        super.onResume()
        activityResumed = true
        // Returning from an external video player, file manager or share
        // chooser can pause this activity without stopping it (and some
        // players only pause the task). Always bring the WebView, its timers
        // and focus back so tabs, inputs and buttons keep responding.
        resumeWebView()
        if (webView != null) startSplashIntro()
        // Opening (or returning to) VidGrab automatically brings up the
        // built-in backend when the configured Server URL points at this phone.
        // On a cold open wait until the first UI frame is ready so Python/
        // uvicorn startup never competes with WebView/Chromium on the startup
        // critical path.
        if (coldStartUiReady) maybeAutoStartBackendOnResume()
        restoreServiceIfNeededAsync()
    }

    private fun restoreServiceIfNeededAsync() {
        Thread({
            try {
                DownloadService.restoreIfNeeded(applicationContext)
            } catch (_: Exception) {
            }
        }, "vidgrab-restore").start()
    }

    override fun onWindowFocusChanged(hasFocus: Boolean) {
        super.onWindowFocusChanged(hasFocus)
        // Regaining window focus (notification shade, dialog, etc.) must not
        // re-run the full JS resume/health/reconcile path; onStart/onResume
        // already handle real returns to the app.
        if (hasFocus) resumeWebView(notifyJs = false)
    }

    override fun onStop() {
        pauseWebView()
        splashOverlay?.pauseTicker()
        super.onStop()
    }

    private fun pauseWebView() {
        val web = webView ?: return
        if (webViewPaused) return
        webViewPaused = true
        try {
            web.onPause()
            web.pauseTimers()
        } catch (_: Exception) {
        }
    }

    private fun resumeWebView(notifyJs: Boolean = true) {
        val web = webView ?: return
        val wasPaused = webViewPaused
        try {
            web.resumeTimers()
            if (wasPaused) {
                web.onResume()
                webViewPaused = false
            }
            if (!web.hasFocus()) web.requestFocus()
            if (wasPaused) web.invalidate()
        } catch (_: Exception) {
        }
        if (pageLoaded && notifyJs) {
            val now = System.currentTimeMillis()
            if (now - lastJsResumeAt < 500L) return
            lastJsResumeAt = now
            web.evaluateJavascript(
                "(function(){try{window.VidGrabOnAppResume && window.VidGrabOnAppResume();}catch(e){}})()",
                null,
            )
        }
    }

    override fun onDestroy() {
        if (legacyReceiverRegistered) {
            try {
                unregisterReceiver(legacyDownloadReceiver)
            } catch (_: Exception) {
            }
            legacyReceiverRegistered = false
        }
        if (serviceReceiverRegistered) {
            try {
                unregisterReceiver(serviceEventReceiver)
            } catch (_: Exception) {
            }
            serviceReceiverRegistered = false
        }
        clearSplashCallbacks()
        cancelScheduledWebViewInit()
        splashOverlay?.pauseTicker()
        splashOverlay = null
        webContainer = null
        webView?.let { web ->
            web.removeJavascriptInterface("VidGrabNative")
            web.stopLoading()
            web.destroy()
        }
        webViewPaused = false
        webView = null
        rootView = null
        super.onDestroy()
    }

    override fun onConfigurationChanged(newConfig: android.content.res.Configuration) {
        super.onConfigurationChanged(newConfig)
        // Theme (dark/light/system) is owned by the web layer and follows
        // matchMedia, so nothing extra is needed here.
    }

    override fun onRequestPermissionsResult(
        requestCode: Int,
        permissions: Array<out String>,
        grantResults: IntArray,
    ) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults)
        if (requestCode != REQUEST_WRITE_STORAGE) return
        val pending = takePendingSave() ?: return
        val granted = grantResults.isNotEmpty() && grantResults[0] == PackageManager.PERMISSION_GRANTED
        if (granted) {
            Thread { enqueueInternal(pending) }.start()
        } else {
            dispatchEvent(
                JSONObject()
                    .put("type", "save_failed")
                    .put("jobId", pending.jobId)
                    .put(
                        "reason",
                        "Storage permission is needed to save files on this Android version. Allow it in system settings, then try again.",
                    )
            )
        }
    }

    // ------------------------------------------------------------- back handling
    @Suppress("DEPRECATION")
    override fun onBackPressed() {
        handleBack()
    }

    @androidx.annotation.RequiresApi(Build.VERSION_CODES.TIRAMISU)
    private fun registerBackCallback() {
        onBackInvokedDispatcher.registerOnBackInvokedCallback(
            android.window.OnBackInvokedDispatcher.PRIORITY_DEFAULT
        ) {
            handleBack()
        }
    }

    /** Ask the web layer to consume Back first (close modal, leave tab, etc.). */
    private fun handleBack() {
        val web = webView
        if (web == null) {
            finish()
            return
        }
        web.evaluateJavascript(
            "(function(){try{return !!(window.VidGrabHandleBack && window.VidGrabHandleBack());}catch(e){return false;}})()"
        ) { result ->
            if (result != "true" && !isFinishing) {
                finish()
            }
        }
    }

    // ------------------------------------------------------------------- WebView
    @SuppressLint("SetJavaScriptEnabled")
    private fun configureWebView(web: WebView) {
        if (BuildConfig.DEBUG) {
            WebView.setWebContentsDebuggingEnabled(true)
        }
        with(web.settings) {
            javaScriptEnabled = true
            domStorageEnabled = true
            databaseEnabled = false
            allowFileAccess = false
            allowContentAccess = false
            @Suppress("DEPRECATION")
            allowFileAccessFromFileURLs = false
            @Suppress("DEPRECATION")
            allowUniversalAccessFromFileURLs = false
            loadsImagesAutomatically = true
            javaScriptCanOpenWindowsAutomatically = false
            mediaPlaybackRequiresUserGesture = true
            setSupportZoom(false)
            builtInZoomControls = false
            displayZoomControls = false
            useWideViewPort = true
            loadWithOverviewMode = true
            textZoom = 100
            cacheMode = WebSettings.LOAD_DEFAULT
            // The backend is commonly reached over LAN HTTP while the UI itself
            // is served from an HTTPS asset origin, so mixed content is allowed.
            mixedContentMode = WebSettings.MIXED_CONTENT_ALWAYS_ALLOW
            safeBrowsingEnabled = true
            // Smoothness / performance: pre-rasterise off-screen tiles, never
            // pop extra windows, and keep the UI surface free of native
            // scrollbars/overscroll glow (the web layer draws its own polish).
            offscreenPreRaster = true
            setSupportMultipleWindows(false)
        }
        web.overScrollMode = View.OVER_SCROLL_NEVER
        web.isVerticalScrollBarEnabled = false
        web.isHorizontalScrollBarEnabled = false
        // Keep this app's WebView renderer at high priority while visible
        // so animations, scrolling and polling stay responsive on phones.
        // (API 26+, matching minSdk.)
        web.setRendererPriorityPolicy(WebView.RENDERER_PRIORITY_IMPORTANT, false)

        web.webChromeClient = object : WebChromeClient() {
            override fun onConsoleMessage(consoleMessage: ConsoleMessage): Boolean {
                val line = "${consoleMessage.message()} (${consoleMessage.sourceId()}:${consoleMessage.lineNumber()})"
                if (consoleMessage.messageLevel() == ConsoleMessage.MessageLevel.ERROR) {
                    Log.w(TAG, line)
                } else if (BuildConfig.DEBUG) {
                    Log.d(TAG, line)
                }
                return true
            }
        }

        web.webViewClient = object : WebViewClient() {
            override fun shouldInterceptRequest(view: WebView, request: WebResourceRequest): WebResourceResponse? {
                return assetLoader?.shouldInterceptRequest(request.url)
            }

            override fun shouldOverrideUrlLoading(view: WebView, request: WebResourceRequest): Boolean {
                val url = request.url
                if (url.host == ASSET_HOST) return false
                val scheme = url.scheme?.lowercase()
                if (scheme == "http" || scheme == "https") {
                    openExternalUrl(url.toString())
                }
                return true
            }

            override fun onPageFinished(view: WebView, url: String?) {
                pageLoaded = true
                val pending = pendingShareText
                if (pending != null) {
                    pendingShareText = null
                    view.post { deliverShareText(pending) }
                }
            }

            override fun onReceivedError(view: WebView, request: WebResourceRequest, error: WebResourceError) {
                if (request.isForMainFrame) {
                    Log.w(TAG, "Main frame error: ${error.description}")
                }
            }
        }
    }

    // -------------------------------------------------------------- share intents
    private fun handleShareIntent(intent: Intent?) {
        if (intent == null) return
        when (intent.action) {
            Intent.ACTION_SEND -> {
                val text = intent.getStringExtra(Intent.EXTRA_TEXT)?.trim().orEmpty()
                if (text.isNotEmpty()) deliverShareText(text)
            }
            Intent.ACTION_VIEW -> {
                val data = intent.dataString?.trim().orEmpty()
                if (data.startsWith("http://") || data.startsWith("https://")) deliverShareText(data)
            }
        }
    }

    private fun deliverShareText(text: String) {
        if (webView == null || !pageLoaded) {
            pendingShareText = text
            return
        }
        dispatchJs("window.VidGrabOnShare && window.VidGrabOnShare(${JSONObject.quote(text)});")
    }

    // ------------------------------------------------------------- native events
    private fun dispatchEvent(event: JSONObject) {
        dispatchJs("window.VidGrabOnNativeEvent && window.VidGrabOnNativeEvent(${JSONObject.quote(event.toString())});")
    }

    private fun dispatchJs(script: String) {
        runOnUiThread {
            webView?.evaluateJavascript(script, null)
        }
    }

    // -------------------------------------------------------------- system bars
    @Suppress("DEPRECATION")
    private fun applySystemBars(dark: Boolean, bgHex: String, persist: Boolean) {
        appDark = dark
        val fallback = if (dark) Color.parseColor("#08070F") else Color.parseColor("#F5F3FB")
        val bg = parseColorOr(bgHex, fallback)
        currentBgColor = bg
        window.setBackgroundDrawable(ColorDrawable(bg))
        rootView?.setBackgroundColor(bg)
        webView?.setBackgroundColor(bg)
        window.statusBarColor = Color.TRANSPARENT
        window.navigationBarColor = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) Color.TRANSPARENT else bg
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            window.isNavigationBarContrastEnforced = false
        }
        // Keep white system-bar icons while the dark branded splash is on top;
        // the web layer may call setSystemBars() for a light theme before the
        // splash has finished fading out.
        val iconsDark = if (splashOverlay != null && !splashRevealStarted) true else dark
        applySystemBarIconAppearance(iconsDark)
        if (persist) {
            prefs.edit().putBoolean(KEY_LAST_DARK, dark).putString(KEY_LAST_BG, bgHex).apply()
        }
    }

    private fun applySystemBarIconAppearance(dark: Boolean) {
        val controller = WindowCompat.getInsetsController(window, window.decorView)
        controller.isAppearanceLightStatusBars = !dark
        controller.isAppearanceLightNavigationBars = !dark
    }

    private fun parseColorOr(hex: String, fallback: Int): Int {
        return try {
            Color.parseColor(hex)
        } catch (_: Exception) {
            fallback
        }
    }

    private fun openExternalUrl(url: String) {
        onUiSync {
            try {
                startActivity(Intent(Intent.ACTION_VIEW, Uri.parse(url)).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
                true
            } catch (_: Exception) {
                toastOnUi("No app is available to open this link.")
                false
            }
        }
    }

    // ------------------------------------------- background download service
    private fun registerDownloadReceiver() {
        // System DownloadManager broadcasts may come from outside the app, so
        // that receiver stays exported. DownloadService events are app-local
        // and use a NOT_EXPORTED receiver so other apps cannot spoof them.
        if (!legacyReceiverRegistered) {
            ContextCompat.registerReceiver(
                this,
                legacyDownloadReceiver,
                IntentFilter(DownloadManager.ACTION_DOWNLOAD_COMPLETE),
                ContextCompat.RECEIVER_EXPORTED,
            )
            legacyReceiverRegistered = true
        }
        if (!serviceReceiverRegistered) {
            ContextCompat.registerReceiver(
                this,
                serviceEventReceiver,
                IntentFilter(DownloadService.ACTION_EVENT),
                ContextCompat.RECEIVER_NOT_EXPORTED,
            )
            serviceReceiverRegistered = true
        }
    }

    private val legacyDownloadReceiver = object : BroadcastReceiver() {
        override fun onReceive(context: Context?, intent: Intent?) {
            if (intent?.action != DownloadManager.ACTION_DOWNLOAD_COMPLETE) return
            val id = intent.getLongExtra(DownloadManager.EXTRA_DOWNLOAD_ID, -1L)
            if (id < 0) return
            val tracked = synchronized(trackedLock) {
                trackedJobs.values.firstOrNull { it.downloadId == id }
            } ?: return
            try {
                val info = JSONObject(buildLegacyDownloadInfo(id))
                val success = info.optString("status") == "successful"
                val reason = info.optString("reason", "")
                dispatchEvent(
                    JSONObject()
                        .put("type", "download_complete")
                        .put("jobId", tracked.jobId)
                        .put("downloadId", id)
                        .put("success", success)
                        .put("fileName", info.optString("fileName", tracked.fileName))
                        .put("mimeType", info.optString("mimeType", tracked.mimeType))
                        .put("bytes", info.optLong("bytes", 0L))
                        .put(
                            "reason",
                            if (success) "" else reason.ifBlank { "The system couldn't save the file." },
                        )
                )
            } catch (e: Exception) {
                Log.w(TAG, "Failed to inspect finished download: ${e.message}")
            }
        }
    }

    private val serviceEventReceiver = object : BroadcastReceiver() {
        override fun onReceive(context: Context?, intent: Intent?) {
            if (intent?.action == DownloadService.ACTION_EVENT) {
                handleDownloadServiceEvent(intent)
            }
        }
    }

    private fun isProbablyEmulator(): Boolean {
        val fingerprint = Build.FINGERPRINT.orEmpty()
        val model = Build.MODEL.orEmpty()
        val product = Build.PRODUCT.orEmpty()
        val hardware = Build.HARDWARE.orEmpty()
        val brand = Build.BRAND.orEmpty()
        val device = Build.DEVICE.orEmpty()
        val lowerFingerprint = fingerprint.lowercase()
        return fingerprint.startsWith("generic") ||
            lowerFingerprint.contains("emulator") ||
            fingerprint.contains("vbox86") ||
            model.contains("google_sdk") ||
            model.contains("Emulator") ||
            model.contains("Android SDK built for") ||
            Build.MANUFACTURER.orEmpty().contains("Genymotion") ||
            (brand.startsWith("generic") && device.startsWith("generic")) ||
            product == "google_sdk" ||
            product.contains("sdk_gphone") ||
            product.contains("sdk_google") ||
            hardware == "goldfish" ||
            hardware == "ranchu" ||
            hardware == "vbox86"
    }

    private fun handleDownloadServiceEvent(intent: Intent) {
        val type = intent.getStringExtra(DownloadService.EXTRA_EVENT_TYPE).orEmpty()
        val raw = intent.getStringExtra(DownloadService.EXTRA_TASK_JSON).orEmpty()
        val obj = try {
            JSONObject(raw)
        } catch (_: Exception) {
            return
        }
        val id = obj.optLong("id", -1L)
        val jobId = obj.optString("jobId", "")
        if (id <= 0L || jobId.isBlank()) return
        val fileName = if (obj.has("finalName") && !obj.isNull("finalName")) {
            obj.optString("finalName", "")
        } else {
            obj.optString("fileName", "")
        }
        when (type) {
            "completed" -> {
                dispatchEvent(
                    JSONObject()
                        .put("type", "download_complete")
                        .put("jobId", jobId)
                        .put("downloadId", id)
                        .put("success", true)
                        .put("fileName", fileName)
                        .put("mimeType", obj.optString("mimeType", ""))
                        .put("bytes", obj.optLong("downloadedBytes", 0L))
                        .put("reason", "")
                )
            }
            "failed" -> {
                val reason = if (obj.has("error") && !obj.isNull("error")) {
                    obj.optString("error", "")
                } else {
                    "The system couldn't save the file."
                }
                dispatchEvent(
                    JSONObject()
                        .put("type", "download_complete")
                        .put("jobId", jobId)
                        .put("downloadId", id)
                        .put("success", false)
                        .put("fileName", fileName)
                        .put("bytes", obj.optLong("downloadedBytes", 0L))
                        .put("reason", reason.ifBlank { "The download was interrupted. Tap Resume to try again." })
                )
            }
            "cancelled" -> {
                dispatchEvent(
                    JSONObject()
                        .put("type", "download_cancelled")
                        .put("jobId", jobId)
                        .put("downloadId", id)
                )
            }
        }
    }

    private fun maybeRequestNotificationPermission() {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.TIRAMISU) return
        if (ContextCompat.checkSelfPermission(this, Manifest.permission.POST_NOTIFICATIONS) ==
            PackageManager.PERMISSION_GRANTED
        ) return
        if (prefs.getBoolean(KEY_NOTIF_ASKED, false)) return
        prefs.edit().putBoolean(KEY_NOTIF_ASKED, true).apply()
        runOnUiThread {
            try {
                requestPermissions(arrayOf(Manifest.permission.POST_NOTIFICATIONS), REQUEST_NOTIFICATIONS)
            } catch (_: Exception) {
            }
        }
    }

    private fun enqueueInternal(save: PendingSave): Long {
        return try {
            val task = DownloadStore.createOrReuse(this, save.jobId, save.fileUrl, save.fileName, save.mimeType, save.apiKey)
            maybeRequestNotificationPermission()
            if (task.status == "queued" || task.status == "running") {
                try {
                    DownloadService.startTask(this, task.id)
                } catch (e: Exception) {
                    val reason = "Couldn't start the background download service: ${e.message ?: "unknown error"}"
                    DownloadStore.update(this, task.id) {
                        it.status = "failed"
                        it.error = reason
                    }
                    dispatchEvent(
                        JSONObject()
                            .put("type", "save_failed")
                            .put("jobId", save.jobId)
                            .put("reason", reason)
                    )
                    return -1L
                }
            }
            dispatchEvent(
                JSONObject()
                    .put("type", "save_queued")
                    .put("jobId", save.jobId)
                    .put("downloadId", task.id)
                    .put("fileName", task.fileName)
            )
            task.id
        } catch (e: SecurityException) {
            dispatchEvent(
                JSONObject()
                    .put("type", "save_failed")
                    .put("jobId", save.jobId)
                    .put("reason", "Storage permission was denied. Allow it in system settings to save files.")
            )
            -1L
        } catch (e: Exception) {
            dispatchEvent(
                JSONObject()
                    .put("type", "save_failed")
                    .put("jobId", save.jobId)
                    .put("reason", "Couldn't start saving the file: ${e.message ?: "unknown error"}")
            )
            -1L
        }
    }

    private fun persistTrackedLocked() {
        try {
            val array = JSONArray()
            for (item in trackedJobs.values) {
                array.put(
                    JSONObject()
                        .put("downloadId", item.downloadId)
                        .put("jobId", item.jobId)
                        .put("fileName", item.fileName)
                        .put("mimeType", item.mimeType)
                )
            }
            prefs.edit().putString(KEY_TRACKED_DOWNLOADS, array.toString()).apply()
        } catch (_: Exception) {
        }
    }

    private fun loadTrackedDownloads() {
        try {
            val raw = prefs.getString(KEY_TRACKED_DOWNLOADS, null) ?: return
            val array = JSONArray(raw)
            synchronized(trackedLock) {
                trackedJobs.clear()
                for (i in 0 until array.length()) {
                    val obj = array.optJSONObject(i) ?: continue
                    val jobId = obj.optString("jobId")
                    val downloadId = obj.optLong("downloadId", -1L)
                    if (jobId.isBlank() || downloadId < 0) continue
                    trackedJobs[jobId] = TrackedDownload(
                        downloadId = downloadId,
                        jobId = jobId,
                        fileName = obj.optString("fileName", "file"),
                        mimeType = obj.optString("mimeType", "application/octet-stream"),
                    )
                }
            }
        } catch (_: Exception) {
            synchronized(trackedLock) { trackedJobs.clear() }
        }
    }

    private fun getTrackedForDownload(downloadId: Long): TrackedDownload? {
        return synchronized(trackedLock) { trackedJobs.values.firstOrNull { it.downloadId == downloadId } }
    }

    private fun buildDownloadInfo(downloadId: Long): String {
        val task = DownloadStore.get(this, downloadId)
        if (task != null) return buildTaskInfo(task)
        return buildLegacyDownloadInfo(downloadId)
    }

    private fun buildTaskInfo(task: NativeDownload): String {
        val out = JSONObject()
        val statusName = when (task.status) {
            "queued" -> "pending"
            "running" -> "running"
            "paused" -> "paused"
            "completed" -> "successful"
            "failed" -> "failed"
            "cancelled" -> "cancelled"
            else -> "unknown"
        }
        out.put("downloadId", task.id)
        out.put("status", statusName)
        out.put("success", task.status == "completed")
        out.put("fileName", task.finalName ?: task.fileName)
        out.put("mimeType", task.mimeType.ifBlank { "application/octet-stream" })
        out.put("bytes", task.downloadedBytes)
        out.put("totalBytes", task.totalBytes)
        out.put("reason", task.error ?: "")
        out.put("httpCode", 0)
        out.put("jobId", task.jobId)
        out.put("retrying", task.retrying)
        out.put("retryCount", task.retryCount)
        out.put("autoPaused", task.autoPaused)
        if (task.status == "running" && task.speedBps > 0.0) {
            out.put("speedBps", task.speedBps)
        } else {
            out.put("speedBps", JSONObject.NULL)
        }
        if (task.status == "running" && task.etaSeconds >= 0L) {
            out.put("etaSeconds", task.etaSeconds)
        } else {
            out.put("etaSeconds", JSONObject.NULL)
        }
        return out.toString()
    }

    private fun buildLegacyDownloadInfo(downloadId: Long): String {
        val out = JSONObject()
        out.put("downloadId", downloadId)
        out.put("status", "unknown")
        out.put("success", false)
        out.put("fileName", "")
        out.put("mimeType", "")
        out.put("bytes", 0L)
        out.put("totalBytes", 0L)
        out.put("reason", "")
        try {
            val dm = getSystemService(DownloadManager::class.java) ?: return out.toString()
            val cursor = dm.query(DownloadManager.Query().setFilterById(downloadId))
            if (cursor == null) {
                out.put("status", "missing")
                return out.toString()
            }
            try {
                if (!cursor.moveToFirst()) {
                    out.put("status", "missing")
                    return out.toString()
                }
                val status = cursor.getInt(cursor.getColumnIndexOrThrow(DownloadManager.COLUMN_STATUS))
                val reason = cursor.getInt(cursor.getColumnIndexOrThrow(DownloadManager.COLUMN_REASON))
                val bytes = cursor.getLong(cursor.getColumnIndexOrThrow(DownloadManager.COLUMN_BYTES_DOWNLOADED_SO_FAR))
                val total = cursor.getLong(cursor.getColumnIndexOrThrow(DownloadManager.COLUMN_TOTAL_SIZE_BYTES))
                val title = runCatching {
                    cursor.getString(cursor.getColumnIndexOrThrow(DownloadManager.COLUMN_TITLE))
                }.getOrNull().orEmpty()
                val mime = runCatching {
                    cursor.getString(cursor.getColumnIndexOrThrow(DownloadManager.COLUMN_MEDIA_TYPE))
                }.getOrNull().orEmpty()
                val localUri = runCatching {
                    cursor.getString(cursor.getColumnIndexOrThrow(DownloadManager.COLUMN_LOCAL_URI))
                }.getOrNull().orEmpty()

                val statusName = when (status) {
                    DownloadManager.STATUS_PENDING -> "pending"
                    DownloadManager.STATUS_RUNNING -> "running"
                    DownloadManager.STATUS_PAUSED -> "paused"
                    DownloadManager.STATUS_SUCCESSFUL -> "successful"
                    DownloadManager.STATUS_FAILED -> "failed"
                    else -> "unknown"
                }
                val tracked = getTrackedForDownload(downloadId)
                var fileName = fileNameFromUri(localUri) ?: title.ifBlank { tracked?.fileName.orEmpty() }
                var finalBytes = bytes
                var finalMime = mime.ifBlank { tracked?.mimeType.orEmpty() }

                if (status == DownloadManager.STATUS_SUCCESSFUL) {
                    val resolvedUri = runCatching { dm.getUriForDownloadedFile(downloadId) }.getOrNull()
                    if (resolvedUri != null) {
                        val display = queryDisplayInfo(resolvedUri)
                        if (display != null) {
                            if (!display.first.isNullOrBlank()) fileName = display.first!!
                            if (display.second > 0) finalBytes = display.second
                        }
                        val resolverType = runCatching { contentResolver.getType(resolvedUri) }.getOrNull()
                        if (!resolverType.isNullOrBlank()) finalMime = resolverType
                    }
                }

                out.put("status", statusName)
                out.put("success", status == DownloadManager.STATUS_SUCCESSFUL)
                out.put("fileName", fileName.ifBlank { tracked?.fileName.orEmpty() })
                out.put("mimeType", finalMime.ifBlank { "application/octet-stream" })
                out.put("bytes", finalBytes)
                out.put("totalBytes", total)
                out.put("reason", if (status == DownloadManager.STATUS_FAILED) reasonText(reason) else "")
                out.put("httpCode", if (status == DownloadManager.STATUS_FAILED && reason >= 400) reason else 0)
            } finally {
                cursor.close()
            }
        } catch (e: Exception) {
            Log.w(TAG, "getDownloadInfo failed: ${e.message}")
            out.put("reason", "Couldn't read the download status.")
        }
        return out.toString()
    }

    private fun fileNameFromUri(uri: String?): String? {
        if (uri.isNullOrBlank()) return null
        return try {
            val path = Uri.parse(uri).lastPathSegment ?: return null
            URLDecoder.decode(path, "UTF-8").takeIf { it.isNotBlank() }
        } catch (_: Exception) {
            null
        }
    }

    private fun queryDisplayInfo(uri: Uri): Pair<String?, Long>? {
        return try {
            val cursor = contentResolver.query(
                uri, arrayOf(OpenableColumns.DISPLAY_NAME, OpenableColumns.SIZE), null, null, null
            ) ?: return null
            cursor.use { c ->
                if (!c.moveToFirst()) return null
                val nameIdx = c.getColumnIndex(OpenableColumns.DISPLAY_NAME)
                val sizeIdx = c.getColumnIndex(OpenableColumns.SIZE)
                val name = if (nameIdx >= 0 && !c.isNull(nameIdx)) c.getString(nameIdx) else null
                val size = if (sizeIdx >= 0 && !c.isNull(sizeIdx)) c.getLong(sizeIdx) else 0L
                name to size
            }
        } catch (_: Exception) {
            null
        }
    }

    private fun reasonText(reason: Int): String {
        return when (reason) {
            DownloadManager.ERROR_CANNOT_RESUME -> "The download couldn't be resumed."
            DownloadManager.ERROR_DEVICE_NOT_FOUND -> "Storage isn't available right now."
            DownloadManager.ERROR_FILE_ALREADY_EXISTS -> "A file with that name already exists."
            DownloadManager.ERROR_FILE_ERROR -> "The system couldn't write the file."
            DownloadManager.ERROR_HTTP_DATA_ERROR -> "The file transfer was interrupted."
            DownloadManager.ERROR_INSUFFICIENT_SPACE -> "Not enough free storage space. Free up some space and try again."
            DownloadManager.ERROR_TOO_MANY_REDIRECTS -> "The server redirected too many times."
            DownloadManager.ERROR_UNHANDLED_HTTP_CODE -> "The server returned an unexpected response."
            DownloadManager.ERROR_UNKNOWN -> "The system couldn't save the file."
            else -> when {
                reason in 400..599 -> "The server returned HTTP $reason while saving the file."
                reason >= 1000 -> "The file couldn't be saved because of a storage error."
                else -> "The system couldn't save the file."
            }
        }
    }

    private fun friendlyReason(reason: Int, httpCode: String = ""): String = reasonText(reason).ifBlank {
        if (httpCode.isNotBlank()) "HTTP $httpCode" else "The system couldn't save the file."
    }

    /**
     * Resolve a shareable content:// URI for a finished DownloadManager item.
     * Prefers DownloadManager's own content URI; falls back to FileProvider for
     * legacy file:// results. Never returns a file:// URI to another app.
     */
    private fun resolveContentUri(downloadId: Long): Uri? {
        val task = DownloadStore.get(this, downloadId)
        if (task != null) {
            if (task.status != "completed") return null
            task.contentUri?.let { raw ->
                val uri = runCatching { Uri.parse(raw) }.getOrNull()
                if (uri != null && uri.scheme == "content") return uri
            }
            task.localPath?.let { path ->
                val file = File(path)
                if (file.exists()) {
                    try {
                        return FileProvider.getUriForFile(this, "$packageName.files", file)
                    } catch (_: Exception) {
                    }
                }
            }
            return null
        }
        val dm = getSystemService(DownloadManager::class.java) ?: return null
        val fromDm = runCatching { dm.getUriForDownloadedFile(downloadId) }.getOrNull()
        if (fromDm?.scheme == "content") return fromDm

        var localCandidate: Uri? = null
        var mediaCandidate: Uri? = null
        try {
            val cursor = dm.query(DownloadManager.Query().setFilterById(downloadId))
            cursor?.use { c ->
                if (c.moveToFirst()) {
                    val local = runCatching {
                        c.getString(c.getColumnIndexOrThrow(DownloadManager.COLUMN_LOCAL_URI))
                    }.getOrNull()
                    if (!local.isNullOrBlank()) localCandidate = Uri.parse(local)
                    if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                        val mp = runCatching {
                            c.getString(c.getColumnIndexOrThrow(DownloadManager.COLUMN_MEDIAPROVIDER_URI))
                        }.getOrNull()
                        if (!mp.isNullOrBlank()) {
                            val parsed = Uri.parse(mp)
                            if (parsed.scheme == "content") mediaCandidate = parsed
                        }
                    }
                }
            }
        } catch (_: Exception) {
        }
        mediaCandidate?.let { return it }

        val fileCandidate = when {
            localCandidate?.scheme == "file" -> localCandidate
            fromDm?.scheme == "file" -> fromDm
            else -> null
        }
        val path = fileCandidate?.path
        if (!path.isNullOrBlank()) {
            val file = File(path)
            if (file.exists()) {
                try {
                    return FileProvider.getUriForFile(this, "$packageName.files", file)
                } catch (_: Exception) {
                    // Fall through to DownloadManager's URI if it has one.
                }
            }
        }
        return fromDm
    }

    private fun queryMime(downloadId: Long): String {
        val task = DownloadStore.get(this, downloadId)
        if (task != null) return task.mimeType.ifBlank { "application/octet-stream" }
        return try {
            getSystemService(DownloadManager::class.java)?.let { dm ->
                dm.query(DownloadManager.Query().setFilterById(downloadId))?.use { c ->
                    if (c.moveToFirst()) {
                        c.getString(c.getColumnIndexOrThrow(DownloadManager.COLUMN_MEDIA_TYPE))
                    } else null
                }
            } ?: getTrackedForDownload(downloadId)?.mimeType.orEmpty()
        } catch (_: Exception) {
            getTrackedForDownload(downloadId)?.mimeType.orEmpty()
        }.ifBlank { "application/octet-stream" }
    }

    // ------------------------------------------------------------- permission flow
    private fun savePendingSave(pending: PendingSave) {
        synchronized(pendingSaveLock) {
            prefs.edit()
                .putString(KEY_PENDING_SAVE, JSONObject()
                    .put("fileUrl", pending.fileUrl)
                    .put("fileName", pending.fileName)
                    .put("mimeType", pending.mimeType)
                    .put("jobId", pending.jobId)
                    .put("apiKey", pending.apiKey)
                    .toString())
                .apply()
        }
    }

    private fun takePendingSave(): PendingSave? {
        synchronized(pendingSaveLock) {
            val raw = prefs.getString(KEY_PENDING_SAVE, null) ?: return null
            prefs.edit().remove(KEY_PENDING_SAVE).apply()
            return try {
                val obj = JSONObject(raw)
                PendingSave(
                    fileUrl = obj.optString("fileUrl"),
                    fileName = obj.optString("fileName"),
                    mimeType = obj.optString("mimeType"),
                    jobId = obj.optString("jobId"),
                    apiKey = obj.optString("apiKey"),
                )
            } catch (_: Exception) {
                null
            }
        }
    }

    // -------------------------------------------------------------------- helpers
    private fun <T> onUiSync(action: () -> T): T? {
        if (Looper.myLooper() == Looper.getMainLooper()) {
            return action()
        }
        val latch = CountDownLatch(1)
        val holder = AtomicReference<T?>()
        runOnUiThread {
            try {
                holder.set(action())
            } catch (e: Exception) {
                Log.w(TAG, "UI action failed: ${e.message}")
            } finally {
                latch.countDown()
            }
        }
        return try {
            if (latch.await(2500, TimeUnit.MILLISECONDS)) holder.get() else null
        } catch (_: InterruptedException) {
            Thread.currentThread().interrupt()
            null
        }
    }

    private fun toastOnUi(message: String) {
        try {
            Toast.makeText(applicationContext, message.take(240), Toast.LENGTH_SHORT).show()
        } catch (_: Exception) {
        }
    }

    private fun sanitizeFileName(raw: String, fallback: String): String {
        var name = raw.trim()
            .replace(Regex("[\\\\/:*?\"<>|\\u0000-\\u001F]"), " ")
            .replace(Regex("\\s+"), " ")
            .trim()
            .trim('.')
        name = name.replace(Regex("^(?i)(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(\\.|$)")) { m ->
            "_" + m.value
        }
        if (name.isEmpty()) name = fallback
        if (name.length > 120) {
            val dot = name.lastIndexOf('.')
            name = if (dot > 0 && name.length - dot <= 9) {
                name.substring(0, 120 - (name.length - dot)) + name.substring(dot)
            } else {
                name.substring(0, 120)
            }
        }
        return name.ifBlank { fallback }
    }

    // ------------------------------------------------------- backend auto-start
    private data class LocalBackendTarget(val port: Int, val baseUrl: String)

    private fun currentBackendAutoStartJsonLocked(): String {
        return JSONObject()
            .put("status", backendAutoStartStatus)
            .put("message", backendAutoStartMessage)
            .put("url", backendAutoStartUrl)
            .put("port", backendAutoStartPort)
            .put("busy", backendAutoStartBusy)
            .put("at", backendAutoStartLastAttemptAt)
            .toString()
    }

    private fun parseLocalBackendTarget(raw: String?): LocalBackendTarget? {
        val text = raw?.trim().orEmpty()
        if (text.isEmpty()) return null
        return try {
            val uri = Uri.parse(text)
            val scheme = uri.scheme?.lowercase() ?: return null
            if (scheme != "http" && scheme != "https") return null
            val host = uri.host?.lowercase()?.trim('[', ']') ?: return null
            if (host != "127.0.0.1" && host != "localhost" && host != "::1") return null
            val port = if (uri.port in 1..65535) uri.port else 8000
            LocalBackendTarget(port, "http://127.0.0.1:$port")
        } catch (_: Exception) {
            null
        }
    }

    private fun probeBackendHealth(port: Int): JSONObject? {
        var conn: HttpURLConnection? = null
        return try {
            val url = URL("http://127.0.0.1:$port/api/v1/health")
            conn = (url.openConnection() as HttpURLConnection).apply {
                connectTimeout = 700
                readTimeout = 1400
                requestMethod = "GET"
                useCaches = false
                setRequestProperty("Accept", "application/json")
            }
            if (conn.responseCode != 200) return null
            val body = conn.inputStream.bufferedReader(Charsets.UTF_8).use { it.readText() }
            JSONObject(body)
        } catch (_: Exception) {
            null
        } finally {
            try {
                conn?.disconnect()
            } catch (_: Exception) {
            }
        }
    }

    private fun maybeAutoStartBackendOnResume() {
        val configured = prefs.getString(KEY_BACKEND_URL, null)?.trim().orEmpty()
            .ifEmpty { BuildConfig.DEFAULT_BACKEND_URL }
        val target = parseLocalBackendTarget(configured) ?: return
        requestBackendAutoStart(target.baseUrl)
    }

    @Suppress("UNUSED_PARAMETER")
    private fun requestBackendAutoStart(url: String?, allowPermissionPrompt: Boolean = false): String {
        val fallback = prefs.getString(KEY_BACKEND_URL, null)?.trim().orEmpty()
            .ifEmpty { BuildConfig.DEFAULT_BACKEND_URL }
        val raw = url?.trim().orEmpty().ifEmpty { fallback }
        val target = parseLocalBackendTarget(raw)
        if (target == null) {
            synchronized(backendAutoStartLock) {
                backendAutoStartStatus = "not_local"
                backendAutoStartMessage = "The Server URL is not a local backend."
                return currentBackendAutoStartJsonLocked()
            }
        }
        if (!raw.equals(prefs.getString(KEY_BACKEND_URL, null), ignoreCase = true)) {
            prefs.edit().putString(KEY_BACKEND_URL, raw).apply()
        }
        val now = System.currentTimeMillis()
        var shouldStart = false
        val immediate: String
        synchronized(backendAutoStartLock) {
            backendAutoStartUrl = target.baseUrl
            backendAutoStartPort = target.port
            if (backendAutoStartBusy) {
                immediate = currentBackendAutoStartJsonLocked()
            } else if (now - backendAutoStartLastAttemptAt < 1500L) {
                immediate = currentBackendAutoStartJsonLocked()
            } else {
                backendAutoStartBusy = true
                backendAutoStartLastAttemptAt = now
                backendAutoStartStatus = "checking"
                backendAutoStartMessage = "Checking the local server…"
                shouldStart = true
                immediate = currentBackendAutoStartJsonLocked()
            }
        }
        if (!shouldStart) return immediate
        updateBackendAutoStartStatus("checking", "Checking the local server…", target, dispatch = true)
        Thread(Runnable {
            runBackendAutoStart(target)
        }, "vidgrab-backend-autostart").start()
        return immediate
    }

    private fun runBackendAutoStart(target: LocalBackendTarget) {
        val health = probeBackendHealth(target.port)
        if (health != null) {
            finishBackendAutoStart("online", "Server is already running.", target, health)
            return
        }
        updateBackendAutoStartStatus("starting", "Starting the built-in server…", target, dispatch = true)
        // Starts the embedded Python/uvicorn server inside this APK on
        // 127.0.0.1:<port>; no Termux or external runtime is involved.
        EmbeddedBackend.ensureStarted(applicationContext, target.port)
        val deadline = System.currentTimeMillis() + 60000L
        var latestHealth: JSONObject? = null
        var probeDelayMs = 150L
        while (System.currentTimeMillis() < deadline) {
            val failure = EmbeddedBackend.failureFor(target.port)
            if (failure != null) {
                finishBackendAutoStart(
                    "error",
                    "The built-in server couldn't start: $failure",
                    target,
                )
                return
            }
            try {
                // Start fast, then back off to ~2 probes/s while the embedded
                // Python/uvicorn server boots so startup does not hammer the
                // loopback stack or burn CPU/battery.
                Thread.sleep(probeDelayMs)
            } catch (_: InterruptedException) {
                Thread.currentThread().interrupt()
                break
            }
            latestHealth = probeBackendHealth(target.port)
            if (latestHealth != null) break
            probeDelayMs = minOf(500L, (probeDelayMs * 135L) / 100L)
        }
        if (latestHealth != null) {
            finishBackendAutoStart("online", "Built-in server is online.", target, latestHealth)
        } else {
            finishBackendAutoStart(
                "offline",
                "The built-in server didn't respond in time. Tap to retry or reopen the app.",
                target,
            )
        }
    }

    private fun updateBackendAutoStartStatus(
        status: String,
        message: String,
        target: LocalBackendTarget,
        dispatch: Boolean,
    ) {
        val payload = JSONObject()
            .put("type", "backend_autostart")
            .put("status", status)
            .put("message", message)
            .put("url", target.baseUrl)
            .put("port", target.port)
            .put("at", System.currentTimeMillis())
        synchronized(backendAutoStartLock) {
            backendAutoStartStatus = status
            backendAutoStartMessage = message
            backendAutoStartUrl = target.baseUrl
            backendAutoStartPort = target.port
        }
        if (dispatch) dispatchEvent(payload)
    }

    private fun finishBackendAutoStart(
        status: String,
        message: String,
        target: LocalBackendTarget,
        health: JSONObject? = null,
    ) {
        val now = System.currentTimeMillis()
        val payload = JSONObject()
            .put("type", "backend_autostart")
            .put("status", status)
            .put("message", message)
            .put("url", target.baseUrl)
            .put("port", target.port)
            .put("at", now)
        if (health != null) {
            payload.put("version", health.optString("version", ""))
            payload.put("ffmpeg_available", health.optBoolean("ffmpeg_available", false))
        }
        synchronized(backendAutoStartLock) {
            backendAutoStartBusy = false
            backendAutoStartStatus = status
            backendAutoStartMessage = message
            backendAutoStartUrl = target.baseUrl
            backendAutoStartPort = target.port
            backendAutoStartLastAttemptAt = now
        }
        dispatchEvent(payload)
    }

    // ------------------------------------------------------------- JS bridge API
    inner class VidGrabBridge {

        @JavascriptInterface
        fun getAppInfo(): String {
            return JSONObject()
                .put("name", "VidGrab")
                .put("version", BuildConfig.VERSION_NAME)
                .put("versionCode", BuildConfig.VERSION_CODE)
                .put("packageName", packageName)
                .put("defaultBackendUrl", BuildConfig.DEFAULT_BACKEND_URL)
                .put("abi", BuildConfig.TARGET_ABI)
                .put("sdkInt", Build.VERSION.SDK_INT)
                .put("isEmulator", isProbablyEmulator())
                .put("downloadsFolder", "Downloads/$DOWNLOAD_SUBDIR")
                .put("nativeBridge", true)
                .put("embeddedBackend", true)
                .put("backendAutoStart", true)
                .put("debug", BuildConfig.DEBUG)
                .toString()
        }

        /** Called by app.js after the first Home frame has been painted. */
        @JavascriptInterface
        fun notifyUiReady() {
            runOnUiThread { onWebUiReady() }
        }

        @JavascriptInterface
        fun setBackendUrl(url: String?): Boolean {
            val value = url?.trim().orEmpty()
            if (value.isEmpty()) return false
            prefs.edit().putString(KEY_BACKEND_URL, value).apply()
            return true
        }

        /**
         * Start the built-in on-device backend when a local Server URL is
         * offline. Returns the current auto-start status as JSON; progress and
         * the final result arrive as a `backend_autostart` native event.
         */
        @JavascriptInterface
        fun autoStartBackend(url: String?, allowPermissionPrompt: Boolean): String {
            return requestBackendAutoStart(url, allowPermissionPrompt)
        }

        @JavascriptInterface
        fun getBackendAutoStartStatus(): String {
            synchronized(backendAutoStartLock) {
                return currentBackendAutoStartJsonLocked()
            }
        }

        @JavascriptInterface
        fun getClipboardText(): String {
            return try {
                onUiSync {
                    val cm = getSystemService(ClipboardManager::class.java)
                    val clip = cm?.primaryClip
                    if (clip == null || clip.itemCount == 0) {
                        ""
                    } else {
                        clip.getItemAt(0).coerceToText(this@MainActivity)?.toString().orEmpty()
                    }
                } ?: ""
            } catch (_: Exception) {
                ""
            }
        }

        @JavascriptInterface
        fun copyText(label: String?, text: String?) {
            val value = text ?: return
            runOnUiThread {
                try {
                    val cm = getSystemService(ClipboardManager::class.java)
                    cm?.setPrimaryClip(ClipData.newPlainText(label?.ifBlank { "VidGrab" } ?: "VidGrab", value))
                    if (Build.VERSION.SDK_INT <= Build.VERSION_CODES.S_V2) {
                        toastOnUi("Copied to clipboard")
                    }
                } catch (_: Exception) {
                    toastOnUi("Couldn't copy to clipboard.")
                }
            }
        }

        @JavascriptInterface
        fun toast(message: String?) {
            val text = message?.trim().orEmpty()
            if (text.isEmpty()) return
            runOnUiThread { toastOnUi(text) }
        }

        @JavascriptInterface
        fun setSystemBars(darkMode: Boolean, bgHex: String?) {
            val hex = bgHex?.takeIf { it.matches(Regex("#[0-9a-fA-F]{6}")) }
                ?: if (darkMode) "#08070F" else "#F5F3FB"
            runOnUiThread { applySystemBars(darkMode, hex, persist = true) }
        }

        @JavascriptInterface
        fun openUrl(url: String?): Boolean {
            val value = url?.trim().orEmpty()
            val lower = value.lowercase()
            val allowed = lower.startsWith("http://") ||
                lower.startsWith("https://") ||
                lower.startsWith("mailto:") ||
                lower.startsWith("tel:")
            if (!allowed) return false
            return onUiSync {
                try {
                    startActivity(Intent(Intent.ACTION_VIEW, Uri.parse(value)).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
                    true
                } catch (_: Exception) {
                    toastOnUi("No app is available to open this link.")
                    false
                }
            } ?: false
        }

        /**
         * Hand a finished backend file to Android's DownloadManager.
         * Returns the download id, or -2 when storage permission is being requested.
         */
        @JavascriptInterface
        fun enqueueDownload(
            fileUrl: String?,
            fileName: String?,
            mimeType: String?,
            jobId: String?,
            apiKey: String?,
        ): Long {
            val id = jobId?.trim().orEmpty()
            val url = fileUrl?.trim().orEmpty()
            if (id.isEmpty() || (!url.startsWith("http://") && !url.startsWith("https://"))) {
                dispatchEvent(
                    JSONObject()
                        .put("type", "save_failed")
                        .put("jobId", id)
                        .put("reason", "The file link is invalid. Please try downloading again.")
                )
                return -1L
            }
            val mime = mimeType?.trim().orEmpty().ifBlank { "application/octet-stream" }
            val name = sanitizeFileName(fileName?.trim().orEmpty(), "vidgrab-${id.take(6)}.mp4")
            val pending = PendingSave(
                fileUrl = url,
                fileName = name,
                mimeType = mime,
                jobId = id,
                apiKey = apiKey?.trim().orEmpty(),
            )

            if (Build.VERSION.SDK_INT <= Build.VERSION_CODES.P &&
                ContextCompat.checkSelfPermission(this@MainActivity, Manifest.permission.WRITE_EXTERNAL_STORAGE) !=
                PackageManager.PERMISSION_GRANTED
            ) {
                savePendingSave(pending)
                runOnUiThread {
                    try {
                        requestPermissions(arrayOf(Manifest.permission.WRITE_EXTERNAL_STORAGE), REQUEST_WRITE_STORAGE)
                    } catch (_: Exception) {
                        dispatchEvent(
                            JSONObject()
                                .put("type", "save_failed")
                                .put("jobId", id)
                                .put("reason", "Couldn't request storage permission.")
                        )
                    }
                }
                return -2L
            }
            return enqueueInternal(pending)
        }

        @JavascriptInterface
        fun getDownloadInfo(downloadId: Long): String = buildDownloadInfo(downloadId)

        @JavascriptInterface
        fun pauseDownload(downloadId: Long): Boolean {
            val task = DownloadStore.get(this@MainActivity, downloadId) ?: return false
            if (task.status == "paused") return true
            if (task.status != "queued" && task.status != "running") return false
            return try {
                DownloadService.pause(this@MainActivity, task.id)
                true
            } catch (_: Exception) {
                false
            }
        }

        @JavascriptInterface
        fun resumeDownload(downloadId: Long): Boolean {
            val task = DownloadStore.get(this@MainActivity, downloadId) ?: return false
            if (task.status == "queued" || task.status == "running") return true
            if (task.status != "paused") return false
            return try {
                DownloadService.resume(this@MainActivity, task.id)
                true
            } catch (_: Exception) {
                false
            }
        }

        @JavascriptInterface
        fun watchBackendJob(jobId: String?, baseUrl: String?, apiKey: String?): Boolean {
            val id = jobId?.trim().orEmpty()
            val url = baseUrl?.trim().orEmpty()
            val watch = WatchStore.watch(this@MainActivity, id, url, apiKey?.trim().orEmpty()) ?: return false
            maybeRequestNotificationPermission()
            return try {
                DownloadService.watchJob(this@MainActivity, watch.jobId)
                true
            } catch (_: Exception) {
                false
            }
        }

        @JavascriptInterface
        fun unwatchBackendJob(jobId: String?): Boolean {
            val id = jobId?.trim().orEmpty()
            if (id.isEmpty()) return false
            return WatchStore.remove(this@MainActivity, id)
        }

        @JavascriptInterface
        fun getDownloadByJob(jobId: String?): Long {
            val id = jobId?.trim().orEmpty()
            if (id.isEmpty()) return -1L
            return DownloadStore.list(this@MainActivity).lastOrNull { it.jobId == id }?.id ?: -1L
        }

        /**
         * Cancel a DownloadManager download started by VidGrab and delete its
         * partial file. Returns true when the system removed the download.
         */
        @JavascriptInterface
        fun cancelDownload(downloadId: Long): Boolean {
            val task = DownloadStore.get(this@MainActivity, downloadId)
            if (task != null) {
                if (task.status == "completed" || task.status == "cancelled") return false
                return try {
                    DownloadService.cancel(this@MainActivity, task.id)
                    true
                } catch (_: Exception) {
                    false
                }
            }
            var removed = false
            try {
                val dm = getSystemService(DownloadManager::class.java)
                if (dm != null) {
                    removed = dm.remove(downloadId) > 0
                }
            } catch (_: Exception) {
                removed = false
            }
            synchronized(trackedLock) {
                var changed = false
                val iterator = trackedJobs.entries.iterator()
                while (iterator.hasNext()) {
                    if (iterator.next().value.downloadId == downloadId) {
                        iterator.remove()
                        changed = true
                    }
                }
                if (changed) persistTrackedLocked()
            }
            return removed
        }

        /** Drop a save request that is still waiting for storage permission. */
        @JavascriptInterface
        fun cancelPendingSave(jobId: String?): Boolean {
            val id = jobId?.trim().orEmpty()
            if (id.isEmpty()) return false
            synchronized(pendingSaveLock) {
                val raw = prefs.getString(KEY_PENDING_SAVE, null) ?: return false
                return try {
                    val obj = JSONObject(raw)
                    if (obj.optString("jobId") == id) {
                        prefs.edit().remove(KEY_PENDING_SAVE).apply()
                        true
                    } else {
                        false
                    }
                } catch (_: Exception) {
                    false
                }
            }
        }

        @JavascriptInterface
        fun openDownload(downloadId: Long): Boolean {
            return onUiSync {
                val uri = resolveContentUri(downloadId)
                if (uri == null) {
                    toastOnUi("This file isn't on the device anymore.")
                    return@onUiSync false
                }
                val mime = queryMime(downloadId)
                val intent = Intent(Intent.ACTION_VIEW).apply {
                    setDataAndType(uri, mime)
                    clipData = ClipData.newUri(contentResolver, "VidGrab file", uri)
                    addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_ACTIVITY_NEW_TASK)
                }
                try {
                    startActivity(intent)
                    true
                } catch (_: ActivityNotFoundException) {
                    toastOnUi("No app on this device can open this file.")
                    false
                } catch (_: Exception) {
                    toastOnUi("Couldn't open the file.")
                    false
                }
            } ?: false
        }

        @JavascriptInterface
        fun shareDownload(downloadId: Long, fileName: String?, mimeType: String?): Boolean {
            return onUiSync {
                val uri = resolveContentUri(downloadId)
                if (uri == null) {
                    toastOnUi("This file isn't on the device anymore.")
                    return@onUiSync false
                }
                val type = mimeType?.trim().orEmpty().ifBlank { queryMime(downloadId) }
                val displayName = fileName?.trim().orEmpty().ifBlank { "VidGrab file" }
                try {
                    val send = Intent(Intent.ACTION_SEND).apply {
                        this.type = type
                        putExtra(Intent.EXTRA_STREAM, uri)
                        clipData = ClipData.newUri(contentResolver, displayName, uri)
                        addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
                    }
                    val chooser = Intent.createChooser(send, "Share $displayName").apply {
                        addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_GRANT_READ_URI_PERMISSION)
                    }
                    startActivity(chooser)
                    true
                } catch (_: Exception) {
                    toastOnUi("No app is available to share this file.")
                    false
                }
            } ?: false
        }

        @JavascriptInterface
        fun openDownloadsFolder(): Boolean {
            return onUiSync {
                try {
                    startActivity(
                        Intent(DownloadManager.ACTION_VIEW_DOWNLOADS).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
                    )
                    true
                } catch (_: Exception) {
                    toastOnUi("No file manager found. Your files are in Downloads/VidGrab.")
                    false
                }
            } ?: false
        }

        @JavascriptInterface
        fun openAppSettings(): Boolean {
            return onUiSync {
                try {
                    val intent = Intent(
                        Settings.ACTION_APPLICATION_DETAILS_SETTINGS,
                        Uri.fromParts("package", packageName, null),
                    ).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
                    startActivity(intent)
                    true
                } catch (_: Exception) {
                    toastOnUi("Couldn't open system settings.")
                    false
                }
            } ?: false
        }

    }

    companion object {
        private const val TAG = "VidGrab"
        private const val ASSET_HOST = "appassets.androidplatform.net"
        private const val ASSETS_URL = "https://$ASSET_HOST/assets/www/index.html"
        private const val DOWNLOAD_SUBDIR = "VidGrab"
        private const val REQUEST_WRITE_STORAGE = 4107
        private const val REQUEST_NOTIFICATIONS = 4108
        private const val MAX_TRACKED_DOWNLOADS = 60
        private const val KEY_LAST_DARK = "last_dark"
        private const val KEY_LAST_BG = "last_bg"
        private const val KEY_TRACKED_DOWNLOADS = "tracked_downloads"
        private const val KEY_PENDING_SAVE = "pending_save"
        private const val KEY_NOTIF_ASKED = "notif_asked"
        private const val KEY_BACKEND_URL = "backend_url"
        private const val SYSTEM_SPLASH_FADE_MS = 100L
        private const val SPLASH_EXIT_FALLBACK_MS = 320L
        private const val SPLASH_MIN_VISIBLE_MS = 300L
        private const val SPLASH_MAX_WAIT_MS = 2400L
        private const val SPLASH_REVEAL_MS = 190L
    }
}
