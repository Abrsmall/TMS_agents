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
    throw new Error(`Не удалось прочитать .env по пути ${envPath}: ${String(err)}`)
}

function confluenceEnv() {
    const baseUrl = process.env.CONFLUENCE_URL?.replace(/\/+$/, "")
    const email = process.env.CONFLUENCE_EMAIL
    const token = process.env.CONFLUENCE_API_TOKEN

    if (!baseUrl || !email || !token) {
        throw new Error(
            "Не заданы переменные окружения Confluence: CONFLUENCE_URL, CONFLUENCE_EMAIL, CONFLUENCE_API_TOKEN"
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

                    const response = await fetch(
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
