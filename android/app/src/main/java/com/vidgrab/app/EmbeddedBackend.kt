package com.vidgrab.app

import android.content.Context
import android.net.Uri
import android.util.Log
import com.chaquo.python.Python
import com.chaquo.python.android.AndroidPlatform
import org.json.JSONObject
import java.io.File

/**
 * Owns the embedded Python backend (Chaquopy).
 *
 * The backend used to live in Termux; v1.4.x bundles Python, Starlette/uvicorn,
 * yt-dlp and FFmpeg inside the APK and runs them in-process. Python is started
 * on the dedicated server thread so Chaquopy treats that thread as Python's
 * main thread and never blocks the Android UI thread.
 */
object EmbeddedBackend {
    private const val TAG = "VidGrabBackend"
    private const val MODULE = "vidgrab_server"

    private val lock = Any()
    private var serverThread: Thread? = null
    private var serverPort = 0
    private var state = "idle" // idle | starting | running | stopped | error
    private var lastError = ""
    private var lastStartAt = 0L
    private var sessionId = 0

    fun parseLocalPort(rawUrl: String?): Int? {
        val text = rawUrl?.trim().orEmpty()
        if (text.isEmpty()) return null
        return try {
            val uri = Uri.parse(text)
            val scheme = uri.scheme?.lowercase()
            if (scheme != "http" && scheme != "https") return null
            val host = uri.host?.lowercase()?.trim('[', ']') ?: return null
            if (host != "127.0.0.1" && host != "localhost" && host != "::1") return null
            if (uri.port in 1..65535) uri.port else 8000
        } catch (_: Exception) {
            null
        }
    }

    fun ensureStartedForUrl(context: Context, rawUrl: String?): Boolean {
        val port = parseLocalPort(rawUrl) ?: return false
        return ensureStarted(context, port)
    }

    /**
     * Start the bundled server on [port] if it isn't already running. Safe to
     * call from any thread: Python initialization and server startup happen on
     * a dedicated background thread.
     *
     * @return true when a new server thread was launched, false when one was
     * already starting/running on that port.
     */
    fun ensureStarted(context: Context, port: Int): Boolean {
        val app = context.applicationContext
        val targetPort = if (port in 1..65535) port else 8000
        var threadToStart: Thread? = null
        synchronized(lock) {
            if (serverThread != null && serverPort == targetPort &&
                (state == "starting" || state == "running")
            ) {
                return false
            }
            if (serverThread != null) {
                stopServerLocked()
                val old = serverThread
                serverThread = null
                serverPort = 0
                if (old != null && old !== Thread.currentThread()) {
                    try {
                        old.join(4000L)
                    } catch (_: InterruptedException) {
                        Thread.currentThread().interrupt()
                    }
                }
            }
            sessionId += 1
            val generation = sessionId
            state = "starting"
            lastError = ""
            lastStartAt = System.currentTimeMillis()
            serverPort = targetPort

            val nativeLibDir = app.applicationInfo.nativeLibraryDir
            val dataDir = File(app.filesDir, "vidgrab-backend")
            val cacheDir = app.cacheDir
            val noBackupDir = app.noBackupFilesDir
            val externalFilesDir = try {
                app.getExternalFilesDir(null)?.absolutePath ?: ""
            } catch (_: Exception) {
                ""
            }

            val thread = Thread({
                try {
                    if (!Python.isStarted()) {
                        Python.start(AndroidPlatform(app))
                    }
                    synchronized(lock) {
                        if (sessionId != generation) return@Thread
                        state = "running"
                    }
                    val module = Python.getInstance().getModule(MODULE)
                    // Blocks on this thread until uvicorn exits or fails.
                    module.callAttr(
                        "run_server",
                        targetPort,
                        nativeLibDir,
                        dataDir.absolutePath,
                        cacheDir.absolutePath,
                        noBackupDir.absolutePath,
                        externalFilesDir,
                    )
                    synchronized(lock) {
                        if (sessionId == generation && state != "error") {
                            state = "stopped"
                        }
                    }
                } catch (t: Throwable) {
                    // Prefer the concise Python-side error (if run_server got far
                    // enough to record one) over Chaquopy's multi-line traceback.
                    val pythonError = try {
                        if (Python.isStarted()) {
                            Python.getInstance().getModule(MODULE).callAttr("last_error")?.toString().orEmpty()
                        } else {
                            ""
                        }
                    } catch (_: Throwable) {
                        ""
                    }
                    val detail = (pythonError.ifBlank { t.message.orEmpty() })
                        .lineSequence()
                        .map { it.trim() }
                        .lastOrNull { it.isNotEmpty() }
                        .orEmpty()
                        .ifBlank { t.javaClass.simpleName }
                    val message = detail.take(300)
                    Log.e(TAG, "Embedded backend failed on port $targetPort: $message", t)
                    synchronized(lock) {
                        if (sessionId == generation) {
                            state = "error"
                            lastError = message
                        }
                    }
                }
            }, "vidgrab-python-server-$targetPort")
            thread.isDaemon = false
            serverThread = thread
            threadToStart = thread
        }
        threadToStart?.start()
        return true
    }

    private fun stopServerLocked() {
        try {
            if (Python.isStarted()) {
                Python.getInstance().getModule(MODULE).callAttr("stop_server")
            }
        } catch (t: Throwable) {
            Log.w(TAG, "Couldn't stop embedded backend cleanly: ${t.message}")
        }
    }

    /** Non-null only when the most recent startup attempt for [port] failed. */
    fun failureFor(port: Int): String? = synchronized(lock) {
        if (serverPort == port && state == "error") {
            lastError.ifBlank { "Python server failed to start." }
        } else {
            null
        }
    }

    fun statusJson(): String = synchronized(lock) {
        JSONObject()
            .put("state", state)
            .put("port", serverPort)
            .put("error", lastError)
            .put("at", lastStartAt)
            .toString()
    }
}
