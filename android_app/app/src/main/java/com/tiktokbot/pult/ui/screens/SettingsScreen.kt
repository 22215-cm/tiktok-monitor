package com.tiktokbot.pult.ui.screens

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ExperimentalLayoutApi
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.rounded.Add
import androidx.compose.material.icons.rounded.Close
import androidx.compose.material.icons.rounded.Save
import androidx.compose.material.icons.rounded.Visibility
import androidx.compose.material.icons.rounded.VisibilityOff
import androidx.compose.material3.AssistChip
import androidx.compose.material3.AssistChipDefaults
import androidx.compose.material3.Button
import androidx.compose.material3.ButtonDefaults
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.InputChip
import androidx.compose.material3.InputChipDefaults
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.PasswordVisualTransformation
import androidx.compose.ui.text.input.VisualTransformation
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.tiktokbot.pult.ui.MainUiState
import com.tiktokbot.pult.ui.theme.AmoledColors

@OptIn(ExperimentalLayoutApi::class)
@Composable
fun SettingsScreen(
    state: MainUiState,
    onTargetChange: (String) -> Unit,
    onAddPhrase: (String) -> Unit,
    onRemovePhrase: (String) -> Unit,
    onProxyChange: (String) -> Unit,
    onSave: () -> Unit,
) {
    var newPhrase by remember { mutableStateOf("") }
    var showProxy by remember { mutableStateOf(false) }

    val cleanPreview = state.targetUsername.trim().removePrefix("@").trim()
    val validUser = cleanPreview.isNotBlank() && Regex("^[A-Za-z0-9_.]{2,32}$").matches(cleanPreview)

    LazyColumn(
        modifier = Modifier.fillMaxSize(),
        contentPadding = PaddingValues(16.dp),
        verticalArrangement = Arrangement.spacedBy(12.dp),
    ) {
        item {
            AmoledCard {
                SectionTitle("Цель мониторинга (BOT_TARGET_USERNAME)")
                Spacer(Modifier.height(10.dp))
                AmoledTextField(
                    value = state.targetUsername,
                    onValueChange = onTargetChange,
                    label = "@username в TikTok",
                    placeholder = "zavtrabydethyze",
                )
                Spacer(Modifier.height(8.dp))
                Text(
                    text = if (validUser) {
                        "Превью: https://www.tiktok.com/@$cleanPreview"
                    } else {
                        "Укажите корректный ник (латиница, цифры, _ и .)"
                    },
                    color = if (validUser) AmoledColors.Success else AmoledColors.Warning,
                    fontSize = 12.sp,
                )
            }
        }

        item {
            AmoledCard {
                SectionTitle("Фразы комментариев (BOT_COMMENT_VARIANTS)")
                Spacer(Modifier.height(10.dp))
                FlowRow(
                    horizontalArrangement = Arrangement.spacedBy(8.dp),
                    verticalArrangement = Arrangement.spacedBy(6.dp),
                ) {
                    state.commentVariants.forEach { phrase ->
                        InputChip(
                            selected = true,
                            onClick = { onRemovePhrase(phrase) },
                            label = { Text(phrase, color = AmoledColors.Text, fontSize = 13.sp) },
                            trailingIcon = {
                                Icon(
                                    Icons.Rounded.Close,
                                    contentDescription = "Удалить",
                                    tint = AmoledColors.Muted,
                                    modifier = Modifier.size(16.dp),
                                )
                            },
                            colors = InputChipDefaults.inputChipColors(
                                selectedContainerColor = AmoledColors.Elevated,
                            ),
                            border = com.tiktokbot.pult.ui.theme.CardBorder,
                        )
                    }
                }
                Spacer(Modifier.height(10.dp))
                Row(verticalAlignment = Alignment.CenterVertically) {
                    AmoledTextField(
                        value = newPhrase,
                        onValueChange = { newPhrase = it },
                        label = "Новая фраза",
                        placeholder = "красотка ❤️",
                        modifier = Modifier.weight(1f),
                    )
                    Spacer(Modifier.width(8.dp))
                    IconButton(
                        onClick = {
                            if (newPhrase.isNotBlank()) {
                                onAddPhrase(newPhrase)
                                newPhrase = ""
                            }
                        },
                    ) {
                        Icon(Icons.Rounded.Add, contentDescription = "Добавить", tint = AmoledColors.Secondary)
                    }
                }
                Spacer(Modifier.height(8.dp))
                Row(horizontalArrangement = Arrangement.spacedBy(6.dp)) {
                    listOf("❤️", "✨", "😍", "🔥").forEach { emoji ->
                        AssistChip(
                            onClick = { newPhrase += emoji },
                            label = { Text(emoji) },
                            colors = AssistChipDefaults.assistChipColors(containerColor = AmoledColors.Field),
                            border = com.tiktokbot.pult.ui.theme.CardBorder,
                        )
                    }
                }
            }
        }

        item {
            AmoledCard {
                SectionTitle("Резидентный прокси (RESIDENTIAL_PROXY)")
                Spacer(Modifier.height(6.dp))
                Text(
                    text = if (state.savedProxyPresent) {
                        "Секрет на GitHub обновлён: ${formatIsoShort(state.proxyUpdatedAt)}"
                    } else {
                        "Секрет RESIDENTIAL_PROXY не задан на GitHub"
                    },
                    color = AmoledColors.Muted,
                    fontSize = 12.sp,
                )
                Spacer(Modifier.height(10.dp))
                AmoledTextField(
                    value = state.proxyInput,
                    onValueChange = onProxyChange,
                    label = "http://user:pass@host:port",
                    placeholder = "http://user:pass@1.2.3.4:8000",
                    visualTransformation = if (showProxy) VisualTransformation.None else PasswordVisualTransformation(),
                    trailingIcon = {
                        IconButton(onClick = { showProxy = !showProxy }) {
                            Icon(
                                if (showProxy) Icons.Rounded.VisibilityOff else Icons.Rounded.Visibility,
                                contentDescription = "Показать/скрыть",
                                tint = AmoledColors.Muted,
                            )
                        }
                    },
                )
            }
        }

        item {
            Button(
                onClick = onSave,
                enabled = !state.isSavingSettings && state.githubToken.isNotBlank(),
                modifier = Modifier
                    .fillMaxWidth()
                    .height(52.dp),
                shape = RoundedCornerShape(16.dp),
                colors = ButtonDefaults.buttonColors(containerColor = AmoledColors.Primary),
            ) {
                Icon(Icons.Rounded.Save, contentDescription = null)
                Spacer(Modifier.width(8.dp))
                Text(
                    if (state.isSavingSettings) "Сохранение..." else "Сохранить в GitHub",
                    fontWeight = FontWeight.Bold,
                )
            }
        }
    }
}
