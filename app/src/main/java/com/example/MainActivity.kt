package com.example

import android.annotation.SuppressLint
import android.app.Activity
import android.content.Intent
import android.net.Uri
import android.os.Bundle
import android.webkit.ValueCallback
import android.webkit.WebChromeClient
import android.webkit.WebResourceRequest
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import androidx.activity.ComponentActivity
import androidx.activity.compose.BackHandler
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.compose.setContent
import androidx.activity.enableEdgeToEdge
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.WindowInsets
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.safeDrawing
import androidx.compose.material3.Scaffold
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.viewinterop.AndroidView
import com.example.ui.theme.TrickA4ifTheme

class MainActivity : ComponentActivity() {
  override fun onCreate(savedInstanceState: Bundle?) {
    super.onCreate(savedInstanceState)
    enableEdgeToEdge()
    setContent {
      TrickA4ifTheme {
        Scaffold(
          modifier = Modifier.fillMaxSize().background(Color(0xFF0B0F17)),
          containerColor = Color(0xFF0B0F17),
          contentWindowInsets = WindowInsets.safeDrawing,
        ) { innerPadding ->
          TrickA4ifShellScreen(modifier = Modifier.fillMaxSize().padding(innerPadding))
        }
      }
    }
  }
}

@SuppressLint("SetJavaScriptEnabled")
@Composable
fun TrickA4ifShellScreen(modifier: Modifier = Modifier) {
  var webViewRef by remember { mutableStateOf<WebView?>(null) }
  var canGoBack by remember { mutableStateOf(false) }
  var pendingFileCallback by remember { mutableStateOf<ValueCallback<Array<Uri>>?>(null) }
  var activeBridgeRef by remember { mutableStateOf<FFmpegBridge?>(null) }

  val fileChooserLauncher =
    rememberLauncherForActivityResult(ActivityResultContracts.StartActivityForResult()) { result ->
      val callback = pendingFileCallback
      pendingFileCallback = null
      if (callback == null) return@rememberLauncherForActivityResult

      if (result.resultCode != Activity.RESULT_OK || result.data == null) {
        callback.onReceiveValue(null)
        return@rememberLauncherForActivityResult
      }

      val data = result.data!!
      val uris = mutableListOf<Uri>()
      val clipData = data.clipData
      if (clipData != null && clipData.itemCount > 0) {
        for (i in 0 until clipData.itemCount) {
          clipData.getItemAt(i)?.uri?.let { uri ->
            activeBridgeRef?.registerPickedUri(uri)
            uris.add(uri)
          }
        }
      } else {
        data.data?.let { uri ->
          activeBridgeRef?.registerPickedUri(uri)
          uris.add(uri)
        }
      }
      callback.onReceiveValue(if (uris.isEmpty()) null else uris.toTypedArray())
    }

  BackHandler(enabled = canGoBack) { webViewRef?.goBack() }

  DisposableEffect(Unit) {
    onDispose {
      pendingFileCallback?.onReceiveValue(null)
      pendingFileCallback = null
      activeBridgeRef?.attachWebView(null)
      activeBridgeRef = null
      webViewRef?.destroy()
      webViewRef = null
    }
  }

  AndroidView(
    modifier = modifier.background(Color(0xFF0B0F17)),
    factory = { context ->
      val ffmpegBridge = FFmpegBridge(context).also { activeBridgeRef = it }
      WebView(context).apply {
        ffmpegBridge.attachWebView(this)
        setBackgroundColor(android.graphics.Color.parseColor("#0B0F17"))
        isHorizontalScrollBarEnabled = false
        settings.apply {
          javaScriptEnabled = true
          domStorageEnabled = true
          useWideViewPort = true
          loadWithOverviewMode = true
          allowFileAccess = true
          allowContentAccess = true
          allowFileAccessFromFileURLs = false
          allowUniversalAccessFromFileURLs = false
          mediaPlaybackRequiresUserGesture = false
          mixedContentMode = WebSettings.MIXED_CONTENT_NEVER_ALLOW
        }

        addJavascriptInterface(
          TrialLicenseBridge(
            context,
            ownerSecretOverride = BuildConfig.OWNER_LICENSE_SECRET.ifBlank { null },
          ),
          "AndroidTrialLicenseBridge",
        )
        addJavascriptInterface(ffmpegBridge, "AndroidNativeCapabilities")
        addJavascriptInterface(ffmpegBridge, "AndroidFFmpegBridge")

        webViewClient =
          object : WebViewClient() {
            override fun shouldOverrideUrlLoading(
              view: WebView?,
              request: WebResourceRequest?,
            ): Boolean {
              if (request?.isForMainFrame != true) return false
              val url = request.url?.toString() ?: return false
              return !url.startsWith("file:///android_asset/")
            }

            override fun onPageFinished(view: WebView?, url: String?) {
              canGoBack = view?.canGoBack() == true
            }
          }

        webChromeClient =
          object : WebChromeClient() {
            override fun onShowFileChooser(
              webView: WebView?,
              filePathCallback: ValueCallback<Array<Uri>>?,
              fileChooserParams: FileChooserParams?,
            ): Boolean {
              pendingFileCallback?.onReceiveValue(null)
              pendingFileCallback = filePathCallback

              val acceptTypes =
                fileChooserParams
                  ?.acceptTypes
                  ?.map { it.trim() }
                  ?.filter { it.isNotEmpty() }
                  .orEmpty()

              val intent =
                Intent(Intent.ACTION_OPEN_DOCUMENT).apply {
                  addCategory(Intent.CATEGORY_OPENABLE)
                  type = if (acceptTypes.size == 1) acceptTypes.first() else "*/*"
                  if (acceptTypes.size > 1) {
                    putExtra(Intent.EXTRA_MIME_TYPES, acceptTypes.toTypedArray())
                  }
                }

              return try {
                fileChooserLauncher.launch(intent)
                true
              } catch (_: Exception) {
                pendingFileCallback?.onReceiveValue(null)
                pendingFileCallback = null
                false
              }
            }
          }

        loadUrl("file:///android_asset/www/index.html")
        webViewRef = this
      }
    },
    update = { webView ->
      webViewRef = webView
      canGoBack = webView.canGoBack()
    },
  )
}
