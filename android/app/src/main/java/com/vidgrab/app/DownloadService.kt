package com.vidgrab.app

import android.Manifest
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.ContentValues
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.content.pm.ServiceInfo
import android.graphics.drawable.Icon
import android.media.MediaScannerConnection
import android.net.ConnectivityManager
import android.net.Network
import android.net.NetworkCapabilities
import android.net.Uri
import android.os.Build
import android.os.Environment
import android.os.Handler
import android.os.IBinder
import android.os.Looper
import android.provider.MediaStore
import android.util.Log
import android.webkit.MimeTypeMap
import androidx.core.content.ContextCompat
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.io.FileOutputStream
import java.io.IOException
import java.io.RandomAccessFile
import java.net.HttpURLConnection
import java.net.URL
import java.net.URLEncoder
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.ExecutorService
import java.util.concurrent.Executors
import java.util.concurrent.RejectedExecutionException
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicInteger
import java.util.concurrent.atomic.AtomicLong

/**
 * Foreground download engine for saving finished backend files to
 * Downloads/VidGrab. Unlike Android's DownloadManager, it supports real
 * pause/resume, cancellation, HTTP Range resume and survives the activity
 * being swiped away. State is persisted by [DownloadStore], so a service
 * restart (START_STICKY) or reopening the app continues every active task
 * from the byte where it stopped.
 */
class DownloadService : Service() {

    private lateinit var executor: ExecutorService
    private lateinit var watchExecutor: ExecutorService
    private val workers = ConcurrentHashMap<Long, TaskWorker>()
    private val watchers = ConcurrentHashMap<String, WatchWorker>()
    private val pendingBackendActions = AtomicInteger(0)
    private val mainHandler = Handler(Looper.getMainLooper())
    private var connectivityManager: ConnectivityManager? = null

    @Volatile
    private var networkAvailable = true

    @Volatile
    private var lastBackendWakeAt = 0L

    @Volatile
    private var inForeground = false

    private val networkCallback = object : ConnectivityManager.NetworkCallback() {
        override fun onAvailable(network: Network) {
            wakeWorkersForNetwork()
        }

        override fun onCapabilitiesChanged(network: Network, caps: NetworkCapabilities) {
            if (caps.hasCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET)) {
                networkAvailable = true
                wakeWorkersForNetwork()
            }
        }

        override fun onLost(network: Network) {
            networkAvailable = hasActiveInternetNetwork()
        }
    }

    @Volatile
    private var shuttingDown = false

    @Volatile
    private var lastNotificationAt = 0L
    @Volatile
    private var lastNotificationKey = ""
    private val notificationLock = Any()

    override fun onCreate() {
        super.onCreate()
        executor = Executors.newFixedThreadPool(3)
        watchExecutor = Executors.newCachedThreadPool()
        createNotificationChannel()
        registerNetworkCallback()
    }

    private fun hasActiveInternetNetwork(): Boolean {
        val cm = connectivityManager ?: return true
        return try {
            val active = cm.activeNetwork ?: return false
            val caps = cm.getNetworkCapabilities(active) ?: return false
            caps.hasCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET)
        } catch (_: Exception) {
            true
        }
    }

    private fun registerNetworkCallback() {
        try {
            val cm = getSystemService(ConnectivityManager::class.java)
            connectivityManager = cm
            networkAvailable = hasActiveInternetNetwork()
            cm?.registerDefaultNetworkCallback(networkCallback)
        } catch (_: Exception) {
            networkAvailable = true
        }
    }

    private fun unregisterNetworkCallback() {
        try {
            connectivityManager?.unregisterNetworkCallback(networkCallback)
        } catch (_: Exception) {
        }
        connectivityManager = null
    }

    private fun wakeWorkersForNetwork() {
        networkAvailable = true
        for (worker in workers.values) {
            try {
                worker.wakeForNetwork()
            } catch (_: Exception) {
            }
        }
        // Watchers poll on their own timers; nudge them as well.
        for (watcher in watchers.values) {
            try {
                watcher.wakeForNetwork()
            } catch (_: Exception) {
            }
        }
        wakeBackendRetries()
        // Resume tasks/watches that were auto-paused only because the network
        // was gone for too long. Explicitly user-paused items (autoPaused=false)
        // stay paused; re-check flags on the main thread to avoid overriding a
        // pause that happened in the meantime.
        val pausedTasks = DownloadStore.list(this).filter { it.status == "paused" && it.autoPaused }.map { it.id }
        val pausedWatches = WatchStore.list(this).filter { it.paused && it.autoPaused }.map { it.jobId }
        if (pausedTasks.isEmpty() && pausedWatches.isEmpty()) return
        mainHandler.post {
            if (shuttingDown) return@post
            for (id in pausedTasks) {
                val current = DownloadStore.get(this, id) ?: continue
                if (current.status == "paused" && current.autoPaused) {
                    resumeTask(id)
                }
            }
            for (jobId in pausedWatches) {
                val current = WatchStore.get(this, jobId) ?: continue
                if (current.paused && current.autoPaused) {
                    WatchStore.update(this, jobId) {
                        it.paused = false
                        it.autoPaused = false
                    }
                    startWatcher(jobId)
                    dispatchBackendAction(current, "resume")
                }
            }
            refreshNotification(true)
        }
    }

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        createNotificationChannel()
        // Every entry point may come from startForegroundService(), so promote
        // the service immediately (within the ANR window) even if the requested
        // action only updates or cancels an already-paused task.
        if (!startOrUpdateForeground(buildNotification())) return START_NOT_STICKY

        val action = intent?.action
        val taskId = intent?.getLongExtra(EXTRA_TASK_ID, -1L) ?: -1L
        val watchJobId = intent?.getStringExtra(EXTRA_WATCH_JOB_ID).orEmpty()
        when (action) {
            ACTION_START -> if (taskId > 0L) startWorker(taskId) else restoreAll(false)
            ACTION_RESTORE -> restoreAll(autoResumeAutoPaused = true)
            ACTION_WATCH -> if (watchJobId.isNotBlank()) startWatcher(watchJobId) else restoreAll(false)
            ACTION_RESUME -> {
                if (taskId > 0L) resumeTask(taskId) else resumeAll()
            }
            ACTION_PAUSE -> if (taskId > 0L) pauseTask(taskId)
            ACTION_CANCEL -> if (taskId > 0L) cancelTask(taskId)
            ACTION_PAUSE_ALL -> pauseAll()
            ACTION_RESUME_ALL -> resumeAll()
            ACTION_CANCEL_ALL -> cancelAll()
            else -> if (action == null) restoreAll(false)
        }

        if (activeTasks().isEmpty() && watchers.isEmpty() && workers.isEmpty() && pendingBackendActions.get() == 0) {
            stopForegroundAndSelfIfIdle()
        } else {
            startOrUpdateForeground(buildNotification())
        }
        return START_STICKY
    }

    override fun onDestroy() {
        shuttingDown = true
        unregisterNetworkCallback()
        // Leave status as "running" so START_STICKY / the next app launch can
        // resume from the saved .part file instead of treating it as failed.
        for (worker in workers.values) worker.detach()
        workers.clear()
        for (watcher in watchers.values) watcher.stop()
        watchers.clear()
        for (task in DownloadStore.list(this)) {
            if (task.status == "cancelled") deleteTempFile(this, task.id)
        }
        try {
            DownloadStore.flush(this)
            WatchStore.flush(this)
        } catch (_: Exception) {
        }
        try {
            executor.shutdownNow()
        } catch (_: Exception) {
        }
        try {
            watchExecutor.shutdownNow()
        } catch (_: Exception) {
        }
        stopForegroundCompat()
        super.onDestroy()
    }

    /**
     * Android 15+ limits dataSync foreground services (6 hours in a 24-hour
     * window). Pause cleanly and stop before the system's ANR deadline so
     * partial files stay resumable and the app never crashes.
     */
    override fun onTimeout(startId: Int, fgsType: Int) {
        Log.w(TAG, "Foreground data-sync timeout reached; pausing active work")
        pauseAllForTimeout()
    }

    private fun pauseAllForTimeout() {
        // Send backend pauses on detached threads so they outlive this service
        // instance when the system's foreground timeout forces a stop. Mark
        // the tasks auto-paused so reopening VidGrab resumes them from their
        // saved .part files without the user having to tap Resume for each.
        pauseAll(
            detachBackendActions = true,
            autoPaused = true,
            reason = "Android paused background downloading to save battery. Tap Resume to continue.",
        )
        stopForegroundCompat()
        stopSelf()
    }

    // ------------------------------------------------------------- notifications
    private fun createNotificationChannel() {
        val manager = getSystemService(NotificationManager::class.java) ?: return
        if (manager.getNotificationChannel(CHANNEL_ID) != null) return
        val channel = NotificationChannel(
            CHANNEL_ID,
            "Downloads",
            NotificationManager.IMPORTANCE_LOW,
        ).apply {
            description = "Progress for active VidGrab downloads"
            setShowBadge(false)
        }
        manager.createNotificationChannel(channel)
    }

    private fun contentIntent(): PendingIntent {
        val intent = Intent(this, MainActivity::class.java).apply {
            addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_CLEAR_TOP)
        }
        return PendingIntent.getActivity(
            this,
            10,
            intent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )
    }

    private fun actionIntent(action: String, requestCode: Int): PendingIntent {
        val intent = Intent(this, DownloadService::class.java).setAction(action)
        return PendingIntent.getForegroundService(
            this,
            requestCode,
            intent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )
    }

    private fun buildNotification(): Notification {
        val active = activeTasks()
        val watchItems = watchers.keys.mapNotNull { WatchStore.get(this, it) }
        val builder = Notification.Builder(this, CHANNEL_ID)
            .setSmallIcon(R.drawable.ic_stat_download)
            .setContentIntent(contentIntent())
            .setOngoing(true)
            .setOnlyAlertOnce(true)
            .setCategory(Notification.CATEGORY_PROGRESS)
            .setVisibility(Notification.VISIBILITY_PUBLIC)
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            builder.setForegroundServiceBehavior(Notification.FOREGROUND_SERVICE_IMMEDIATE)
        }

        if (active.isEmpty() && watchItems.isEmpty()) {
            builder
                .setContentTitle("VidGrab")
                .setContentText("Updating downloads…")
                .setProgress(0, 0, true)
        } else if (active.isEmpty()) {
            val first = watchItems.first()
            val label = first.title?.takeIf { it.isNotBlank() } ?: "download"
            val title = if (watchItems.size == 1) "Downloading $label" else "Downloading ${watchItems.size} files"
            val avg = watchItems.map { it.progress.coerceIn(0.0, 100.0) }.average()
            val hasProgress = avg > 0.5
            builder
                .setContentTitle(title)
                .setContentText(
                    if (hasProgress) "Downloading · ${avg.toInt()}%" else "Starting download…"
                )
                .setProgress(100, avg.toInt().coerceIn(0, 100), !hasProgress)
            addNotificationActions(builder)
        } else {
            val first = active.first()
            val queuedWatches = watchItems.size
            val title = when {
                active.size == 1 && queuedWatches == 0 -> "Downloading ${first.finalName ?: first.fileName}"
                else -> "Downloading ${active.size + queuedWatches} files"
            }
            val knownTotal = active.sumOf { if (it.totalBytes > 0L) it.totalBytes else 0L }
            val allKnown = active.all { it.totalBytes > 0L }
            val done = active.sumOf { task ->
                val total = if (task.totalBytes > 0L) task.totalBytes else task.downloadedBytes
                task.downloadedBytes.coerceIn(0L, maxOf(total, 0L))
            }
            val indeterminate = !allKnown || knownTotal <= 0L
            val percent = if (indeterminate) 0 else ((done.toDouble() / knownTotal.toDouble()) * 100.0).toInt().coerceIn(0, 100)
            val text = if (indeterminate) {
                "Downloading…"
            } else {
                "${formatBytes(done)} / ${formatBytes(knownTotal)} · $percent%"
            }
            builder
                .setContentTitle(title)
                .setContentText(text)
                .setProgress(100, percent, indeterminate)
            addNotificationActions(builder)
        }
        return builder.build()
    }

    private fun addNotificationActions(builder: Notification.Builder) {
        val pauseIcon = Icon.createWithResource(this, android.R.drawable.ic_media_pause)
        val cancelIcon = Icon.createWithResource(this, android.R.drawable.ic_menu_close_clear_cancel)
        builder.addAction(
            Notification.Action.Builder(
                pauseIcon,
                "Pause all",
                actionIntent(ACTION_PAUSE_ALL, 11),
            ).build()
        )
        builder.addAction(
            Notification.Action.Builder(
                cancelIcon,
                "Cancel all",
                actionIntent(ACTION_CANCEL_ALL, 12),
            ).build()
        )
    }

    private fun startOrUpdateForeground(notification: Notification): Boolean {
        if (shuttingDown) return false
        return try {
            if (!inForeground) {
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                    startForeground(NOTIF_ID, notification, ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC)
                } else {
                    startForeground(NOTIF_ID, notification)
                }
                inForeground = true
            } else {
                getSystemService(NotificationManager::class.java)?.notify(NOTIF_ID, notification)
            }
            true
        } catch (e: Exception) {
            Log.w(TAG, "Couldn't update foreground notification: ${e.message}")
            if (!inForeground) {
                // Never leave a startForegroundService() request without a
                // startForeground() call: stop immediately to avoid an ANR.
                try {
                    stopSelf()
                } catch (_: Exception) {
                }
                false
            } else {
                true
            }
        }
    }

    private fun stopForegroundCompat() {
        if (inForeground) {
            try {
                stopForeground(STOP_FOREGROUND_REMOVE)
            } catch (_: Exception) {
            }
            inForeground = false
        }
        try {
            getSystemService(NotificationManager::class.java)?.cancel(NOTIF_ID)
        } catch (_: Exception) {
        }
    }

    private fun stopForegroundAndSelfIfIdle() {
        if (activeTasks().isNotEmpty() || watchers.isNotEmpty() ||
            workers.isNotEmpty() || pendingBackendActions.get() > 0
        ) return
        mainHandler.post {
            if (activeTasks().isEmpty() && watchers.isEmpty() &&
                workers.isEmpty() && pendingBackendActions.get() == 0 && !shuttingDown
            ) {
                stopForegroundCompat()
                stopSelf()
            }
        }
    }

    private fun notificationKey(): String {
        val active = activeTasks()
        val watchCount = watchers.size
        if (active.isNotEmpty()) {
            val sb = StringBuilder("a").append(active.size).append(":").append(watchCount)
            for (task in active) {
                sb.append('|').append(task.id)
                    .append(':').append(task.status)
                    .append(':').append(task.downloadedBytes)
                    .append(':').append(task.totalBytes)
                    .append(':').append(task.retrying)
                    .append(':').append(task.autoPaused)
                    .append(':').append(task.finalName ?: task.fileName)
            }
            return sb.toString()
        }
        val watchItems = watchers.keys.sorted().mapNotNull { WatchStore.get(this, it) }
        if (watchItems.isNotEmpty()) {
            val sb = StringBuilder("w").append(watchItems.size)
            for (item in watchItems) {
                sb.append('|').append(item.jobId)
                    .append(':').append(item.progress.coerceIn(0.0, 100.0).toInt())
                    .append(':').append(item.title.orEmpty().take(32))
            }
            return sb.toString()
        }
        return "empty"
    }

    private fun refreshNotification(force: Boolean) {
        if (shuttingDown || !inForeground) return
        val shouldPost = synchronized(notificationLock) {
            val now = System.currentTimeMillis()
            if (!force && now - lastNotificationAt < 900L) return@synchronized false
            val key = notificationKey()
            if (!force && key == lastNotificationKey) return@synchronized false
            lastNotificationAt = now
            lastNotificationKey = key
            true
        }
        if (!shouldPost) return
        mainHandler.post {
            if (!shuttingDown && inForeground) startOrUpdateForeground(buildNotification())
        }
    }

    private fun activeTasks(): List<NativeDownload> =
        DownloadStore.list(this).filter { it.status == "queued" || it.status == "running" }

    // ------------------------------------------------------------------ controls
    private fun restoreAll(autoResumeAutoPaused: Boolean = false) {
        for (task in DownloadStore.list(this)) {
            if (task.status == "queued" || task.status == "running") {
                startWorker(task.id)
            } else if (autoResumeAutoPaused && task.status == "paused" && task.autoPaused) {
                resumeTask(task.id)
            }
        }
        for (watch in WatchStore.list(this)) {
            if (!watch.paused) {
                startWatcher(watch.jobId)
            } else if (autoResumeAutoPaused && watch.autoPaused) {
                WatchStore.update(this, watch.jobId) {
                    it.paused = false
                    it.autoPaused = false
                }
                startWatcher(watch.jobId)
                dispatchBackendAction(watch, "resume")
            }
        }
    }

    private fun startWorker(id: Long) {
        if (shuttingDown) return
        val task = DownloadStore.get(this, id) ?: return
        if (task.status != "queued" && task.status != "running") return
        // If the process was recreated by START_STICKY while a download from
        // the built-in server was active, bring the embedded backend back up
        // on its loopback port before the worker retries the file request.
        EmbeddedBackend.ensureStartedForUrl(this, task.fileUrl)
        if (workers.containsKey(id)) return
        val worker = TaskWorker(id)
        if (workers.putIfAbsent(id, worker) != null) return
        DownloadStore.update(this, id) {
            it.status = "running"
            it.error = null
            it.retrying = false
            it.autoPaused = false
        }
        try {
            executor.execute(worker)
        } catch (_: RejectedExecutionException) {
            workers.remove(id, worker)
            DownloadStore.update(this, id) {
                if (it.status == "running") it.status = "paused"
            }
        }
    }

    private fun pauseTask(
        id: Long,
        autoPaused: Boolean = false,
        reason: String? = null,
    ) {
        val task = DownloadStore.get(this, id) ?: return
        if (task.status != "running" && task.status != "queued") return
        DownloadStore.update(this, id) {
            it.status = "paused"
            it.autoPaused = autoPaused
            it.retrying = false
            it.error = reason
        }
        workers[id]?.requestPause()
    }

    private fun resumeTask(id: Long) {
        val task = DownloadStore.get(this, id) ?: return
        if (task.status != "paused") return
        DownloadStore.update(this, id) {
            it.status = "queued"
            it.error = null
            it.retrying = false
            it.retryCount = 0
            it.autoPaused = false
        }
        startWorker(id)
    }

    private fun cancelTask(id: Long) {
        val task = DownloadStore.get(this, id) ?: return
        if (task.status == "completed" || task.status == "cancelled") return
        DownloadStore.update(this, id) {
            it.status = "cancelled"
            it.error = null
            it.retrying = false
            it.autoPaused = false
        }
        val worker = workers[id]
        if (worker != null) {
            worker.requestCancel()
        } else {
            deleteTempFile(this, id)
            broadcastEvent("cancelled", DownloadStore.get(this, id))
        }
    }

    private fun pauseAll(
        detachBackendActions: Boolean = false,
        autoPaused: Boolean = false,
        reason: String? = null,
    ) {
        for (task in activeTasks()) pauseTask(task.id, autoPaused, reason)
        val jobIds = HashSet<String>()
        jobIds.addAll(watchers.keys)
        for (watch in WatchStore.list(this)) {
            if (!watch.paused) jobIds.add(watch.jobId)
        }
        for (jobId in jobIds) {
            val watch = WatchStore.get(this, jobId) ?: continue
            // Mark the watch paused locally right away (and stop its worker)
            // so the service can settle even before the backend confirms; the
            // backend pause request keeps the server-side job resumable.
            WatchStore.update(this, jobId) {
                it.paused = true
                it.autoPaused = autoPaused
            }
            watchers.remove(jobId)?.stop()
            dispatchBackendAction(watch, "pause", detachBackendActions)
        }
    }

    private fun resumeAll() {
        for (task in DownloadStore.list(this)) {
            if (task.status == "paused") resumeTask(task.id)
        }
        for (watch in WatchStore.list(this)) {
            if (watch.paused) {
                WatchStore.update(this, watch.jobId) {
                    it.paused = false
                    it.autoPaused = false
                }
                startWatcher(watch.jobId)
                // The notification Pause all action paused the backend job;
                // register the watcher first, then tell the backend to resume.
                dispatchBackendAction(watch, "resume")
            }
        }
    }

    private fun cancelAll() {
        for (task in DownloadStore.list(this)) {
            if (task.status == "queued" || task.status == "running" || task.status == "paused") {
                cancelTask(task.id)
            }
        }
        val handled = HashSet<String>()
        for (jobId in watchers.keys.toList()) {
            val watch = WatchStore.get(this, jobId)
            WatchStore.remove(this, jobId)
            watchers[jobId]?.stop()
            handled.add(jobId)
            if (watch != null) dispatchBackendAction(watch, "cancel")
        }
        for (watch in WatchStore.list(this)) {
            if (watch.jobId in handled) continue
            WatchStore.remove(this, watch.jobId)
            dispatchBackendAction(watch, "cancel")
        }
    }

    // ------------------------------------------------------------- backend watch
    private fun startWatcher(jobId: String) {
        if (shuttingDown || jobId.isBlank()) return
        val watch = WatchStore.get(this, jobId) ?: return
        if (watch.paused) return
        EmbeddedBackend.ensureStartedForUrl(this, watch.baseUrl)
        val worker = WatchWorker(watch)
        if (watchers.putIfAbsent(jobId, worker) != null) return
        try {
            watchExecutor.execute(worker)
        } catch (_: RejectedExecutionException) {
            watchers.remove(jobId, worker)
        }
    }

    /**
     * Keep the service alive until pause/cancel POSTs finish, otherwise a
     * queued request could be dropped by [onDestroy]'s executor shutdown.
     * Timeout-driven pauses pass detachBackendActions so the requests run on
     * short-lived threads that do not belong to this service instance.
     */
    private fun dispatchBackendAction(watch: WatchJob, action: String, detachBackendActions: Boolean = false) {
        if (detachBackendActions || shuttingDown) {
            try {
                Thread({ backendAction(watch, action) }, "VidGrabBackend-$action").apply {
                    isDaemon = true
                    start()
                }
            } catch (_: Exception) {
            }
            return
        }
        pendingBackendActions.incrementAndGet()
        try {
            watchExecutor.execute {
                try {
                    backendAction(watch, action)
                } finally {
                    if (pendingBackendActions.decrementAndGet() == 0) {
                        mainHandler.post { stopForegroundAndSelfIfIdle() }
                    }
                }
            }
        } catch (_: Exception) {
            pendingBackendActions.decrementAndGet()
        }
    }

    private fun backendAction(watch: WatchJob, action: String) {
        performBackendPost(watch.baseUrl, watch.jobId, watch.apiKey, action)
    }

    private fun performBackendPost(
        baseUrl: String,
        jobId: String,
        apiKey: String,
        action: String,
    ): Int {
        val path = "/api/v1/jobs/${URLEncoder.encode(jobId, "UTF-8")}/$action"
        return performBackendPostPath(baseUrl, apiKey, path)
    }

    /**
     * Tell the embedded backend that connectivity is back. Jobs sleeping in
     * retry backoff wake up immediately and continue from their saved partial
     * file instead of waiting for the next backoff timer or socket timeout.
     */
    private fun wakeBackendRetries() {
        val now = System.currentTimeMillis()
        if (now - lastBackendWakeAt < 1200L) return
        lastBackendWakeAt = now
        val targets = LinkedHashMap<String, String>()
        for (watch in WatchStore.list(this)) {
            val base = watch.baseUrl.trim()
            if (base.isNotEmpty()) targets.putIfAbsent(base, watch.apiKey)
        }
        // Active device-save tasks also carry the API key used for their
        // backend job, so include it in case the watcher entry was just
        // removed or replaced while the backend job is still retrying.
        val taskKey = DownloadStore.list(this)
            .firstOrNull { it.apiKey.isNotBlank() }?.apiKey.orEmpty()
        val defaultKey = targets.values.firstOrNull { it.isNotBlank() } ?: taskKey
        targets.putIfAbsent(BuildConfig.DEFAULT_BACKEND_URL, defaultKey)
        try {
            watchExecutor.execute {
                for ((base, key) in targets) {
                    if (shuttingDown) return@execute
                    performBackendPostPath(base, key, "/api/v1/jobs/wake")
                }
            }
        } catch (_: Exception) {
        }
    }

    private fun performBackendPostPath(baseUrl: String, apiKey: String, path: String): Int =
        performBackendRequest(baseUrl, apiKey, path, "POST")

    /**
     * Delete the embedded server's private copy once the device-side .part
     * file has every byte. This drops peak storage for huge (10 GB+) jobs from
     * three copies to two while a publish/resume still works from the local
     * file (tasks mark themselves complete). Remote backends are left to the
     * normal cleanup call after saving.
     */
    private fun releaseLocalBackendCopy(task: NativeDownload) {
        try {
            val url = URL(task.fileUrl)
            val host = url.host?.lowercase().orEmpty()
            if (host != "127.0.0.1" && host != "localhost" && host != "::1" && host != "[::1]") return
            val base = "${url.protocol}://${url.authority}"
            val path = "/api/v1/jobs/${URLEncoder.encode(task.jobId, "UTF-8")}"
            performBackendRequest(base, task.apiKey, path, "DELETE")
        } catch (_: Exception) {
        }
    }

    private fun performBackendRequest(
        baseUrl: String,
        apiKey: String,
        path: String,
        method: String,
    ): Int {
        EmbeddedBackend.ensureStartedForUrl(this, baseUrl)
        val url = try {
            URL("${baseUrl.trimEnd('/')}$path")
        } catch (_: Exception) {
            return -1
        }
        var connection: HttpURLConnection? = null
        return try {
            connection = (url.openConnection() as? HttpURLConnection) ?: return -1
            connection.requestMethod = method
            connection.connectTimeout = 8_000
            connection.readTimeout = 10_000
            connection.useCaches = false
            connection.setRequestProperty("User-Agent", "VidGrab/${BuildConfig.VERSION_NAME}")
            if (apiKey.isNotBlank()) connection.setRequestProperty("X-API-Key", apiKey)
            if (method == "POST") {
                connection.doOutput = true
                connection.outputStream.use { }
            }
            connection.responseCode
        } catch (_: Exception) {
            -1
        } finally {
            try {
                connection?.disconnect()
            } catch (_: Exception) {
            }
        }
    }

    // ------------------------------------------------------------------- events
    private fun broadcastEvent(type: String, task: NativeDownload?) {
        if (task == null) return
        try {
            val intent = Intent(ACTION_EVENT).setPackage(packageName)
            intent.putExtra(EXTRA_EVENT_TYPE, type)
            intent.putExtra(EXTRA_TASK_JSON, task.toJson().toString())
            sendBroadcast(intent)
        } catch (_: Exception) {
        }
    }

    private enum class Attempt { COMPLETE, RESTART, STOPPED }

    private class HttpStatusException(
        val httpCode: Int,
        message: String,
        val retryable: Boolean = false,
    ) : IOException(message)

    private class SegmentSpec(val start: Long, val end: Long, val done: AtomicLong) {
        val length: Long get() = end - start + 1L
    }

    private data class SegmentState(val total: Long, val specs: MutableList<SegmentSpec>)

    /** EWMA throughput + ETA helper shared by the single and segmented engines. */
    private class SpeedMeter {
        private var lastAt = 0L
        private var lastBytes = 0L
        private var smoothed = 0.0

        fun update(bytes: Long, total: Long, now: Long): Pair<Double, Long>? {
            if (lastAt == 0L) {
                lastAt = now
                lastBytes = bytes
                return null
            }
            val elapsed = now - lastAt
            if (elapsed < 300L) return null
            val delta = (bytes - lastBytes).coerceAtLeast(0L)
            val instant = delta * 1000.0 / elapsed.toDouble()
            smoothed = if (smoothed <= 0.0) instant else smoothed * 0.65 + instant * 0.35
            if (delta == 0L) smoothed *= 0.4
            lastAt = now
            lastBytes = bytes
            val eta = if (total > 0L && smoothed > 512.0) {
                ((total - bytes).coerceAtLeast(0L) / smoothed).toLong()
            } else {
                -1L
            }
            val clampedEta = if (eta in 0..604800L) eta else -1L
            return smoothed to clampedEta
        }
    }

    private inner class TaskWorker(private val taskId: Long) : Runnable {
        @Volatile
        private var conn: HttpURLConnection? = null

        @Volatile
        private var pauseRequested = false

        @Volatile
        private var cancelRequested = false

        @Volatile
        private var detached = false

        @Volatile
        private var networkWake = false

        // Active connections of the multi-connection (segmented) engine, so
        // Pause, Cancel and service teardown can interrupt every stream at once.
        private val segmentConnections = ConcurrentHashMap.newKeySet<HttpURLConnection>()

        // True while a segmented transfer is owning the .part file. In that
        // mode the file is preallocated to its full length, so [liveBytes]
        // (not file.length()) is the real downloaded byte count.
        @Volatile
        private var segmented = false

        @Volatile
        private var liveBytes = -1L

        // Set when the server rejected ranged requests; that worker then
        // sticks to the classic single-stream path for this task.
        @Volatile
        private var segmentsDisabled = false

        @Volatile
        private var nonRetryableError: HttpStatusException? = null

        private val segmentLock = Any()

        fun requestPause() {
            pauseRequested = true
            disconnect()
        }

        fun requestCancel() {
            cancelRequested = true
            pauseRequested = true
            disconnect()
        }

        fun detach() {
            detached = true
            pauseRequested = true
            disconnect()
        }

        fun wakeForNetwork() {
            networkWake = true
        }

        private fun disconnect() {
            try {
                conn?.disconnect()
            } catch (_: Exception) {
            }
            for (active in segmentConnections.toList()) {
                try {
                    active.disconnect()
                } catch (_: Exception) {
                }
            }
        }

        /** True byte count already saved to disk for the current transfer. */
        private fun bytesOnDisk(temp: File): Long {
            val live = liveBytes
            if (segmented && live >= 0L) return live
            return if (temp.exists()) temp.length() else 0L
        }

        override fun run() {
            try {
                val task = DownloadStore.get(this@DownloadService, taskId) ?: return
                if (task.status == "cancelled") {
                    deleteTempFile(this@DownloadService, taskId)
                    broadcastEvent("cancelled", DownloadStore.get(this@DownloadService, taskId))
                    return
                }
                if (task.status != "running") return
                downloadLoop(task)
            } catch (e: Exception) {
                if (!detached) {
                    Log.w(TAG, "Download worker crashed: ${e.message}")
                    if (cancelRequested) {
                        finishCancelled()
                    } else if (pauseRequested) {
                        val temp = tempFile(this@DownloadService, taskId)
                        finishPaused(
                            bytesOnDisk(temp),
                            DownloadStore.get(this@DownloadService, taskId)?.totalBytes ?: 0L,
                        )
                    } else {
                        // Keep the partial file instead of discarding progress
                        // because of an unexpected internal error.
                        finishPausedWithError(
                            "The download paused unexpectedly: ${e.message ?: "unknown error"}. Tap Resume to continue.",
                            autoResume = false,
                        )
                    }
                }
            } finally {
                workers.remove(taskId, this)
                if (!detached) {
                    val now = DownloadStore.get(this@DownloadService, taskId)
                    if (now != null && now.status == "queued") {
                        // Pause and Resume were tapped in quick succession while
                        // this worker was unwinding: start the fresh worker now.
                        mainHandler.post {
                            startWorker(taskId)
                            refreshNotification(true)
                        }
                    } else {
                        mainHandler.post {
                            refreshNotification(true)
                            stopForegroundAndSelfIfIdle()
                        }
                    }
                }
            }
        }

        private fun isRetryableHttp(code: Int): Boolean =
            code == 408 || code == 409 || code == 425 || code == 429 || code >= 500

        private fun retryDelay(attempt: Int): Long {
            val exponent = minOf(maxOf(attempt - 1, 0), 12)
            val delay = RETRY_BASE_DELAY_MS * Math.pow(1.6, exponent.toDouble())
            return delay.toLong().coerceIn(RETRY_BASE_DELAY_MS, RETRY_MAX_DELAY_MS)
        }

        private fun downloadLoop(task: NativeDownload) {
            val temp = tempFile(this@DownloadService, taskId)
            temp.parentFile?.mkdirs()
            val sidecar = sidecarFile(this@DownloadService, taskId)
            val savedSegments = loadSegmentState(sidecar, temp)
            if (savedSegments != null) {
                segmented = true
                liveBytes = savedSegments.specs.sumOf { it.done.get() }
            } else {
                if (sidecar.exists()) {
                    // Unreadable/incomplete segment map: the preallocated .part
                    // can't be trusted, so start cleanly.
                    try {
                        sidecar.delete()
                    } catch (_: Exception) {
                    }
                    truncate(temp)
                }
                segmented = false
                liveBytes = -1L
            }
            nonRetryableError = null

            var total = savedSegments?.total ?: task.totalBytes
            val startBytes = if (savedSegments != null) {
                liveBytes
            } else if (temp.exists()) {
                temp.length()
            } else {
                0L
            }
            DownloadStore.update(this@DownloadService, taskId) {
                it.status = "running"
                it.downloadedBytes = startBytes
                if (total > 0L) it.totalBytes = total
                it.retrying = false
                it.autoPaused = false
                it.error = null
                it.speedBps = 0.0
                it.etaSeconds = -1L
            }
            refreshNotification(true)
            val readyLocal = DownloadStore.get(this@DownloadService, taskId)
            if (readyLocal?.complete == true && temp.exists() && temp.length() > 0L) {
                // The transfer already finished earlier; only the local
                // publish step needs retrying.
                finishCompleted(temp)
                return
            }
            var attempt = 0
            var retryWindowStart = System.currentTimeMillis()

            fun abortRequested(): Boolean {
                if (detached) return true
                if (cancelRequested) {
                    finishCancelled()
                    return true
                }
                if (pauseRequested) {
                    finishPaused(bytesOnDisk(temp), total)
                    return true
                }
                return false
            }

            fun handleRecoverableFailure(before: Long, note: String?): Boolean {
                val now = System.currentTimeMillis()
                val after = bytesOnDisk(temp)
                DownloadStore.update(this@DownloadService, taskId) {
                    it.downloadedBytes = after
                    if (total > 0L) it.totalBytes = total
                }
                if (after > before) {
                    // Progress was made during this attempt: reset the
                    // backoff and the no-progress window so a slow but
                    // advancing download keeps going.
                    attempt = 0
                    retryWindowStart = now
                }
                attempt += 1
                if (now - retryWindowStart >= RETRY_WINDOW_MS) {
                    finishAutoPaused(
                        "Connection lost for too long. Partial progress is saved — tap Resume or reopen VidGrab to continue."
                    )
                    return true
                }
                val delay = retryDelay(attempt)
                val seconds = ((delay + 999L) / 1000L).coerceAtLeast(1L)
                val message = note
                    ?: "Connection lost — retrying automatically in ${seconds}s (attempt $attempt). Saved progress is kept."
                DownloadStore.update(this@DownloadService, taskId) {
                    if (it.status == "running") {
                        it.retrying = true
                        it.retryCount = attempt
                        it.error = message
                        it.downloadedBytes = after
                        if (total > 0L) it.totalBytes = total
                        it.speedBps = 0.0
                        it.etaSeconds = -1L
                    }
                }
                refreshNotification(false)
                // If the embedded backend crashed/stopped, bring it back while
                // the retry delay runs; for HTTP statuses this is a no-op.
                EmbeddedBackend.ensureStartedForUrl(this@DownloadService, task.fileUrl)
                if (!waitBeforeRetry(delay)) return abortRequested()
                if (abortRequested()) return true
                DownloadStore.update(this@DownloadService, taskId) {
                    if (it.status == "running") {
                        it.retrying = false
                        it.error = null
                    }
                }
                refreshNotification(false)
                return false
            }

            while (true) {
                if (abortRequested()) return
                val before = bytesOnDisk(temp)
                try {
                    when (downloadAttempt(task, temp, before)) {
                        Attempt.COMPLETE -> {
                            if (abortRequested()) return
                            val doneBytes = bytesOnDisk(temp)
                            DownloadStore.update(this@DownloadService, taskId) {
                                it.complete = true
                                it.downloadedBytes = doneBytes
                                if (total > 0L) it.totalBytes = total
                                it.speedBps = 0.0
                                it.etaSeconds = -1L
                            }
                            finishCompleted(temp)
                            return
                        }
                        Attempt.STOPPED -> {
                            if (abortRequested()) return
                            if (handleRecoverableFailure(before, null)) return
                        }
                        Attempt.RESTART -> {
                            if (abortRequested()) return
                            DownloadStore.update(this@DownloadService, taskId) {
                                it.complete = false
                            }
                            attempt = 0
                            retryWindowStart = System.currentTimeMillis()
                            waitBeforeRetry(250L)
                            if (abortRequested()) return
                        }
                    }
                } catch (e: HttpStatusException) {
                    if (abortRequested()) return
                    if (!e.retryable) {
                        finishFailed(
                            e.message ?: "The server rejected the download request.",
                            deletePartial = true,
                        )
                        return
                    }
                    val note = "The server is temporarily unavailable — retrying automatically (HTTP ${e.httpCode}). Saved progress is kept."
                    if (handleRecoverableFailure(before, note)) return
                } catch (e: IOException) {
                    if (abortRequested()) return
                    if (handleRecoverableFailure(before, null)) return
                } catch (e: Exception) {
                    if (abortRequested()) return
                    Log.w(TAG, "Unexpected download error: ${e.message}")
                    if (handleRecoverableFailure(before, null)) return
                }
                total = DownloadStore.get(this@DownloadService, taskId)?.totalBytes ?: total
            }
        }

        /**
         * Sleep in short slices so Pause, Cancel, service destroy and network
         * return all interrupt or shorten the backoff promptly.
         */
        private fun waitBeforeRetry(delayMs: Long): Boolean {
            val started = System.currentTimeMillis()
            while (true) {
                if (detached || cancelRequested || pauseRequested) return false
                if (networkWake) {
                    networkWake = false
                    return true
                }
                val elapsed = System.currentTimeMillis() - started
                if (elapsed >= delayMs) return true
                try {
                    Thread.sleep(minOf(150L, delayMs - elapsed).coerceAtLeast(1L))
                } catch (_: InterruptedException) {
                    Thread.currentThread().interrupt()
                    return false
                }
            }
        }

        private fun httpErrorMessage(code: Int): String = when (code) {
            401, 403 -> "The server rejected the download request."
            404, 410 -> "The download link expired. Please try again."
            409 -> "The download is still finishing. Waiting for it to become ready."
            408 -> "The server timed out preparing the file."
            429 -> "The server is busy. Waiting before trying again."
            else -> "The server returned HTTP $code while downloading the file."
        }

        private fun disconnectSegmentConnections() {
            for (active in segmentConnections.toList()) {
                try {
                    active.disconnect()
                } catch (_: Exception) {
                }
            }
        }

        /**
         * Probe whether the server honours byte ranges and how big the file is.
         * Returns the total byte count, -1 when ranges are unusable, or -2 when
         * Pause/Cancel/teardown arrived while probing.
         */
        private fun probeRanges(url: URL, task: NativeDownload): Long {
            var connection: HttpURLConnection? = null
            try {
                connection = (url.openConnection() as? HttpURLConnection) ?: return -1L
                connection.instanceFollowRedirects = true
                connection.connectTimeout = 15_000
                connection.readTimeout = 15_000
                connection.useCaches = false
                connection.requestMethod = "GET"
                connection.setRequestProperty("Accept-Encoding", "identity")
                connection.setRequestProperty("User-Agent", "VidGrab/${BuildConfig.VERSION_NAME}")
                if (task.apiKey.isNotBlank()) connection.setRequestProperty("X-API-Key", task.apiKey)
                connection.setRequestProperty("Range", "bytes=0-0")
                conn = connection
                segmentConnections.add(connection)
                if (pauseRequested || cancelRequested || detached) return -2L
                val code = connection.responseCode
                if (pauseRequested || cancelRequested || detached) return -2L
                if (code != 206) return -1L
                val range = parseContentRange(connection.getHeaderField("Content-Range")) ?: return -1L
                if (range.first != 0L) return -1L
                return range.second
            } catch (_: Exception) {
                if (pauseRequested || cancelRequested || detached) return -2L
                return -1L
            } finally {
                connection?.let { segmentConnections.remove(it) }
                if (conn === connection) conn = null
                try {
                    connection?.disconnect()
                } catch (_: Exception) {
                }
            }
        }

        private fun chooseSegmentCount(total: Long): Int {
            if (total <= 0L) return 1
            val preferred = when {
                total < 8L * 1024L * 1024L -> 4
                total < 64L * 1024L * 1024L -> 8
                total < 256L * 1024L * 1024L -> 12
                else -> 16
            }
            val bySize = (total / SEGMENT_MIN_CHUNK_BYTES).toInt().coerceAtLeast(1)
            return minOf(preferred, bySize)
        }

        private fun buildSegments(total: Long): MutableList<SegmentSpec> {
            val count = chooseSegmentCount(total)
            val base = total / count
            val remainder = total % count
            val specs = ArrayList<SegmentSpec>(count)
            var start = 0L
            for (i in 0 until count) {
                val length = base + if (i < remainder) 1L else 0L
                if (length <= 0L) break
                specs.add(SegmentSpec(start, start + length - 1L, AtomicLong(0L)))
                start += length
            }
            return specs
        }

        private fun saveSegmentState(sidecar: File, state: SegmentState) {
            try {
                val root = JSONObject()
                root.put("version", 1)
                root.put("total", state.total)
                val arr = JSONArray()
                for (spec in state.specs) {
                    arr.put(
                        JSONObject()
                            .put("start", spec.start)
                            .put("end", spec.end)
                            .put("done", spec.done.get())
                    )
                }
                root.put("segments", arr)
                val tmp = File(sidecar.parentFile, sidecar.name + ".tmp")
                tmp.writeText(root.toString())
                if (!tmp.renameTo(sidecar)) {
                    tmp.copyTo(sidecar, overwrite = true)
                    try {
                        tmp.delete()
                    } catch (_: Exception) {
                    }
                }
            } catch (e: Exception) {
                Log.w(TAG, "Couldn't persist segment map: ${e.message}")
            }
        }

        private fun loadSegmentState(sidecar: File, temp: File): SegmentState? {
            if (!sidecar.isFile || !temp.isFile) return null
            return try {
                val root = JSONObject(sidecar.readText())
                val total = root.optLong("total", -1L)
                if (total <= 0L || temp.length() != total) return null
                val arr = root.optJSONArray("segments") ?: return null
                if (arr.length() <= 0) return null
                val specs = ArrayList<SegmentSpec>(arr.length())
                var expected = 0L
                for (i in 0 until arr.length()) {
                    val obj = arr.optJSONObject(i) ?: return null
                    val start = obj.optLong("start", -1L)
                    val end = obj.optLong("end", -1L)
                    val done = obj.optLong("done", -1L)
                    val length = end - start + 1L
                    if (start != expected || length <= 0L || done < 0L || done > length) return null
                    specs.add(SegmentSpec(start, end, AtomicLong(done)))
                    expected = end + 1L
                }
                if (expected != total) return null
                SegmentState(total, specs)
            } catch (_: Exception) {
                null
            }
        }

        private fun prepareSegmentedFile(temp: File, sidecar: File, state: SegmentState): Boolean {
            return try {
                temp.parentFile?.mkdirs()
                // Persist the map before preallocating: a crash between the two
                // steps must never leave a full-length file without a segment map.
                synchronized(segmentLock) {
                    saveSegmentState(sidecar, state)
                }
                if (!sidecar.isFile) return false
                val raf = RandomAccessFile(temp, "rw")
                try {
                    raf.setLength(state.total)
                } finally {
                    raf.close()
                }
                segmented = true
                liveBytes = 0L
                true
            } catch (e: Exception) {
                Log.w(TAG, "Couldn't prepare segmented file: ${e.message}")
                try {
                    sidecar.delete()
                } catch (_: Exception) {
                }
                false
            }
        }

        private fun downloadAttempt(task: NativeDownload, temp: File, existing: Long): Attempt {
            val url = try {
                URL(task.fileUrl)
            } catch (_: Exception) {
                throw HttpStatusException(0, "The download link is invalid. Please try again.", retryable = false)
            }
            val sidecar = File(temp.parentFile, temp.name + ".segments")

            // Resume an interrupted multi-connection transfer from its saved
            // segment map before considering any other strategy.
            val savedState = loadSegmentState(sidecar, temp)
            if (savedState != null) {
                return downloadSegmented(task, url, temp, sidecar, savedState)
            }
            if (sidecar.exists()) {
                try {
                    sidecar.delete()
                } catch (_: Exception) {
                }
                truncate(temp)
                segmented = false
                liveBytes = -1L
                DownloadStore.update(this@DownloadService, taskId) {
                    it.downloadedBytes = 0L
                }
            }

            // Fresh large files use parallel ranged connections (FDM-style)
            // whenever the server supports byte ranges.
            if (existing <= 0L && !segmentsDisabled) {
                val probedTotal = probeRanges(url, task)
                if (probedTotal == -2L) return Attempt.STOPPED
                if (probedTotal >= SEGMENT_MIN_BYTES) {
                    val specs = buildSegments(probedTotal)
                    if (specs.size > 1) {
                        val state = SegmentState(probedTotal, specs)
                        if (prepareSegmentedFile(temp, sidecar, state)) {
                            return downloadSegmented(task, url, temp, sidecar, state)
                        }
                        segmentsDisabled = true
                        try {
                            sidecar.delete()
                        } catch (_: Exception) {
                        }
                        truncate(temp)
                        segmented = false
                        liveBytes = -1L
                    }
                }
            }

            return downloadSingle(task, url, temp, existing)
        }

        /**
         * Parallel ranged download: each segment writes its own slice of the
         * preallocated .part file through a RandomAccessFile, and its progress
         * is stored in a sidecar map so Pause/Cancel/process death can resume
         * every segment exactly where it stopped.
         */
        private fun downloadSegmented(
            task: NativeDownload,
            url: URL,
            temp: File,
            sidecar: File,
            state: SegmentState,
        ): Attempt {
            val total = state.total
            val specs = state.specs
            segmented = true
            liveBytes = specs.sumOf { it.done.get() }
            nonRetryableError = null
            DownloadStore.update(this@DownloadService, taskId) {
                it.downloadedBytes = liveBytes
                if (total > 0L) it.totalBytes = total
            }
            refreshNotification(false)

            val failed = AtomicBoolean(false)
            val fallback = AtomicBoolean(false)
            val meter = SpeedMeter()
            val progressLock = Any()
            var lastPersistAt = 0L
            var lastSidecarSaveAt = 0L

            fun persistProgress(force: Boolean) {
                val now = System.currentTimeMillis()
                synchronized(progressLock) {
                    if (!force && now - lastPersistAt < 400L) return
                    lastPersistAt = now
                }
                val bytes = specs.sumOf { it.done.get() }.coerceIn(0L, total)
                liveBytes = bytes
                val report = synchronized(progressLock) { meter.update(bytes, total, now) }
                // Segment sidecar fsync-like rewrites are relatively expensive;
                // pause/cancel/finish still force-save, while steady progress
                // saves at most about once a second.
                if (force || now - lastSidecarSaveAt >= 1200L) {
                    lastSidecarSaveAt = now
                    synchronized(segmentLock) {
                        saveSegmentState(sidecar, state)
                    }
                }
                DownloadStore.update(this@DownloadService, taskId) {
                    it.downloadedBytes = bytes
                    if (total > 0L) it.totalBytes = total
                    if (report != null) {
                        it.speedBps = report.first
                        it.etaSeconds = report.second
                    }
                }
                refreshNotification(false)
            }

            fun runSegment(index: Int) {
                val spec = specs[index]
                val length = spec.length
                var done = spec.done.get().coerceIn(0L, length)
                if (done >= length) return
                try {
                    val raf = RandomAccessFile(temp, "rw")
                    try {
                        val buffer = ByteArray(SEGMENT_BUFFER_BYTES)
                        while (!failed.get() && !fallback.get() &&
                            !pauseRequested && !cancelRequested && !detached && done < length
                        ) {
                            val target = spec.start + done
                            var connection: HttpURLConnection? = null
                            try {
                                connection = (url.openConnection() as? HttpURLConnection)
                                    ?: throw IOException("Unsupported download link.")
                                connection.instanceFollowRedirects = true
                                connection.connectTimeout = 15_000
                                connection.readTimeout = 30_000
                                connection.useCaches = false
                                connection.requestMethod = "GET"
                                connection.setRequestProperty("Accept-Encoding", "identity")
                                connection.setRequestProperty("User-Agent", "VidGrab/${BuildConfig.VERSION_NAME}")
                                if (task.apiKey.isNotBlank()) {
                                    connection.setRequestProperty("X-API-Key", task.apiKey)
                                }
                                connection.setRequestProperty("Range", "bytes=$target-${spec.end}")
                                segmentConnections.add(connection)
                                conn = connection
                                if (pauseRequested || cancelRequested || detached) break
                                val code = connection.responseCode
                                if (pauseRequested || cancelRequested || detached) break
                                if (code == 206) {
                                    val range = parseContentRange(connection.getHeaderField("Content-Range"))
                                    if (range == null || range.first != target ||
                                        (range.second > 0L && range.second != total)
                                    ) {
                                        fallback.set(true)
                                        break
                                    }
                                    val input = connection.inputStream
                                        ?: throw IOException("The server didn't send the file.")
                                    input.use { stream ->
                                        raf.seek(target)
                                        while (!failed.get() && !fallback.get() &&
                                            !pauseRequested && !cancelRequested && !detached && done < length
                                        ) {
                                            val read = stream.read(buffer)
                                            if (read < 0) break
                                            if (read == 0) continue
                                            val remaining = length - done
                                            val toWrite = if (read.toLong() > remaining) remaining.toInt() else read
                                            if (toWrite <= 0) break
                                            raf.write(buffer, 0, toWrite)
                                            done += toWrite
                                            spec.done.set(done)
                                            persistProgress(false)
                                        }
                                    }
                                    if (done < length && !failed.get() && !fallback.get() &&
                                        !pauseRequested && !cancelRequested && !detached
                                    ) {
                                        throw IOException("The connection closed before the segment finished.")
                                    }
                                } else if (code == 200) {
                                    // Server ignored the Range header: restart cleanly.
                                    fallback.set(true)
                                    break
                                } else if (code == 416) {
                                    if (done >= length) break
                                    fallback.set(true)
                                    break
                                } else {
                                    val message = httpErrorMessage(code)
                                    if (isRetryableHttp(code)) {
                                        throw IOException(message)
                                    }
                                    nonRetryableError = HttpStatusException(code, message, retryable = false)
                                    failed.set(true)
                                    disconnectSegmentConnections()
                                    break
                                }
                            } finally {
                                if (connection != null) {
                                    segmentConnections.remove(connection)
                                    if (conn === connection) conn = null
                                    try {
                                        connection.disconnect()
                                    } catch (_: Exception) {
                                    }
                                }
                            }
                        }
                    } finally {
                        try {
                            raf.close()
                        } catch (_: Exception) {
                        }
                    }
                } catch (e: Exception) {
                    if (!failed.get() && !fallback.get() && !pauseRequested &&
                        !cancelRequested && !detached && nonRetryableError == null
                    ) {
                        Log.w(TAG, "Segment $index failed: ${e.message}")
                        failed.set(true)
                        disconnectSegmentConnections()
                    }
                } finally {
                    persistProgress(true)
                }
            }

            val threads = ArrayList<Thread>(specs.size)
            for (i in specs.indices) {
                val thread = Thread({ runSegment(i) }, "VidGrabSeg-$taskId-$i")
                thread.isDaemon = true
                threads.add(thread)
            }
            for (thread in threads) thread.start()
            for (thread in threads) {
                try {
                    thread.join()
                } catch (_: InterruptedException) {
                    Thread.currentThread().interrupt()
                }
            }
            persistProgress(true)
            val bytes = liveBytes.coerceIn(0L, total)

            if (pauseRequested || cancelRequested || detached) return Attempt.STOPPED

            if (fallback.get()) {
                segmentsDisabled = true
                segmented = false
                liveBytes = -1L
                try {
                    sidecar.delete()
                } catch (_: Exception) {
                }
                truncate(temp)
                DownloadStore.update(this@DownloadService, taskId) {
                    it.downloadedBytes = 0L
                    it.speedBps = 0.0
                    it.etaSeconds = -1L
                }
                return Attempt.RESTART
            }

            val fatal = nonRetryableError
            if (fatal != null) {
                segmented = false
                liveBytes = -1L
                throw fatal
            }
            if (failed.get()) {
                throw IOException("A download connection was interrupted.")
            }
            if (specs.any { it.done.get() < it.length } || bytes < total) {
                throw IOException("The connection closed before the file finished.")
            }
            segmented = false
            liveBytes = total
            try {
                sidecar.delete()
            } catch (_: Exception) {
            }
            DownloadStore.update(this@DownloadService, taskId) {
                it.downloadedBytes = total
                it.totalBytes = total
                it.speedBps = 0.0
                it.etaSeconds = -1L
            }
            refreshNotification(false)
            return Attempt.COMPLETE
        }

        private fun downloadSingle(
            task: NativeDownload,
            url: URL,
            temp: File,
            existing: Long,
        ): Attempt {
            val connection = url.openConnection() as? HttpURLConnection
                ?: throw IOException("Unsupported download link.")
            connection.instanceFollowRedirects = true
            connection.connectTimeout = 15_000
            connection.readTimeout = 30_000
            connection.useCaches = false
            connection.requestMethod = "GET"
            connection.setRequestProperty("Accept-Encoding", "identity")
            connection.setRequestProperty("User-Agent", "VidGrab/${BuildConfig.VERSION_NAME}")
            if (task.apiKey.isNotBlank()) {
                connection.setRequestProperty("X-API-Key", task.apiKey)
            }
            if (existing > 0L) {
                connection.setRequestProperty("Range", "bytes=$existing-")
            }
            conn = connection
            try {
                val code = connection.responseCode
                if (detached) return Attempt.STOPPED
                if (cancelRequested || pauseRequested) return Attempt.STOPPED

                if (code == 416) {
                    val totalFromHeader = parseUnsatisfiedTotal(connection.getHeaderField("Content-Range"))
                    if (existing > 0L && totalFromHeader > 0L && existing == totalFromHeader) {
                        DownloadStore.update(this@DownloadService, taskId) {
                            it.downloadedBytes = existing
                            it.totalBytes = totalFromHeader
                        }
                        return Attempt.COMPLETE
                    }
                    truncate(temp)
                    DownloadStore.update(this@DownloadService, taskId) {
                        it.downloadedBytes = 0L
                        it.totalBytes = 0L
                    }
                    return Attempt.RESTART
                }

                if (code != 200 && code != 206) {
                    throw HttpStatusException(code, httpErrorMessage(code), retryable = isRetryableHttp(code))
                }

                var append: Boolean
                var startOffset: Long
                var totalBytes: Long

                if (code == 206) {
                    val range = parseContentRange(connection.getHeaderField("Content-Range"))
                        ?: throw IOException("The server sent an invalid partial response.")
                    startOffset = range.first
                    totalBytes = range.second
                    if (totalBytes <= 0L) {
                        val length = connection.contentLengthLong
                        totalBytes = if (length > 0L) startOffset + length else 0L
                    }
                    if (existing <= 0L || startOffset != existing) {
                        // Unexpected range: restart cleanly from byte zero.
                        truncate(temp)
                        DownloadStore.update(this@DownloadService, taskId) {
                            it.downloadedBytes = 0L
                            it.totalBytes = maxOf(totalBytes, 0L)
                        }
                        return Attempt.RESTART
                    }
                    append = true
                } else {
                    startOffset = 0L
                    totalBytes = connection.contentLengthLong
                    if (existing > 0L) truncate(temp)
                    append = false
                }

                DownloadStore.update(this@DownloadService, taskId) {
                    it.downloadedBytes = startOffset
                    if (totalBytes > 0L) it.totalBytes = totalBytes
                }

                val input = connection.inputStream ?: throw IOException("The server didn't send the file.")
                val output = FileOutputStream(temp, append)
                var bytes = startOffset
                val buffer = ByteArray(256 * 1024)
                val meter = SpeedMeter()
                var lastPersist = 0L
                try {
                    while (true) {
                        if (detached || cancelRequested || pauseRequested) break
                        val read = input.read(buffer)
                        if (read < 0) break
                        if (read == 0) continue
                        output.write(buffer, 0, read)
                        bytes += read
                        val now = System.currentTimeMillis()
                        if (now - lastPersist >= 400L) {
                            lastPersist = now
                            val report = meter.update(bytes, totalBytes, now)
                            DownloadStore.update(this@DownloadService, taskId) {
                                it.downloadedBytes = bytes
                                if (totalBytes > 0L) it.totalBytes = totalBytes
                                if (report != null) {
                                    it.speedBps = report.first
                                    it.etaSeconds = report.second
                                }
                            }
                            refreshNotification(false)
                        }
                    }
                    output.flush()
                } finally {
                    try {
                        output.close()
                    } catch (_: Exception) {
                    }
                    try {
                        input.close()
                    } catch (_: Exception) {
                    }
                }

                DownloadStore.update(this@DownloadService, taskId) {
                    it.downloadedBytes = bytes
                    if (totalBytes > 0L) it.totalBytes = totalBytes
                    it.speedBps = 0.0
                    it.etaSeconds = -1L
                }
                if (detached || cancelRequested || pauseRequested) return Attempt.STOPPED
                if (totalBytes > 0L && bytes < totalBytes) {
                    throw IOException("The connection closed before the file finished.")
                }
                if (bytes <= 0L) throw IOException("The server sent an empty file.")
                refreshNotification(false)
                return Attempt.COMPLETE
            } finally {
                if (conn === connection) conn = null
                try {
                    connection.disconnect()
                } catch (_: Exception) {
                }
            }
        }

        private fun finishPaused(bytes: Long, total: Long) {
            if (detached) return
            DownloadStore.update(this@DownloadService, taskId) {
                if (it.status == "running" || it.status == "paused") {
                    it.status = "paused"
                    // The temp file on disk is the source of truth: a retry may
                    // have truncated a stale partial before this pause arrived.
                    it.downloadedBytes = bytes.coerceAtLeast(0L)
                    if (total > 0L) it.totalBytes = total
                    it.retrying = false
                    it.speedBps = 0.0
                    it.etaSeconds = -1L
                    if (!it.autoPaused) it.error = null
                }
            }
            refreshNotification(true)
        }

        private fun finishAutoPaused(message: String) {
            if (detached) return
            val temp = tempFile(this@DownloadService, taskId)
            val bytes = bytesOnDisk(temp)
            DownloadStore.update(this@DownloadService, taskId) {
                if (it.status != "cancelled") {
                    it.status = "paused"
                    it.autoPaused = true
                    it.retrying = false
                    it.error = message
                    it.downloadedBytes = bytes
                    it.speedBps = 0.0
                    it.etaSeconds = -1L
                }
            }
            refreshNotification(true)
        }

        private fun finishPausedWithError(message: String, autoResume: Boolean) {
            if (detached) return
            val temp = tempFile(this@DownloadService, taskId)
            val bytes = bytesOnDisk(temp)
            DownloadStore.update(this@DownloadService, taskId) {
                if (it.status != "cancelled") {
                    it.status = "paused"
                    it.autoPaused = autoResume
                    it.retrying = false
                    it.error = message
                    it.downloadedBytes = bytes
                    it.speedBps = 0.0
                    it.etaSeconds = -1L
                }
            }
            refreshNotification(true)
        }

        private fun finishCancelled() {
            if (detached) return
            deleteTempFile(this@DownloadService, taskId)
            val snap = DownloadStore.update(this@DownloadService, taskId) {
                it.status = "cancelled"
                it.error = null
                it.retrying = false
                it.retryCount = 0
                it.autoPaused = false
                it.downloadedBytes = 0L
                it.complete = false
                it.speedBps = 0.0
                it.etaSeconds = -1L
            }
            broadcastEvent("cancelled", snap)
            refreshNotification(true)
        }

        private fun finishFailed(message: String, deletePartial: Boolean = false) {
            if (detached) return
            if (deletePartial) deleteTempFile(this@DownloadService, taskId)
            val snap = DownloadStore.update(this@DownloadService, taskId) {
                if (it.status != "cancelled") {
                    it.status = "failed"
                    it.error = message
                    it.retrying = false
                    it.autoPaused = false
                    it.speedBps = 0.0
                    it.etaSeconds = -1L
                    if (deletePartial) {
                        it.downloadedBytes = 0L
                        it.totalBytes = 0L
                        it.complete = false
                    }
                }
            }
            broadcastEvent("failed", snap)
            refreshNotification(true)
        }

        private fun finishCompleted(temp: File) {
            if (detached) return
            try {
                sidecarFile(this@DownloadService, taskId).delete()
            } catch (_: Exception) {
            }
            val task = DownloadStore.get(this@DownloadService, taskId) ?: return
            if (task.status == "cancelled") {
                finishCancelled()
                return
            }
            // Free the embedded backend's duplicate before copying to public
            // Downloads/VidGrab so a 10 GB+ file never needs three full copies.
            releaseLocalBackendCopy(task)
            var publishAttempt = 0
            while (true) {
                if (detached) return
                if (cancelRequested) {
                    finishCancelled()
                    return
                }
                if (pauseRequested) {
                    finishPaused(if (temp.exists()) temp.length() else 0L, task.totalBytes)
                    return
                }
                try {
                    val published = publishToDownloads(task, temp)
                    val snap = DownloadStore.update(this@DownloadService, taskId) {
                        it.status = "completed"
                        it.downloadedBytes = published.bytes
                        it.totalBytes = published.bytes
                        it.finalName = published.name
                        it.contentUri = published.contentUri
                        it.localPath = published.localPath
                        it.error = null
                        it.retrying = false
                        it.autoPaused = false
                        it.speedBps = 0.0
                        it.etaSeconds = -1L
                    }
                    broadcastEvent("completed", snap)
                    refreshNotification(true)
                    return
                } catch (e: Exception) {
                    publishAttempt += 1
                    Log.w(TAG, "Publishing download failed (attempt $publishAttempt): ${e.message}")
                    val message = when (e) {
                        is SecurityException -> "Storage permission is needed to save files on this Android version. The completed file is kept until you allow it and tap Resume."
                        else -> "Couldn't save the file to Downloads/VidGrab: ${e.message ?: "unknown error"}"
                    }
                    val retryPublish = e !is SecurityException && publishAttempt < PUBLISH_MAX_ATTEMPTS
                    if (retryPublish) {
                        DownloadStore.update(this@DownloadService, taskId) {
                            if (it.status != "cancelled") {
                                it.retrying = true
                                it.retryCount = publishAttempt
                                it.error = "Saving to device failed — retrying…"
                            }
                        }
                        refreshNotification(false)
                        val delay = minOf(4000L, PUBLISH_RETRY_BASE_MS * publishAttempt)
                        if (!waitBeforeRetry(delay)) {
                            if (detached) return
                            if (cancelRequested) {
                                finishCancelled()
                                return
                            }
                            if (pauseRequested) {
                                finishPaused(if (temp.exists()) temp.length() else 0L, task.totalBytes)
                                return
                            }
                        }
                        continue
                    }
                    // Keep the fully downloaded .part file so tapping Resume
                    // retries only the local publish step (the worker sees the
                    // file is already complete via HTTP Range 416).
                    finishPausedWithError(message, autoResume = false)
                    return
                }
            }
        }
    }

    private enum class WatchPoll { READY, CONTINUE, RETRY, PAUSED, STOP }

    private inner class WatchWorker(private val watch: WatchJob) : Runnable {
        private val registeredAt = System.currentTimeMillis()
        private val pauseGraceMs = 3000L

        @Volatile
        private var stopped = false

        @Volatile
        private var networkWake = false

        @Volatile
        private var conn: HttpURLConnection? = null

        fun stop() {
            stopped = true
            try {
                conn?.disconnect()
            } catch (_: Exception) {
            }
        }

        fun wakeForNetwork() {
            networkWake = true
        }

        override fun run() {
            try {
                watchLoop()
            } catch (e: Exception) {
                Log.w(TAG, "Backend watch crashed: ${e.message}")
            } finally {
                watchers.remove(watch.jobId, this)
                if (!shuttingDown) {
                    mainHandler.post {
                        refreshNotification(true)
                        stopForegroundAndSelfIfIdle()
                    }
                }
            }
        }

        private fun watchLoop() {
            var failures = 0
            while (!stopped && !shuttingDown) {
                val stored = WatchStore.get(this@DownloadService, watch.jobId) ?: return
                if (stored.paused) return
                when (pollOnce()) {
                    WatchPoll.READY -> return
                    WatchPoll.STOP -> return
                    WatchPoll.PAUSED -> return
                    WatchPoll.RETRY -> {
                        failures += 1
                        // Never abandon an active backend download just
                        // because the embedded server restarted or the
                        // connection dropped; bring the server back and keep
                        // polling with bounded backoff.
                        if (failures == 1 || failures % 4 == 0) {
                            EmbeddedBackend.ensureStartedForUrl(this@DownloadService, stored.baseUrl)
                        }
                        sleepQuietly(minOf(8000L, 1200L + failures * 500L))
                    }
                    WatchPoll.CONTINUE -> {
                        failures = 0
                        refreshNotification(false)
                        sleepQuietly(650L)
                    }
                }
            }
        }

        private fun sleepQuietly(ms: Long) {
            var waited = 0L
            while (waited < ms && !stopped && !shuttingDown) {
                if (networkWake) {
                    networkWake = false
                    return
                }
                try {
                    Thread.sleep(100L)
                } catch (_: InterruptedException) {
                    Thread.currentThread().interrupt()
                    return
                }
                waited += 100L
            }
        }

        private fun currentWatch(): WatchJob? = WatchStore.get(this@DownloadService, watch.jobId)

        private fun pollOnce(): WatchPoll {
            val stored = currentWatch() ?: return WatchPoll.STOP
            if (stored.paused) return WatchPoll.PAUSED
            val base = stored.baseUrl.trimEnd('/')
            val url = try {
                URL("$base/api/v1/jobs/${URLEncoder.encode(watch.jobId, "UTF-8")}")
            } catch (_: Exception) {
                return WatchPoll.STOP
            }
            var connection: HttpURLConnection? = null
            try {
                connection = (url.openConnection() as? HttpURLConnection) ?: return WatchPoll.RETRY
                connection.requestMethod = "GET"
                connection.connectTimeout = 10_000
                connection.readTimeout = 12_000
                connection.useCaches = false
                connection.setRequestProperty("Accept", "application/json")
                connection.setRequestProperty("Accept-Encoding", "identity")
                connection.setRequestProperty("User-Agent", "VidGrab/${BuildConfig.VERSION_NAME}")
                if (stored.apiKey.isNotBlank()) connection.setRequestProperty("X-API-Key", stored.apiKey)
                conn = connection
                val code = connection.responseCode
                if (stopped || shuttingDown) return WatchPoll.STOP
                if (code == 404 || code == 410 || code == 401 || code == 403) {
                    WatchStore.remove(this@DownloadService, watch.jobId)
                    return WatchPoll.STOP
                }
                if (code != 200) return WatchPoll.RETRY
                val raw = connection.inputStream.bufferedReader(Charsets.UTF_8).use { it.readText() }
                val snap = JSONObject(raw)
                val status = snap.optString("status", "")
                when (status) {
                    "ready" -> {
                        val fallbackName = "vidgrab-${watch.jobId.take(6)}.mp4"
                        val fileName = sanitizeName(
                            snap.optString("filename").takeIf { it.isNotBlank() } ?: fallbackName,
                            fallbackName,
                        )
                        val mime = snap.optString("mime_type").takeIf { it.isNotBlank() }
                            ?: "application/octet-stream"
                        val path = snap.optString("file_url").takeIf { it.isNotBlank() }
                            ?: "/api/v1/jobs/${watch.jobId}/file"
                        val fileUrl = if (path.startsWith("http://") || path.startsWith("https://")) path
                        else "$base/${path.trimStart('/')}"
                        WatchStore.remove(this@DownloadService, watch.jobId)
                        val task = DownloadStore.createOrReuse(
                            this@DownloadService,
                            watch.jobId,
                            fileUrl,
                            fileName,
                            mime,
                            stored.apiKey,
                        )
                        if (task.status == "queued" || task.status == "running") {
                            mainHandler.post {
                                startWorker(task.id)
                                refreshNotification(true)
                            }
                        } else {
                            mainHandler.post {
                                refreshNotification(true)
                                stopForegroundAndSelfIfIdle()
                            }
                        }
                        return WatchPoll.READY
                    }
                    "cancelled" -> {
                        WatchStore.remove(this@DownloadService, watch.jobId)
                        return WatchPoll.STOP
                    }
                    "failed" -> {
                        val resumable = snap.optBoolean("resumable", false)
                        val code = snap.optString("error_code", "")
                        if (resumable || code == "network_error" || code == "timeout") {
                            // The backend exhausted its retry window while
                            // offline. Ask it to continue from saved partial
                            // files; keep watching until ready or cancelled.
                            val result = performBackendPost(
                                stored.baseUrl,
                                watch.jobId,
                                stored.apiKey,
                                "resume",
                            )
                            if (result == 200) return WatchPoll.CONTINUE
                            if (result == 404 || result == 410 || result == 409) {
                                WatchStore.remove(this@DownloadService, watch.jobId)
                                return WatchPoll.STOP
                            }
                            return WatchPoll.RETRY
                        }
                        WatchStore.remove(this@DownloadService, watch.jobId)
                        return WatchPoll.STOP
                    }
                    "paused" -> {
                        // A fresh watcher may be registered just before the
                        // backend processes a resume request and can briefly
                        // read the old "paused" snapshot. Ignore that for a
                        // short grace period so a resumed job keeps a watcher.
                        if (System.currentTimeMillis() - registeredAt < pauseGraceMs) {
                            return WatchPoll.CONTINUE
                        }
                        WatchStore.update(this@DownloadService, watch.jobId) {
                            it.paused = true
                            it.autoPaused = false
                        }
                        return WatchPoll.PAUSED
                    }
                    "queued", "downloading", "processing" -> {
                        val rawProgress = snap.optDouble("progress", stored.progress).let { if (it.isFinite()) it else 0.0 }
                        val conversion = snap.optDouble("conversion_percent", Double.NaN)
                        val progress = if (status == "processing" && conversion.isFinite()) {
                            conversion.coerceIn(0.0, 100.0)
                        } else {
                            rawProgress
                        }
                        val title = snap.optString("title").takeIf { it.isNotBlank() }
                        WatchStore.update(this@DownloadService, watch.jobId) {
                            it.progress = progress
                            if (title != null) it.title = title
                        }
                        return WatchPoll.CONTINUE
                    }
                    else -> return WatchPoll.CONTINUE
                }
            } catch (_: Exception) {
                return WatchPoll.RETRY
            } finally {
                if (conn === connection) conn = null
                try {
                    connection?.disconnect()
                } catch (_: Exception) {
                }
            }
        }
    }

    // --------------------------------------------------------- publishing files
    private data class PublishResult(
        val name: String,
        val contentUri: String?,
        val localPath: String?,
        val bytes: Long,
    )

    private fun publishToDownloads(task: NativeDownload, temp: File): PublishResult {
        val mime = task.mimeType.ifBlank { guessMimeType(task.fileName) }
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            return publishToMediaStore(task, temp, mime)
        }
        return publishToLegacyStorage(task, temp, mime)
    }

    private fun publishToMediaStore(task: NativeDownload, temp: File, mime: String): PublishResult {
        val resolver = contentResolver
        val relativeDir = Environment.DIRECTORY_DOWNLOADS + "/VidGrab"
        val existing = HashSet<String>()
        try {
            val cursor = resolver.query(
                MediaStore.Downloads.EXTERNAL_CONTENT_URI,
                arrayOf(MediaStore.Downloads.DISPLAY_NAME),
                "${MediaStore.Downloads.RELATIVE_PATH} LIKE ?",
                arrayOf("$relativeDir%"),
                null,
            )
            cursor?.use { c ->
                while (c.moveToNext()) {
                    val name = c.getString(0)
                    if (!name.isNullOrBlank()) existing.add(name.lowercase())
                }
            }
        } catch (_: Exception) {
        }
        val name = uniqueName(task.fileName, existing)
        val values = ContentValues().apply {
            put(MediaStore.Downloads.DISPLAY_NAME, name)
            put(MediaStore.Downloads.MIME_TYPE, mime)
            put(MediaStore.Downloads.RELATIVE_PATH, relativeDir)
            put(MediaStore.Downloads.IS_PENDING, 1)
        }
        val uri: Uri = resolver.insert(MediaStore.Downloads.EXTERNAL_CONTENT_URI, values)
            ?: throw IOException("Couldn't create the file in Downloads/VidGrab.")
        try {
            val output = resolver.openOutputStream(uri)
                ?: throw IOException("Couldn't open the new file for writing.")
            output.use { out ->
                temp.inputStream().use { input ->
                    input.copyTo(out, 256 * 1024)
                }
            }
            val done = ContentValues().apply { put(MediaStore.Downloads.IS_PENDING, 0) }
            resolver.update(uri, done, null, null)
        } catch (e: Exception) {
            try {
                resolver.delete(uri, null, null)
            } catch (_: Exception) {
            }
            throw if (e is IOException) e else IOException(e.message ?: "Couldn't save the file.", e)
        }
        val bytes = temp.length()
        try {
            temp.delete()
        } catch (_: Exception) {
        }
        try {
            sidecarFile(this, task.id).delete()
        } catch (_: Exception) {
        }
        return PublishResult(name, uri.toString(), null, bytes)
    }

    private fun publishToLegacyStorage(task: NativeDownload, temp: File, mime: String): PublishResult {
        if (ContextCompat.checkSelfPermission(this, Manifest.permission.WRITE_EXTERNAL_STORAGE) !=
            PackageManager.PERMISSION_GRANTED
        ) {
            throw SecurityException("Storage permission is needed to save files on this Android version.")
        }
        @Suppress("DEPRECATION")
        val baseDir = File(Environment.getExternalStoragePublicDirectory(Environment.DIRECTORY_DOWNLOADS), "VidGrab")
        if (!baseDir.exists() && !baseDir.mkdirs()) {
            throw IOException("Couldn't create the Downloads/VidGrab folder.")
        }
        val existing = (baseDir.list() ?: emptyArray()).map { it.lowercase() }.toHashSet()
        val name = uniqueName(task.fileName, existing)
        val target = File(baseDir, name)
        temp.inputStream().use { input ->
            FileOutputStream(target).use { out ->
                input.copyTo(out, 256 * 1024)
            }
        }
        val bytes = target.length()
        try {
            temp.delete()
        } catch (_: Exception) {
        }
        try {
            sidecarFile(this, task.id).delete()
        } catch (_: Exception) {
        }
        try {
            MediaScannerConnection.scanFile(this, arrayOf(target.absolutePath), arrayOf(mime), null)
        } catch (_: Exception) {
        }
        return PublishResult(name, null, target.absolutePath, bytes)
    }

    private fun uniqueName(raw: String, existingLowercase: Set<String>): String {
        val clean = raw.trim().ifBlank { "vidgrab-file" }
        if (clean.lowercase() !in existingLowercase) return clean
        val dot = clean.lastIndexOf('.')
        val base = if (dot > 0) clean.substring(0, dot) else clean
        val ext = if (dot > 0) clean.substring(dot) else ""
        for (index in 1..999) {
            val candidate = "$base ($index)$ext"
            if (candidate.lowercase() !in existingLowercase) return candidate
        }
        return "$base (${System.currentTimeMillis()})$ext"
    }

    private fun guessMimeType(fileName: String): String {
        val ext = fileName.substringAfterLast('.', "").lowercase()
        if (ext.isBlank()) return "application/octet-stream"
        return MimeTypeMap.getSingleton().getMimeTypeFromExtension(ext) ?: "application/octet-stream"
    }

    private fun parseContentRange(header: String?): Pair<Long, Long>? {
        if (header.isNullOrBlank()) return null
        val match = Regex("bytes\\s+(\\d+)-(\\d+)/(\\d+|\\*)", RegexOption.IGNORE_CASE).find(header) ?: return null
        val start = match.groupValues[1].toLongOrNull() ?: return null
        val total = match.groupValues[3].toLongOrNull() ?: -1L
        return start to total
    }

    private fun parseUnsatisfiedTotal(header: String?): Long {
        if (header.isNullOrBlank()) return -1L
        val match = Regex("bytes\\s+\\*/(\\d+)", RegexOption.IGNORE_CASE).find(header) ?: return -1L
        return match.groupValues[1].toLongOrNull() ?: -1L
    }

    private fun truncate(file: File) {
        try {
            FileOutputStream(file, false).use { }
        } catch (_: Exception) {
        }
    }

    private fun sanitizeName(raw: String, fallback: String): String {
        var name = raw.trim()
            .replace(Regex("[\\\\/:*?\"<>|\\u0000-\\u001F]"), " ")
            .replace(Regex("\\s+"), " ")
            .trim()
            .trim('.')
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

    private fun formatBytes(bytes: Long): String {
        if (bytes < 1024L) return "$bytes B"
        val units = arrayOf("KB", "MB", "GB", "TB")
        var value = bytes.toDouble() / 1024.0
        var index = 0
        while (value >= 1024.0 && index < units.size - 1) {
            value /= 1024.0
            index += 1
        }
        return if (value >= 100) {
            "${value.toInt()} ${units[index]}"
        } else if (value >= 10) {
            String.format(java.util.Locale.US, "%.1f %s", value, units[index])
        } else {
            String.format(java.util.Locale.US, "%.2f %s", value, units[index])
        }
    }

    companion object {
        private const val TAG = "VidGrabDl"
        private const val CHANNEL_ID = "vidgrab_downloads"
        private const val NOTIF_ID = 4201
        // Network resilience: keep partial files and retry with capped
        // exponential backoff for up to six hours without progress. A flaky
        // connection that still moves bytes resets the backoff and window.
        private const val RETRY_BASE_DELAY_MS = 800L
        private const val RETRY_MAX_DELAY_MS = 15_000L
        private const val RETRY_WINDOW_MS = 6L * 60L * 60L * 1000L
        private const val PUBLISH_MAX_ATTEMPTS = 5
        private const val PUBLISH_RETRY_BASE_MS = 700L
        // Multi-connection (FDM-style) engine tuning. Files at least
        // SEGMENT_MIN_BYTES are split into 4–16 ranged parts depending on size,
        // each at least SEGMENT_MIN_CHUNK_BYTES long, with a 128 KB copy buffer
        // per stream.
        private const val SEGMENT_MIN_BYTES = 2L * 1024L * 1024L
        private const val SEGMENT_MIN_CHUNK_BYTES = 512L * 1024L
        private const val SEGMENT_BUFFER_BYTES = 128 * 1024

        const val ACTION_START = "com.vidgrab.app.action.START_DOWNLOAD"
        const val ACTION_RESTORE = "com.vidgrab.app.action.RESTORE_DOWNLOADS"
        const val ACTION_WATCH = "com.vidgrab.app.action.WATCH_BACKEND_JOB"
        const val ACTION_RESUME = "com.vidgrab.app.action.RESUME_DOWNLOAD"
        const val ACTION_PAUSE = "com.vidgrab.app.action.PAUSE_DOWNLOAD"
        const val ACTION_CANCEL = "com.vidgrab.app.action.CANCEL_DOWNLOAD"
        const val ACTION_PAUSE_ALL = "com.vidgrab.app.action.PAUSE_ALL"
        const val ACTION_RESUME_ALL = "com.vidgrab.app.action.RESUME_ALL"
        const val ACTION_CANCEL_ALL = "com.vidgrab.app.action.CANCEL_ALL"
        const val ACTION_EVENT = "com.vidgrab.app.action.DOWNLOAD_EVENT"
        const val EXTRA_TASK_ID = "task_id"
        const val EXTRA_WATCH_JOB_ID = "watch_job_id"
        const val EXTRA_EVENT_TYPE = "event_type"
        const val EXTRA_TASK_JSON = "task_json"

        private fun sendAction(context: Context, action: String, taskId: Long = -1L) {
            val intent = Intent(context.applicationContext, DownloadService::class.java).setAction(action)
            if (taskId > 0L) intent.putExtra(EXTRA_TASK_ID, taskId)
            ContextCompat.startForegroundService(context.applicationContext, intent)
        }

        fun startTask(context: Context, taskId: Long) = sendAction(context, ACTION_START, taskId)

        fun pause(context: Context, taskId: Long) = sendAction(context, ACTION_PAUSE, taskId)

        fun resume(context: Context, taskId: Long) = sendAction(context, ACTION_RESUME, taskId)

        fun cancel(context: Context, taskId: Long) = sendAction(context, ACTION_CANCEL, taskId)

        /** Called from MainActivity when it opens and finds unfinished work saved on disk. */
        fun restoreIfNeeded(context: Context) {
            val pendingTasks = DownloadStore.list(context).any {
                it.status == "queued" || it.status == "running" || (it.status == "paused" && it.autoPaused)
            }
            val pendingWatches = WatchStore.list(context).any { !it.paused || it.autoPaused }
            if (pendingTasks || pendingWatches) {
                try {
                    sendAction(context, ACTION_RESTORE)
                } catch (_: Exception) {
                }
            }
        }

        fun watchJob(context: Context, jobId: String) {
            val intent = Intent(context.applicationContext, DownloadService::class.java)
                .setAction(ACTION_WATCH)
                .putExtra(EXTRA_WATCH_JOB_ID, jobId)
            ContextCompat.startForegroundService(context.applicationContext, intent)
        }

        fun tempFile(context: Context, id: Long): File =
            File(File(context.applicationContext.filesDir, "downloads"), "$id.part")

        fun sidecarFile(context: Context, id: Long): File =
            File(File(context.applicationContext.filesDir, "downloads"), "$id.part.segments")

        fun deleteTempFile(context: Context, id: Long) {
            try {
                tempFile(context, id).delete()
            } catch (_: Exception) {
            }
            try {
                sidecarFile(context, id).delete()
            } catch (_: Exception) {
            }
        }
    }
}
