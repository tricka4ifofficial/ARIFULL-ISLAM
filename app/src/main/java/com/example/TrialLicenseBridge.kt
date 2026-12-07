package com.example

import android.annotation.SuppressLint
import android.content.Context
import android.os.Build
import android.provider.Settings
import android.util.Base64
import android.webkit.JavascriptInterface
import java.security.MessageDigest
import java.util.Locale
import javax.crypto.Mac
import javax.crypto.spec.SecretKeySpec
import org.json.JSONObject

/**
 * Native Android WebView bridge performing real HMAC-SHA256 verification for
 * owner-issued TA4IF1.<payload>.<signature> license keys matching trial_license_engine.py.
 */
class TrialLicenseBridge(
  private val context: Context,
  private val ownerSecretOverride: String? = null,
) {
  companion object {
    private const val APP_SLUG = "trick_a4if_copyright_remover"
    private const val KEY_PREFIX = "TA4IF1"
    private const val DEFAULT_SIGNING_SALT = "trick_a4if_owner_license_v1"
  }

  private fun deriveHmacKey(): Pair<ByteArray, Boolean> {
    val customSecret = ownerSecretOverride?.trim().orEmpty()
    val usingDefault = customSecret.isEmpty()
    val effectiveSecret = if (usingDefault) DEFAULT_SIGNING_SALT else customSecret
    val sha = MessageDigest.getInstance("SHA-256")
    val keyBytes = sha.digest("$APP_SLUG:$effectiveSecret".toByteArray(Charsets.UTF_8))
    return Pair(keyBytes, usingDefault)
  }

  @SuppressLint("HardwareIds")
  @JavascriptInterface
  fun getDeviceFingerprint(): String {
    val androidId =
      try {
        Settings.Secure.getString(context.contentResolver, Settings.Secure.ANDROID_ID).orEmpty()
      } catch (_: Exception) {
        ""
      }
    val raw = listOf("android", Build.BOARD, Build.MODEL, Build.HARDWARE, androidId, APP_SLUG)
      .joinToString("|")
    val digest = MessageDigest.getInstance("SHA-256").digest(raw.toByteArray(Charsets.UTF_8))
    return digest.joinToString("") { "%02X".format(it) }.take(32)
  }

  @JavascriptInterface
  fun getDeviceId(): String {
    val fp = getDeviceFingerprint()
    return "TA4IF-DEV-${fp.substring(0, 4)}-${fp.substring(4, 8)}-${fp.substring(8, 12)}"
  }

  @JavascriptInterface
  fun getSecretModeJson(): String {
    val usingDefault = ownerSecretOverride?.trim().isNullOrEmpty()
    return JSONObject()
      .put("usingDefaultSalt", usingDefault)
      .put("secretMode", if (usingDefault) "default_dev_salt" else "production_build_secret")
      .put("deviceFingerprint", getDeviceFingerprint())
      .put("deviceId", getDeviceId())
      .toString()
  }

  private fun decodeBase64Url(token: String): ByteArray {
    return Base64.decode(token, Base64.URL_SAFE or Base64.NO_WRAP or Base64.NO_PADDING)
  }

  private fun encodeBase64Url(bytes: ByteArray): String {
    return Base64.encodeToString(bytes, Base64.URL_SAFE or Base64.NO_WRAP or Base64.NO_PADDING)
  }

  @JavascriptInterface
  fun verifyKey(licenseKey: String): String {
    val cleaned = licenseKey.replace(Regex("\\s+"), "")
    val parts = cleaned.split(".")
    if (parts.size != 3 || parts[0] != KEY_PREFIX || parts[1].isEmpty() || parts[2].isEmpty()) {
      return JSONObject()
        .put("allowed", false)
        .put("reason", "Invalid key format. Expected $KEY_PREFIX.<payload>.<signature>.")
        .toString()
    }

    val payloadBytes: ByteArray
    val payloadJson: JSONObject
    try {
      payloadBytes = decodeBase64Url(parts[1])
      payloadJson = JSONObject(String(payloadBytes, Charsets.UTF_8))
      if (payloadJson.optInt("v", -1) != 1 ||
        payloadJson.optString("lid", "").isBlank() ||
        payloadJson.optString("plan", "").isBlank()
      ) {
        return JSONObject()
          .put("allowed", false)
          .put("reason", "Malformed license payload fields.")
          .toString()
      }
    } catch (exc: Exception) {
      return JSONObject()
        .put("allowed", false)
        .put("reason", "Malformed license payload: ${exc.message ?: "decode error"}")
        .toString()
    }

    val (secretKeyBytes, usingDefaultSalt) = deriveHmacKey()
    val mac = Mac.getInstance("HmacSHA256")
    mac.init(SecretKeySpec(secretKeyBytes, "HmacSHA256"))
    val expectedSig = encodeBase64Url(mac.doFinal(payloadBytes))

    val sigMatches = MessageDigest.isEqual(
      parts[2].toByteArray(Charsets.US_ASCII),
      expectedSig.toByteArray(Charsets.US_ASCII),
    )
    if (!sigMatches) {
      return JSONObject()
        .put("allowed", false)
        .put("reason", "HMAC-SHA256 signature verification failed.")
        .put("usingDefaultSalt", usingDefaultSalt)
        .toString()
    }

    val requiredFp = payloadJson.optString("dfp", "").trim().uppercase(Locale.US)
    if (requiredFp.isNotEmpty()) {
      val currentFp = getDeviceFingerprint().uppercase(Locale.US)
      if (requiredFp != currentFp) {
        return JSONObject()
          .put("allowed", false)
          .put(
            "reason",
            "License is bound to a different Device Fingerprint (expected ${requiredFp.take(8)}..., current ${currentFp.take(8)}...).",
          )
          .put("usingDefaultSalt", usingDefaultSalt)
          .toString()
      }
    }

    val nowSec = System.currentTimeMillis() / 1000L
    if (!payloadJson.isNull("exp")) {
      val expSec = payloadJson.optLong("exp", 0L)
      if (expSec <= nowSec) {
        return JSONObject()
          .put("allowed", false)
          .put("reason", "License '${payloadJson.optString("plan")}' has expired.")
          .put("usingDefaultSalt", usingDefaultSalt)
          .toString()
      }
    }

    val plan = payloadJson.optString("plan", "PRO")
    val saltNote = if (usingDefaultSalt) {
      " (verified with default local salt; pass TRICK_A4IF_LICENSE_SECRET in release Gradle builds)"
    } else {
      " (verified against production build secret)"
    }
    return JSONObject()
      .put("allowed", true)
      .put("reason", "Verified $plan license for ${context.packageName}$saltNote.")
      .put("usingDefaultSalt", usingDefaultSalt)
      .put("secretMode", if (usingDefaultSalt) "default_dev_salt" else "production_build_secret")
      .put("payload", payloadJson)
      .toString()
  }
}
