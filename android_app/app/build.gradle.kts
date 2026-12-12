plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
    id("com.chaquo.python")
}

android {
    namespace = "vn.omr.scanner"
    compileSdk = 34

    defaultConfig {
        applicationId = "vn.omr.scanner"
        minSdk = 26
        targetSdk = 34
        versionCode = 1
        versionName = "7.0.0-offline"

        ndk {
            abiFilters += listOf("arm64-v8a")
        }
    }

    buildTypes {
        release {
            isMinifyEnabled = false
            proguardFiles(
                getDefaultProguardFile("proguard-android-optimize.txt"),
                "proguard-rules.pro"
            )
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }

    kotlinOptions {
        jvmTarget = "17"
    }
}

chaquopy {
    defaultConfig {
        version = "3.10"
        pip {
            install("pydantic==1.10.18")
            install("fastapi==0.99.1")
            install("uvicorn==0.24.0")
            install("python-multipart==0.0.9")
            install("opencv-python-headless==4.5.1.48")
            install("numpy==1.26.2")
            install("openpyxl==3.1.5")
            install("pillow==11.0.0")
        }
    }
}

dependencies {
    implementation("androidx.core:core-ktx:1.13.1")
    implementation("androidx.appcompat:appcompat:1.7.0")
    implementation("androidx.webkit:webkit:1.12.1")
}
