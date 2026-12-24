import java.util.Properties

plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
    id("com.chaquo.python")
}

// The backend Python runtime and packages are bundled into the APK by
// Chaquopy; the same sources are tested standalone from backend/. The Gradle
// sync below stages fresh copies at build time so the two can never drift.
val stagedPythonDir = layout.buildDirectory.dir("generated/vidgrab-python")
val syncBackendPython by tasks.registering(Sync::class) {
    from(rootProject.file("../backend/app")) {
        include("**/*.py")
        exclude("**/__pycache__/**", "**/*.pyc")
    }
    into(stagedPythonDir.map { it.dir("app") })
}

val keystoreProps = Properties().apply {
    val f = rootProject.file("keystore.properties")
    if (f.exists()) f.inputStream().use { load(it) }
}
val hasReleaseKeystore = keystoreProps.getProperty("storeFile") != null

// Default backend points at the built-in on-device server (embedded Python +
// yt-dlp + FFmpeg running inside this APK on 127.0.0.1:8000). Override at build
// time for a PC server / Android emulator:
//   ./gradlew assembleRelease -Pvidgrab.backendUrl=https://api.example.com
//   ./gradlew assembleRelease -Pvidgrab.backendUrl=http://10.0.2.2:8000
val backendUrl = (project.findProperty("vidgrab.backendUrl") as String?) ?: "http://127.0.0.1:8000"

// One APK per CPU architecture keeps each download small for older phones.
// Build 64-bit (default):  ./gradlew :app:assembleRelease
// Build 32-bit (old ARM):  ./gradlew :app:assembleRelease -Pvidgrab.targetAbi=armeabi-v7a
val targetAbi = (project.findProperty("vidgrab.targetAbi") as String?)
    ?.trim()
    ?.takeIf { it.isNotEmpty() }
    ?: "arm64-v8a"
require(targetAbi == "arm64-v8a" || targetAbi == "armeabi-v7a") {
    "Unsupported vidgrab.targetAbi=$targetAbi (expected arm64-v8a or armeabi-v7a)"
}

android {
    namespace = "com.vidgrab.app"
    compileSdk = 36

    defaultConfig {
        applicationId = "com.vidgrab.app"
        minSdk = 26
        targetSdk = 36
        versionCode = 25
        versionName = "1.4.18"

        buildConfigField("String", "DEFAULT_BACKEND_URL", "\"${backendUrl.replace("\"", "\\\"")}\"")
        buildConfigField("String", "TARGET_ABI", "\"$targetAbi\"")

        // Chaquopy ships a native Python runtime and FFmpeg ships native
        // executables/libraries, so package only the requested architecture.
        ndk {
            abiFilters += listOf(targetAbi)
        }
    }

    signingConfigs {
        if (hasReleaseKeystore) {
            create("release") {
                storeFile = rootProject.file(keystoreProps.getProperty("storeFile"))
                storePassword = keystoreProps.getProperty("storePassword")
                keyAlias = keystoreProps.getProperty("keyAlias")
                keyPassword = keystoreProps.getProperty("keyPassword")
                enableV1Signing = true
                enableV2Signing = true
                enableV3Signing = true
                enableV4Signing = true
            }
        }
    }

    buildTypes {
        release {
            isMinifyEnabled = false
            isShrinkResources = false
            if (hasReleaseKeystore) {
                signingConfig = signingConfigs.getByName("release")
            }
            proguardFiles(getDefaultProguardFile("proguard-android-optimize.txt"), "proguard-rules.pro")
        }
        debug {
            applicationIdSuffix = ".debug"
            versionNameSuffix = "-debug"
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
    kotlinOptions {
        jvmTarget = "17"
    }
    buildFeatures {
        buildConfig = true
    }
    packaging {
        resources {
            excludes += "/META-INF/{AL2.0,LGPL2.1}"
        }
        jniLibs {
            // libffmpeg.so / libffprobe.so are executable CLI binaries packaged
            // as native libs; Android only allows executing them from the
            // read-only nativeLibraryDir when they are extracted at install time.
            useLegacyPackaging = true
        }
    }
}

chaquopy {
    defaultConfig {
        // Python 3.11 is the last Chaquopy runtime that supports both
        // arm64-v8a and armeabi-v7a (needed for 32-bit phones like Realme C11).
        version = "3.11"
        buildPython("python3")
        pip {
            install("starlette==1.10.0")
            install("uvicorn==0.58.0")
            install("yt-dlp==2026.12.12")
            install("yt-dlp-ejs==0.9.0")
        }
    }
}

chaquopy {
    sourceSets {
        getByName("main") {
            // vidgrab_server.py lives in src/main/python; the backend package
            // is staged from ../backend/app by syncBackendPython.
            srcDir(stagedPythonDir)
        }
    }
}

tasks.configureEach {
    if (name.contains("Python", ignoreCase = true) && this !== syncBackendPython.get()) {
        dependsOn(syncBackendPython)
    }
}

dependencies {
    implementation("androidx.core:core-ktx:1.17.0")
    implementation("androidx.webkit:webkit:1.14.0")
}
