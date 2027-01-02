package com.vidgrab.app

import android.animation.ValueAnimator
import android.content.Context
import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.graphics.Canvas
import android.graphics.Color
import android.graphics.LinearGradient
import android.graphics.Paint
import android.graphics.RadialGradient
import android.graphics.RectF
import android.graphics.Shader
import android.graphics.Typeface
import android.view.View
import kotlin.math.PI
import kotlin.math.sin

/**
 * Branded cold-start splash drawn by the app itself.
 *
 * The native window is drawn behind the Android 12+ system splash. It starts as
 * an exact match for the system splash (flat brand background + centred logo)
 * and then, while the WebView boots underneath, animates the logo into place,
 * reveals the wordmark/tagline and runs a soft glow/ring/track loop. Once the
 * web UI reports its first painted frame the activity fades this overlay out.
 */
class SplashOverlayView(context: Context) : View(context) {
    private val density = resources.displayMetrics.density
    private val scaledDensity = resources.displayMetrics.scaledDensity

    private val logo: Bitmap = BitmapFactory.decodeResource(resources, R.drawable.ic_splash_logo)
    private val logoSize = 192f * density
    private val logoRadius = logoSize / 2f
    private val logoRestOffset = 44f * density

    private val backgroundPaint = Paint().apply {
        color = Color.parseColor(SPLASH_BACKGROUND)
        style = Paint.Style.FILL
    }
    private val ambientPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply { style = Paint.Style.FILL }
    private val ambientWarmPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply { style = Paint.Style.FILL }
    private val glowPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply { style = Paint.Style.FILL }
    private val ringPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        style = Paint.Style.STROKE
        strokeWidth = 1.4f * density
    }
    private val logoPaint = Paint(Paint.ANTI_ALIAS_FLAG or Paint.FILTER_BITMAP_FLAG).apply {
        isDither = true
    }
    private val wordPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = Color.parseColor("#FAF8FF")
        textAlign = Paint.Align.CENTER
        typeface = Typeface.create("sans-serif", Typeface.BOLD)
        textSize = 31f * scaledDensity
        isSubpixelText = true
    }
    private val taglinePaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = Color.parseColor("#C9C2E6")
        textAlign = Paint.Align.CENTER
        typeface = Typeface.create("sans-serif", Typeface.NORMAL)
        textSize = 13f * scaledDensity
        isSubpixelText = true
    }
    private val trackPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = Color.WHITE
        style = Paint.Style.FILL
    }
    private val sweepPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        style = Paint.Style.FILL
        shader = LinearGradient(
            0f,
            0f,
            SWEEP_WIDTH_DP * density,
            0f,
            Color.parseColor("#7C5CFF"),
            Color.parseColor("#FF4D9D"),
            Shader.TileMode.CLAMP,
        )
    }
    private val rect = RectF()

    private var widthPx = 0f
    private var heightPx = 0f
    private var animStartNs = 0L
    private var introRequested = false
    private var tickerRunning = false
    private val ticker = object : Runnable {
        override fun run() {
            if (!tickerRunning) return
            invalidate()
            postOnAnimation(this)
        }
    }

    init {
        isClickable = true
        importantForAccessibility = View.IMPORTANT_FOR_ACCESSIBILITY_NO
    }

    override fun onSizeChanged(w: Int, h: Int, oldw: Int, oldh: Int) {
        super.onSizeChanged(w, h, oldw, oldh)
        widthPx = w.toFloat()
        heightPx = h.toFloat()
        if (w <= 0 || h <= 0) return
        ambientPaint.shader = RadialGradient(
            w * 0.5f,
            h * 0.43f,
            maxOf(w, h) * 0.62f,
            intArrayOf(
                Color.argb(54, 124, 92, 255),
                Color.argb(24, 188, 45, 255),
                Color.TRANSPARENT,
            ),
            floatArrayOf(0f, 0.46f, 1f),
            Shader.TileMode.CLAMP,
        )
        ambientWarmPaint.shader = RadialGradient(
            w * 0.84f,
            h * 0.76f,
            w * 0.62f,
            intArrayOf(
                Color.argb(34, 255, 77, 157),
                Color.argb(14, 255, 100, 100),
                Color.TRANSPARENT,
            ),
            floatArrayOf(0f, 0.5f, 1f),
            Shader.TileMode.CLAMP,
        )
        glowPaint.shader = RadialGradient(
            0f,
            0f,
            330f * density,
            intArrayOf(
                Color.argb(124, 124, 92, 255),
                Color.argb(52, 255, 77, 157),
                Color.TRANSPARENT,
            ),
            floatArrayOf(0f, 0.38f, 1f),
            Shader.TileMode.CLAMP,
        )
    }

    /** Begin the intro once; further calls are ignored. */
    fun beginIntro() {
        if (introRequested) return
        introRequested = true
        if (animStartNs != 0L) return
        animStartNs = System.nanoTime()
        if (ValueAnimator.areAnimatorsEnabled()) {
            startTicker()
        } else {
            invalidate()
        }
    }

    fun pauseTicker() {
        tickerRunning = false
        removeCallbacks(ticker)
    }

    fun resumeTicker() {
        if (animStartNs == 0L) return
        if (!ValueAnimator.areAnimatorsEnabled()) return
        if (tickerRunning || !isAttachedToWindow) return
        startTicker()
    }

    override fun onAttachedToWindow() {
        super.onAttachedToWindow()
        if (animStartNs != 0L && ValueAnimator.areAnimatorsEnabled() && !tickerRunning) {
            startTicker()
        }
    }

    override fun onDetachedFromWindow() {
        pauseTicker()
        super.onDetachedFromWindow()
    }

    private fun startTicker() {
        if (tickerRunning || !isAttachedToWindow) return
        tickerRunning = true
        postOnAnimation(ticker)
    }

    override fun onDraw(canvas: Canvas) {
        super.onDraw(canvas)
        val w = widthPx
        val h = heightPx
        if (w <= 0f || h <= 0f) return

        val motion = ValueAnimator.areAnimatorsEnabled()
        val elapsedMs = when {
            animStartNs == 0L -> 0f
            !motion -> 2400f
            else -> ((System.nanoTime() - animStartNs) / 1_000_000f).coerceAtLeast(0f)
        }

        canvas.drawRect(0f, 0f, w, h, backgroundPaint)

        val cx = w / 2f
        val cy = h / 2f

        val intro = easeOutCubic(clamp01(elapsedMs / 560f))
        val loopSec = maxOf(0f, elapsedMs - 560f) / 1000f
        val loop = loopSec * 2f * PI.toFloat()

        // Ambient brand glows fade in from the flat system-splash background.
        val ambientPulse = if (motion) 0.88f + 0.12f * sin(loop / 2.6f) else 1f
        ambientPaint.alpha = (255f * intro * ambientPulse).toInt().coerceIn(0, 255)
        if (ambientPaint.alpha > 0) canvas.drawRect(0f, 0f, w, h, ambientPaint)
        val warmPulse = if (motion) 0.84f + 0.16f * sin(loop / 3.1f + 1.2f) else 1f
        ambientWarmPaint.alpha = (255f * intro * warmPulse).toInt().coerceIn(0, 255)
        if (ambientWarmPaint.alpha > 0) canvas.drawRect(0f, 0f, w, h, ambientWarmPaint)

        val moveP = easeOutCubic(clamp01((elapsedMs - 20f) / 520f))
        val logoY = lerp(cy, cy - logoRestOffset, moveP)
        val popP = clamp01((elapsedMs - 40f) / 470f)
        val pop = if (motion) sin(PI.toFloat() * popP) else 0f
        val breathIn = clamp01(maxOf(0f, elapsedMs - 560f) / 450f)
        val breath = if (motion) sin(loop / 1.9f) * breathIn else 0f
        val logoScale = 1f + 0.055f * pop + 0.018f * breath

        val glowAlpha = if (motion) (0.78f + 0.22f * sin(loop / 2.2f + 0.4f)) else 1f
        canvas.save()
        canvas.translate(cx, logoY)
        glowPaint.alpha = (255f * intro * glowAlpha).toInt().coerceIn(0, 255)
        if (glowPaint.alpha > 0) canvas.drawCircle(0f, 0f, 330f * density, glowPaint)

        if (elapsedMs > 120f || !motion) {
            val ringIntro = if (motion) clamp01((elapsedMs - 120f) / 420f) else 1f
            for (index in 0 until 2) {
                val phase = if (motion) {
                    val raw = maxOf(0f, elapsedMs - 120f) / 1900f + index * 0.5f
                    raw % 1f
                } else {
                    0.28f + index * 0.34f
                }
                val ringRadius = logoRadius + 12f * density + 74f * density * phase
                val alpha = ((1f - phase) * 0.5f * ringIntro * 255f).toInt().coerceIn(0, 255)
                ringPaint.color = if (index == 0) {
                    Color.argb(alpha, 138, 122, 255)
                } else {
                    Color.argb(alpha, 255, 110, 177)
                }
                canvas.drawCircle(0f, 0f, ringRadius, ringPaint)
            }
        }
        canvas.restore()

        // Logo: starts exactly at the system splash's centre/size (scale 1),
        // lifts slightly and pops while the wordmark fades in underneath.
        canvas.save()
        canvas.translate(cx, logoY)
        canvas.scale(logoScale, logoScale)
        val half = logoRadius
        rect.set(-half, -half, half, half)
        canvas.drawBitmap(logo, null, rect, logoPaint)
        canvas.restore()

        val wordIn = easeOutCubic(clamp01((elapsedMs - 230f) / 420f))
        if (wordIn > 0f) {
            wordPaint.alpha = (255f * wordIn).toInt().coerceIn(0, 255)
            val dy = (1f - wordIn) * 16f * density
            canvas.drawText("VidGrab", cx, cy + 104f * density + dy, wordPaint)
        }

        val tagIn = easeOutCubic(clamp01((elapsedMs - 350f) / 420f))
        if (tagIn > 0f) {
            taglinePaint.alpha = (255f * tagIn * 0.92f).toInt().coerceIn(0, 255)
            val dy = (1f - tagIn) * 12f * density
            canvas.drawText("Your format. Your size.", cx, cy + 134f * density + dy, taglinePaint)
        }

        val trackIn = easeOutCubic(clamp01((elapsedMs - 430f) / 380f))
        if (trackIn > 0f) {
            val trackY = cy + 160f * density
            val trackW = 52f * density
            val trackH = 4f * density
            val trackRadius = trackH / 2f
            trackPaint.alpha = (255f * trackIn * 0.22f).toInt().coerceIn(0, 255)
            rect.set(cx - trackW / 2f, trackY - trackRadius, cx + trackW / 2f, trackY + trackRadius)
            canvas.drawRoundRect(rect, trackRadius, trackRadius, trackPaint)

            val sweepWidth = SWEEP_WIDTH_DP * density
            val sweepP = if (motion) {
                val raw = (maxOf(0f, elapsedMs - 460f) / 1450f) % 1f
                easeInOutCubic(if (raw < 0.5f) raw * 2f else (1f - raw) * 2f)
            } else {
                0.5f
            }
            val left = cx - trackW / 2f + (trackW - sweepWidth) * sweepP
            sweepPaint.alpha = (255f * trackIn).toInt().coerceIn(0, 255)
            canvas.save()
            canvas.translate(left, trackY)
            rect.set(0f, -trackRadius, sweepWidth, trackRadius)
            canvas.drawRoundRect(rect, trackRadius, trackRadius, sweepPaint)
            canvas.restore()
        }
    }

    private fun clamp01(value: Float): Float = value.coerceIn(0f, 1f)

    private fun easeOutCubic(value: Float): Float {
        val t = 1f - clamp01(value)
        return 1f - t * t * t
    }

    private fun easeInOutCubic(value: Float): Float {
        val t = clamp01(value)
        return if (t < 0.5f) {
            4f * t * t * t
        } else {
            val u = -2f * t + 2f
            1f - (u * u * u) / 2f
        }
    }

    private fun lerp(start: Float, end: Float, fraction: Float): Float =
        start + (end - start) * fraction

    companion object {
        const val SPLASH_BACKGROUND = "#08070F"
        private const val SWEEP_WIDTH_DP = 20f
    }
}
