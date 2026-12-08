package com.musehub.tablet

import android.annotation.SuppressLint
import android.app.AlertDialog
import android.app.DownloadManager
import android.content.ContentValues
import android.content.Context
import android.content.Intent
import android.graphics.Color
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.Environment
import android.provider.MediaStore
import android.util.Base64
import android.view.Gravity
import android.view.View
import android.view.ViewGroup
import android.view.WindowManager
import android.webkit.CookieManager
import android.webkit.JavascriptInterface
import android.webkit.URLUtil
import android.webkit.ValueCallback
import android.webkit.WebChromeClient
import android.webkit.WebResourceError
import android.webkit.WebResourceRequest
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.Button
import android.widget.EditText
import android.widget.FrameLayout
import android.widget.LinearLayout
import android.widget.Switch
import android.widget.TextView
import android.widget.Toast
import androidx.activity.OnBackPressedCallback
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AppCompatActivity
import androidx.core.view.ViewCompat
import androidx.core.view.WindowCompat
import androidx.core.view.WindowInsetsCompat
import java.io.File
import java.io.FileOutputStream

/**
 * Muse Hub · Android 平板原生客户端（Kotlin + Jetpack WebView）
 * 适配 10"–13" 安卓平板横竖屏无缝旋转、分屏多任务、Edge-to-Edge 手势条安全区、
 * 相册图片/MP4 多选直传、成片与 Blob 导出保存、原生断网兜底与防锁屏连拍守护。
 */
class MainActivity : AppCompatActivity() {

    private lateinit var rootLayout: FrameLayout
    private lateinit var webView: WebView
    private lateinit var errorOverlay: LinearLayout
    private lateinit var errorDetailView: TextView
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

        rootLayout = FrameLayout(this)
        webView = WebView(this)
        rootLayout.addView(
            webView,
            FrameLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT)
        )

        errorOverlay = buildErrorOverlay()
        errorOverlay.visibility = View.GONE
        rootLayout.addView(
            errorOverlay,
            FrameLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT)
        )
        setContentView(rootLayout)

        // 同步系统状态栏 / 导航手势条 / 软键盘安全区
        ViewCompat.setOnApplyWindowInsetsListener(rootLayout) { v, insets ->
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
        settings.setSupportMultipleWindows(false)
        // 交由无限画布接管双指捏合矢量缩放，防止 Android WebView 整页缩放模糊
        settings.setSupportZoom(false)
        settings.builtInZoomControls = false
        settings.displayZoomControls = false
        settings.userAgentString = settings.userAgentString + " MuseHubAndroidTablet/2.6"

        CookieManager.getInstance().setAcceptCookie(true)
        CookieManager.getInstance().setAcceptThirdPartyCookies(webView, true)

        webView.addJavascriptInterface(AndroidBridge(), "MuseAndroid")
        webView.webViewClient = object : WebViewClient() {
            override fun onPageFinished(view: WebView?, url: String?) {
                super.onPageFinished(view, url)
                injectBlobDownloadBridge()
            }

            override fun shouldOverrideUrlLoading(view: WebView?, request: WebResourceRequest?): Boolean {
                val uri = request?.url ?: return false
                val scheme = uri.scheme?.lowercase().orEmpty()
                if (scheme == "http" || scheme == "https") {
                    return false
                }
                return try {
                    startActivity(Intent(Intent.ACTION_VIEW, uri))
                    true
                } catch (_: Exception) {
                    true
                }
            }

            override fun onReceivedError(
                view: WebView?,
                request: WebResourceRequest?,
                error: WebResourceError?
            ) {
                if (request?.isForMainFrame == true) {
                    val msg = error?.description?.toString() ?: "无法连接到后端服务器"
                    showErrorOverlay(msg)
                }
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
                val accept = fileChooserParams?.acceptTypes
                    ?.map { it.trim() }
                    ?.filter { it.isNotEmpty() }
                    ?.toTypedArray()
                val intent = Intent(Intent.ACTION_GET_CONTENT).apply {
                    addCategory(Intent.CATEGORY_OPENABLE)
                    type = "*/*"
                    putExtra(
                        Intent.EXTRA_MIME_TYPES,
                        if (!accept.isNullOrEmpty()) accept else arrayOf("image/*", "video/mp4", "video/webm", "audio/*", "text/*", "application/json")
                    )
                    putExtra(Intent.EXTRA_ALLOW_MULTIPLE, true)
                }
                return try {
                    fileChooserLauncher.launch(Intent.createChooser(intent, "选择图片、视频或配置文件"))
                    true
                } catch (e: Exception) {
                    this@MainActivity.filePathCallback?.onReceiveValue(null)
                    this@MainActivity.filePathCallback = null
                    Toast.makeText(this@MainActivity, "无法打开文件选择器：${e.message}", Toast.LENGTH_SHORT).show()
                    false
                }
            }
        }

        webView.setDownloadListener { url, userAgent, contentDisposition, mimeType, _ ->
            if (url.startsWith("blob:", ignoreCase = true)) {
                Toast.makeText(this, "正在导出文件…", Toast.LENGTH_SHORT).show()
                return@setDownloadListener
            }
            try {
                val req = DownloadManager.Request(Uri.parse(url))
                val fileName = URLUtil.guessFileName(url, contentDisposition, mimeType)
                req.setMimeType(mimeType)
                req.addRequestHeader("User-Agent", userAgent)
                val cookies = CookieManager.getInstance().getCookie(url)
                if (!cookies.isNullOrEmpty()) {
                    req.addRequestHeader("Cookie", cookies)
                }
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
                if (errorOverlay.visibility == View.VISIBLE) {
                    showServerDialog(false)
                    return
                }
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
            loadTargetUrl(savedUrl)
        }
    }

    override fun onResume() {
        super.onResume()
        webView.onResume()
    }

    override fun onPause() {
        webView.onPause()
        super.onPause()
    }

    override fun onDestroy() {
        filePathCallback?.onReceiveValue(null)
        filePathCallback = null
        (webView.parent as? ViewGroup)?.removeView(webView)
        webView.stopLoading()
        webView.removeJavascriptInterface("MuseAndroid")
        webView.destroy()
        super.onDestroy()
    }

    private fun buildErrorOverlay(): LinearLayout {
        val box = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            gravity = Gravity.CENTER
            setBackgroundColor(Color.parseColor("#F8FAFC"))
            setPadding(64, 64, 64, 64)
        }
        val title = TextView(this).apply {
            text = "无法连接到 Muse Hub 后端"
            textSize = 20f
            setTextColor(Color.parseColor("#0F172A"))
            gravity = Gravity.CENTER
        }
        errorDetailView = TextView(this).apply {
            textSize = 14f
            setTextColor(Color.parseColor("#475569"))
            gravity = Gravity.CENTER
            setPadding(0, 16, 0, 32)
        }
        val btnRow = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER
        }
        val retryBtn = Button(this).apply {
            text = "重试连接"
            setOnClickListener {
                val u = prefs.getString("server_url", "")?.trim().orEmpty()
                if (u.isNotEmpty()) loadTargetUrl(u) else showServerDialog(false)
            }
        }
        val cfgBtn = Button(this).apply {
            text = "修改服务器地址"
            setOnClickListener { showServerDialog(false) }
        }
        btnRow.addView(retryBtn)
        btnRow.addView(cfgBtn)
        box.addView(title)
        box.addView(errorDetailView)
        box.addView(btnRow)
        return box
    }

    private fun showErrorOverlay(reason: String) {
        val cur = prefs.getString("server_url", "")?.trim().orEmpty()
        errorDetailView.text = "$reason\n当前地址：$cur"
        errorOverlay.visibility = View.VISIBLE
    }

    private fun loadTargetUrl(url: String) {
        errorOverlay.visibility = View.GONE
        webView.loadUrl(url)
    }

    private fun injectBlobDownloadBridge() {
        val js = """
            (function(){
              if(window.__museAndroidBlobBridge) return;
              window.__museAndroidBlobBridge = true;
              document.addEventListener('click', function(e){
                var a = e.target && e.target.closest ? e.target.closest('a[href^="blob:"]') : null;
                if(!a || !a.hasAttribute('download') || !window.MuseAndroid) return;
                var href = a.getAttribute('href') || '';
                var fname = a.getAttribute('download') || 'muse-export.txt';
                e.preventDefault();
                fetch(href).then(function(r){ return r.blob(); }).then(function(blob){
                  var reader = new FileReader();
                  reader.onloadend = function(){
                    var s = String(reader.result || '');
                    var i = s.indexOf(',');
                    if(i > 0){
                      window.MuseAndroid.saveBlobBase64(fname, blob.type || 'application/octet-stream', s.slice(i + 1));
                    }
                  };
                  reader.readAsDataURL(blob);
                }).catch(function(){});
              }, true);
            })();
        """.trimIndent()
        webView.evaluateJavascript(js, null)
    }

    private fun saveBase64ToDownloads(filename: String, mimeType: String, base64Data: String) {
        try {
            val bytes = Base64.decode(base64Data, Base64.DEFAULT)
            val safeName = filename.replace(Regex("[/\\\\:*?\"<>|]"), "_").ifBlank { "muse-export.bin" }
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                val values = ContentValues().apply {
                    put(MediaStore.Downloads.DISPLAY_NAME, safeName)
                    put(MediaStore.Downloads.MIME_TYPE, mimeType.ifBlank { "application/octet-stream" })
                    put(MediaStore.Downloads.RELATIVE_PATH, Environment.DIRECTORY_DOWNLOADS + "/MuseHub")
                }
                val uri = contentResolver.insert(MediaStore.Downloads.EXTERNAL_CONTENT_URI, values)
                    ?: throw IllegalStateException("MediaStore 写入失败")
                contentResolver.openOutputStream(uri)?.use { it.write(bytes) }
            } else {
                @Suppress("DEPRECATION")
                val dir = File(Environment.getExternalStoragePublicDirectory(Environment.DIRECTORY_DOWNLOADS), "MuseHub")
                if (!dir.exists()) dir.mkdirs()
                FileOutputStream(File(dir, safeName)).use { it.write(bytes) }
            }
            runOnUiThread {
                Toast.makeText(this, "✓ 已保存到下载目录：MuseHub/$safeName", Toast.LENGTH_LONG).show()
            }
        } catch (e: Exception) {
            runOnUiThread {
                Toast.makeText(this, "保存失败：${e.message}", Toast.LENGTH_LONG).show()
            }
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
            hint = "http://192.168.1.100:18620/admin"
            setText(prefs.getString("server_url", "http://192.168.1.100:18620/admin"))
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
                loadTargetUrl(url)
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
        fun saveBlobBase64(filename: String, mimeType: String, base64Data: String) {
            Thread { saveBase64ToDownloads(filename, mimeType, base64Data) }.start()
        }

        @JavascriptInterface
        fun platformInfo(): String = "android-tablet"
    }
}
