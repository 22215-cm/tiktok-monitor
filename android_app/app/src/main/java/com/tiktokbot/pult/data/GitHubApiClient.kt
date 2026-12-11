package com.tiktokbot.pult.data

import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import org.json.JSONArray
import org.json.JSONObject
import java.util.concurrent.TimeUnit

data class WorkflowRunInfo(
    val id: Long,
    val runNumber: Int,
    val status: String,
    val conclusion: String,
    val runStartedAt: String,
    val updatedAt: String,
    val event: String,
)

data class PublicKeyInfo(
    val keyId: String,
    val key: String,
)

data class ConnectionStatus(
    val connected: Boolean,
    val repoExists: Boolean,
    val workflowFound: Boolean,
    val canReadSecrets: Boolean,
    val canReadVariables: Boolean,
    val message: String,
)

class GitHubApiException(val code: Int, message: String) : Exception(message)

class GitHubApiClient {
    private val client = OkHttpClient.Builder()
        .connectTimeout(15, TimeUnit.SECONDS)
        .readTimeout(20, TimeUnit.SECONDS)
        .writeTimeout(20, TimeUnit.SECONDS)
        .build()

    private val jsonMedia = "application/json; charset=utf-8".toMediaType()

    private fun parseRepo(ownerRepo: String): Pair<String, String> {
        val parts = ownerRepo.trim().removePrefix("https://github.com/").removeSuffix(".git").split("/")
        if (parts.size != 2 || parts[0].isBlank() || parts[1].isBlank()) {
            throw IllegalArgumentException("Неверный формат репозитория (нужно owner/repo)")
        }
        return parts[0].trim() to parts[1].trim()
    }

    private suspend fun execute(
        method: String,
        url: String,
        token: String,
        bodyJson: String? = null,
    ): Pair<Int, String> = withContext(Dispatchers.IO) {
        val tok = token.trim()
        if (tok.isBlank()) {
            throw GitHubApiException(401, "Не задан GitHub Personal Access Token")
        }
        val reqBuilder = Request.Builder()
            .url(url)
            .header("Accept", "application/vnd.github+json")
            .header("X-GitHub-Api-Version", "2022-11-28")
            .header("Authorization", "Bearer $tok")

        when (method) {
            "GET" -> reqBuilder.get()
            "POST" -> reqBuilder.post((bodyJson ?: "{}").toRequestBody(jsonMedia))
            "PATCH" -> reqBuilder.patch((bodyJson ?: "{}").toRequestBody(jsonMedia))
            "PUT" -> reqBuilder.put((bodyJson ?: "{}").toRequestBody(jsonMedia))
            else -> throw IllegalArgumentException("Unsupported method $method")
        }

        client.newCall(reqBuilder.build()).execute().use { resp ->
            val raw = resp.body?.string().orEmpty()
            resp.code to raw
        }
    }

    private fun extractErrorMessage(code: Int, raw: String): String {
        val parsed = runCatching { JSONObject(raw).optString("message") }.getOrNull().orEmpty()
        return if (parsed.isNotBlank()) "HTTP $code: $parsed" else "HTTP $code"
    }

    suspend fun testConnection(ownerRepo: String, token: String): ConnectionStatus {
        val (owner, repo) = parseRepo(ownerRepo)
        val base = "https://api.github.com/repos/$owner/$repo"

        val (repoCode, repoBody) = execute("GET", base, token)
        if (repoCode !in 200..299) {
            return ConnectionStatus(
                connected = false,
                repoExists = false,
                workflowFound = false,
                canReadSecrets = false,
                canReadVariables = false,
                message = extractErrorMessage(repoCode, repoBody),
            )
        }

        val (wfCode, _) = execute("GET", "$base/actions/workflows/$WORKFLOW_FILE", token)
        val (secCode, _) = execute("GET", "$base/actions/secrets/public-key", token)
        val (varCode, _) = execute("GET", "$base/actions/variables", token)

        val wfOk = wfCode in 200..299
        val secOk = secCode in 200..299
        val varOk = varCode in 200..299
        val allOk = wfOk && secOk && varOk
        val msg = buildString {
            append(if (allOk) "Подключено: $owner/$repo" else "Частичный доступ: $owner/$repo")
            if (!wfOk) append(" • нет $WORKFLOW_FILE")
            if (!secOk) append(" • нет прав Secrets")
            if (!varOk) append(" • нет прав Variables")
        }
        return ConnectionStatus(
            connected = allOk,
            repoExists = true,
            workflowFound = wfOk,
            canReadSecrets = secOk,
            canReadVariables = varOk,
            message = msg,
        )
    }

    suspend fun getWorkflowRuns(ownerRepo: String, token: String): List<WorkflowRunInfo> {
        val (owner, repo) = parseRepo(ownerRepo)
        val url = "https://api.github.com/repos/$owner/$repo/actions/workflows/$WORKFLOW_FILE/runs?per_page=10"
        val (code, body) = execute("GET", url, token)
        if (code !in 200..299) {
            throw GitHubApiException(code, extractErrorMessage(code, body))
        }
        val root = JSONObject(body)
        val arr = root.optJSONArray("workflow_runs") ?: JSONArray()
        val result = ArrayList<WorkflowRunInfo>(arr.length())
        for (i in 0 until arr.length()) {
            val obj = arr.optJSONObject(i) ?: continue
            result.add(
                WorkflowRunInfo(
                    id = obj.optLong("id"),
                    runNumber = obj.optInt("run_number"),
                    status = obj.optString("status", "unknown"),
                    conclusion = obj.optString("conclusion", ""),
                    runStartedAt = obj.optString("run_started_at", obj.optString("created_at", "")),
                    updatedAt = obj.optString("updated_at", ""),
                    event = obj.optString("event", ""),
                )
            )
        }
        return result
    }

    suspend fun dispatchWorkflow(ownerRepo: String, token: String, testLatest: Boolean) {
        val (owner, repo) = parseRepo(ownerRepo)
        val url = "https://api.github.com/repos/$owner/$repo/actions/workflows/$WORKFLOW_FILE/dispatches"
        val payload = JSONObject()
            .put("ref", "main")
            .put("inputs", JSONObject().put("test_latest", if (testLatest) "true" else "false"))
            .toString()
        val (code, body) = execute("POST", url, token, payload)
        if (code !in 200..299) {
            throw GitHubApiException(code, extractErrorMessage(code, body))
        }
    }

    suspend fun cancelRun(ownerRepo: String, token: String, runId: Long) {
        val (owner, repo) = parseRepo(ownerRepo)
        val url = "https://api.github.com/repos/$owner/$repo/actions/runs/$runId/cancel"
        val (code, body) = execute("POST", url, token, "{}")
        if (code !in 200..299) {
            throw GitHubApiException(code, extractErrorMessage(code, body))
        }
    }

    suspend fun getVariable(ownerRepo: String, token: String, name: String): String? {
        val (owner, repo) = parseRepo(ownerRepo)
        val url = "https://api.github.com/repos/$owner/$repo/actions/variables/$name"
        val (code, body) = execute("GET", url, token)
        if (code == 404) return null
        if (code !in 200..299) {
            throw GitHubApiException(code, extractErrorMessage(code, body))
        }
        return JSONObject(body).optString("value", "")
    }

    suspend fun upsertVariable(ownerRepo: String, token: String, name: String, value: String) {
        val (owner, repo) = parseRepo(ownerRepo)
        val patchUrl = "https://api.github.com/repos/$owner/$repo/actions/variables/$name"
        val body = JSONObject().put("name", name).put("value", value).toString()
        val (patchCode, patchResp) = execute("PATCH", patchUrl, token, body)
        if (patchCode in 200..299) return
        if (patchCode != 404) {
            throw GitHubApiException(patchCode, extractErrorMessage(patchCode, patchResp))
        }
        val postUrl = "https://api.github.com/repos/$owner/$repo/actions/variables"
        val (postCode, postResp) = execute("POST", postUrl, token, body)
        if (postCode !in 200..299) {
            throw GitHubApiException(postCode, extractErrorMessage(postCode, postResp))
        }
    }

    suspend fun getSecretUpdatedAt(ownerRepo: String, token: String, name: String): String? {
        val (owner, repo) = parseRepo(ownerRepo)
        val url = "https://api.github.com/repos/$owner/$repo/actions/secrets/$name"
        val (code, body) = execute("GET", url, token)
        if (code == 404) return null
        if (code !in 200..299) {
            throw GitHubApiException(code, extractErrorMessage(code, body))
        }
        return JSONObject(body).optString("updated_at", "")
    }

    suspend fun getPublicKey(ownerRepo: String, token: String): PublicKeyInfo {
        val (owner, repo) = parseRepo(ownerRepo)
        val url = "https://api.github.com/repos/$owner/$repo/actions/secrets/public-key"
        val (code, body) = execute("GET", url, token)
        if (code !in 200..299) {
            throw GitHubApiException(code, extractErrorMessage(code, body))
        }
        val obj = JSONObject(body)
        return PublicKeyInfo(
            keyId = obj.getString("key_id"),
            key = obj.getString("key"),
        )
    }

    suspend fun putEncryptedSecret(ownerRepo: String, token: String, name: String, plainValue: String) {
        val (owner, repo) = parseRepo(ownerRepo)
        val pk = getPublicKey(ownerRepo, token)
        val encrypted = SealedBoxCrypto.encryptForGitHub(pk.key, plainValue)
        val url = "https://api.github.com/repos/$owner/$repo/actions/secrets/$name"
        val payload = JSONObject()
            .put("encrypted_value", encrypted)
            .put("key_id", pk.keyId)
            .toString()
        val (code, body) = execute("PUT", url, token, payload)
        if (code !in 200..299) {
            throw GitHubApiException(code, extractErrorMessage(code, body))
        }
    }

    companion object {
        const val WORKFLOW_FILE = "monitor_24_7.yml"
    }
}
