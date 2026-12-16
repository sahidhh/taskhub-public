plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

android {
    namespace = "app.taskhub"
    compileSdk = 35
    defaultConfig {
        applicationId = "app.taskhub.mobile"
        minSdk = 26
        targetSdk = 35
        // CI sets VERSION_CODE (for example the run number) so an updater sees each build as newer.
        versionCode = System.getenv("VERSION_CODE")?.toIntOrNull() ?: 1
        // A tag such as "v1.2.3" becomes "1.2.3".
        versionName = System.getenv("VERSION_NAME")?.trim()?.removePrefix("v")?.takeIf { it.isNotEmpty() } ?: "0.1.0"
    }
    // Release key comes from the environment (see .github/workflows/release-apk.yml). Without KEYSTORE_FILE the
    // release build stays unsigned and the debug build is not affected.
    val keystore = System.getenv("KEYSTORE_FILE")?.takeIf { it.isNotEmpty() } // CI passes "" when unsigned
    signingConfigs {
        if (keystore != null) create("release") {
            val storePass = System.getenv("KEYSTORE_PASSWORD")
            storeFile = file(keystore)
            storePassword = storePass
            keyAlias = System.getenv("KEY_ALIAS")?.takeIf { it.isNotEmpty() } ?: "release"
            keyPassword = System.getenv("KEY_PASSWORD")?.takeIf { it.isNotEmpty() } ?: storePass
        }
    }
    buildTypes {
        release {
            isMinifyEnabled = false
            if (keystore != null) signingConfig = signingConfigs.getByName("release")
        }
    }
    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
    kotlinOptions { jvmTarget = "17" }
}

dependencies {
    implementation("com.google.android.gms:play-services-code-scanner:16.1.0") // QR scan, no camera permission
    testImplementation("junit:junit:4.13.2")
    testImplementation("org.json:json:20240303") // android.jar's org.json is stubbed on the JVM
}
