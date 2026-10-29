// controller/app/build.gradle.kts
plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

android {
    namespace = "com.replica.remotecontroller"
    compileSdk = 34

    defaultConfig {
        applicationId = "com.replica.remotecontroller"
        minSdk = 24          // SurfaceViewRenderer + Unified Plan need 24+
        targetSdk = 34
        versionCode = 1
        versionName = "0.1"
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
    kotlinOptions { jvmTarget = "17" }
}

dependencies {
    // Prebuilt Google WebRTC (open-source libwebrtc build on Maven Central)
    implementation("org.webrtc:google-webrtc:1.0.32006")
    // WebSocket signaling client
    implementation("com.squareup.okhttp3:okhttp:4.12.0")
    implementation("androidx.appcompat:appcompat:1.7.0")
    implementation("androidx.core:core-ktx:1.13.1")
}
