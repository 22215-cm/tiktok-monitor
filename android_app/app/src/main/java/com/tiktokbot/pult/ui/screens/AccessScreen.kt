package com.tiktokbot.pult.ui.screens

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.rounded.VerifiedUser
import androidx.compose.material.icons.rounded.Visibility
import androidx.compose.material.icons.rounded.VisibilityOff
import androidx.compose.material3.Button
import androidx.compose.material3.ButtonDefaults
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.PasswordVisualTransformation
import androidx.compose.ui.text.input.VisualTransformation
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.tiktokbot.pult.ui.MainUiState
import com.tiktokbot.pult.ui.theme.AmoledColors

@Composable
fun AccessScreen(
    state: MainUiState,
    onUpdateFields: (String, String) -> Unit,
    onTestConnection: () -> Unit,
) {
    var showToken by remember { mutableStateOf(false) }

    LazyColumn(
        modifier = Modifier.fillMaxSize(),
        contentPadding = PaddingValues(16.dp),
        verticalArrangement = Arrangement.spacedBy(12.dp),
    ) {
        item {
            AmoledCard {
                SectionTitle("Доступ к GitHub репозиторию")
                Spacer(Modifier.height(6.dp))
                Text(
                    "Токен и данные шифруются локально в EncryptedSharedPreferences (AES256_GCM).",
                    color = AmoledColors.Muted,
                    fontSize = 12.sp,
                )
                Spacer(Modifier.height(12.dp))
                AmoledTextField(
                    value = state.ownerRepo,
                    onValueChange = { onUpdateFields(it, state.githubToken) },
                    label = "owner/repo",
                    placeholder = "22215-cm/tiktok-monitor",
                )
                Spacer(Modifier.height(10.dp))
                AmoledTextField(
                    value = state.githubToken,
                    onValueChange = { onUpdateFields(state.ownerRepo, it) },
                    label = "Personal Access Token (repo + actions + secrets/variables)",
                    placeholder = "github_pat_...",
                    visualTransformation = if (showToken) VisualTransformation.None else PasswordVisualTransformation(),
                    trailingIcon = {
                        IconButton(onClick = { showToken = !showToken }) {
                            Icon(
                                if (showToken) Icons.Rounded.VisibilityOff else Icons.Rounded.Visibility,
                                contentDescription = "Показать/скрыть",
                                tint = AmoledColors.Muted,
                            )
                        }
                    },
                )
                Spacer(Modifier.height(14.dp))
                Button(
                    onClick = onTestConnection,
                    enabled = !state.isCheckingConnection,
                    modifier = Modifier
                        .fillMaxWidth()
                        .height(50.dp),
                    shape = RoundedCornerShape(14.dp),
                    colors = ButtonDefaults.buttonColors(containerColor = AmoledColors.Primary),
                ) {
                    Icon(Icons.Rounded.VerifiedUser, contentDescription = null)
                    Spacer(Modifier.width(8.dp))
                    Text(
                        if (state.isCheckingConnection) "Проверка..." else "Проверить подключение",
                        fontWeight = FontWeight.Bold,
                    )
                }
            }
        }

        state.connectionStatus?.let { cs ->
            item {
                AmoledCard(elevated = true) {
                    SectionTitle("Результат проверки")
                    Spacer(Modifier.height(8.dp))
                    Text(
                        text = cs.message,
                        color = if (cs.connected) AmoledColors.Success else AmoledColors.Warning,
                        fontSize = 13.sp,
                        fontWeight = FontWeight.SemiBold,
                    )
                    Spacer(Modifier.height(8.dp))
                    CheckLine("Репозиторий найден", cs.repoExists)
                    CheckLine("Workflow monitor_24_7.yml", cs.workflowFound)
                    CheckLine("Доступ к Secrets", cs.canReadSecrets)
                    CheckLine("Доступ к Variables", cs.canReadVariables)
                }
            }
        }
    }
}

@Composable
private fun CheckLine(label: String, ok: Boolean) {
    Text(
        text = "${if (ok) "✅" else "❌"} $label",
        color = if (ok) AmoledColors.Text else AmoledColors.Muted,
        fontSize = 13.sp,
    )
}
