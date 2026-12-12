# Keep rules for OMR Scanner Offline Android wrapper
-keepclassmembers class vn.omr.scanner.MainActivity$AndroidBridge {
    @android.webkit.JavascriptInterface <methods>;
}
