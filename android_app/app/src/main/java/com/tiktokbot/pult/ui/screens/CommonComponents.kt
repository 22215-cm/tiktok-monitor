package com.tiktokbot.pult.ui.screens

import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ColumnScope
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.Card
import androidx.compose.material3.CardDefaults
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.OutlinedTextFieldDefaults
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.ui.Modifier
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.VisualTransformation
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.tiktokbot.pult.ui.theme.AmoledColors
import com.tiktokbot.pult.ui.theme.CardBorder
import com.tiktokbot.pult.ui.theme.CardShape
import java.time.Duration
import java.time.Instant
import java.time.ZoneId
import java.time.format.DateTimeFormatter

@Composable
fun AmoledCard(
    modifier: Modifier = Modifier,
    elevated: Boolean = false,
    content: @Composable ColumnScope.() -> Unit,
) {
    Card(
        modifier = modifier.fillMaxWidth(),
        shape = CardShape,
        border = CardBorder,
        colors = CardDefaults.cardColors(
            containerColor = if (elevated) AmoledColors.Elevated else AmoledColors.Card,
            contentColor = AmoledColors.Text,
        ),
    ) {
        Column(modifier = Modifier.padding(16.dp), content = content)
    }
}

@Composable
fun AmoledTextField(
    value: String,
    onValueChange: (String) -> Unit,
    label: String,
    modifier: Modifier = Modifier,
    placeholder: String = "",
    singleLine: Boolean = true,
    visualTransformation: VisualTransformation = VisualTransformation.None,
    trailingIcon: @Composable (() -> Unit)? = null,
) {
    OutlinedTextField(
        value = value,
        onValueChange = onValueChange,
        modifier = modifier.fillMaxWidth(),
        label = { Text(label, color = AmoledColors.Muted) },
        placeholder = if (placeholder.isNotBlank()) {
            { Text(placeholder, color = AmoledColors.Muted.copy(alpha = 0.6f)) }
        } else null,
        singleLine = singleLine,
        visualTransformation = visualTransformation,
        trailingIcon = trailingIcon,
        shape = RoundedCornerShape(14.dp),
        colors = OutlinedTextFieldDefaults.colors(
            focusedContainerColor = AmoledColors.Field,
            unfocusedContainerColor = AmoledColors.Field,
            focusedBorderColor = AmoledColors.Secondary,
            unfocusedBorderColor = AmoledColors.Border,
            focusedTextColor = AmoledColors.Text,
            unfocusedTextColor = AmoledColors.Text,
            cursorColor = AmoledColors.Primary,
        ),
    )
}

@Composable
fun SectionTitle(text: String) {
    Text(
        text = text,
        color = AmoledColors.Text,
        fontSize = 15.sp,
        fontWeight = FontWeight.SemiBold,
    )
}

fun formatDurationSeconds(totalSeconds: Long): String {
    val s = totalSeconds.coerceAtLeast(0)
    val h = s / 3600
    val m = (s % 3600) / 60
    val sec = s % 60
    return String.format("%02d:%02d:%02d", h, m, sec)
}

fun formatIsoShort(iso: String?): String {
    if (iso.isNullOrBlank()) return "—"
    return runCatching {
        val instant = Instant.parse(iso)
        DateTimeFormatter.ofPattern("dd.MM HH:mm:ss")
            .withZone(ZoneId.systemDefault())
            .format(instant)
    }.getOrDefault(iso)
}

fun computeRunDurationText(startIso: String, endIso: String): String {
    return runCatching {
        val s = Instant.parse(startIso)
        val e = Instant.parse(endIso)
        val sec = Duration.between(s, e).seconds.coerceAtLeast(0)
        when {
            sec >= 3600 -> "${sec / 3600}ч ${(sec % 3600) / 60}м"
            sec >= 60 -> "${sec / 60}м ${sec % 60}с"
            else -> "${sec}с"
        }
    }.getOrDefault("—")
}
