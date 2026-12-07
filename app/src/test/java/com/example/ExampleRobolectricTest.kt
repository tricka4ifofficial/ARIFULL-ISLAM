package com.example

import android.content.Context
import androidx.test.core.app.ApplicationProvider
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config

@RunWith(RobolectricTestRunner::class)
@Config(sdk = [36])
class ExampleRobolectricTest {

  @Test
  fun `app name matches TRICK A4IF COPYRIGHT REMOVER`() {
    val context = ApplicationProvider.getApplicationContext<Context>()
    val appName = context.getString(R.string.app_name)
    assertEquals("TRICK A4IF COPYRIGHT REMOVER", appName)
  }

  @Test
  fun `bundled www shell assets exist`() {
    val context = ApplicationProvider.getApplicationContext<Context>()
    val assets = context.assets.list("www")?.toSet().orEmpty()
    assertTrue("index.html missing from assets/www", assets.contains("index.html"))
    assertTrue("styles.css missing from assets/www", assets.contains("styles.css"))
    assertTrue("app.js missing from assets/www", assets.contains("app.js"))
  }
}
