package com.tiktokbot.pult.ui.theme

import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.darkColorScheme
import androidx.compose.runtime.Composable
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.unit.dp

object AmoledColors {
    val Background = Color(0xFF0B0B0F)
    val Card = Color(0xFF15151C)
    val Elevated = Color(0xFF1B1B25)
    val Field = Color(0xFF0F0F15)
    val Border = Color(0xFF262633)
    val Primary = Color(0xFFFE2C55)
    val Secondary = Color(0xFF25F4EE)
    val Success = Color(0xFF25F4B0)
    val Warning = Color(0xFFFFB020)
    val Text = Color(0xFFF2F2F7)
    val Muted = Color(0xFF8B8BA0)
}

val CardShape = RoundedCornerShape(20.dp)
val CardBorder = BorderStroke(1.dp, AmoledColors.Border)

private val AmoledColorScheme = darkColorScheme(
    primary = AmoledColors.Primary,
    onPrimary = AmoledColors.Text,
    secondary = AmoledColors.Secondary,
    onSecondary = AmoledColors.Background,
    tertiary = AmoledColors.Success,
    background = AmoledColors.Background,
    onBackground = AmoledColors.Text,
    surface = AmoledColors.Card,
    onSurface = AmoledColors.Text,
    surfaceVariant = AmoledColors.Elevated,
    onSurfaceVariant = AmoledColors.Muted,
    outline = AmoledColors.Border,
    error = AmoledColors.Primary,
    onError = AmoledColors.Text,
)

@Composable
fun TikTokBotPultTheme(content: @Composable () -> Unit) {
    MaterialTheme(
        colorScheme = AmoledColorScheme,
        content = content,
    )
}
