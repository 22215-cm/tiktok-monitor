package com.tiktokbot.pult.ui.screens

import android.annotation.SuppressLint
import android.webkit.CookieManager
import android.webkit.WebView
import android.webkit.WebViewClient
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.rounded.CloudUpload
import androidx.compose.material.icons.rounded.DeleteSweep
import androidx.compose.material.icons.rounded.Refresh
import androidx.compose.material3.Button
import androidx.compose.material3.ButtonDefaults
import androidx.compose.material3.Icon
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.compose.ui.viewinterop.AndroidView
import com.tiktokbot.pult.ui.MainUiState
import com.tiktokbot.pult.ui.theme.AmoledColors
import com.tiktokbot.pult.ui.theme.CardBorder

@SuppressLint("SetJavaScriptEnabled")
@Composable
fun SessionScreen(
    state: MainUiState,
    onExtractAndUpload: () -> Unit,
) {
    var webViewRef by remember { mutableStateOf<WebView?>(null) }

    Column(
        modifier = Modifier
            .fillMaxSize()
            .padding(16.dp),
        verticalArrangement = Arrangement.spacedBy(10.dp),
    ) {
        AmoledCard {
            SectionTitle("Сессия TikTok (TIKTOK_STATE_JSON)")
            Spacer(Modifier.height(4.dp))
            Text(
                text = if (state.tiktokStateUpdatedAt != null) {
                    "Последнее обновление секрета: ${formatIsoShort(state.tiktokStateUpdatedAt)}"
                } else {
                    "Статус секрета не загружен или отсутствует"
                },
                color = AmoledColors.Secondary,
                fontSize = 12.sp,
            )
            if (!state.sessionUploadStep.isNullOrBlank()) {
                Spacer(Modifier.height(4.dp))
                Text(state.sessionUploadStep, color = AmoledColors.Success, fontSize = 12.sp)
            }
            Spacer(Modifier.height(10.dp))
            Row(
                modifier = Modifier.fillMaxWidth(),
                horizontalArrangement = Arrangement.spacedBy(8.dp),
            ) {
                OutlinedButton(
                    onClick = { webViewRef?.reload() },
                    modifier = Modifier.weight(1f),
                    shape = RoundedCornerShape(12.dp),
                    border = CardBorder,
                ) {
                    Icon(Icons.Rounded.Refresh, contentDescription = null, tint = AmoledColors.Secondary)
                    Spacer(Modifier.width(4.dp))
                    Text("Обновить", color = AmoledColors.Text, fontSize = 12.sp)
                }
                OutlinedButton(
                    onClick = {
                        CookieManager.getInstance().removeAllCookies(null)
                        CookieManager.getInstance().flush()
                        webViewRef?.loadUrl("https://www.tiktok.com/login")
                    },
                    modifier = Modifier.weight(1f),
                    shape = RoundedCornerShape(12.dp),
                    border = CardBorder,
                ) {
                    Icon(Icons.Rounded.DeleteSweep, contentDescription = null, tint = AmoledColors.Warning)
                    Spacer(Modifier.width(4.dp))
                    Text("Очистить куки", color = AmoledColors.Warning, fontSize = 12.sp)
                }
            }
            Spacer(Modifier.height(8.dp))
            Button(
                onClick = onExtractAndUpload,
                enabled = !state.isUploadingSession && state.githubToken.isNotBlank(),
                modifier = Modifier.fillMaxWidth(),
                shape = RoundedCornerShape(14.dp),
                colors = ButtonDefaults.buttonColors(containerColor = AmoledColors.Primary),
            ) {
                Icon(Icons.Rounded.CloudUpload, contentDescription = null)
                Spacer(Modifier.width(6.dp))
                Text(
                    if (state.isUploadingSession) "Загрузка..." else "Извлечь куки и обновить TIKTOK_STATE_JSON",
                    fontSize = 12.sp,
                    fontWeight = FontWeight.Bold,
                )
            }
        }

        AndroidView(
            modifier = Modifier
                .fillMaxWidth()
                .weight(1f)
                .clip(RoundedCornerShape(18.dp)),
            factory = { ctx ->
                WebView(ctx).apply {
                    CookieManager.getInstance().setAcceptCookie(true)
                    CookieManager.getInstance().setAcceptThirdPartyCookies(this, true)
                    settings.javaScriptEnabled = true
                    settings.domStorageEnabled = true
                    settings.useWideViewPort = true
                    settings.loadWithOverviewMode = true
                    webViewClient = WebViewClient()
                    loadUrl("https://www.tiktok.com/login")
                    webViewRef = this
                }
            },
        )
    }
}
