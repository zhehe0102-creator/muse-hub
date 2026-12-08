package com.musehub.tablet

import android.annotation.SuppressLint
import android.app.AlertDialog
import android.app.DownloadManager
import android.content.Context
import android.content.Intent
import android.net.Uri
import android.os.Bundle
import android.os.Environment
import android.view.WindowManager
import android.webkit.CookieManager
import android.webkit.JavascriptInterface
import android.webkit.URLUtil
import android.webkit.ValueCallback
import android.webkit.WebChromeClient
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.Switch
import android.widget.Toast
import androidx.activity.OnBackPressedCallback
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AppCompatActivity
import androidx.core.view.ViewCompat
import androidx.core.view.WindowCompat
import androidx.core.view.WindowInsetsCompat

/**
 * Muse Hub · Android 平板原生客户端（Kotlin + Jetpack WebView）
 * 适配 10"–13" 安卓平板横竖屏无缝旋转、分屏多任务、Edge-to-Edge 手势条安全区、
 * 相册图片/MP4 多选直传、成片一键保存到系统下载/相册、以及防锁屏连拍守护。
 */
class MainActivity : AppCompatActivity() {

    private lateinit var webView: WebView
    private var filePathCallback: ValueCallback<Array<Uri>>? = null
    private var lastBackPressMs: Long = 0L

    private val prefs by lazy { getSharedPreferences("muse_hub_tablet", Context.MODE_PRIVATE) }

    private val fileChooserLauncher = registerForActivityResult(
        ActivityResultContracts.StartActivityForResult()
    ) { result ->
        val cb = filePathCallback
        filePathCallback = null
        if (cb == null) return@registerForActivityResult
        if (result.resultCode != RESULT_OK || result.data == null) {
            cb.onReceiveValue(null)
            return@registerForActivityResult
        }
        val data = result.data!!
        val uris = mutableListOf<Uri>()
        val clip = data.clipData
        if (clip != null) {
            for (i in 0 until clip.itemCount) {
                clip.getItemAt(i).uri?.let { uris.add(it) }
            }
        } else {
            data.data?.let { uris.add(it) }
        }
        cb.onReceiveValue(if (uris.isEmpty()) null else uris.toTypedArray())
    }

    @SuppressLint("SetJavaScriptEnabled")
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        WindowCompat.setDecorFitsSystemWindows(window, false)
        applyKeepAwake(prefs.getBoolean("keep_awake", true))

        webView = WebView(this)
        setContentView(webView)

        // 同步系统状态栏 / 导航手势条 / 软键盘安全区
        ViewCompat.setOnApplyWindowInsetsListener(webView) { v, insets ->
            val sysBars = insets.getInsets(WindowInsetsCompat.Type.systemBars())
            val ime = insets.getInsets(WindowInsetsCompat.Type.ime())
            v.setPadding(sysBars.left, sysBars.top, sysBars.right, maxOf(sysBars.bottom, ime.bottom))
            insets
        }

        val settings = webView.settings
        settings.javaScriptEnabled = true
        settings.domStorageEnabled = true
        settings.databaseEnabled = true
        settings.allowFileAccess = true
        settings.mediaPlaybackRequiresUserGesture = false
        settings.mixedContentMode = WebSettings.MIXED_CONTENT_COMPATIBILITY_MODE
        settings.useWideViewPort = true
        settings.loadWithOverviewMode = true
        // 交由无限画布接管双指捏合矢量缩放，防止 Android WebView 整页缩放模糊
        settings.setSupportZoom(false)
        settings.builtInZoomControls = false
        settings.displayZoomControls = false
        settings.userAgentString = settings.userAgentString + " MuseHubAndroidTablet/2.5"

        CookieManager.getInstance().setAcceptCookie(true)
        CookieManager.getInstance().setAcceptThirdPartyCookies(webView, true)

        webView.addJavascriptInterface(AndroidBridge(), "MuseAndroid")
        webView.webViewClient = object : WebViewClient() {
            override fun onReceivedError(
                view: WebView?,
                errorCode: Int,
                description: String?,
                failingUrl: String?
            ) {
                Toast.makeText(
                    this@MainActivity,
                    "连接 Muse Hub 后端失败（长按返回键可重设服务器地址）",
                    Toast.LENGTH_LONG
                ).show()
            }
        }

        webView.webChromeClient = object : WebChromeClient() {
            override fun onShowFileChooser(
                webView: WebView?,
                filePathCallback: ValueCallback<Array<Uri>>?,
                fileChooserParams: FileChooserParams?
            ): Boolean {
                this@MainActivity.filePathCallback?.onReceiveValue(null)
                this@MainActivity.filePathCallback = filePathCallback
                val intent = Intent(Intent.ACTION_GET_CONTENT).apply {
                    addCategory(Intent.CATEGORY_OPENABLE)
                    type = "*/*"
                    putExtra(Intent.EXTRA_MIME_TYPES, arrayOf("image/*", "video/mp4", "video/webm", "audio/*"))
                    putExtra(Intent.EXTRA_ALLOW_MULTIPLE, true)
                }
                fileChooserLauncher.launch(Intent.createChooser(intent, "选择图片或视频素材"))
                return true
            }
        }

        webView.setDownloadListener { url, userAgent, contentDisposition, mimeType, _ ->
            try {
                val req = DownloadManager.Request(Uri.parse(url))
                val fileName = URLUtil.guessFileName(url, contentDisposition, mimeType)
                req.setMimeType(mimeType)
                req.addRequestHeader("User-Agent", userAgent)
                req.setTitle(fileName)
                req.setDescription("正在保存 Muse Hub 成片素材")
                req.setNotificationVisibility(DownloadManager.Request.VISIBILITY_VISIBLE_NOTIFY_COMPLETED)
                req.setDestinationInExternalPublicDir(Environment.DIRECTORY_DOWNLOADS, "MuseHub/$fileName")
                val dm = getSystemService(Context.DOWNLOAD_SERVICE) as DownloadManager
                dm.enqueue(req)
                Toast.makeText(this, "开始下载：$fileName", Toast.LENGTH_SHORT).show()
            } catch (e: Exception) {
                Toast.makeText(this, "下载失败：${e.message}", Toast.LENGTH_SHORT).show()
            }
        }

        onBackPressedDispatcher.addCallback(this, object : OnBackPressedCallback(true) {
            override fun handleOnBackPressed() {
                if (webView.canGoBack()) {
                    webView.goBack()
                    return
                }
                val now = System.currentTimeMillis()
                if (now - lastBackPressMs < 1800) {
                    finish()
                } else {
                    lastBackPressMs = now
                    Toast.makeText(this@MainActivity, "再按一次退出 Muse Hub", Toast.LENGTH_SHORT).show()
                }
            }
        })

        val savedUrl = prefs.getString("server_url", "")?.trim().orEmpty()
        if (savedUrl.isEmpty()) {
            showServerDialog(firstLaunch = true)
        } else {
            webView.loadUrl(savedUrl)
        }
    }

    private fun applyKeepAwake(enabled: Boolean) {
        if (enabled) window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        else window.clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
    }

    private fun showServerDialog(firstLaunch: Boolean = false) {
        val layout = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(48, 32, 48, 16)
        }
        val input = EditText(this).apply {
            hint = "http://192.168.31.9:18620/admin"
            setText(prefs.getString("server_url", "http://192.168.31.9:18620/admin"))
            setSingleLine(true)
        }
        val keepSw = Switch(this).apply {
            text = "批量连拍时保持屏幕常亮"
            isChecked = prefs.getBoolean("keep_awake", true)
            setPadding(0, 24, 0, 0)
        }
        layout.addView(input)
        layout.addView(keepSw)

        AlertDialog.Builder(this)
            .setTitle("Muse Hub 平板后端连接设置")
            .setMessage("请输入电脑端局域网 IP、Tailscale 地址或公网地址：")
            .setView(layout)
            .setCancelable(!firstLaunch)
            .setPositiveButton("保存并连接") { _, _ ->
                var url = input.text.toString().trim()
                if (!url.startsWith("http://") && !url.startsWith("https://")) {
                    url = "http://$url"
                }
                if (!url.contains("/admin")) {
                    url = url.trimEnd('/') + "/admin"
                }
                prefs.edit()
                    .putString("server_url", url)
                    .putBoolean("keep_awake", keepSw.isChecked)
                    .apply()
                applyKeepAwake(keepSw.isChecked)
                webView.loadUrl(url)
            }
            .apply {
                if (!firstLaunch) setNegativeButton("取消", null)
            }
            .show()
    }

    inner class AndroidBridge {
        @JavascriptInterface
        fun openServerSettings() {
            runOnUiThread { showServerDialog(false) }
        }

        @JavascriptInterface
        fun platformInfo(): String = "android-tablet"
    }
}
