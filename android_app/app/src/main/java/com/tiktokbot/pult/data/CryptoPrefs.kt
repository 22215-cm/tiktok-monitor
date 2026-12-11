package com.tiktokbot.pult.data

import android.content.Context
import android.content.SharedPreferences
import androidx.security.crypto.EncryptedSharedPreferences
import androidx.security.crypto.MasterKey

class CryptoPrefs(context: Context) {
    private val prefs: SharedPreferences

    init {
        val masterKey = MasterKey.Builder(context)
            .setKeyScheme(MasterKey.KeyScheme.AES256_GCM)
            .build()
        prefs = EncryptedSharedPreferences.create(
            context,
            "tiktok_bot_pult_secure_prefs",
            masterKey,
            EncryptedSharedPreferences.PrefKeyEncryptionScheme.AES256_SIV,
            EncryptedSharedPreferences.PrefValueEncryptionScheme.AES256_GCM,
        )
    }

    var ownerRepo: String
        get() = prefs.getString(KEY_OWNER_REPO, DEFAULT_REPO).orEmpty().ifBlank { DEFAULT_REPO }
        set(value) {
            prefs.edit().putString(KEY_OWNER_REPO, value.trim().ifBlank { DEFAULT_REPO }).apply()
        }

    var githubToken: String
        get() = prefs.getString(KEY_GITHUB_TOKEN, "").orEmpty()
        set(value) {
            prefs.edit().putString(KEY_GITHUB_TOKEN, value.trim()).apply()
        }

    var cachedProxy: String
        get() = prefs.getString(KEY_PROXY, "").orEmpty()
        set(value) {
            prefs.edit().putString(KEY_PROXY, value.trim()).apply()
        }

    companion object {
        const val DEFAULT_REPO = "22215-cm/tiktok-monitor"
        private const val KEY_OWNER_REPO = "owner_repo"
        private const val KEY_GITHUB_TOKEN = "github_token"
        private const val KEY_PROXY = "cached_proxy"
    }
}
