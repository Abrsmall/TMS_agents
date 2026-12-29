import { spawnSync } from "node:child_process"
import { existsSync, mkdirSync, writeFileSync } from "node:fs"
import { join, resolve } from "node:path"
import { fileURLToPath } from "node:url"
import { Plugin } from "@opencode/plugin"

// =============================================================================
// Артефакты прогона: единая точка записи (оба контура)
//
// Основной Workflow и eval-прогон используют одни и те же артефакты и схемы
// (contracts/schemas/*.json). Здесь один инструмент save_artifact с действиями:
//   save     — записать артефакт субагента (только DRAFT; FINALIZED → AccessDenied)
//   finalize — DRAFT → FINALIZED (только Orchestrator; блокируется, пока есть
//              открытые вопросы без ответа/IGNOR)
//   reopen   — FINALIZED → DRAFT (только Orchestrator)
//   status   — реестр прогона
//
// Уровни защиты (Defense in Depth):
//   1) агент/плагин: запись только своего артефакта и только в DRAFT;
//   2) оркестратор: finalize/reopen разрешены лишь при EVAL_ORCHESTRATOR=1
//      (переменную ставит только запуск прогона, не модель);
//   3) ОС: после FINALIZED файл физически read-only (chmod/attrib в Python).
//
// Адреса:
//   eval-прогон:       artifacts/eval_run_<eval_run_id>/<bucket>/<artifact>.json
//   основной Workflow: artifacts/<run_id>/<artifact>.json
// =============================================================================

const projectRoot = resolve(fileURLToPath(new URL(".", import.meta.url)), "../..")
const storeScript = join(projectRoot, "evals", "artifact_store.py")

const ARTIFACTS: Record<string, string> = {
    "requirement-reviewer": "requirement_review.json",
    "task-designer": "jira_tasks.json",
    "test-designer": "test_model.json",
}

type Action = "save" | "finalize" | "reopen" | "status"

function pythonCommand(): string[] {
    const candidates = [join(projectRoot, "scripts", "python.exe"), "python", "python3"]
    for (const candidate of candidates) {
        if (candidate === "python" || candidate === "python3" || existsSync(candidate)) {
            return [candidate]
        }
    }
    return ["python"]
}

function runStore(action: Action, args: Record<string, string | undefined>, env: NodeJS.ProcessEnv, flags: string[] = []) {
    const [python, ...rest] = pythonCommand()
    const cli = [
        ...rest,
        storeScript,
        action,
        "--eval-run", String(args.evalRunId ?? ""),
        ...(args.bucket ? ["--bucket", String(args.bucket)] : []),
        ...(args.agent ? ["--agent", String(args.agent)] : []),
        ...(args.file ? ["--file", String(args.file)] : []),
        ...flags,
    ]
    const result = spawnSync(python, cli, {
        cwd: projectRoot,
        encoding: "utf8",
        env,
        timeout: 30_000,
    })
    const stdout = (result.stdout || "").trim()
    const stderr = (result.stderr || "").trim()
    return {
        code: result.status ?? 1,
        stdout,
        stderr,
        message: [stdout, stderr].filter(Boolean).join("\n"),
    }
}

/** Уровень оркестратора: задан явно запуском прогона (не моделью). */
function isOrchestratorLevel(env: NodeJS.ProcessEnv) {
    return env.EVAL_ORCHESTRATOR === "1" && Boolean(env.EVAL_EVAL_RUN_ID)
}

/**
 * Адрес артефакта. Контуры не смешиваются:
 *   eval-прогон:       eval_run_id (обязательно с префиксом eval_run_) + bucket из окружения;
 *   основной Workflow: run_id (run_<...>) — адрес артефактов, без bucket.
 */
function resolveAddress(env: NodeJS.ProcessEnv) {
    const explicitEval = env.EVAL_EVAL_RUN_ID || ""
    const runId = env.EVAL_RUN_ID || env.RUN_ID || ""
    const isEval = Boolean(explicitEval) || runId.startsWith("eval_run_") || runId.startsWith("eval_")
    if (isEval) {
        const evalRunId = explicitEval || runId
        const bucket = env.EVAL_BUCKET || ""
        return { evalRunId, bucket, bucketRequired: true }
    }
    return { evalRunId: runId, bucket: "", bucketRequired: false }
}

export default Plugin.define({
    id: "artifact-store",

    async setup(ctx) {
        await ctx.tool.transform((editor) => {
            editor.add({
                name: "save_artifact",
                description:
                    "Сохранить/зафиксировать артефакт субагента (requirement_review / jira_tasks / test_model). " +
                    "DRAFT можно перезаписывать его Producer'у; FINALIZED защищён от записи (AccessDenied) " +
                    "и выставляется только Orchestrator после Quality Gate и закрытия открытых вопросов.",
                input: {
                    type: "object",
                    properties: {
                        action: {
                            type: "string",
                            enum: ["save", "finalize", "reopen", "status"],
                            description: "save — записать документ (DRAFT); finalize/reopen — только Orchestrator.",
                        },
                        bucket: {
                            type: "string",
                            description: "Каталог прогона: page_id / inline-<case_id> (eval) или <run_id> (основной Workflow).",
                        },
                        agent: {
                            type: "string",
                            enum: Object.keys(ARTIFACTS),
                            description: "Агент-владелец артефакта.",
                        },
                        payload: {
                            type: "object",
                            description: "Документ артефакта (action=save) по contracts/schemas/*.schema.json.",
                        },
                        force: {
                            type: "boolean",
                            description: "finalize: зафиксировать, несмотря на открытые вопросы (только Orchestrator, фиксируется в артефакте).",
                        },
                    },
                    required: ["action"],
                    additionalProperties: false,
                },
                options: { codemode: true },
                execute: async (input: any) => {
                    const action = String(input.action || "save") as Action
                    const env = { ...process.env }
                    const { evalRunId, bucket: defaultBucket, bucketRequired } = resolveAddress(env)
                    const attemptedAgent = String(input.agent || "")
                    const fixedAgent = env.EVAL_AGENT || ""
                    const orchestrator = isOrchestratorLevel(env)

                    if (action === "status") {
                        const out = runStore("status", { evalRunId }, env)
                        if (out.code !== 0) {
                            throw new Error(`save_artifact: ${out.message || "нет реестра"}`)
                        }
                        return { content: out.stdout || "{}" }
                    }

                    if (!evalRunId) {
                        throw new Error(
                            "save_artifact недоступен: не задан адрес прогона (EVAL_EVAL_RUN_ID или EVAL_RUN_ID). " +
                            "Зафиксируй блокировку сохранения артефакта и эскалируй — не пиши файл в обход."
                        )
                    }

                    const agent = fixedAgent || attemptedAgent
                    if (!agent || !ARTIFACTS[agent]) {
                        throw new Error(`неизвестный агент: ${attemptedAgent || "(не задан)"}`)
                    }
                    if (fixedAgent && attemptedAgent && attemptedAgent !== fixedAgent) {
                        throw new Error(
                            `AccessDenied: агент ${fixedAgent} не может записывать артефакт другого агента (${attemptedAgent}).`
                        )
                    }

                    const bucket = String(input.bucket || defaultBucket)
                    if (bucketRequired && !bucket) {
                        throw new Error("save_artifact: в eval-прогоне не задан bucket (page_id / inline-<case_id>)")
                    }

                    if (action === "finalize" || action === "reopen") {
                        if (!orchestrator) {
                            throw new Error(
                                "AccessDenied: Artifact is locked. Перевод DRAFT→FINALIZED выполняет " +
                                "только Orchestrator после Quality Gate и решения человека (EVAL_ORCHESTRATOR=1)."
                            )
                        }
                        if (!bucket) {
                            throw new Error("save_artifact: не задан bucket (page_id / inline-<case_id> / run_id)")
                        }
                        const flags = action === "finalize" && input.force ? ["--force"] : []
                        const out = runStore(action, { evalRunId, bucket, agent }, env, flags)
                        if (out.code === 3) {
                            throw new Error(out.message || "AccessDenied: Artifact is locked.")
                        }
                        if (out.code === 4) {
                            throw new Error(
                                `${out.message}. Артефакт остаётся DRAFT: получи ответ человека (ANSWERED) ` +
                                "или явную команду IGNOR, затем повтори finalize."
                            )
                        }
                        if (out.code !== 0) {
                            throw new Error(`save_artifact[${action}]: ${out.message || "ошибка"}`)
                        }
                        return {
                            content: JSON.stringify({
                                action,
                                agent,
                                bucket,
                                lifecycle_status: action === "finalize" ? "FINALIZED" : "DRAFT",
                            }),
                        }
                    }

                    const payload = input.payload
                    if (!payload || typeof payload !== "object") {
                        throw new Error("save_artifact: payload должен быть JSON-объектом (документ по схеме)")
                    }

                    const tmpDir = join(projectRoot, "evals", "results", ".tmp")
                    mkdirSync(tmpDir, { recursive: true })
                    const file = join(tmpDir, `payload_${Date.now()}_${Math.random().toString(16).slice(2)}.json`)
                    writeFileSync(file, JSON.stringify(payload), "utf8")

                    const out = runStore("save", { evalRunId, bucket, agent, file }, env)
                    if (out.code === 3) {
                        throw new Error(
                            `${out.message} Артефакт зафиксирован (FINALIZED): перезапись запрещена. ` +
                            "Если нужна новая итерация — это действие Orchestrator (reopen)."
                        )
                    }
                    if (out.code !== 0) {
                        throw new Error(`save_artifact: ${out.message || "ошибка записи"}`)
                    }
                    return {
                        content: JSON.stringify({
                            saved: true,
                            agent,
                            bucket,
                            lifecycle_status: "DRAFT",
                            path: out.stdout.split("\n").pop(),
                        }),
                    }
                },
            })
        })
    },
})
