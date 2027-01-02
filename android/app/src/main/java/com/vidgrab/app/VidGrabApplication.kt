package com.vidgrab.app

import android.app.Application

/**
 * VidGrab application entry point.
 *
 * The embedded Python backend is intentionally not started synchronously here.
 * On a cold open MainActivity triggers it once the first web UI frame is ready
 * (after Chromium/WebView startup and the splash reveal), and DownloadService
 * starts it on demand before restoring download/watch work. Keeping Python and
 * uvicorn library loading off the early startup path removes CPU/storage
 * contention from WebView startup and the splash animation.
 */
class VidGrabApplication : Application()
