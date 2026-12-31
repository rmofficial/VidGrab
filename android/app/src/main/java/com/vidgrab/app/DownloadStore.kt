package com.vidgrab.app

import android.content.Context
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit

/**
 * Shared single background thread used to flush throttled progress-only
 * writes. Serializing the full task list on every 400 ms progress tick made
 * downloads compete with the UI thread for SharedPreferences/disk time; now
 * progress is persisted at most once per interval while structural/status
 * changes still write immediately.
 */
private object StoreFlushScheduler {
    private val executor = Executors.newSingleThreadScheduledExecutor { runnable ->
        Thread(runnable, "vidgrab-store-flush").apply { isDaemon = true }
    }

    fun schedule(delayMs: Long, task: () -> Unit) {
        try {
            executor.schedule(task, delayMs.coerceAtLeast(0L), TimeUnit.MILLISECONDS)
        } catch (_: Exception) {
            task()
        }
    }
}

/**
 * Persisted state for downloads handled by [DownloadService].
 *
 * Everything needed to resume after the app (or the service process) is killed
 * — including the original URL, headers, current byte count and public
 * destination — lives in private SharedPreferences and is written on every
 * meaningful state change.
 */
data class NativeDownload(
    val id: Long,
    val jobId: String,
    val fileUrl: String,
    val fileName: String,
    val mimeType: String,
    val apiKey: String,
    var status: String, // queued | running | paused | completed | failed | cancelled
    var downloadedBytes: Long,
    var totalBytes: Long,
    var error: String?,
    var contentUri: String?,
    var localPath: String?,
    var finalName: String?,
    val createdAt: Long,
    var retrying: Boolean = false,
    var retryCount: Int = 0,
    var autoPaused: Boolean = false,
    // True once every byte has been fetched into the local .part file. Used
    // when publishing to Downloads failed after a completed transfer so a
    // resume publishes the local file instead of re-downloading it (the local
    // backend copy may already have been released to save storage space).
    var complete: Boolean = false,
    // Live throughput shown during device-side transfers. Reset to 0 / -1
    // whenever the worker is not actively transferring.
    var speedBps: Double = 0.0,
    var etaSeconds: Long = -1L,
) {
    fun snapshot(): NativeDownload = copy()

    fun toJson(): JSONObject = JSONObject()
        .put("id", id)
        .put("jobId", jobId)
        .put("fileUrl", fileUrl)
        .put("fileName", fileName)
        .put("mimeType", mimeType)
        .put("apiKey", apiKey)
        .put("status", status)
        .put("downloadedBytes", downloadedBytes)
        .put("totalBytes", totalBytes)
        .put("error", error ?: JSONObject.NULL)
        .put("contentUri", contentUri ?: JSONObject.NULL)
        .put("localPath", localPath ?: JSONObject.NULL)
        .put("finalName", finalName ?: JSONObject.NULL)
        .put("createdAt", createdAt)
        .put("retrying", retrying)
        .put("retryCount", retryCount)
        .put("autoPaused", autoPaused)
        .put("complete", complete)
        .put("speedBps", speedBps)
        .put("etaSeconds", etaSeconds)

    companion object {
        fun fromJson(obj: JSONObject): NativeDownload? {
            val id = obj.optLong("id", -1L)
            val jobId = obj.optString("jobId")
            val fileUrl = obj.optString("fileUrl")
            if (id <= 0L || jobId.isBlank() || fileUrl.isBlank()) return null
            fun nullableString(key: String): String? {
                if (!obj.has(key) || obj.isNull(key)) return null
                val value = obj.optString(key)
                return value.takeIf { it.isNotBlank() && it != "null" }
            }
            return NativeDownload(
                id = id,
                jobId = jobId,
                fileUrl = fileUrl,
                fileName = obj.optString("fileName", "vidgrab-file").ifBlank { "vidgrab-file" },
                mimeType = obj.optString("mimeType", "application/octet-stream").ifBlank { "application/octet-stream" },
                apiKey = obj.optString("apiKey", ""),
                status = obj.optString("status", "failed"),
                downloadedBytes = obj.optLong("downloadedBytes", 0L).coerceAtLeast(0L),
                totalBytes = obj.optLong("totalBytes", 0L).coerceAtLeast(0L),
                error = nullableString("error"),
                contentUri = nullableString("contentUri"),
                localPath = nullableString("localPath"),
                finalName = nullableString("finalName"),
                createdAt = obj.optLong("createdAt", System.currentTimeMillis()),
                retrying = obj.optBoolean("retrying", false),
                retryCount = obj.optInt("retryCount", 0).coerceAtLeast(0),
                autoPaused = obj.optBoolean("autoPaused", false),
                complete = obj.optBoolean("complete", false),
                speedBps = obj.optDouble("speedBps", 0.0).let { if (it.isNaN() || it < 0.0) 0.0 else it },
                etaSeconds = obj.optLong("etaSeconds", -1L).coerceAtLeast(-1L),
            )
        }
    }
}

object DownloadStore {
    private const val PREFS_NAME = "vidgrab_downloader"
    private const val KEY_TASKS = "tasks_v1"
    private const val KEY_NEXT_ID = "next_id"
    private const val MAX_TASKS = 80
    private const val PROGRESS_PERSIST_INTERVAL_MS = 1200L
    private val TERMINAL = setOf("completed", "failed", "cancelled")

    private val lock = Any()
    private var loadedFor: Context? = null
    private var dirty = false
    private var flushScheduled = false
    private var lastPersistAt = 0L
    private val tasks = LinkedHashMap<Long, NativeDownload>()
    // Kept far away from Android DownloadManager ids so legacy history entries
    // (created before v1.3) never collide with the in-app download engine.
    private var nextId = 900_000_000_000L

    private fun prefs(context: Context) =
        context.applicationContext.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)

    private fun ensureLoadedLocked(context: Context) {
        val app = context.applicationContext
        if (loadedFor === app) return
        tasks.clear()
        val p = prefs(app)
        nextId = maxOf(900_000_000_000L, p.getLong(KEY_NEXT_ID, 900_000_000_000L))
        val raw = p.getString(KEY_TASKS, null)
        if (!raw.isNullOrBlank()) {
            try {
                val array = JSONArray(raw)
                for (i in 0 until array.length()) {
                    val obj = array.optJSONObject(i) ?: continue
                    val task = NativeDownload.fromJson(obj) ?: continue
                    tasks[task.id] = task
                    if (task.id >= nextId) nextId = task.id + 1
                }
            } catch (_: Exception) {
                tasks.clear()
            }
        }
        loadedFor = app
    }

    private fun pruneLocked() {
        if (tasks.size <= MAX_TASKS) return
        val removable = tasks.values
            .filter { it.status in TERMINAL }
            .sortedBy { it.createdAt }
        for (task in removable) {
            if (tasks.size <= MAX_TASKS) break
            tasks.remove(task.id)
        }
    }

    private fun persistLockedLocked(context: Context) {
        try {
            pruneLocked()
            val array = JSONArray()
            for (task in tasks.values) array.put(task.toJson())
            prefs(context).edit()
                .putString(KEY_TASKS, array.toString())
                .putLong(KEY_NEXT_ID, nextId)
                .apply()
            dirty = false
            lastPersistAt = System.currentTimeMillis()
        } catch (_: Exception) {
        }
    }

    private fun persistProgressLocked(context: Context) {
        dirty = true
        val now = System.currentTimeMillis()
        val elapsed = now - lastPersistAt
        if (elapsed >= PROGRESS_PERSIST_INTERVAL_MS) {
            persistLockedLocked(context)
            return
        }
        if (flushScheduled) return
        flushScheduled = true
        StoreFlushScheduler.schedule(PROGRESS_PERSIST_INTERVAL_MS - elapsed) {
            synchronized(lock) {
                flushScheduled = false
                val app = loadedFor ?: return@synchronized
                if (dirty) persistLockedLocked(app)
            }
        }
    }

    /** Write any throttled progress immediately (service shutdown etc.). */
    fun flush(context: Context) {
        synchronized(lock) {
            ensureLoadedLocked(context)
            if (dirty || flushScheduled) {
                flushScheduled = false
                persistLockedLocked(context)
            }
        }
    }

    fun list(context: Context): List<NativeDownload> {
        synchronized(lock) {
            ensureLoadedLocked(context)
            return tasks.values.map { it.snapshot() }
        }
    }

    fun get(context: Context, id: Long): NativeDownload? {
        synchronized(lock) {
            ensureLoadedLocked(context)
            return tasks[id]?.snapshot()
        }
    }

    /**
     * A job may call save twice if the app was killed in the tiny window
     * between enqueueing and persisting its JS state. Reuse any live or
     * completed native task for the same backend job so the file is never
     * downloaded twice.
     */
    fun createOrReuse(
        context: Context,
        jobId: String,
        fileUrl: String,
        fileName: String,
        mimeType: String,
        apiKey: String,
    ): NativeDownload {
        synchronized(lock) {
            ensureLoadedLocked(context)
            val existing = tasks.values.firstOrNull { it.jobId == jobId }
            if (existing != null) {
                if (existing.status != "failed" && existing.status != "cancelled") {
                    // Live, paused or already completed task for this backend
                    // job: keep it and its partial/final file untouched.
                    return existing.snapshot()
                }
                val downloadsDir = File(context.applicationContext.filesDir, "downloads")
                val temp = File(downloadsDir, "${existing.id}.part")
                val sidecar = File(downloadsDir, "${existing.id}.part.segments")
                val keepPartial = existing.status == "failed" && temp.exists() && temp.length() > 0L
                if (existing.status == "cancelled") {
                    try {
                        if (temp.exists()) temp.delete()
                    } catch (_: Exception) {
                    }
                    try {
                        if (sidecar.exists()) sidecar.delete()
                    } catch (_: Exception) {
                    }
                }
                // Retry the same task id in place instead of deleting it, so
                // any saved .part file from a failed/interrupted attempt can
                // still be resumed with HTTP Range. A segmented partial is
                // preallocated to the full size, so use its saved byte count
                // rather than the file length.
                val partialBytes = if (sidecar.isFile) {
                    existing.downloadedBytes.coerceAtLeast(0L)
                } else {
                    temp.length()
                }
                val bytes = if (keepPartial) partialBytes else 0L
                val reset = existing.copy(
                    fileUrl = fileUrl,
                    fileName = fileName,
                    mimeType = mimeType,
                    apiKey = apiKey,
                    status = "queued",
                    downloadedBytes = bytes,
                    totalBytes = if (keepPartial) existing.totalBytes.coerceAtLeast(bytes) else 0L,
                    error = null,
                    contentUri = null,
                    localPath = null,
                    finalName = null,
                    retrying = false,
                    retryCount = 0,
                    autoPaused = false,
                    complete = false,
                    speedBps = 0.0,
                    etaSeconds = -1L,
                )
                tasks[reset.id] = reset
                persistLockedLocked(context)
                return reset.snapshot()
            }
            val id = nextId++
            val task = NativeDownload(
                id = id,
                jobId = jobId,
                fileUrl = fileUrl,
                fileName = fileName,
                mimeType = mimeType,
                apiKey = apiKey,
                status = "queued",
                downloadedBytes = 0L,
                totalBytes = 0L,
                error = null,
                contentUri = null,
                localPath = null,
                finalName = null,
                createdAt = System.currentTimeMillis(),
            )
            tasks[id] = task
            persistLockedLocked(context)
            return task.snapshot()
        }
    }

    fun update(context: Context, id: Long, mutate: (NativeDownload) -> Unit): NativeDownload? {
        synchronized(lock) {
            ensureLoadedLocked(context)
            val task = tasks[id] ?: return null
            val beforeStatus = task.status
            val beforeError = task.error
            val beforeRetrying = task.retrying
            val beforeRetryCount = task.retryCount
            val beforeAutoPaused = task.autoPaused
            val beforeComplete = task.complete
            val beforeContentUri = task.contentUri
            val beforeLocalPath = task.localPath
            val beforeFinalName = task.finalName
            val beforeFileName = task.fileName
            val beforeFileUrl = task.fileUrl
            val beforeApiKey = task.apiKey
            mutate(task)
            val critical = task.status != beforeStatus ||
                task.error != beforeError ||
                task.retrying != beforeRetrying ||
                task.retryCount != beforeRetryCount ||
                task.autoPaused != beforeAutoPaused ||
                task.complete != beforeComplete ||
                task.contentUri != beforeContentUri ||
                task.localPath != beforeLocalPath ||
                task.finalName != beforeFinalName ||
                task.fileName != beforeFileName ||
                task.fileUrl != beforeFileUrl ||
                task.apiKey != beforeApiKey
            if (critical) persistLockedLocked(context)
            else persistProgressLocked(context)
            return task.snapshot()
        }
    }
}

/**
 * A backend job the foreground service watches on its own, so a download keeps
 * moving (and is saved to Downloads/VidGrab) even after the app activity or
 * process is killed. Once the backend reports the file ready, the service turns
 * the watch into a normal [NativeDownload] and downloads it with HTTP Range
 * resume support.
 */
data class WatchJob(
    val jobId: String,
    val baseUrl: String,
    val apiKey: String,
    var paused: Boolean,
    var progress: Double,
    var title: String?,
    val createdAt: Long,
    var autoPaused: Boolean = false,
) {
    fun snapshot(): WatchJob = copy()

    fun toJson(): JSONObject = JSONObject()
        .put("jobId", jobId)
        .put("baseUrl", baseUrl)
        .put("apiKey", apiKey)
        .put("paused", paused)
        .put("progress", progress)
        .put("title", title ?: JSONObject.NULL)
        .put("createdAt", createdAt)
        .put("autoPaused", autoPaused)

    companion object {
        fun fromJson(obj: JSONObject): WatchJob? {
            val jobId = obj.optString("jobId")
            val baseUrl = obj.optString("baseUrl")
            if (jobId.isBlank() || baseUrl.isBlank()) return null
            val title = if (obj.has("title") && !obj.isNull("title")) {
                obj.optString("title").takeIf { it.isNotBlank() }
            } else null
            return WatchJob(
                jobId = jobId,
                baseUrl = baseUrl.trimEnd('/'),
                apiKey = obj.optString("apiKey", ""),
                paused = obj.optBoolean("paused", false),
                progress = obj.optDouble("progress", 0.0).let { if (it.isFinite()) it else 0.0 },
                title = title,
                createdAt = obj.optLong("createdAt", System.currentTimeMillis()),
                autoPaused = obj.optBoolean("autoPaused", false),
            )
        }
    }
}

object WatchStore {
    private const val KEY_WATCHES = "watches_v1"
    private const val MAX_WATCHES = 24
    private const val PROGRESS_PERSIST_INTERVAL_MS = 1500L

    private val lock = Any()
    private var loadedFor: Context? = null
    private var dirty = false
    private var flushScheduled = false
    private var lastPersistAt = 0L
    private val watches = LinkedHashMap<String, WatchJob>()

    private fun prefs(context: Context) =
        context.applicationContext.getSharedPreferences("vidgrab_downloader", Context.MODE_PRIVATE)

    private fun ensureLoadedLocked(context: Context) {
        val app = context.applicationContext
        if (loadedFor === app) return
        watches.clear()
        val raw = prefs(app).getString(KEY_WATCHES, null)
        if (!raw.isNullOrBlank()) {
            try {
                val array = JSONArray(raw)
                for (i in 0 until array.length()) {
                    val obj = array.optJSONObject(i) ?: continue
                    val item = WatchJob.fromJson(obj) ?: continue
                    watches[item.jobId] = item
                }
            } catch (_: Exception) {
                watches.clear()
            }
        }
        loadedFor = app
    }

    private fun persistLocked(context: Context) {
        try {
            while (watches.size > MAX_WATCHES) {
                val oldest = watches.values.minByOrNull { it.createdAt } ?: break
                watches.remove(oldest.jobId)
            }
            val array = JSONArray()
            for (item in watches.values) array.put(item.toJson())
            prefs(context).edit().putString(KEY_WATCHES, array.toString()).apply()
            dirty = false
            lastPersistAt = System.currentTimeMillis()
        } catch (_: Exception) {
        }
    }

    private fun persistProgressLocked(context: Context) {
        dirty = true
        val now = System.currentTimeMillis()
        val elapsed = now - lastPersistAt
        if (elapsed >= PROGRESS_PERSIST_INTERVAL_MS) {
            persistLocked(context)
            return
        }
        if (flushScheduled) return
        flushScheduled = true
        StoreFlushScheduler.schedule(PROGRESS_PERSIST_INTERVAL_MS - elapsed) {
            synchronized(lock) {
                flushScheduled = false
                val app = loadedFor ?: return@synchronized
                if (dirty) persistLocked(app)
            }
        }
    }

    fun flush(context: Context) {
        synchronized(lock) {
            ensureLoadedLocked(context)
            if (dirty || flushScheduled) {
                flushScheduled = false
                persistLocked(context)
            }
        }
    }

    fun list(context: Context): List<WatchJob> {
        synchronized(lock) {
            ensureLoadedLocked(context)
            return watches.values.map { it.snapshot() }
        }
    }

    fun get(context: Context, jobId: String): WatchJob? {
        synchronized(lock) {
            ensureLoadedLocked(context)
            return watches[jobId]?.snapshot()
        }
    }

    /** Add (or refresh) a watch and mark it active again. */
    fun watch(context: Context, jobId: String, baseUrl: String, apiKey: String): WatchJob? {
        val cleanJob = jobId.trim()
        val cleanUrl = baseUrl.trim().trimEnd('/')
        if (cleanJob.isEmpty() || (!cleanUrl.startsWith("http://") && !cleanUrl.startsWith("https://"))) return null
        synchronized(lock) {
            ensureLoadedLocked(context)
            val existing = watches[cleanJob]
            val item = if (existing != null) {
                existing.copy(
                    baseUrl = cleanUrl,
                    apiKey = apiKey,
                    paused = false,
                    autoPaused = false,
                )
            } else {
                WatchJob(
                    jobId = cleanJob,
                    baseUrl = cleanUrl,
                    apiKey = apiKey,
                    paused = false,
                    progress = 0.0,
                    title = null,
                    createdAt = System.currentTimeMillis(),
                )
            }
            watches[cleanJob] = item
            persistLocked(context)
            return item.snapshot()
        }
    }

    fun update(context: Context, jobId: String, mutate: (WatchJob) -> Unit): WatchJob? {
        synchronized(lock) {
            ensureLoadedLocked(context)
            val item = watches[jobId] ?: return null
            val beforePaused = item.paused
            val beforeAutoPaused = item.autoPaused
            val beforeTitle = item.title
            val beforeBaseUrl = item.baseUrl
            val beforeApiKey = item.apiKey
            mutate(item)
            val critical = item.paused != beforePaused ||
                item.autoPaused != beforeAutoPaused ||
                item.title != beforeTitle ||
                item.baseUrl != beforeBaseUrl ||
                item.apiKey != beforeApiKey
            if (critical) persistLocked(context)
            else persistProgressLocked(context)
            return item.snapshot()
        }
    }

    fun remove(context: Context, jobId: String): Boolean {
        synchronized(lock) {
            ensureLoadedLocked(context)
            val removed = watches.remove(jobId) != null
            if (removed) persistLocked(context)
            return removed
        }
    }
}
