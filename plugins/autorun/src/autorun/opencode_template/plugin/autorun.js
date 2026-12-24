// OpenCode adapter for autorun's shared in-process daemon transport.
// Policy and command parsing remain in Python; this file maps OpenCode events
// to portable hook frames and native veto behavior.

import { allowNotice, createDaemonBridge, denialReason, isDegraded, responseMessage } from "./daemon-client.mjs"

const bridge = createDaemonBridge({
  cliType: "opencode",
  socketPath: __AUTORUN_SOCKET__,
  portFile: __AUTORUN_PORT_FILE__,
  hookEntryCommand: __AUTORUN_HOOK_ENTRY_COMMAND__,
})

// The model calls this through the `autorun` tool, so it runs as the model:
// commands that change permissions answer that only the user can run them.
export async function runArCommand(command, directory, sessionId) {
  // OpenCode also calls every exported function once at startup, as a plugin.
  if (typeof command !== "string") return {}
  return bridge.runCommand(command, directory, sessionId, {}, "model")
}

function promptText(parts) {
  return (Array.isArray(parts) ? parts : [])
    .filter((part) => part?.type === "text" && typeof part.text === "string")
    .map((part) => part.text)
    .join("\n")
}

function hasSyntheticPart(parts) {
  return (Array.isArray(parts) ? parts : []).some((part) => part?.synthetic === true)
}

const todoReplyKey = "todo.updated"

function modelText(response) {
  return response?.hookSpecificOutput?.additionalContext || ""
}

function sessionInfo(result) {
  return result?.data ?? result
}

function noticePart(message) {
  return {
    type: "text",
    text: `[autorun notice]\n${message}`,
    synthetic: true,
    metadata: { source: "autorun-hook" },
  }
}

async function logClient(client, directory, level, message) {
  if (typeof client?.app?.log !== "function") return
  try {
    await client.app.log({
      query: { directory },
      body: { service: "autorun", level, message },
    })
  } catch {
    // Logging is best-effort and must never write to the plugin process streams.
  }
}

async function surfaceStopDenial(client, sessionID, directory, reason) {
  const continuation = {
    path: { id: sessionID },
    query: { directory },
    body: {
      parts: [{
        type: "text",
        text: reason,
        synthetic: true,
        metadata: { source: "autorun-stop-gate" },
      }],
    },
  }
  if (typeof client?.session?.promptAsync === "function") {
    try {
      await client.session.promptAsync(continuation)
      return
    } catch (error) {
      await logClient(
        client,
        directory,
        "warn",
        `OpenCode promptAsync continuation failed: ${error instanceof Error ? error.message : String(error)}`,
      )
    }
  }
  if (typeof client?.session?.prompt === "function") {
    // prompt() resolves only when the whole turn ends. Awaiting it would hold
    // this idle handler for that long, so a failure is handled when it arrives.
    Promise.resolve()
      .then(() => client.session.prompt(continuation))
      .catch(async (error) => {
        await logClient(
          client,
          directory,
          "warn",
          `OpenCode prompt continuation failed: ${error instanceof Error ? error.message : String(error)}`,
        )
        await warnCannotContinue(client, directory, reason)
      })
    return
  }
  await warnCannotContinue(client, directory, reason)
}

// Text for the user alone: the model never sees a toast.
async function showUser(client, directory, message, duration = 12000) {
  if (typeof client?.tui?.showToast !== "function") return
  try {
    await client.tui.showToast({ query: { directory }, body: { title: "Autorun", message, variant: "warning", duration } })
  } catch {
    // A notice that cannot be shown must not fail the prompt or the tool.
  }
}

// OpenCode reports a prompt its plugin stopped as "Unexpected server error"
// and shows one toast at a time, so the reason follows that error's toast.
const heldPromptNoticeDelayMs = 400
function explainHeldPrompt(client, directory, parts, reason) {
  setTimeout(async () => {
    // With an attachment the text alone is not the prompt; the up arrow
    // brings back both.
    const textOnly = (Array.isArray(parts) ? parts : []).every((part) => part?.type === "text")
    if (textOnly && typeof client?.tui?.appendPrompt === "function") {
      await client.tui.appendPrompt({ query: { directory }, body: { text: promptText(parts) } }).catch(() => {})
    }
    await showUser(client, directory, reason, 30000)
  }, heldPromptNoticeDelayMs)
}

async function warnCannotContinue(client, directory, reason) {
  if (typeof client?.tui?.showToast === "function") {
    try {
      await client.tui.showToast({
        query: { directory },
        body: {
          title: "Autorun could not continue this session",
          message: `${reason}\n\nThis OpenCode client cannot enforce the continuation; continue manually.`,
          variant: "warning",
          duration: 12000,
        },
      })
      return
    } catch (error) {
      await logClient(
        client,
        directory,
        "warn",
        `OpenCode Stop warning toast failed: ${error instanceof Error ? error.message : String(error)}`,
      )
    }
  }
  await logClient(
    client,
    directory,
    "warn",
    `Stop blocked but this OpenCode client cannot continue the session: ${reason}`,
  )
}

export const AutorunPlugin = async ({ serverUrl, directory, client }) => {
  // A session's parent does not change. Eight entries bound retained session
  // ids; Map insertion order supplies the LRU. A failed SDK lookup covers this
  // prompt plus the next two, then one later prompt retries.
  const promptAuthors = new Map()
  const toolNotices = new Map()
  const promptAuthorCacheLimit = 8
  const failedLookupPromptCount = 3

  function cachePromptAuthor(sessionID, entry) {
    promptAuthors.delete(sessionID)
    promptAuthors.set(sessionID, entry)
    while (promptAuthors.size > promptAuthorCacheLimit) {
      promptAuthors.delete(promptAuthors.keys().next().value)
    }
    return entry
  }

  function cachedPromptAuthor(sessionID) {
    const entry = promptAuthors.get(sessionID)
    if (entry) cachePromptAuthor(sessionID, entry)
    return entry
  }

  async function promptAuthor(sessionID, parts) {
    // OpenCode marks compaction, plugin-injected parts, and autorun's own Stop
    // continuation as synthetic. Synthetic evidence outranks session shape.
    if (hasSyntheticPart(parts)) return "automation"
    if (!sessionID || typeof client?.session?.get !== "function") return "automation"

    const cached = cachedPromptAuthor(sessionID)
    if (cached?.author) {
      if (cached.author !== "automation") return cached.author
      if (cached.promptsRemaining > 0) {
        cached.promptsRemaining -= 1
        return "automation"
      }
      promptAuthors.delete(sessionID)
    } else if (cached?.lookup) {
      try {
        return await cached.lookup
      } catch {
        cachePromptAuthor(sessionID, {
          author: "automation",
          promptsRemaining: failedLookupPromptCount - 1,
        })
        return "automation"
      }
    }

    const lookup = client.session
      .get({ path: { id: sessionID }, query: { directory: String(directory ?? "") } })
      .then((result) => {
        const session = sessionInfo(result)
        if (!session || typeof session !== "object") throw new Error("session lookup returned no session")
        return session.parentID ? "subagent" : "user"
      })
    cachePromptAuthor(sessionID, { lookup })
    try {
      const author = await lookup
      cachePromptAuthor(sessionID, { author })
      return author
    } catch {
      cachePromptAuthor(sessionID, {
        author: "automation",
        promptsRemaining: failedLookupPromptCount - 1,
      })
      return "automation"
    }
  }

  // The newest assistant message that reported usage, for the cache guard:
  // OpenCode keeps no transcript file to name. With `limit`, OpenCode returns
  // the newest messages, oldest first; chat.message fires before the new
  // prompt is saved, so the last assistant entry is the previous response.
  async function lastResponseUsage(sessionID) {
    if (typeof client?.session?.messages !== "function") return undefined
    try {
      const messages = sessionInfo(await client.session.messages({
        path: { id: sessionID },
        query: { directory: String(directory ?? ""), limit: 4 },
      }))
      if (!Array.isArray(messages)) return undefined
      for (let index = messages.length - 1; index >= 0; index -= 1) {
        const info = messages[index]?.info
        if (info?.role !== "assistant" || !info.tokens || !info.time) continue
        const cache = info.tokens.cache ?? {}
        // An aborted request records zero tokens and wrote no cache.
        if (!((info.tokens.input ?? 0) + (cache.read ?? 0) + (cache.write ?? 0))) continue
        return { providerID: info.providerID, modelID: info.modelID, tokens: info.tokens, time: info.time }
      }
    } catch {
      // No reading means no cache notice; the prompt is never delayed by it.
    }
    return undefined
  }

  await bridge.askDaemon({
    hook_event_name: "OpenCodeAttach",
    server_url: String(serverUrl ?? ""),
    cwd: String(directory ?? ""),
  })

  const hooks = {
    "chat.message": async (input, output) => {
      const prompt = promptText(output?.parts)
      const author = await promptAuthor(input.sessionID, output?.parts)
      // Only a user's prompt is checked against the cache, so only it pays the lookup.
      const usage = author === "user" ? await lastResponseUsage(input.sessionID) : undefined
      const response = await bridge.askDaemon({
        hook_event_name: "UserPromptSubmit",
        session_id: input.sessionID,
        prompt,
        prompt_author: author,
        ...(usage ? { last_response_usage: usage } : {}),
        cwd: String(directory ?? ""),
      })
      const blocked = denialReason(response)
      if (blocked) {
        explainHeldPrompt(client, directory, output?.parts, blocked)
        throw new Error(blocked)
      }
      const forModel = modelText(response)
      if (forModel && Array.isArray(output?.parts)) output.parts.push(noticePart(forModel))
      const forUser = response?.systemMessage
      if (forUser && forUser !== forModel) await showUser(client, directory, forUser)
    },

    "tool.execute.before": async (input, output) => {
      const response = await bridge.askToolGate({
        hook_event_name: "PreToolUse",
        session_id: input.sessionID,
        tool_name: input.tool,
        tool_input: output?.args,
        cwd: String(directory ?? ""),
      })
      const reason = denialReason(response)
      if (reason) throw new Error(reason)
      const notice = allowNotice(response)
      if (notice) {
        if (!toolNotices.has(input.sessionID)) toolNotices.set(input.sessionID, new Map())
        toolNotices.get(input.sessionID).set(input.callID, notice)
        if (typeof client?.tui?.showToast === "function") {
          Promise.resolve().then(() => client.tui.showToast({
            query: { directory },
            body: { title: isDegraded(notice) ? "Autorun is degraded" : "Autorun", message: notice, variant: "warning" },
          })).catch(() => {})
        }
      }
    },

    "tool.execute.after": async (input, output) => {
      const notices = toolNotices.get(input.sessionID)
      const pending = [notices?.get(input.callID), notices?.get(todoReplyKey)]
      notices?.delete(input.callID)
      notices?.delete(todoReplyKey)
      if (notices?.size === 0) toolNotices.delete(input.sessionID)
      // Activity resets the Stop loop; todo.updated owns task-result capture.
      const response = await bridge.askDaemon({
        hook_event_name: "PostToolUse",
        session_id: input.sessionID,
        tool_name: input.tool,
        cwd: String(directory ?? ""),
      })
      const text = [...pending, modelText(response)].filter(Boolean).join("\n\n")
      if (!text || !output) return
      // An MCP tool's result is a content list; every other tool's is a string.
      if (typeof output.output === "string") output.output += `\n\n${text}`
      else if (Array.isArray(output.content)) output.content.push({ type: "text", text })
    },

    "experimental.session.compacting": async (input, output) => {
      const response = await bridge.askDaemon({
        hook_event_name: "PreCompact",
        session_id: input.sessionID,
        cwd: String(directory ?? ""),
      })
      const message = responseMessage(response)
      if (message && Array.isArray(output?.context)) output.context.push(message)
    },

    event: async ({ event }) => {
      const properties = event?.properties ?? {}
      if (event?.type === "session.deleted") {
        const sessionID = properties.sessionID ?? properties.id ?? properties.info?.id
        if (sessionID) promptAuthors.delete(String(sessionID))
        if (sessionID) toolNotices.delete(sessionID)
        if (sessionID) await bridge.askDaemon({
          hook_event_name: "SessionEnd",
          session_id: String(sessionID),
          cwd: String(directory ?? ""),
        })
        return
      }
      if (event?.type === "session.idle") {
        if (!properties.sessionID) return
        // The reading the daemon times its notice before cache expiry by.
        const usage = await lastResponseUsage(String(properties.sessionID))
        const response = await bridge.askDaemon({
          hook_event_name: "Stop",
          session_id: String(properties.sessionID),
          ...(usage ? { last_response_usage: usage } : {}),
          cwd: String(directory ?? ""),
        })
        const reason = denialReason(response)
        if (!reason) {
          const notice = allowNotice(response)
          if (notice && typeof client?.tui?.showToast === "function") {
            await client.tui.showToast({
              query: { directory },
              body: { title: "Autorun", message: notice, variant: "info" },
            }).catch(() => {})
          }
          return
        }
        await surfaceStopDenial(
          client,
          String(properties.sessionID),
          String(directory ?? ""),
          reason,
        )
        return
      }
      if (event?.type === "session.compacted") {
        if (!properties.sessionID) return
        await bridge.askDaemon({
          hook_event_name: "PostCompact",
          session_id: String(properties.sessionID),
          cwd: String(directory ?? ""),
        })
        return
      }
      if (event?.type !== "todo.updated") return
      const todos = properties.todos
      // No session id means no session to attribute the list to; sending ""
      // would file it under a per-process key every session shares.
      if (!properties.sessionID || !Array.isArray(todos)) return
      const sessionID = String(properties.sessionID)
      const reply = modelText(await bridge.askDaemon({
        hook_event_name: "PostToolUse",
        session_id: sessionID,
        tool_name: "todowrite",
        tool_input: { todos },
        tool_result: JSON.stringify({ todos }),
        cwd: String(directory ?? ""),
      }))
      // This event has no result to add to; the next finished tool carries it.
      if (reply) {
        if (!toolNotices.has(sessionID)) toolNotices.set(sessionID, new Map())
        toolNotices.get(sessionID).set(todoReplyKey, reply)
      }
    },

    dispose: async () => {
      await bridge.askDaemon({
        hook_event_name: "OpenCodeDetach",
        cwd: String(directory ?? ""),
      })
    },
  }

  // OpenCode supplies this package inside its Bun process. Bare-Bun transport
  // tests do not, so command registration is optional while tool veto remains
  // available.
  try {
    const { tool } = await import("@opencode-ai/plugin")
    hooks.tool = {
      autorun: tool({
        description:
          "Run an autorun command: status, help, or task (for example task status). " +
          "This model-callable tool cannot run commands reserved for a verified user prompt.",
        args: {
          command: tool.schema
            .string()
            .describe("command and arguments, e.g. 'status' or 'task status'"),
        },
        async execute({ command }, context) {
          return runArCommand(command, directory, context?.sessionID)
        },
      }),
    }
  } catch {
    // The veto is independent of optional command-tool packaging.
  }

  return hooks
}
