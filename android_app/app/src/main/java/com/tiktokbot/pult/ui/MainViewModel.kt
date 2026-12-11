package com.tiktokbot.pult.ui

import android.app.Application
import android.webkit.CookieManager
import androidx.lifecycle.AndroidViewModel
import androidx.lifecycle.viewModelScope
import com.tiktokbot.pult.data.ConnectionStatus
import com.tiktokbot.pult.data.CryptoPrefs
import com.tiktokbot.pult.data.GitHubApiClient
import com.tiktokbot.pult.data.WorkflowRunInfo
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.launch
import org.json.JSONArray
import org.json.JSONObject
import java.time.Duration
import java.time.Instant

data class MainUiState(
    val ownerRepo: String = CryptoPrefs.DEFAULT_REPO,
    val githubToken: String = "",
    val connectionStatus: ConnectionStatus? = null,
    val isCheckingConnection: Boolean = false,

    val runs: List<WorkflowRunInfo> = emptyList(),
    val isLoadingDashboard: Boolean = false,
    val isDispatching: Boolean = false,
    val remainingSeconds: Long? = null,

    val targetUsername: String = "",
    val commentVariants: List<String> = listOf("красотка ❤️", "вау ✨"),
    val proxyInput: String = "",
    val savedProxyPresent: Boolean = false,
    val proxyUpdatedAt: String? = null,
    val isSavingSettings: Boolean = false,

    val tiktokStateUpdatedAt: String? = null,
    val sessionUploadStep: String? = null,
    val isUploadingSession: Boolean = false,

    val snackbarMessage: String? = null,
)

class MainViewModel(app: Application) : AndroidViewModel(app) {
    private val prefs = CryptoPrefs(app.applicationContext)
    private val api = GitHubApiClient()

    private val _state = MutableStateFlow(
        MainUiState(
            ownerRepo = prefs.ownerRepo,
            githubToken = prefs.githubToken,
            proxyInput = prefs.cachedProxy,
        )
    )
    val state: StateFlow<MainUiState> = _state.asStateFlow()

    private var tickerJob: Job? = null

    init {
        if (prefs.githubToken.isNotBlank()) {
            testConnection(prefs.ownerRepo, prefs.githubToken, silent = true)
            refreshAll()
        }
    }

    fun consumeSnackbar() {
        _state.update { it.copy(snackbarMessage = null) }
    }

    private fun showMessage(msg: String) {
        _state.update { it.copy(snackbarMessage = msg) }
    }

    fun updateAccessFields(ownerRepo: String, token: String) {
        _state.update { it.copy(ownerRepo = ownerRepo, githubToken = token) }
    }

    fun testConnection(ownerRepo: String, token: String, silent: Boolean = false) {
        val cleanRepo = ownerRepo.trim().ifBlank { CryptoPrefs.DEFAULT_REPO }
        val cleanTok = token.trim()
        prefs.ownerRepo = cleanRepo
        prefs.githubToken = cleanTok
        _state.update {
            it.copy(
                ownerRepo = cleanRepo,
                githubToken = cleanTok,
                isCheckingConnection = true,
            )
        }
        viewModelScope.launch {
            runCatching { api.testConnection(cleanRepo, cleanTok) }
                .onSuccess { status ->
                    _state.update { it.copy(connectionStatus = status, isCheckingConnection = false) }
                    if (!silent) showMessage(status.message)
                    if (status.repoExists) refreshAll()
                }
                .onFailure { err ->
                    val status = ConnectionStatus(
                        connected = false,
                        repoExists = false,
                        workflowFound = false,
                        canReadSecrets = false,
                        canReadVariables = false,
                        message = err.message ?: "Ошибка подключения",
                    )
                    _state.update { it.copy(connectionStatus = status, isCheckingConnection = false) }
                    if (!silent) showMessage(status.message)
                }
        }
    }

    fun refreshAll() {
        refreshDashboard()
        loadSettings()
        loadSessionStatus()
    }

    fun refreshDashboard() {
        val s = _state.value
        if (s.githubToken.isBlank()) return
        _state.update { it.copy(isLoadingDashboard = true) }
        viewModelScope.launch {
            runCatching {
                val runs = api.getWorkflowRuns(s.ownerRepo, s.githubToken)
                val target = runCatching {
                    api.getVariable(s.ownerRepo, s.githubToken, "BOT_TARGET_USERNAME")
                }.getOrNull()
                val proxyUpdated = runCatching {
                    api.getSecretUpdatedAt(s.ownerRepo, s.githubToken, "RESIDENTIAL_PROXY")
                }.getOrNull()
                Triple(runs, target, proxyUpdated)
            }.onSuccess { (runs, target, proxyUpdated) ->
                _state.update { cur ->
                    cur.copy(
                        runs = runs,
                        targetUsername = target?.takeIf { it.isNotBlank() } ?: cur.targetUsername,
                        savedProxyPresent = proxyUpdated != null,
                        proxyUpdatedAt = proxyUpdated,
                        isLoadingDashboard = false,
                    )
                }
                restartCountdownIfNeeded(runs.firstOrNull())
            }.onFailure { err ->
                _state.update { it.copy(isLoadingDashboard = false) }
                showMessage(err.message ?: "Не удалось обновить статус")
            }
        }
    }

    private fun restartCountdownIfNeeded(latest: WorkflowRunInfo?) {
        tickerJob?.cancel()
        if (latest == null || (latest.status != "in_progress" && latest.status != "queued")) {
            _state.update { it.copy(remainingSeconds = null) }
            return
        }
        tickerJob = viewModelScope.launch {
            while (true) {
                val startedAt = runCatching { Instant.parse(latest.runStartedAt) }.getOrNull()
                val rem = if (startedAt != null) {
                    val elapsed = Duration.between(startedAt, Instant.now()).seconds.coerceAtLeast(0)
                    (MAX_RUNTIME_SECONDS - elapsed).coerceAtLeast(0)
                } else {
                    MAX_RUNTIME_SECONDS
                }
                _state.update { it.copy(remainingSeconds = rem) }
                delay(1000L)
            }
        }
    }

    fun dispatchBot(testLatest: Boolean) {
        val s = _state.value
        _state.update { it.copy(isDispatching = true) }
        viewModelScope.launch {
            runCatching {
                api.dispatchWorkflow(s.ownerRepo, s.githubToken, testLatest)
            }.onSuccess {
                showMessage(if (testLatest) "Тест на посте запущен" else "Монитор 24/7 запущен")
                delay(1800L)
                _state.update { it.copy(isDispatching = false) }
                refreshDashboard()
            }.onFailure { err ->
                _state.update { it.copy(isDispatching = false) }
                showMessage(err.message ?: "Ошибка запуска workflow")
            }
        }
    }

    fun cancelActiveRun() {
        val s = _state.value
        val activeRun = s.runs.firstOrNull { it.status == "in_progress" || it.status == "queued" }
        if (activeRun == null) {
            showMessage("Нет активного запуска для остановки")
            return
        }
        _state.update { it.copy(isDispatching = true) }
        viewModelScope.launch {
            runCatching {
                api.cancelRun(s.ownerRepo, s.githubToken, activeRun.id)
            }.onSuccess {
                showMessage("Отправлен запрос на остановку #${activeRun.runNumber}")
                delay(1500L)
                _state.update { it.copy(isDispatching = false) }
                refreshDashboard()
            }.onFailure { err ->
                _state.update { it.copy(isDispatching = false) }
                showMessage(err.message ?: "Не удалось остановить запуск")
            }
        }
    }

    fun loadSettings() {
        val s = _state.value
        if (s.githubToken.isBlank()) return
        viewModelScope.launch {
            val target = runCatching {
                api.getVariable(s.ownerRepo, s.githubToken, "BOT_TARGET_USERNAME")
            }.getOrNull()
            val variantsRaw = runCatching {
                api.getVariable(s.ownerRepo, s.githubToken, "BOT_COMMENT_VARIANTS")
            }.getOrNull()
            val proxyUpdated = runCatching {
                api.getSecretUpdatedAt(s.ownerRepo, s.githubToken, "RESIDENTIAL_PROXY")
            }.getOrNull()

            val parsedVariants = parseVariantsString(variantsRaw)
            _state.update { cur ->
                cur.copy(
                    targetUsername = target ?: cur.targetUsername,
                    commentVariants = if (parsedVariants.isNotEmpty()) parsedVariants else cur.commentVariants,
                    savedProxyPresent = proxyUpdated != null,
                    proxyUpdatedAt = proxyUpdated,
                )
            }
        }
    }

    private fun parseVariantsString(raw: String?): List<String> {
        val trimmed = raw?.trim().orEmpty()
        if (trimmed.isBlank()) return emptyList()
        if (trimmed.startsWith("[")) {
            val arr = runCatching { JSONArray(trimmed) }.getOrNull()
            if (arr != null) {
                return buildList {
                    for (i in 0 until arr.length()) {
                        val v = arr.optString(i).trim()
                        if (v.isNotBlank()) add(v)
                    }
                }
            }
        }
        return trimmed.split("||").map { it.trim() }.filter { it.isNotBlank() }
    }

    fun setTargetUsername(value: String) {
        _state.update { it.copy(targetUsername = value) }
    }

    fun addCommentVariant(phrase: String) {
        val clean = phrase.trim()
        if (clean.isBlank()) return
        _state.update { cur ->
            if (clean in cur.commentVariants) cur
            else cur.copy(commentVariants = cur.commentVariants + clean)
        }
    }

    fun removeCommentVariant(phrase: String) {
        _state.update { cur ->
            cur.copy(commentVariants = cur.commentVariants.filterNot { it == phrase })
        }
    }

    fun setProxyInput(value: String) {
        _state.update { it.copy(proxyInput = value) }
    }

    fun saveSettingsToGitHub() {
        val s = _state.value
        val cleanTarget = s.targetUsername.trim().removePrefix("@").trim()
        if (cleanTarget.isBlank() || !USERNAME_REGEX.matches(cleanTarget)) {
            showMessage("Укажите корректный @username (латиница, цифры, _ и .)")
            return
        }
        if (s.commentVariants.isEmpty()) {
            showMessage("Добавьте хотя бы одну фразу комментария")
            return
        }

        _state.update { it.copy(isSavingSettings = true) }
        viewModelScope.launch {
            runCatching {
                api.upsertVariable(s.ownerRepo, s.githubToken, "BOT_TARGET_USERNAME", cleanTarget)
                val variantsJson = JSONArray(s.commentVariants).toString()
                api.upsertVariable(s.ownerRepo, s.githubToken, "BOT_COMMENT_VARIANTS", variantsJson)

                val proxyClean = s.proxyInput.trim()
                if (proxyClean.isNotBlank() && proxyClean != prefs.cachedProxy) {
                    api.putEncryptedSecret(s.ownerRepo, s.githubToken, "RESIDENTIAL_PROXY", proxyClean)
                    prefs.cachedProxy = proxyClean
                } else if (proxyClean.isNotBlank()) {
                    prefs.cachedProxy = proxyClean
                }
            }.onSuccess {
                _state.update { it.copy(isSavingSettings = false, targetUsername = cleanTarget) }
                showMessage("Настройки сохранены в GitHub")
                loadSettings()
            }.onFailure { err ->
                _state.update { it.copy(isSavingSettings = false) }
                showMessage(err.message ?: "Ошибка сохранения в GitHub")
            }
        }
    }

    fun loadSessionStatus() {
        val s = _state.value
        if (s.githubToken.isBlank()) return
        viewModelScope.launch {
            val updated = runCatching {
                api.getSecretUpdatedAt(s.ownerRepo, s.githubToken, "TIKTOK_STATE_JSON")
            }.getOrNull()
            _state.update { it.copy(tiktokStateUpdatedAt = updated) }
        }
    }

    fun extractCookiesAndUpload() {
        val s = _state.value
        if (s.githubToken.isBlank()) {
            showMessage("Сначала настройте GitHub токен во вкладке «Доступ»")
            return
        }
        _state.update { it.copy(isUploadingSession = true, sessionUploadStep = "Чтение кук из WebView...") }
        viewModelScope.launch {
            runCatching {
                val cm = CookieManager.getInstance()
                cm.flush()
                val cookieMap = linkedMapOf<String, String>()
                for (url in listOf("https://www.tiktok.com", "https://tiktok.com")) {
                    val raw = cm.getCookie(url).orEmpty()
                    raw.split(";").forEach { pair ->
                        val eq = pair.indexOf('=')
                        if (eq > 0) {
                            val name = pair.substring(0, eq).trim()
                            val value = pair.substring(eq + 1).trim()
                            if (name.isNotBlank()) cookieMap[name] = value
                        }
                    }
                }
                if (cookieMap.isEmpty() || (!cookieMap.containsKey("sessionid") && !cookieMap.containsKey("sid_tt"))) {
                    error("Сессионные куки (sessionid/sid_tt) не найдены — сначала войдите в TikTok")
                }

                _state.update { it.copy(sessionUploadStep = "Сборка Playwright storage_state (${cookieMap.size} кук)...") }
                val cookiesArr = JSONArray()
                val expiresSec = (System.currentTimeMillis() / 1000L) + 180L * 24L * 3600L
                for ((name, value) in cookieMap) {
                    cookiesArr.put(
                        JSONObject()
                            .put("name", name)
                            .put("value", value)
                            .put("domain", ".tiktok.com")
                            .put("path", "/")
                            .put("expires", expiresSec)
                            .put("httpOnly", false)
                            .put("secure", true)
                            .put("sameSite", "None")
                    )
                }
                val storageState = JSONObject()
                    .put("cookies", cookiesArr)
                    .put("origins", JSONArray())
                    .toString()

                _state.update { it.copy(sessionUploadStep = "Шифрование SealedBox и отправка в GitHub...") }
                api.putEncryptedSecret(s.ownerRepo, s.githubToken, "TIKTOK_STATE_JSON", storageState)
            }.onSuccess {
                _state.update { it.copy(isUploadingSession = false, sessionUploadStep = "Готово! TIKTOK_STATE_JSON обновлён.") }
                showMessage("Куки успешно загружены в TIKTOK_STATE_JSON")
                loadSessionStatus()
            }.onFailure { err ->
                _state.update { it.copy(isUploadingSession = false, sessionUploadStep = "Ошибка: ${err.message}") }
                showMessage(err.message ?: "Ошибка экспорта кук")
            }
        }
    }

    companion object {
        const val MAX_RUNTIME_SECONDS = 19800L
        private val USERNAME_REGEX = Regex("^[A-Za-z0-9_.]{2,32}$")
    }
}
