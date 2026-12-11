package com.tiktokbot.pult

import android.os.Bundle
import androidx.activity.ComponentActivity
import androidx.activity.compose.setContent
import androidx.activity.enableEdgeToEdge
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.rounded.Cookie
import androidx.compose.material.icons.rounded.Dashboard
import androidx.compose.material.icons.rounded.Key
import androidx.compose.material.icons.rounded.Tune
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.Icon
import androidx.compose.material3.NavigationBar
import androidx.compose.material3.NavigationBarItem
import androidx.compose.material3.NavigationBarItemDefaults
import androidx.compose.material3.Scaffold
import androidx.compose.material3.SnackbarHost
import androidx.compose.material3.SnackbarHostState
import androidx.compose.material3.Text
import androidx.compose.material3.TopAppBar
import androidx.compose.material3.TopAppBarDefaults
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.vector.ImageVector
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.lifecycle.viewmodel.compose.viewModel
import com.tiktokbot.pult.ui.MainViewModel
import com.tiktokbot.pult.ui.screens.AccessScreen
import com.tiktokbot.pult.ui.screens.DashboardScreen
import com.tiktokbot.pult.ui.screens.SessionScreen
import com.tiktokbot.pult.ui.screens.SettingsScreen
import com.tiktokbot.pult.ui.theme.AmoledColors
import com.tiktokbot.pult.ui.theme.TikTokBotPultTheme

class MainActivity : ComponentActivity() {
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        enableEdgeToEdge()
        setContent {
            TikTokBotPultTheme {
                TikTokBotPultApp()
            }
        }
    }
}

private data class NavTab(val label: String, val icon: ImageVector)

@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun TikTokBotPultApp(vm: MainViewModel = viewModel()) {
    val state by vm.state.collectAsState()
    var selectedTab by remember { mutableIntStateOf(0) }
    val snackbarHostState = remember { SnackbarHostState() }

    LaunchedEffect(state.snackbarMessage) {
        val msg = state.snackbarMessage
        if (!msg.isNullOrBlank()) {
            snackbarHostState.showSnackbar(msg)
            vm.consumeSnackbar()
        }
    }

    val tabs = listOf(
        NavTab("Пульт", Icons.Rounded.Dashboard),
        NavTab("Настройки", Icons.Rounded.Tune),
        NavTab("Сессия", Icons.Rounded.Cookie),
        NavTab("Доступ", Icons.Rounded.Key),
    )

    Scaffold(
        containerColor = AmoledColors.Background,
        snackbarHost = { SnackbarHost(snackbarHostState) },
        topBar = {
            TopAppBar(
                title = {
                    Text(
                        "Пульт TikTok-бота",
                        color = AmoledColors.Text,
                        fontWeight = FontWeight.Bold,
                        fontSize = 18.sp,
                    )
                },
                actions = {
                    val connected = state.connectionStatus?.connected == true
                    val chipColor = when {
                        connected -> AmoledColors.Success
                        state.githubToken.isBlank() -> AmoledColors.Muted
                        else -> AmoledColors.Warning
                    }
                    Row(
                        modifier = Modifier
                            .padding(end = 12.dp)
                            .clip(RoundedCornerShape(99.dp))
                            .background(AmoledColors.Elevated)
                            .border(1.dp, AmoledColors.Border, RoundedCornerShape(99.dp))
                            .padding(horizontal = 10.dp, vertical = 5.dp),
                        verticalAlignment = Alignment.CenterVertically,
                    ) {
                        Box(
                            modifier = Modifier
                                .size(8.dp)
                                .clip(CircleShape)
                                .background(chipColor),
                        )
                        Spacer(Modifier.width(6.dp))
                        Text(
                            text = when {
                                connected -> "GitHub OK"
                                state.githubToken.isBlank() -> "Нет токена"
                                else -> "Не проверен"
                            },
                            color = chipColor,
                            fontSize = 11.sp,
                            fontWeight = FontWeight.SemiBold,
                        )
                    }
                },
                colors = TopAppBarDefaults.topAppBarColors(containerColor = AmoledColors.Background),
            )
        },
        bottomBar = {
            NavigationBar(containerColor = AmoledColors.Card) {
                tabs.forEachIndexed { idx, tab ->
                    NavigationBarItem(
                        selected = selectedTab == idx,
                        onClick = { selectedTab = idx },
                        icon = { Icon(tab.icon, contentDescription = tab.label) },
                        label = { Text(tab.label, fontSize = 11.sp) },
                        colors = NavigationBarItemDefaults.colors(
                            selectedIconColor = AmoledColors.Primary,
                            selectedTextColor = AmoledColors.Primary,
                            unselectedIconColor = AmoledColors.Muted,
                            unselectedTextColor = AmoledColors.Muted,
                            indicatorColor = AmoledColors.Elevated,
                        ),
                    )
                }
            }
        },
    ) { innerPadding ->
        Box(
            modifier = Modifier
                .fillMaxSize()
                .padding(innerPadding),
        ) {
            when (selectedTab) {
                0 -> DashboardScreen(
                    state = state,
                    onRefresh = vm::refreshDashboard,
                    onStart247 = { vm.dispatchBot(testLatest = false) },
                    onTestLatest = { vm.dispatchBot(testLatest = true) },
                    onStop = vm::cancelActiveRun,
                )
                1 -> SettingsScreen(
                    state = state,
                    onTargetChange = vm::setTargetUsername,
                    onAddPhrase = vm::addCommentVariant,
                    onRemovePhrase = vm::removeCommentVariant,
                    onProxyChange = vm::setProxyInput,
                    onSave = vm::saveSettingsToGitHub,
                )
                2 -> SessionScreen(
                    state = state,
                    onExtractAndUpload = vm::extractCookiesAndUpload,
                )
                3 -> AccessScreen(
                    state = state,
                    onUpdateFields = vm::updateAccessFields,
                    onTestConnection = { vm.testConnection(state.ownerRepo, state.githubToken) },
                )
            }
        }
    }
}
