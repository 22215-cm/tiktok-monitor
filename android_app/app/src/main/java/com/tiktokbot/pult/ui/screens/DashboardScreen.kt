package com.tiktokbot.pult.ui.screens

import androidx.compose.animation.core.RepeatMode
import androidx.compose.animation.core.animateFloat
import androidx.compose.animation.core.infiniteRepeatable
import androidx.compose.animation.core.rememberInfiniteTransition
import androidx.compose.animation.core.tween
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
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
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.rounded.Bolt
import androidx.compose.material.icons.rounded.PlayArrow
import androidx.compose.material.icons.rounded.Refresh
import androidx.compose.material.icons.rounded.Stop
import androidx.compose.material3.Button
import androidx.compose.material3.ButtonDefaults
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.alpha
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.tiktokbot.pult.data.WorkflowRunInfo
import com.tiktokbot.pult.ui.MainUiState
import com.tiktokbot.pult.ui.theme.AmoledColors

@Composable
fun DashboardScreen(
    state: MainUiState,
    onRefresh: () -> Unit,
    onStart247: () -> Unit,
    onTestLatest: () -> Unit,
    onStop: () -> Unit,
) {
    val latest = state.runs.firstOrNull()
    val isRunning = latest != null && (latest.status == "in_progress" || latest.status == "queued")

    LazyColumn(
        modifier = Modifier.fillMaxSize(),
        contentPadding = PaddingValues(16.dp),
        verticalArrangement = Arrangement.spacedBy(12.dp),
    ) {
        item {
            AmoledCard(elevated = true) {
                Row(
                    modifier = Modifier.fillMaxWidth(),
                    horizontalArrangement = Arrangement.SpaceBetween,
                    verticalAlignment = Alignment.CenterVertically,
                ) {
                    Row(verticalAlignment = Alignment.CenterVertically) {
                        StatusDot(isRunning = isRunning, conclusion = latest?.conclusion.orEmpty())
                        Spacer(Modifier.width(10.dp))
                        Column {
                            Text(
                                text = when {
                                    latest == null -> "Нет данных о запусках"
                                    latest.status == "in_progress" -> "Бот работает (#${latest.runNumber})"
                                    latest.status == "queued" -> "В очереди (#${latest.runNumber})"
                                    latest.conclusion == "success" -> "Завершён успешно (#${latest.runNumber})"
                                    latest.conclusion == "cancelled" -> "Остановлен (#${latest.runNumber})"
                                    else -> "Ошибка (${latest.conclusion.ifBlank { latest.status }})"
                                },
                                color = AmoledColors.Text,
                                fontSize = 16.sp,
                                fontWeight = FontWeight.Bold,
                            )
                            Text(
                                text = if (isRunning && state.remainingSeconds != null) {
                                    "Осталось до рестарта: ${formatDurationSeconds(state.remainingSeconds)}"
                                } else {
                                    "Обновлено: ${formatIsoShort(latest?.updatedAt)}"
                                },
                                color = if (isRunning) AmoledColors.Secondary else AmoledColors.Muted,
                                fontSize = 13.sp,
                            )
                        }
                    }
                    IconButton(onClick = onRefresh, enabled = !state.isLoadingDashboard) {
                        Icon(Icons.Rounded.Refresh, contentDescription = "Обновить", tint = AmoledColors.Secondary)
                    }
                }

                Spacer(Modifier.height(14.dp))
                Row(
                    modifier = Modifier.fillMaxWidth(),
                    horizontalArrangement = Arrangement.spacedBy(10.dp),
                ) {
                    InfoPill(
                        label = "Цель",
                        value = state.targetUsername.ifBlank { "из CONFIG_JSON" }.let {
                            if (it.startsWith("@") || it == "из CONFIG_JSON") it else "@$it"
                        },
                        accent = AmoledColors.Secondary,
                        modifier = Modifier.weight(1f),
                    )
                    InfoPill(
                        label = "Прокси",
                        value = if (state.savedProxyPresent) "Настроен" else "Direct / не задан",
                        accent = if (state.savedProxyPresent) AmoledColors.Success else AmoledColors.Warning,
                        modifier = Modifier.weight(1f),
                    )
                }
            }
        }

        item {
            AmoledCard {
                SectionTitle("Управление")
                Spacer(Modifier.height(12.dp))
                Row(
                    modifier = Modifier.fillMaxWidth(),
                    horizontalArrangement = Arrangement.spacedBy(8.dp),
                ) {
                    Button(
                        onClick = onStart247,
                        enabled = !state.isDispatching && state.githubToken.isNotBlank(),
                        modifier = Modifier.weight(1f),
                        shape = RoundedCornerShape(14.dp),
                        colors = ButtonDefaults.buttonColors(containerColor = AmoledColors.Primary),
                    ) {
                        Icon(Icons.Rounded.PlayArrow, contentDescription = null, modifier = Modifier.size(18.dp))
                        Spacer(Modifier.width(4.dp))
                        Text("Запустить 24/7", fontSize = 12.sp, maxLines = 1)
                    }
                    Button(
                        onClick = onTestLatest,
                        enabled = !state.isDispatching && state.githubToken.isNotBlank(),
                        modifier = Modifier.weight(1f),
                        shape = RoundedCornerShape(14.dp),
                        colors = ButtonDefaults.buttonColors(
                            containerColor = AmoledColors.Elevated,
                            contentColor = AmoledColors.Secondary,
                        ),
                    ) {
                        Icon(Icons.Rounded.Bolt, contentDescription = null, modifier = Modifier.size(18.dp))
                        Spacer(Modifier.width(4.dp))
                        Text("Тест на посте", fontSize = 12.sp, maxLines = 1)
                    }
                }
                Spacer(Modifier.height(8.dp))
                OutlinedButton(
                    onClick = onStop,
                    enabled = isRunning && !state.isDispatching,
                    modifier = Modifier.fillMaxWidth(),
                    shape = RoundedCornerShape(14.dp),
                    border = com.tiktokbot.pult.ui.theme.CardBorder,
                ) {
                    Icon(
                        Icons.Rounded.Stop,
                        contentDescription = null,
                        tint = if (isRunning) AmoledColors.Warning else AmoledColors.Muted,
                    )
                    Spacer(Modifier.width(6.dp))
                    Text(
                        "Остановить активный запуск",
                        color = if (isRunning) AmoledColors.Warning else AmoledColors.Muted,
                    )
                }
            }
        }

        item {
            Text(
                "Последние запуски / события",
                color = AmoledColors.Muted,
                fontSize = 13.sp,
                fontWeight = FontWeight.Medium,
                modifier = Modifier.padding(horizontal = 4.dp, vertical = 2.dp),
            )
        }

        if (state.runs.isEmpty()) {
            item {
                AmoledCard {
                    Text(
                        if (state.githubToken.isBlank()) {
                            "Добавьте GitHub токен во вкладке «Доступ», чтобы видеть запуски."
                        } else {
                            "Запуски не найдены. Нажмите обновить или запустите бота."
                        },
                        color = AmoledColors.Muted,
                        fontSize = 13.sp,
                    )
                }
            }
        } else {
            items(state.runs, key = { it.id }) { run ->
                RunItemCard(run)
            }
        }
    }
}

@Composable
private fun StatusDot(isRunning: Boolean, conclusion: String) {
    val color = when {
        isRunning -> AmoledColors.Success
        conclusion == "success" -> AmoledColors.Secondary
        conclusion == "cancelled" -> AmoledColors.Warning
        else -> AmoledColors.Primary
    }
    val alpha = if (isRunning) {
        val transition = rememberInfiniteTransition(label = "pulse")
        val anim by transition.animateFloat(
            initialValue = 0.35f,
            targetValue = 1f,
            animationSpec = infiniteRepeatable(tween(750), RepeatMode.Reverse),
            label = "dotAlpha",
        )
        anim
    } else 1f

    Box(
        modifier = Modifier
            .size(12.dp)
            .alpha(alpha)
            .clip(CircleShape)
            .background(color),
    )
}

@Composable
private fun InfoPill(
    label: String,
    value: String,
    accent: Color,
    modifier: Modifier = Modifier,
) {
    Column(
        modifier = modifier
            .clip(RoundedCornerShape(14.dp))
            .background(AmoledColors.Field)
            .padding(horizontal = 12.dp, vertical = 10.dp),
    ) {
        Text(label, color = AmoledColors.Muted, fontSize = 11.sp)
        Spacer(Modifier.height(2.dp))
        Text(value, color = accent, fontSize = 13.sp, fontWeight = FontWeight.SemiBold, maxLines = 1)
    }
}

@Composable
private fun RunItemCard(run: WorkflowRunInfo) {
    val active = run.status == "in_progress" || run.status == "queued"
    val badgeColor = when {
        active -> AmoledColors.Success
        run.conclusion == "success" -> AmoledColors.Secondary
        run.conclusion == "cancelled" -> AmoledColors.Warning
        else -> AmoledColors.Primary
    }
    AmoledCard {
        Row(
            modifier = Modifier.fillMaxWidth(),
            horizontalArrangement = Arrangement.SpaceBetween,
            verticalAlignment = Alignment.CenterVertically,
        ) {
            Column {
                Text(
                    text = "Запуск #${run.runNumber} • ${run.event}",
                    color = AmoledColors.Text,
                    fontSize = 14.sp,
                    fontWeight = FontWeight.SemiBold,
                )
                Spacer(Modifier.height(2.dp))
                Text(
                    text = "Старт: ${formatIsoShort(run.runStartedAt)} • Длительность: ${
                        if (active) "идёт" else computeRunDurationText(run.runStartedAt, run.updatedAt)
                    }",
                    color = AmoledColors.Muted,
                    fontSize = 12.sp,
                )
            }
            Text(
                text = if (active) run.status else run.conclusion.ifBlank { run.status },
                color = badgeColor,
                fontSize = 12.sp,
                fontWeight = FontWeight.Bold,
            )
        }
    }
}
