import { readFileSync } from "node:fs"
import { resolve } from "node:path"
import { fileURLToPath } from "node:url"
import { Plugin } from "@opencode/plugin"

// Из <имя_проекта>/opencode/plugins/ поднимаемся на 2 уровня вверх -> <имя_проекта>/.env
const envPath = resolve(fileURLToPath(new URL(".", import.meta.url)), "../../.env")

try {
    const content = readFileSync(envPath, "utf8")
    for (const line of content.split(/\r?\n/)) {
        const trimmed = line.trim()
        if (!trimmed || trimmed.startsWith("#")) continue
        const eqIdx = trimmed.indexOf("=")
        if (eqIdx === -1) continue
        const key = trimmed.slice(0, eqIdx).trim()
        const val = trimmed.slice(eqIdx + 1).trim().replace(/^['"]|['"]$/g, "")
        process.env[key] = val
    }
} catch (err) {
    // Не роняем плагин на этапе загрузки: фиксируем ошибку конфигурации,
    // чтобы она была явно диагностирована при первом вызове инструмента
    // (см. AGENTS.md, Tool Usage Rules: ошибка Tool должна быть явной и эскалируемой).
    process.env.CONFLUENCE_ENV_LOAD_ERROR = String(err)
    console.error(`[confluence] Не удалось прочитать .env по пути ${envPath}: ${String(err)}`)
}

function confluenceEnv() {
    if (process.env.CONFLUENCE_ENV_LOAD_ERROR) {
        throw new Error(
            `Confluence tool недоступен: ошибка загрузки конфигурации (.env). ${process.env.CONFLUENCE_ENV_LOAD_ERROR}`
        )
    }

    const baseUrl = process.env.CONFLUENCE_URL?.replace(/\/+$/, "")
    const email = process.env.CONFLUENCE_EMAIL
    const token = process.env.CONFLUENCE_API_TOKEN

    if (!baseUrl || !email || !token) {
        throw new Error(
            "Confluence tool недоступен: не заданы переменные окружения Confluence (CONFLUENCE_URL, CONFLUENCE_EMAIL, CONFLUENCE_API_TOKEN)"
        )
    }

    return {
        baseUrl,
        auth: Buffer.from(`${email}:${token}`).toString("base64")
    }
}

export default Plugin.define({
    id: "confluence",

    async setup(ctx) {
        await ctx.tool.transform((editor) => {
            editor.add({
                name: "confluence_get_page",
                description: "Получить страницу Confluence по pageId",
                input: {
                    type: "object",
                    properties: {
                        pageId: { type: "string", minLength: 1 }
                    },
                    required: ["pageId"],
                    additionalProperties: false
                },
                options: { codemode: true },
                execute: async (input, context) => {
                    const { pageId } = input as { pageId: string }
                    const { baseUrl, auth } = confluenceEnv()

                    // Read-only инструмент: допускается только GET (см. AGENTS.md, Source of Truth -> Confluence).
                    const response = await fetchWithRetry(
                        `${baseUrl}/wiki/api/v2/pages/${encodeURIComponent(pageId)}?body-format=storage`,
                        {
                            method: "GET",
                            headers: {
                                Authorization: `Basic ${auth}`,
                                Accept: "application/json"
                            },
                            signal: context.signal
                        }
                    )

                    if (!response.ok) {
                        throw new Error(
                            `Confluence API error: ${response.status} ${response.statusText}`
                        )
                    }

                    return { content: JSON.stringify(await response.json()) }
                }
            })
        })
    }
})

/**
 * Ограниченный retry для безопасных (read) операций.
 * Политика из AGENTS.md (Tool Usage Rules): не более 2 повторных попыток
 * с экспоненциально растущей паузой; только для временных сбоев.
 */
async function fetchWithRetry(url: string, init: RequestInit, maxRetries = 2): Promise<Response> {
    const retryableStatuses = new Set([429, 500, 502, 503, 504])
    let attempt = 0

    for (;;) {
        try {
            const response = await fetch(url, init)
            if (!retryableStatuses.has(response.status) || attempt >= maxRetries) {
                return response
            }
            attempt++
        } catch (err) {
            if (attempt >= maxRetries) throw err
            attempt++
        }
        // Экспоненциальная пауза: 500мс, 1000мс
        const delayMs = 500 * 2 ** (attempt - 1)
        await new Promise((resolve) => setTimeout(resolve, delayMs))
    }
}
