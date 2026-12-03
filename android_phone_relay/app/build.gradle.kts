plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

android {
    namespace = "dev.uitestactions.phonerelay"
    compileSdk = 35

    defaultConfig {
        applicationId = "dev.uitestactions.phonerelay"
        minSdk = 30 // Android 11+ native Wireless Debugging (_adb-tls-connect._tcp)
        targetSdk = 35
        versionCode = 50000
        versionName = "5.0.0"
    }

    signingConfigs {
        create("ciRelease") {
            val ksPath = System.getenv("UITA_RELAY_KEYSTORE_PATH")
            if (!ksPath.isNullOrBlank()) {
                storeFile = file(ksPath)
                storePassword = System.getenv("UITA_RELAY_KEYSTORE_PASSWORD") ?: ""
                keyAlias = System.getenv("UITA_RELAY_KEY_ALIAS") ?: "uita-relay"
                keyPassword = System.getenv("UITA_RELAY_KEY_PASSWORD") ?: storePassword
            }
        }
    }

    buildTypes {
        debug {
            applicationIdSuffix = ""
        }
        release {
            isMinifyEnabled = false
            proguardFiles(
                getDefaultProguardFile("proguard-android-optimize.txt"),
                "proguard-rules.pro",
            )
            val ksPath = System.getenv("UITA_RELAY_KEYSTORE_PATH")
            signingConfig = if (!ksPath.isNullOrBlank()) {
                signingConfigs.getByName("ciRelease")
            } else {
                signingConfigs.getByName("debug")
            }
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
    kotlinOptions {
        jvmTarget = "17"
    }
    testOptions {
        unitTests.isReturnDefaultValues = true
    }
}

dependencies {
    implementation("com.squareup.okhttp3:okhttp:4.12.0")
    implementation("androidx.core:core-ktx:1.15.0")
    implementation("androidx.appcompat:appcompat:1.7.0")
    testImplementation("junit:junit:4.13.2")
    testImplementation("org.json:json:20240303")
}
