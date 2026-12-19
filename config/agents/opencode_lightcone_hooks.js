import { spawn } from "node:child_process"
import { resolve } from "node:path"

const DEFAULT_PLUGIN_ROOT =
  "/opt/neurodesktop/agent-skills/plugins/lightcone"

const SAVE_TOOLS = new Set(["write", "edit", "patch", "apply_patch"])
const HOOK_TIMEOUT_MS = 90_000

function hookRoot() {
  return process.env.NEURODESKTOP_LIGHTCONE_PLUGIN_ROOT || DEFAULT_PLUGIN_ROOT
}

function additionalContext(stdout) {
  try {
    const payload = JSON.parse(stdout)
    const context = payload?.hookSpecificOutput?.additionalContext
    return typeof context === "string" ? context.trim() : ""
  } catch {
    return ""
  }
}

function runHook(script, payload, cwd, timeoutMs) {
  const root = hookRoot()
  return new Promise((done) => {
    const child = spawn("bash", [`${root}/hooks/scripts/${script}`], {
      cwd,
      env: {
        ...process.env,
        CLAUDE_PLUGIN_ROOT: root,
        PLUGIN_ROOT: root,
      },
      stdio: ["pipe", "pipe", "ignore"],
    })
    let stdout = ""
    const timer = setTimeout(() => child.kill(), timeoutMs)

    child.stdout.setEncoding("utf8")
    child.stdout.on("data", (chunk) => {
      stdout += chunk
    })
    child.on("error", () => {
      clearTimeout(timer)
      done("")
    })
    child.on("close", (code) => {
      clearTimeout(timer)
      done(code === 0 ? additionalContext(stdout) : "")
    })
    child.stdin.end(JSON.stringify(payload))
  })
}

function toolPayload(event, directory) {
  const input = event.input && typeof event.input === "object" ? event.input : {}
  const rawPath =
    typeof input.filePath === "string"
      ? input.filePath
      : typeof input.path === "string"
        ? input.path
        : undefined
  const filePath = rawPath ? resolve(directory, rawPath) : undefined
  return {
    cwd: directory,
    session_id: event.sessionID,
    tool_name: event.tool,
    tool_input: {
      ...input,
      file_path: filePath,
    },
    tool_response: {
      filePath,
    },
  }
}

function appendContext(event, context) {
  if (!context || event.status !== "completed") return
  const content = event.result.content
  event.result = {
    ...event.result,
    content: Array.isArray(content)
      ? [...content, { type: "text", text: context }]
      : content
        ? `${content}\n\n${context}`
        : context,
  }
}

export default {
  id: "neurodesktop-lightcone-hooks",
  async setup(ctx) {
    const directory = ctx.location.directory
    // OpenCode has no SessionStart context channel. The session context hook
    // is the durable equivalent: both upstream SessionStart hooks run once
    // when the plugin loads and their results reach every model request.
    const sessionContexts = (
      await Promise.all([
        runHook("astra-session-start.sh", { cwd: directory }, directory, HOOK_TIMEOUT_MS),
        runHook("lightcone-session-start.sh", { cwd: directory }, directory, HOOK_TIMEOUT_MS),
      ])
    ).filter(Boolean)

    await ctx.session.hook("context", (event) => {
      for (const context of sessionContexts) {
        event.system.push({ type: "text", text: context })
      }
    })
    await ctx.tool.hook("execute.after", async (event) => {
      if (!SAVE_TOOLS.has(event.tool)) return

      const context = await runHook(
        "validate-on-save.sh",
        toolPayload(event, directory),
        directory,
        HOOK_TIMEOUT_MS,
      )
      appendContext(event, context)
    })
  },
}
