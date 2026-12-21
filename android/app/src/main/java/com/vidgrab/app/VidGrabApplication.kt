package com.vidgrab.app

import android.app.Application
import android.util.Log

/**
 * Starts the embedded Python backend as early as possible in the app process
 * lifecycle. Android creates the Application before the launcher Activity, so
 * Python/runtime/uvicorn start-up overlaps WebView inflation and asset loading
 * instead of beginning only after MainActivity.onCreate().
 *
 * When the process is recreated for START_STICKY DownloadService work, this
 * also brings the loopback server up before the worker retries its .part file.
 */
class VidGrabApplication : Application() {
    override fun onCreate() {
        super.onCreate()
        try {
            EmbeddedBackend.ensureStarted(this, DEFAULT_PORT)
        } catch (t: Throwable) {
            // Never crash app startup because eager pre-warm failed; MainActivity
            // and DownloadService retry ensureStarted on demand.
            Log.w("VidGrabBackend", "Early embedded backend start failed: ${t.message}")
        }
    }

    companion object {
        private const val DEFAULT_PORT = 8000
    }
}
