package com.example

import android.app.ActivityManager
import android.content.Context
import android.media.MediaMetadataRetriever
import android.net.Uri
import android.os.Build
import android.os.Environment
import android.os.Handler
import android.os.Looper
import android.provider.OpenableColumns
import android.webkit.JavascriptInterface
import android.webkit.WebView
import java.io.BufferedReader
import java.io.File
import java.io.FileOutputStream
import java.io.InputStreamReader
import java.lang.reflect.InvocationHandler
import java.lang.reflect.Proxy
import java.util.Locale
import java.util.UUID
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.ExecutorService
import java.util.concurrent.Executors
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicLong
import java.util.concurrent.atomic.AtomicReference
import kotlin.math.abs
import kotlin.math.max
import kotlin.math.min
import kotlin.math.roundToInt
import org.json.JSONArray
import org.json.JSONObject

/**
 * Native Android media bridge for TRICK A4IF COPYRIGHT REMOVER.
 *
 * - Reports honest hardware tier & native FFmpeg availability via [getCapabilitiesJson].
 * - Resolves real `content://` URIs picked by the user and inspects metadata with [MediaMetadataRetriever].
 * - Executes real FFmpeg filter graphs via FFmpegKit AAR (reflection) or bundled `libffmpeg.so` native
 *   executable, streaming real 0.0%-100.0% progress and stderr logs to the WebView UI.
 * - Never fabricates progress timers, mock outputs, or simulated completion when no native FFmpeg engine exists.
 */
class FFmpegBridge(private val context: Context) {

  private enum class EngineKind(val id: String) {
    NONE("none"),
    FFMPEG_KIT_AAR("ffmpeg_kit_aar"),
    NATIVE_BINARY("native_binary"),
  }

  private data class EngineDetection(
    val kind: EngineKind,
    val linked: Boolean,
    val pathOrClass: String?,
  )

  private data class MediaInspection(
    val path: String,
    val durationMs: Long,
    val width: Int,
    val height: Int,
    val hasAudio: Boolean,
  )

  private val mainHandler = Handler(Looper.getMainLooper())
  private val executor: ExecutorService = Executors.newSingleThreadExecutor()
  private val webViewRef = AtomicReference<WebView?>(null)
  private val stagedUris = ConcurrentHashMap<String, Uri>()
  private val stagedFilesCache = ConcurrentHashMap<String, File>()

  private val jobRunning = AtomicBoolean(false)
  private val cancelRequested = AtomicBoolean(false)
  private val activeJobId = AtomicReference<String?>(null)
  private val activeProcess = AtomicReference<Process?>(null)
  private val activeFfmpegKitSessionId = AtomicLong(-1L)

  fun attachWebView(webView: WebView?) {
    webViewRef.set(webView)
  }

  fun registerPickedUri(uri: Uri) {
    var displayName = ""
    var sizeBytes = -1L
    try {
      context.contentResolver.query(
        uri,
        arrayOf(OpenableColumns.DISPLAY_NAME, OpenableColumns.SIZE),
        null,
        null,
        null,
      )?.use { cursor ->
        if (cursor.moveToFirst()) {
          val nameIdx = cursor.getColumnIndex(OpenableColumns.DISPLAY_NAME)
          val sizeIdx = cursor.getColumnIndex(OpenableColumns.SIZE)
          if (nameIdx >= 0) displayName = cursor.getString(nameIdx).orEmpty()
          if (sizeIdx >= 0 && !cursor.isNull(sizeIdx)) sizeBytes = cursor.getLong(sizeIdx)
        }
      }
    } catch (_: Exception) {
      // Fallback to URI last path segment below
    }

    if (displayName.isBlank()) {
      displayName = uri.lastPathSegment?.substringAfterLast('/')?.trim().orEmpty()
    }
    if (displayName.isNotBlank()) {
      stagedUris[displayName] = uri
      if (sizeBytes >= 0L) {
        stagedUris["$displayName|$sizeBytes"] = uri
      }
    }
    stagedUris[uri.toString()] = uri
  }

  private fun detectEngine(): EngineDetection {
    try {
      Class.forName("com.arthenica.ffmpegkit.FFmpegKit")
      return EngineDetection(
        kind = EngineKind.FFMPEG_KIT_AAR,
        linked = true,
        pathOrClass = "com.arthenica.ffmpegkit.FFmpegKit",
      )
    } catch (_: ClassNotFoundException) {
      // Check native binary next
    } catch (_: LinkageError) {
      // Check native binary next
    }

    val nativeDir = context.applicationInfo.nativeLibraryDir
    val candidates = listOfNotNull(
      if (!nativeDir.isNullOrBlank()) File(nativeDir, "libffmpeg.so") else null,
      if (!nativeDir.isNullOrBlank()) File(nativeDir, "ffmpeg") else null,
      File(context.filesDir, "bin/ffmpeg"),
    )
    for (file in candidates) {
      if (file.exists() && file.isFile && file.canExecute()) {
        return EngineDetection(
          kind = EngineKind.NATIVE_BINARY,
          linked = true,
          pathOrClass = file.absolutePath,
        )
      }
    }

    return EngineDetection(
      kind = EngineKind.NONE,
      linked = false,
      pathOrClass = null,
    )
  }

  @JavascriptInterface
  fun getCapabilitiesJson(): String {
    val am = context.getSystemService(Context.ACTIVITY_SERVICE) as? ActivityManager
    val memInfo = ActivityManager.MemoryInfo()
    am?.getMemoryInfo(memInfo)

    val totalRamMb = if (memInfo.totalMem > 0L) (memInfo.totalMem / (1024L * 1024L)).toInt() else 0
    val cpuCores = Runtime.getRuntime().availableProcessors().coerceAtLeast(1)
    val recommendedTier = when {
      totalRamMb in 1..4096 || cpuCores <= 4 -> "low"
      totalRamMb >= 10240 && cpuCores >= 8 -> "high"
      else -> "medium"
    }

    val engine = detectEngine()
    val msg = if (engine.linked) {
      "Native Android FFmpeg engine (${engine.kind.id}) detected at '${engine.pathOrClass}'."
    } else {
      "Native Android FFmpeg binary (libffmpeg.so) or FFmpegKit AAR is not bundled into this APK yet. " +
        "Place an FFmpegKit .aar under app/libs/ or executable libffmpeg.so under app/src/main/jniLibs/<abi>/ and rebuild."
    }

    return JSONObject()
      .put("nativeFFmpegLinked", engine.linked)
      .put("engineKind", engine.kind.id)
      .put("engineTarget", engine.pathOrClass ?: JSONObject.NULL)
      .put("totalRamMb", totalRamMb)
      .put("cpuCores", cpuCores)
      .put("recommendedTier", recommendedTier)
      .put("deviceModel", "${Build.MANUFACTURER} ${Build.MODEL}")
      .put("androidSdk", Build.VERSION.SDK_INT)
      .put("supportedAbis", JSONArray(Build.SUPPORTED_ABIS.toList()))
      .put("message", msg)
      .toString()
  }

  @JavascriptInterface
  fun inspectMediaJson(fileDescriptorJson: String): String {
    return try {
      val obj = JSONObject(fileDescriptorJson)
      val file = resolveInputFile(obj, "media")
        ?: return JSONObject()
          .put("ok", false)
          .put("error", "Unable to resolve selected Android URI/file path.")
          .toString()
      val info = inspectMediaFile(file)
      JSONObject()
        .put("ok", true)
        .put("path", info.path)
        .put("durationMs", info.durationMs)
        .put("width", info.width)
        .put("height", info.height)
        .put("hasAudio", info.hasAudio)
        .toString()
    } catch (exc: Exception) {
      JSONObject()
        .put("ok", false)
        .put("error", exc.message ?: "Failed to inspect media.")
        .toString()
    }
  }

  @JavascriptInterface
  fun executeJob(payloadJson: String): String {
    val payload = try {
      JSONObject(payloadJson)
    } catch (exc: Exception) {
      return JSONObject()
        .put("accepted", false)
        .put("error", "Invalid job payload JSON: ${exc.message}")
        .toString()
    }

    if (!jobRunning.compareAndSet(false, true)) {
      return JSONObject()
        .put("accepted", false)
        .put("error", "Another native FFmpeg job is currently running.")
        .toString()
    }

    val engine = detectEngine()
    val jobId = "job_${UUID.randomUUID().toString().take(8)}"
    activeJobId.set(jobId)
    cancelRequested.set(false)

    if (!engine.linked) {
      jobRunning.set(false)
      activeJobId.set(null)
      val errMsg =
        "Native FFmpeg binary/library is not bundled in this APK (no FFmpegKit AAR or libffmpeg.so found). " +
          "Cannot execute on-device render; no mock output generated."
      emitJsEvent(
        JSONObject()
          .put("type", "complete")
          .put("jobId", jobId)
          .put("success", false)
          .put("nativeFFmpegLinked", false)
          .put("error", errMsg),
      )
      return JSONObject()
        .put("accepted", false)
        .put("jobId", jobId)
        .put("nativeFFmpegLinked", false)
        .put("error", errMsg)
        .toString()
    }

    executor.execute {
      runJobOnWorker(jobId, payload, engine)
    }

    return JSONObject()
      .put("accepted", true)
      .put("jobId", jobId)
      .put("nativeFFmpegLinked", true)
      .put("engineKind", engine.kind.id)
      .toString()
  }

  @JavascriptInterface
  fun cancelJob(): String {
    cancelRequested.set(true)
    val jobId = activeJobId.get()
    var cancelledSignal = false

    val proc = activeProcess.get()
    if (proc != null) {
      try {
        proc.destroyForcibly()
        cancelledSignal = true
      } catch (_: Exception) {
      }
    }

    val sessionId = activeFfmpegKitSessionId.get()
    if (sessionId > 0L) {
      try {
        val kitClass = Class.forName("com.arthenica.ffmpegkit.FFmpegKit")
        val cancelMethod = kitClass.getMethod("cancel", Long::class.javaPrimitiveType)
        cancelMethod.invoke(null, sessionId)
        cancelledSignal = true
      } catch (_: Exception) {
      }
    }

    return JSONObject()
      .put("requested", true)
      .put("jobId", jobId ?: JSONObject.NULL)
      .put("signalSent", cancelledSignal)
      .toString()
  }

  private fun runJobOnWorker(jobId: String, payload: JSONObject, engine: EngineDetection) {
    try {
      emitLog(jobId, "Resolving on-device input media...")
      val workflow = payload.optString("workflow", "movie_cut")
      val outDir = resolveOutputDir()
      val outName = sanitizeFilename(
        payload.optString("outputFilename", ""),
        defaultPrefix = workflow,
      )
      val outputFile = uniqueOutputFile(outDir, outName)

      val args = when (workflow) {
        "video_maker" -> buildVideoMakerArgs(jobId, payload, outputFile)
        "shorts" -> buildShortsArgs(jobId, payload, outputFile)
        "movie_cut" -> buildMovieCutArgs(jobId, payload, outputFile)
        else -> throw IllegalArgumentException("Unsupported workflow: $workflow")
      }

      val durationMs = estimateTargetDurationMs(payload, args)
      emitLog(jobId, "Engine=${engine.kind.id}, target=${outputFile.name}")

      val ok = when (engine.kind) {
        EngineKind.NATIVE_BINARY -> runNativeBinary(jobId, engine.pathOrClass!!, args, durationMs)
        EngineKind.FFMPEG_KIT_AAR -> runFFmpegKit(jobId, args, durationMs)
        EngineKind.NONE -> false
      }

      if (cancelRequested.get()) {
        outputFile.delete()
        emitComplete(jobId, false, null, "Render cancelled by user.", cancelled = true)
      } else if (ok && outputFile.exists() && outputFile.length() > 0L) {
        emitProgress(jobId, 100.0)
        emitComplete(jobId, true, outputFile.absolutePath, null, cancelled = false)
      } else {
        outputFile.delete()
        emitComplete(
          jobId,
          false,
          null,
          "Native FFmpeg did not produce a valid output file.",
          cancelled = false,
        )
      }
    } catch (exc: Exception) {
      emitLog(jobId, "[ERROR] ${exc.message ?: exc.javaClass.simpleName}")
      emitComplete(
        jobId,
        false,
        null,
        exc.message ?: "Native FFmpeg execution error.",
        cancelled = cancelRequested.get(),
      )
    } finally {
      activeProcess.set(null)
      activeFfmpegKitSessionId.set(-1L)
      activeJobId.set(null)
      jobRunning.set(false)
    }
  }

  // ------------------------------------------------------------------
  // Real FFmpeg Execution Backends (Binary Subprocess & FFmpegKit AAR)
  // ------------------------------------------------------------------

  private fun runNativeBinary(
    jobId: String,
    binaryPath: String,
    baseArgs: List<String>,
    durationMs: Long,
  ): Boolean {
    val cmd = mutableListOf(binaryPath)
    cmd.add("-hide_banner")
    cmd.add("-nostats")
    cmd.add("-progress")
    cmd.add("pipe:1")
    cmd.addAll(baseArgs)

    val pb = ProcessBuilder(cmd)
    pb.redirectErrorStream(true)
    val process = pb.start()
    activeProcess.set(process)

    val reader = BufferedReader(InputStreamReader(process.inputStream, Charsets.UTF_8))
    var line: String?
    var lastPct = -1.0
    while (reader.readLine().also { line = it } != null) {
      if (cancelRequested.get()) {
        process.destroyForcibly()
        break
      }
      val text = line!!.trim()
      if (text.startsWith("out_time_us=") || text.startsWith("out_time_ms=")) {
        val rawNum = text.substringAfter('=').toLongOrNull()
        if (rawNum != null && rawNum >= 0L && durationMs > 0L) {
          val curMs = if (text.startsWith("out_time_us=")) rawNum / 1000L else rawNum
          val pct = min(99.9, max(0.0, (curMs.toDouble() / durationMs.toDouble()) * 100.0))
          if (pct - lastPct >= 0.5) {
            lastPct = pct
            emitProgress(jobId, pct)
          }
        }
      } else if (text.isNotEmpty() && !text.startsWith("frame=") && !text.startsWith("fps=") &&
        !text.startsWith("bitrate=") && !text.startsWith("total_size=") && !text.startsWith("progress=")
      ) {
        val msFromClock = parseClockTimestampMs(text)
        if (msFromClock != null && durationMs > 0L) {
          val pct = min(99.9, max(0.0, (msFromClock.toDouble() / durationMs.toDouble()) * 100.0))
          if (pct - lastPct >= 0.5) {
            lastPct = pct
            emitProgress(jobId, pct)
          }
        } else {
          emitLog(jobId, text)
        }
      }
    }

    val exitCode = process.waitFor()
    return exitCode == 0 && !cancelRequested.get()
  }

  private fun runFFmpegKit(
    jobId: String,
    args: List<String>,
    durationMs: Long,
  ): Boolean {
    val kitClass = Class.forName("com.arthenica.ffmpegkit.FFmpegKit")
    val statsCallbackClass = Class.forName("com.arthenica.ffmpegkit.StatisticsCallback")
    val logCallbackClass = Class.forName("com.arthenica.ffmpegkit.LogCallback")
    val executeCallbackClass = Class.forName("com.arthenica.ffmpegkit.FFmpegSessionCompleteCallback")
    val returnCodeClass = Class.forName("com.arthenica.ffmpegkit.ReturnCode")

    val doneLatch = java.util.concurrent.CountDownLatch(1)
    val successFlag = AtomicBoolean(false)
    var lastPct = -1.0

    val statsProxy = Proxy.newProxyInstance(
      statsCallbackClass.classLoader,
      arrayOf(statsCallbackClass),
      InvocationHandler { _, method, mArgs ->
        if (method.name == "apply" && mArgs != null && mArgs.isNotEmpty()) {
          val stats = mArgs[0]
          val timeVal = stats.javaClass.getMethod("getTime").invoke(stats) as? Number
          val curMs = timeVal?.toDouble() ?: 0.0
          if (durationMs > 0L && curMs >= 0.0) {
            val pct = min(99.9, max(0.0, (curMs / durationMs.toDouble()) * 100.0))
            if (pct - lastPct >= 0.5) {
              lastPct = pct
              emitProgress(jobId, pct)
            }
          }
        }
        null
      },
    )

    val logProxy = Proxy.newProxyInstance(
      logCallbackClass.classLoader,
      arrayOf(logCallbackClass),
      InvocationHandler { _, method, mArgs ->
        if (method.name == "apply" && mArgs != null && mArgs.isNotEmpty()) {
          val logObj = mArgs[0]
          val msg = (logObj.javaClass.getMethod("getMessage").invoke(logObj) as? String)?.trim()
          if (!msg.isNullOrEmpty() && !msg.startsWith("frame=")) {
            emitLog(jobId, msg)
          }
        }
        null
      },
    )

    val completeProxy = Proxy.newProxyInstance(
      executeCallbackClass.classLoader,
      arrayOf(executeCallbackClass),
      InvocationHandler { _, method, mArgs ->
        if (method.name == "apply" && mArgs != null && mArgs.isNotEmpty()) {
          try {
            val session = mArgs[0]
            val rc = session.javaClass.getMethod("getReturnCode").invoke(session)
            val isSuccessMethod = returnCodeClass.getMethod("isSuccess", returnCodeClass)
            val ok = (isSuccessMethod.invoke(null, rc) as? Boolean) == true
            successFlag.set(ok)
          } finally {
            doneLatch.countDown()
          }
        }
        null
      },
    )

    val execAsyncWithArgs = kitClass.getMethod(
      "executeWithArgumentsAsync",
      Array<String>::class.java,
      executeCallbackClass,
      logCallbackClass,
      statsCallbackClass,
    )
    val sessionObj = execAsyncWithArgs.invoke(
      null,
      args.toTypedArray(),
      completeProxy,
      logProxy,
      statsProxy,
    )
    val sid = (sessionObj?.javaClass?.getMethod("getSessionId")?.invoke(sessionObj) as? Number)?.toLong() ?: -1L
    activeFfmpegKitSessionId.set(sid)

    doneLatch.await()
    return successFlag.get() && !cancelRequested.get()
  }

  // ------------------------------------------------------------------
  // FFmpeg Filter Graph & Command Builders (Hardware Tier Aware)
  // ------------------------------------------------------------------

  private fun tierEncodingArgs(payload: JSONObject): Triple<List<String>, Int, Double> {
    val tier = payload.optString("performanceTier", "medium").lowercase(Locale.US)
    return when (tier) {
      "low" -> Triple(
        listOf("-c:v", "libx264", "-preset", "ultrafast", "-crf", "26", "-threads", "2", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "96k"),
        720,
        1.12,
      )
      "high" -> Triple(
        listOf("-c:v", "libx264", "-preset", "medium", "-crf", "18", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k"),
        2160,
        1.25,
      )
      else -> Triple(
        listOf("-c:v", "libx264", "-preset", "veryfast", "-crf", "22", "-threads", "4", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k"),
        1080,
        1.25,
      )
    }
  }

  private fun buildVideoMakerArgs(jobId: String, payload: JSONObject, outputFile: File): List<String> {
    val mainObj = payload.optJSONObject("mainVideo")
      ?: throw IllegalArgumentException("mainVideo descriptor is required.")
    val mainFile = resolveInputFile(mainObj, "vm_main")
      ?: throw IllegalArgumentException("Could not open Main Video from device URI.")
    val mainMeta = inspectMediaFile(mainFile)
    val (encArgs, maxShortEdge, _) = tierEncodingArgs(payload)

    val personalFile = payload.optJSONObject("personalVideo")?.let { resolveInputFile(it, "vm_personal") }
    val outW = makeEven(if (mainMeta.width > 0) min(mainMeta.width, maxShortEdge * 16 / 9) else 1280)
    val outH = makeEven(if (mainMeta.height > 0) min(mainMeta.height, maxShortEdge) else 720)

    val args = mutableListOf("-y", "-i", mainFile.absolutePath)
    val filters = mutableListOf<String>()
    filters.add(
      "[0:v]scale=w=$outW:h=$outH:force_original_aspect_ratio=decrease," +
        "pad=$outW:$outH:(ow-iw)/2:(oh-ih)/2:color=#0B0F17,setsar=1[v_main]",
    )
    var lastV = "v_main"

    if (personalFile != null) {
      args.addAll(listOf("-i", personalFile.absolutePath))
      val pScale = clampDouble(payload.optDouble("personalScale", 0.28), 0.12, 0.55)
      val pipW = makeEven((outW * pScale).roundToInt())
      val posExpr = overlayPositionExpr(payload.optString("personalPosition", "bottom_right"))
      val pStart = max(0.0, payload.optDouble("personalStartSec", 0.0))
      filters.add("[1:v]scale=$pipW:-2,setpts=PTS-STARTPTS+$pStart/TB[v_pip]")
      filters.add("[$lastV][v_pip]overlay=$posExpr:eof_action=pass[v_ovr]")
      lastV = "v_ovr"
    }

    val frameText = payload.optString("frameText", "").trim()
    if (frameText.isNotEmpty()) {
      val safeTxt = escapeDrawtext(frameText)
      val yExpr = if (payload.optString("frameTextPosition", "top") == "bottom") "h-th-28" else "24"
      filters.add(
        "[$lastV]drawtext=text='$safeTxt':fontcolor=white:fontsize=28:box=1:boxcolor=black@0.6:boxborderw=10:x=(w-text_w)/2:y=$yExpr[v_txt]",
      )
      lastV = "v_txt"
    }

    filters.add("[$lastV]format=yuv420p[v_out]")
    var aMap = "0:a?"
    if (personalFile != null && payload.optBoolean("personalAudioMix", false)) {
      val pMeta = inspectMediaFile(personalFile)
      if (mainMeta.hasAudio && pMeta.hasAudio) {
        filters.add("[0:a]aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo[a0]")
        filters.add("[1:a]aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo[a1]")
        filters.add("[a0][a1]amix=inputs=2:duration=first:dropout_transition=2[a_out]")
        aMap = "[a_out]"
      }
    }

    args.addAll(listOf("-filter_complex", filters.joinToString(";"), "-map", "[v_out]", "-map", aMap))
    args.addAll(encArgs)
    args.addAll(listOf("-movflags", "+faststart", outputFile.absolutePath))
    emitLog(jobId, "Video Maker filter graph prepared (${outW}x${outH}).")
    return args
  }

  private fun buildShortsArgs(jobId: String, payload: JSONObject, outputFile: File): List<String> {
    val inObj = payload.optJSONObject("inputVideo")
      ?: throw IllegalArgumentException("inputVideo descriptor is required for SHORTS.")
    val inFile = resolveInputFile(inObj, "sh_in")
      ?: throw IllegalArgumentException("Could not open SHORTS source video from device URI.")
    val inMeta = inspectMediaFile(inFile)
    val (encArgs, _, _) = tierEncodingArgs(payload)

    val tw = makeEven(max(360, payload.optInt("targetWidth", 720)))
    val th = makeEven(max(640, payload.optInt("targetHeight", 1280)))
    val style = payload.optString("framingStyle", "crop")
    val cropMode = payload.optString("cropMode", "AUTO").uppercase(Locale.US)
    val xRatio = if (cropMode == "MANUAL") clampDouble(payload.optDouble("xOffsetRatio", 0.5), 0.0, 1.0) else 0.5
    val yRatio = if (cropMode == "MANUAL") clampDouble(payload.optDouble("yOffsetRatio", 0.5), 0.0, 1.0) else 0.5

    val args = mutableListOf("-y", "-i", inFile.absolutePath)
    val filters = mutableListOf<String>()

    var vLabel = "v_framed"
    if (style == "blur_pillar") {
      filters.add("[0:v]scale=$tw:$th:force_original_aspect_ratio=increase,crop=$tw:$th,boxblur=20:1[v_bg]")
      filters.add("[0:v]scale=$tw:$th:force_original_aspect_ratio=decrease,setsar=1[v_fg]")
      filters.add("[v_bg][v_fg]overlay=(W-w)/2:(H-h)/2[v_framed]")
    } else {
      filters.add(
        "[0:v]scale=$tw:$th:force_original_aspect_ratio=increase," +
          "crop=$tw:$th:(iw-ow)*$xRatio:(ih-oh)*$yRatio,setsar=1[v_framed]",
      )
    }

    val caption = payload.optString("captionText", "").trim()
    if (caption.isNotEmpty()) {
      val safeTxt = escapeDrawtext(caption)
      val yExpr = when (payload.optString("captionPosition", "bottom")) {
        "top" -> "48"
        "center" -> "(h-text_h)/2"
        else -> "h-th-72"
      }
      filters.add(
        "[$vLabel]drawtext=text='$safeTxt':fontcolor=white:fontsize=34:box=1:boxcolor=black@0.65:boxborderw=12:x=(w-text_w)/2:y=$yExpr[v_cap]",
      )
      vLabel = "v_cap"
    }
    filters.add("[$vLabel]format=yuv420p[v_out]")

    val voiceClean = clampDouble(payload.optDouble("voiceCleanStrength", 0.0), 0.0, 1.0)
    val loudnorm = payload.optBoolean("loudnessNormalize", false)
    val voiceGainDb = clampDouble(payload.optDouble("voiceGainDb", 0.0), -24.0, 18.0)
    val bgmFile = payload.optJSONObject("bgmAudio")?.let { resolveInputFile(it, "sh_bgm") }

    var aMap = "0:a?"
    if (inMeta.hasAudio) {
      val vDsp = mutableListOf("aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo")
      if (voiceClean > 0.01) {
        val hp = 85 + (voiceClean * 55).roundToInt()
        val nr = 8 + (voiceClean * 16).roundToInt()
        vDsp.add("highpass=f=$hp")
        vDsp.add("lowpass=f=8500")
        vDsp.add("afftdn=nr=$nr:nf=-25")
      }
      if (loudnorm) {
        vDsp.add("loudnorm=I=-16:TP=-1.5:LRA=11")
      }
      if (abs(voiceGainDb) > 0.1) {
        vDsp.add("volume=${String.format(Locale.US, "%.1f", voiceGainDb)}dB")
      }

      if (bgmFile != null) {
        val bgmMeta = inspectMediaFile(bgmFile)
        if (bgmMeta.hasAudio) {
          args.addAll(listOf("-stream_loop", "-1", "-i", bgmFile.absolutePath))
          val bgmGain = clampDouble(payload.optDouble("bgmGainDb", -12.0), -36.0, 12.0)
          filters.add("[0:a]${vDsp.joinToString(",")}[v_aud]")
          filters.add(
            "[1:a]aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo," +
              "volume=${String.format(Locale.US, "%.1f", bgmGain)}dB[bgm_aud]",
          )
          if (payload.optBoolean("bgmDucking", true)) {
            filters.add("[bgm_aud][v_aud]sidechaincompress=threshold=0.03:ratio=4:attack=20:release=250[bgm_duck]")
            filters.add("[v_aud][bgm_duck]amix=inputs=2:duration=first:dropout_transition=2[a_out]")
          } else {
            filters.add("[v_aud][bgm_aud]amix=inputs=2:duration=first:dropout_transition=2[a_out]")
          }
          aMap = "[a_out]"
        } else {
          filters.add("[0:a]${vDsp.joinToString(",")}[a_out]")
          aMap = "[a_out]"
        }
      } else {
        filters.add("[0:a]${vDsp.joinToString(",")}[a_out]")
        aMap = "[a_out]"
      }
    }

    args.addAll(listOf("-filter_complex", filters.joinToString(";"), "-map", "[v_out]", "-map", aMap))
    args.addAll(encArgs)
    args.addAll(listOf("-movflags", "+faststart", outputFile.absolutePath))
    emitLog(jobId, "SHORTS filter graph prepared (${tw}x${th}, mode=$cropMode).")
    return args
  }

  private fun buildMovieCutArgs(jobId: String, payload: JSONObject, outputFile: File): List<String> {
    val inObj = payload.optJSONObject("inputVideo")
      ?: throw IllegalArgumentException("inputVideo descriptor is required for MOVIE CUT.")
    val inFile = resolveInputFile(inObj, "mc_in")
      ?: throw IllegalArgumentException("Could not open MOVIE CUT input video from device URI.")
    val inMeta = inspectMediaFile(inFile)
    val (encArgs, maxShortEdge, maxZoomCap) = tierEncodingArgs(payload)

    val trimStart = max(0.0, payload.optDouble("trimStartSec", 0.0))
    val trimEnd = payload.optDouble("trimEndSec", 0.0)
    val args = mutableListOf("-y")
    if (trimStart > 0.01) {
      args.addAll(listOf("-ss", String.format(Locale.US, "%.3f", trimStart)))
    }
    args.addAll(listOf("-i", inFile.absolutePath))
    if (trimEnd > trimStart + 0.1) {
      args.addAll(listOf("-t", String.format(Locale.US, "%.3f", trimEnd - trimStart)))
    }

    val vSteps = mutableListOf<String>()
    val manualCrop = payload.optJSONObject("manualCrop")
    if (payload.optString("cropMode", "AUTO").equals("MANUAL", ignoreCase = true) && manualCrop != null) {
      val xr = clampDouble(manualCrop.optDouble("xRatio", 0.0), 0.0, 0.9)
      val yr = clampDouble(manualCrop.optDouble("yRatio", 0.0), 0.0, 0.9)
      val wr = clampDouble(manualCrop.optDouble("widthRatio", 1.0), 0.1, 1.0 - xr)
      val hr = clampDouble(manualCrop.optDouble("heightRatio", 1.0), 0.1, 1.0 - yr)
      vSteps.add(
        String.format(
          Locale.US,
          "crop=w=trunc(iw*%.4f/2)*2:h=trunc(ih*%.4f/2)*2:x=trunc(iw*%.4f/2)*2:y=trunc(ih*%.4f/2)*2",
          wr,
          hr,
          xr,
          yr,
        ),
      )
    }

    if (payload.optBoolean("mirror", false)) {
      vSteps.add("hflip")
    }
    val flipEvery = payload.optDouble("flipEverySec", 0.0)
    if (flipEvery >= 0.5) {
      vSteps.add("hflip:enable='mod(floor(t/${String.format(Locale.US, "%.2f", flipEvery)}),2)'")
    }

    val srcW = if (inMeta.width > 0) min(inMeta.width, maxShortEdge * 16 / 9) else 1280
    val srcH = if (inMeta.height > 0) min(inMeta.height, maxShortEdge) else 720
    val outW = makeEven(srcW)
    val outH = makeEven(srcH)
    if (payload.optString("fitMode", "Fit - no stretch") == "Fit") {
      vSteps.add("scale=$outW:$outH,setsar=1")
    } else {
      vSteps.add("scale=$outW:$outH:force_original_aspect_ratio=decrease,pad=$outW:$outH:(ow-iw)/2:(oh-ih)/2,setsar=1")
    }

    val subtleZoom = clampDouble(payload.optDouble("subtleZoom", 1.0), 1.0, maxZoomCap)
    if (subtleZoom > 1.005) {
      val zw = makeEven((outW * subtleZoom).roundToInt())
      val zh = makeEven((outH * subtleZoom).roundToInt())
      vSteps.add("scale=$zw:$zh:flags=bilinear,crop=$outW:$outH:(iw-ow)/2:(ih-oh)/2")
    }

    val cg = payload.optJSONObject("colourGrading")
    if (cg != null) {
      val b = clampDouble(cg.optDouble("brightness", 0.0), -1.0, 1.0)
      val c = clampDouble(cg.optDouble("contrast", 1.0), 0.0, 3.0)
      val s = clampDouble(cg.optDouble("saturation", 1.0), 0.0, 3.0)
      val g = clampDouble(cg.optDouble("gamma", 1.0), 0.1, 5.0)
      val h = clampDouble(cg.optDouble("hue", 0.0), -180.0, 180.0)
      val t = clampDouble(cg.optDouble("temperature", 0.0), -1.0, 1.0)
      if (abs(b) > 0.01 || abs(c - 1.0) > 0.01 || abs(s - 1.0) > 0.01 || abs(g - 1.0) > 0.01) {
        vSteps.add(String.format(Locale.US, "eq=brightness=%.2f:contrast=%.2f:saturation=%.2f:gamma=%.2f", b, c, s, g))
      }
      if (abs(h) > 0.5) {
        vSteps.add(String.format(Locale.US, "hue=h=%.1f", h))
      }
      if (abs(t) > 0.02) {
        val rs = clampDouble(t * 0.18, -0.3, 0.3)
        val bs = clampDouble(-t * 0.18, -0.3, 0.3)
        vSteps.add(String.format(Locale.US, "colorbalance=rs=%.2f:bs=%.2f", rs, bs))
      }
    }

    val filters = mutableListOf("[0:v]${vSteps.joinToString(",")}[v_base]")
    var lastV = "v_base"

    val personalFile = payload.optJSONObject("personalVideo")?.let { resolveInputFile(it, "mc_personal") }
    if (personalFile != null) {
      args.addAll(listOf("-i", personalFile.absolutePath))
      val pScale = clampDouble(payload.optDouble("personalScale", 0.28), 0.12, 0.55)
      val pipW = makeEven((outW * pScale).roundToInt())
      val posExpr = overlayPositionExpr(payload.optString("personalPosition", "bottom_right"))
      val pStart = max(0.0, payload.optDouble("personalStartSec", 0.0))
      filters.add("[1:v]scale=$pipW:-2,setpts=PTS-STARTPTS+$pStart/TB[v_pip]")
      filters.add("[$lastV][v_pip]overlay=$posExpr:eof_action=pass[v_ovr]")
      lastV = "v_ovr"
    }
    filters.add("[$lastV]format=yuv420p[v_out]")

    var aMap = "0:a?"
    if (inMeta.hasAudio) {
      val aSteps = mutableListOf<String>()
      val aiVoiceCut = payload.optBoolean("aiVoiceCut", false)
      val bgmRemover = payload.optBoolean("backgroundMusicRemover", false)
      val strength = clampDouble(payload.optDouble("voiceClearStrength", 0.5), 0.0, 1.0)
      val nrMode = payload.optString("noiseReductionMode", "balanced").lowercase(Locale.US)
      val loudnorm = payload.optBoolean("loudnessNormalize", false)

      if (aiVoiceCut) {
        aSteps.add("pan=stereo|c0=c0-0.85*c1|c1=c1-0.85*c0")
      }
      aSteps.add("aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo")
      if (bgmRemover) {
        val hp = 120 + (strength * 90).roundToInt()
        val lp = 7200 - (strength * 1500).roundToInt()
        aSteps.add("highpass=f=$hp")
        aSteps.add("lowpass=f=$lp")
      }
      when (nrMode) {
        "gentle" -> aSteps.add("afftdn=nr=8:nf=-28")
        "balanced" -> aSteps.add("afftdn=nr=14:nf=-25")
        "aggressive" -> aSteps.add("afftdn=nr=22:nf=-22")
      }
      if (loudnorm) {
        aSteps.add("loudnorm=I=-16:TP=-1.5:LRA=11")
      }

      if (personalFile != null && payload.optBoolean("personalAudioMix", false)) {
        val pMeta = inspectMediaFile(personalFile)
        if (pMeta.hasAudio) {
          filters.add("[0:a]${aSteps.joinToString(",")}[a_main]")
          filters.add("[1:a]aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo[a_pip]")
          filters.add("[a_main][a_pip]amix=inputs=2:duration=first:dropout_transition=2[a_out]")
        } else {
          filters.add("[0:a]${aSteps.joinToString(",")}[a_out]")
        }
      } else {
        filters.add("[0:a]${aSteps.joinToString(",")}[a_out]")
      }
      aMap = "[a_out]"
    }

    args.addAll(listOf("-filter_complex", filters.joinToString(";"), "-map", "[v_out]", "-map", aMap))
    args.addAll(encArgs)
    args.addAll(listOf("-movflags", "+faststart", outputFile.absolutePath))
    emitLog(jobId, "MOVIE CUT filter graph prepared (${outW}x${outH}, zoom=${String.format(Locale.US, "%.2f", subtleZoom)}x).")
    return args
  }

  // ------------------------------------------------------------------
  // File Resolution, Metadata & WebView Event Emitters
  // ------------------------------------------------------------------

  private fun resolveInputFile(desc: JSONObject, tag: String): File? {
    val uriStr = desc.optString("uri", "").trim()
    val name = desc.optString("name", "").trim()
    val size = desc.optLong("sizeBytes", -1L)

    val directFile = if (uriStr.startsWith("/") || uriStr.startsWith("file://")) {
      val path = if (uriStr.startsWith("file://")) Uri.parse(uriStr).path else uriStr
      path?.let { File(it) }?.takeIf { it.exists() && it.isFile }
    } else null
    if (directFile != null) return directFile

    val cacheKey = "$tag|$name|$size|$uriStr"
    stagedFilesCache[cacheKey]?.takeIf { it.exists() && it.length() > 0L }?.let { return it }

    val resolvedUri = when {
      uriStr.startsWith("content://") -> Uri.parse(uriStr)
      name.isNotEmpty() && size >= 0L -> stagedUris["$name|$size"] ?: stagedUris[name]
      name.isNotEmpty() -> stagedUris[name]
      else -> null
    } ?: return null

    val stageDir = File(context.cacheDir, "ffmpeg_inputs").apply { mkdirs() }
    val safeName = sanitizeFilename(name, defaultPrefix = tag)
    val stagedFile = File(stageDir, "${System.currentTimeMillis()}_$safeName")
    context.contentResolver.openInputStream(resolvedUri)?.use { input ->
      FileOutputStream(stagedFile).use { output ->
        input.copyTo(output, bufferSize = 64 * 1024)
      }
    } ?: return null

    if (!stagedFile.exists() || stagedFile.length() <= 0L) {
      stagedFile.delete()
      return null
    }
    stagedFilesCache[cacheKey] = stagedFile
    return stagedFile
  }

  private fun inspectMediaFile(file: File): MediaInspection {
    val retriever = MediaMetadataRetriever()
    return try {
      retriever.setDataSource(file.absolutePath)
      val durMs = retriever.extractMetadata(MediaMetadataRetriever.METADATA_KEY_DURATION)?.toLongOrNull() ?: 0L
      val w = retriever.extractMetadata(MediaMetadataRetriever.METADATA_KEY_VIDEO_WIDTH)?.toIntOrNull() ?: 0
      val h = retriever.extractMetadata(MediaMetadataRetriever.METADATA_KEY_VIDEO_HEIGHT)?.toIntOrNull() ?: 0
      val hasAudio = retriever.extractMetadata(MediaMetadataRetriever.METADATA_KEY_HAS_AUDIO)
        ?.equals("yes", ignoreCase = true) ?: true
      MediaInspection(file.absolutePath, durMs, w, h, hasAudio)
    } catch (_: Exception) {
      MediaInspection(file.absolutePath, 0L, 0, 0, true)
    } finally {
      try {
        retriever.release()
      } catch (_: Exception) {
      }
    }
  }

  private fun estimateTargetDurationMs(payload: JSONObject, args: List<String>): Long {
    val workflow = payload.optString("workflow", "")
    if (workflow == "movie_cut") {
      val s = max(0.0, payload.optDouble("trimStartSec", 0.0))
      val e = payload.optDouble("trimEndSec", 0.0)
      if (e > s + 0.1) return ((e - s) * 1000.0).toLong()
    }
    val inKey = if (workflow == "video_maker") "mainVideo" else "inputVideo"
    val file = payload.optJSONObject(inKey)?.let { resolveInputFile(it, "dur") }
    if (file != null) {
      return inspectMediaFile(file).durationMs
    }
    val tIdx = args.indexOf("-t")
    if (tIdx >= 0 && tIdx + 1 < args.size) {
      val sec = args[tIdx + 1].toDoubleOrNull()
      if (sec != null && sec > 0.0) return (sec * 1000.0).toLong()
    }
    return 0L
  }

  private fun resolveOutputDir(): File {
    val movies = context.getExternalFilesDir(Environment.DIRECTORY_MOVIES)
    val base = movies ?: File(context.filesDir, "outputs")
    if (!base.exists()) base.mkdirs()
    return base
  }

  private fun uniqueOutputFile(dir: File, filename: String): File {
    var candidate = File(dir, filename)
    if (!candidate.exists()) return candidate
    val stem = filename.substringBeforeLast('.')
    val ext = filename.substringAfterLast('.', "mp4")
    var idx = 1
    while (candidate.exists()) {
      candidate = File(dir, "${stem}_$idx.$ext")
      idx += 1
    }
    return candidate
  }

  private fun sanitizeFilename(raw: String, defaultPrefix: String): String {
    val cleaned = raw.trim().replace(Regex("[^A-Za-z0-9._-]"), "_")
    val base = if (cleaned.isNotEmpty()) cleaned else "${defaultPrefix}_${System.currentTimeMillis() / 1000}.mp4"
    return if (base.lowercase(Locale.US).endsWith(".mp4")) base else "$base.mp4"
  }

  private fun overlayPositionExpr(pos: String): String {
    return when (pos.lowercase(Locale.US)) {
      "top_left" -> "20:20"
      "top_right" -> "W-w-20:20"
      "bottom_left" -> "20:H-h-20"
      "center" -> "(W-w)/2:(H-h)/2"
      else -> "W-w-20:H-h-20"
    }
  }

  private fun escapeDrawtext(txt: String): String {
    return txt.replace("\\", "\\\\")
      .replace(":", "\\:")
      .replace("'", "\\'")
      .replace("%", "\\%")
  }

  private fun parseClockTimestampMs(line: String): Long? {
    val match = Regex("time=(\\d{2}):(\\d{2}):(\\d{2})\\.(\\d{2})").find(line) ?: return null
    val h = match.groupValues[1].toLongOrNull() ?: return null
    val m = match.groupValues[2].toLongOrNull() ?: return null
    val s = match.groupValues[3].toLongOrNull() ?: return null
    val cs = match.groupValues[4].toLongOrNull() ?: return null
    return ((h * 3600L) + (m * 60L) + s) * 1000L + (cs * 10L)
  }

  private fun makeEven(value: Int): Int {
    val clamped = max(2, value)
    return if (clamped % 2 == 0) clamped else clamped - 1
  }

  private fun clampDouble(v: Double, low: Double, high: Double): Double {
    if (v.isNaN() || v.isInfinite()) return low
    return max(low, min(high, v))
  }

  private fun emitProgress(jobId: String, percent: Double) {
    emitJsEvent(
      JSONObject()
        .put("type", "progress")
        .put("jobId", jobId)
        .put("percent", (percent * 10.0).roundToInt() / 10.0),
    )
  }

  private fun emitLog(jobId: String, line: String) {
    emitJsEvent(
      JSONObject()
        .put("type", "log")
        .put("jobId", jobId)
        .put("line", line),
    )
  }

  private fun emitComplete(
    jobId: String,
    success: Boolean,
    outputPath: String?,
    error: String?,
    cancelled: Boolean,
  ) {
    emitJsEvent(
      JSONObject()
        .put("type", "complete")
        .put("jobId", jobId)
        .put("success", success)
        .put("outputPath", outputPath ?: JSONObject.NULL)
        .put("error", error ?: JSONObject.NULL)
        .put("cancelled", cancelled),
    )
  }

  private fun emitJsEvent(payload: JSONObject) {
    val wv = webViewRef.get() ?: return
    val jsonLiteral = JSONObject.quote(payload.toString())
    mainHandler.post {
      wv.evaluateJavascript(
        "if (window.__ta4ifNativeEvent) { window.__ta4ifNativeEvent(JSON.parse($jsonLiteral)); }",
        null,
      )
    }
  }
}
