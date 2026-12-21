# VidGrab uses no reflection-based libraries; keep the JS bridge explicit.
-keepclassmembers class com.vidgrab.app.MainActivity$VidGrabBridge {
    @android.webkit.JavascriptInterface <methods>;
}
