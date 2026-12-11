package com.tiktokbot.pult.data

import android.util.Base64
import com.goterl.lazysodium.LazySodiumAndroid
import com.goterl.lazysodium.SodiumAndroid
import com.goterl.lazysodium.interfaces.Box
import java.nio.charset.StandardCharsets

object SealedBoxCrypto {
    private val lazySodium by lazy { LazySodiumAndroid(SodiumAndroid()) }

    fun encryptForGitHub(base64PublicKey: String, plainText: String): String {
        val publicKeyBytes = Base64.decode(base64PublicKey.trim(), Base64.DEFAULT)
        val messageBytes = plainText.toByteArray(StandardCharsets.UTF_8)
        val cipherBytes = ByteArray(messageBytes.size + Box.SEALBYTES)
        val ok = lazySodium.cryptoBoxSeal(
            cipherBytes,
            messageBytes,
            messageBytes.size.toLong(),
            publicKeyBytes,
        )
        if (!ok) {
            error("cryptoBoxSeal failed")
        }
        return Base64.encodeToString(cipherBytes, Base64.NO_WRAP)
    }
}
