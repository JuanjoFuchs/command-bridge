plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

// NO ADDRESS IS BUILT INTO THE APP (JJ: "never hard code an address"). The network security config is a fixed
// file, src/main/res/xml/network_security_config.xml: plain http only to loopback, TLS everywhere else. The home
// Wi-Fi is https too, and the app trusts it by the pin of the PC's own certificate, learnt at pairing (Net.kt), so
// it works at whatever address DHCP gives the PC. Nothing here reads an address, and no property can add one.

android {
    namespace = "dev.commandbridge.companion"
    compileSdk = 34

    defaultConfig {
        applicationId = "dev.commandbridge.companion"
        minSdk = 29
        targetSdk = 34
        versionCode = 18
        versionName = "0.9.7"
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
    kotlinOptions {
        jvmTarget = "17"
    }
}

dependencies {
    implementation("com.squareup.okhttp3:okhttp:4.12.0")
    // addWebMessageListener: page -> app calls that say which frame posted (spec 033 review).
    implementation("androidx.webkit:webkit:1.8.0")
    testImplementation("junit:junit:4.13.2")
    // The real org.json for JVM unit tests: android.jar's copy is a stub that throws "not mocked".
    testImplementation("org.json:json:20231013")
}
