import type { ExtensionAPI, ExtensionContext } from "@earendil-works/pi-coding-agent";
import { createRequire } from "node:module";
import { isAbsolute } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import { allowNotice, autorunDisabled, createDaemonBridge, denialReason, isDegraded, responseMessage } from "./daemon-client.mjs";

const TASK_STATUSES = ["pending", "in_progress", "completed", "deleted"];
const TASK_ID_SCHEMA = {
  type: "string",
  minLength: 1,
  description: "Non-empty ID returned by TaskCreate",
};
const TaskCreateParameters = {
  type: "object",
  properties: {
    subject: { type: "string", description: "Short imperative task title" },
    description: { type: "string", description: "Concrete completion requirements" },
    activeForm: { type: "string", description: "Present-progress activity label" },
  },
  required: ["subject"],
  additionalProperties: false,
};
const TaskUpdateFields = {
  subject: { type: "string" },
  description: { type: "string" },
  activeForm: { type: "string" },
  status: { type: "string", enum: TASK_STATUSES, description: "Replacement status; deleted is the delete operation." },
  addBlockedBy: {
    type: "array",
    items: { type: "string", minLength: 1 },
    description: "Additional blocker IDs to append; [] makes no change.",
  },
  addBlocks: {
    type: "array",
    items: { type: "string", minLength: 1 },
    description: "Additional dependent IDs to append; [] makes no change.",
  },
};
const TaskUpdateParameters = {
  type: "object",
  properties: {
    taskId: TASK_ID_SCHEMA,
    ...TaskUpdateFields,
    taskUpdates: {
      type: "array",
      minItems: 1,
      description: "Atomic per-task updates; use this instead of taskId. Each taskId must be unique.",
      items: {
        type: "object",
        properties: {
          taskId: TASK_ID_SCHEMA,
          ...TaskUpdateFields,
        },
        required: ["taskId"],
        additionalProperties: false,
      },
    },
  },
  anyOf: [
    { required: ["taskId"], not: { required: ["taskUpdates"] } },
    { required: ["taskUpdates"], not: { required: ["taskId"] } },
  ],
  required: [],
  additionalProperties: false,
};
const TaskListParameters = {
  type: "object",
  properties: {},
  additionalProperties: false,
};
const TaskGetParameters = {
  type: "object",
  properties: {
    taskId: TASK_ID_SCHEMA,
  },
  required: ["taskId"],
  additionalProperties: false,
};

const bridge = createDaemonBridge({
  cliType: __AUTORUN_CLI_TYPE__,
  socketPath: __AUTORUN_SOCKET__,
  portFile: __AUTORUN_PORT_FILE__,
  hookEntryCommand: __AUTORUN_HOOK_ENTRY_COMMAND__,
  inprocessCapabilities: ["response_projection_v2", "task_operations_v1"],
});

// Fallback only. The daemon mints task ids (task_next_id_v1) so they are the
// session's sequential integers, the same shape Claude Code uses; this
// harness-prefixed random id is used only when no daemon answers, and the
// PostToolUse receipt then confirms or flags it as before.
export function createTaskId(): string {
  const random = globalThis.crypto?.randomUUID?.().replaceAll("-", "");
  const prefix = __AUTORUN_CLI_TYPE__;
  return random
    ? `${prefix}-${random}`
    : `${prefix}-${Date.now()}-${Math.random().toString(36).slice(2)}`;
}

async function mintTaskId(ctx: ExtensionContext, pi: ExtensionAPI): Promise<string> {
  const response = await bridge.askDaemon(operationFrame(ctx, "task_next_id_v1", pi));
  const operation = response?._autorun_bridge;
  const minted = operation?.operation === "task_next_id_v1" ? operation.task_id : undefined;
  return typeof minted === "string" && minted.trim() ? minted : createTaskId();
}

// With AUTORUN_DISABLE set the bridge asks the daemon nothing, so a missing
// answer means autorun is stood down, not that the daemon failed.
const TASKS_DISABLED = "autorun is disabled (AUTORUN_DISABLE is set). Unset AUTORUN_DISABLE to track tasks.";

function textResult(text: string, details: Record<string, unknown>) {
  return { content: [{ type: "text" as const, text }], details };
}

function confirmedTaskText(task: Record<string, any>): string {
  const subject = String(task.subject ?? "").trim();
  return `Task ${task.id} [${task.status}]${subject ? ` ${subject}` : ""}`;
}

function throwIfAborted(signal: AbortSignal | undefined): void {
  if (signal?.aborted) throw signal.reason ?? new Error("Task operation aborted");
}

function sessionId(ctx: ExtensionContext): string {
  return ctx.sessionManager.getSessionId();
}

function boundedTranscript(ctx: ExtensionContext): unknown[] {
  const messages = ctx.sessionManager.buildSessionContext().messages;
  const limit = 64 * 1024;
  const recent: unknown[] = [];
  let bytes = 2;
  for (let index = messages.length - 1; index >= 0; index -= 1) {
    const message = messages[index];
    const encoded = JSON.stringify(message);
    const messageBytes = Buffer.byteLength(encoded, "utf8") + (recent.length > 0 ? 1 : 0);
    if (bytes + messageBytes > limit) break;
    recent.unshift(message);
    bytes += messageBytes;
  }
  return recent;
}

function runtimeMetadata(
  ctx: ExtensionContext,
  pi: ExtensionAPI,
): Record<string, unknown> {
  const metadata: Record<string, unknown> = {};
  // Pi core declares `getActiveTools(): string[]` on ExtensionAPI (verified in
  // @earendil-works/pi-coding-agent dist/core/extensions/types.d.ts), and has
  // since long before this extension existed. The defensive check keeps
  // synthetic/third-party ExtensionAPI shims fail-open.
  if (typeof pi.getActiveTools === "function") {
    try {
      metadata.active_tools = pi.getActiveTools();
    } catch {
      // Capability telemetry must not break command or lifecycle delivery.
    }
  }
  // PI_SUBAGENT_* is a convention of the third-party `pi-subagents` package
  // (github.com/nicobailon/pi-subagents), not a Pi core guarantee: core sets
  // no environment on the children its bundled subagent example spawns. So
  // absence is the normal case, and it has to degrade to "this is a top-level
  // agent" rather than to a wrong identity. Do not promote these reads to a
  // required contract without checking that source again.
  if (process.env.PI_SUBAGENT_CHILD !== "1") return metadata;

  const runId = process.env.PI_SUBAGENT_RUN_ID?.trim() || sessionId(ctx);
  const childIndex = process.env.PI_SUBAGENT_CHILD_INDEX?.trim();
  metadata.agent_id = childIndex ? `${runId}:${childIndex}` : runId;
  const agentType = process.env.PI_SUBAGENT_CHILD_AGENT?.trim();
  if (agentType) metadata.agent_type = agentType;
  return metadata;
}

function frame(
  ctx: ExtensionContext,
  event: string,
  pi: ExtensionAPI,
): Record<string, unknown> {
  return {
    hook_event_name: event,
    session_id: sessionId(ctx),
    transcript_path: ctx.sessionManager.getSessionFile(),
    session_transcript: boundedTranscript(ctx),
    cwd: ctx.cwd,
    ...runtimeMetadata(ctx, pi),
  };
}

// In-process task operations (mint, get, list, reproject) read task state
// only, so they send no transcript: a mint costs a few hundred bytes on the
// socket instead of the bounded 64 KiB projection that policy events carry.
function operationFrame(
  ctx: ExtensionContext,
  operation: string,
  pi: ExtensionAPI,
): Record<string, unknown> {
  return {
    hook_event_name: "AutorunOperation",
    session_id: sessionId(ctx),
    transcript_path: ctx.sessionManager.getSessionFile(),
    cwd: ctx.cwd,
    inprocess_operation: operation,
    ...runtimeMetadata(ctx, pi),
  };
}

// Pi's input event says where a prompt came from. Only a prompt the user
// typed is the user's (= autorun.core.resolve_prompt_author); one sent over
// RPC or by another extension is automation, and so is a missing source.
function promptAuthorOf(source: unknown): "user" | "automation" {
  return source === "interactive" ? "user" : "automation";
}

function resolveChildBridgeEntry(subagentSource: string): string | undefined {
  const require = createRequire(subagentSource);
  try {
    return require.resolve("pi-subagents/required-child-extensions");
  } catch (error) {
    // Bun also reports a missing export as MODULE_NOT_FOUND. Probe the package
    // entry without loading it before treating the tool as unrelated.
    if ((error as NodeJS.ErrnoException).code === "MODULE_NOT_FOUND") {
      try {
        require.resolve("pi-subagents");
      } catch (packageError) {
        if ((packageError as NodeJS.ErrnoException).code === "MODULE_NOT_FOUND") return undefined;
      }
    }
    throw error;
  }
}

export default function autorunPiExtension(pi: ExtensionAPI) {
  let continuationInFlight = false;
  let childBridgeRegistration: { dispose(): void } | undefined;
  // Author of the prompt the latest input event carried, for the
  // before_agent_start frame that follows it.
  let pendingPromptAuthor: "user" | "automation" | undefined;
  // The daemon's answer to the UserPromptSubmit frame the input event already
  // sent, for the before_agent_start that follows, so one prompt runs the
  // prompt handlers once. null: sent, and the daemon did not answer.
  let pendingPromptResponse: Record<string, any> | null | undefined;

  function disposeChildBridgeRegistration(): void {
    const registration = childBridgeRegistration;
    childBridgeRegistration = undefined;
    try {
      registration?.dispose();
    } catch {
      // Optional extension cleanup must not interrupt autorun's session events.
    }
  }

  // `source` is the session_start reason. A "fork" reason tells the daemon
  // these snapshots are the parent's history, so the fork does not own them
  // (autorun.core.record_conversation_fork).
  async function reprojectTaskReceipts(ctx: ExtensionContext, source?: string): Promise<void> {
    const taskRecords: Record<string, unknown>[] = [];
    for (const entry of ctx.sessionManager.getBranch()) {
      if (entry.type !== "message") continue;
      const message: any = entry.message;
      if (message.role !== "toolResult") continue;
      if (message.toolName !== "TaskCreate" && message.toolName !== "TaskUpdate") continue;
      const snapshot = message.details?.taskSnapshot;
      if (snapshot && typeof snapshot === "object") taskRecords.push(snapshot);
      const snapshots = message.details?.taskSnapshots;
      if (Array.isArray(snapshots)) {
        for (const item of snapshots) {
          if (item && typeof item === "object") taskRecords.push(item);
        }
      }
    }
    await bridge.askDaemon({
      ...operationFrame(ctx, "task_reproject_v1", pi),
      ...(source ? { source } : {}),
      task_records: taskRecords,
    });
  }

  function showUser(message: string, ctx: ExtensionContext, level: "info" | "warning" = "info"): void {
    if (ctx.mode === "print") {
      process.stdout.write(message + "\n");
      return;
    }
    ctx.ui.notify(message, level);
  }

  function deliverCommandResponse(response: Record<string, any>, ctx: ExtensionContext): void {
    const message = responseMessage(response);
    if (response?._autorun_bridge?.starts_agent_turn === true) {
      pi.sendMessage(
        { customType: "autorun-command", content: message, display: true },
        { triggerTurn: true, ...(ctx.isIdle() ? {} : { deliverAs: "followUp" }) },
      );
      return;
    }
    // A reply whose model text differs from what the user is shown asks for a
    // turn: `/ar cache ok` after a hold carries the held prompt there.
    const forModel = response?.hookSpecificOutput?.additionalContext;
    if (typeof forModel === "string" && forModel && forModel !== message) {
      pi.sendMessage(
        { customType: "autorun-command", content: forModel, display: false },
        { triggerTurn: true, ...(ctx.isIdle() ? {} : { deliverAs: "followUp" }) },
      );
    }
    showUser(message, ctx);
  }

  pi.registerTool({
    name: "TaskCreate",
    label: "Create task",
    description: "Create one tracked autorun task and return its stable ID.",
    parameters: TaskCreateParameters as any,
    executionMode: "sequential",
    async execute(_callId, params: any, signal, _onUpdate, ctx) {
      throwIfAborted(signal);
      const id = await mintTaskId(ctx, pi);
      throwIfAborted(signal);
      const task = { id, ...params, status: "pending" };
      return textResult(`Created task ${task.id}: ${task.subject}`, { task });
    },
  });

  pi.registerTool({
    name: "TaskUpdate",
    label: "Update task",
    description: "Update a tracked autorun task's fields, status, or dependencies.",
    parameters: TaskUpdateParameters as any,
    executionMode: "sequential",
    async execute(_callId, params: any, signal) {
      throwIfAborted(signal);
      if (Array.isArray(params.taskUpdates)) {
        const ids = params.taskUpdates.map((item: any) => item.taskId).join(", ");
        return textResult(`Updated tasks ${ids}`, { taskUpdates: params.taskUpdates });
      }
      return textResult(`Updated task ${params.taskId}`, {
        taskId: params.taskId,
        updates: { ...params },
      });
    },
  });

  pi.registerTool({
    name: "TaskList",
    label: "List tasks",
    description: "List tracked autorun tasks for the current Pi session.",
    parameters: TaskListParameters as any,
    executionMode: "sequential",
    async execute(_callId, _params, signal, _onUpdate, ctx) {
      throwIfAborted(signal);
      const response = await bridge.askDaemon(operationFrame(ctx, "task_list_v1", pi));
      throwIfAborted(signal);
      const operation = response?._autorun_bridge;
      if (operation?.operation !== "task_list_v1" || !Array.isArray(operation.tasks)) {
        const reason = autorunDisabled() ? TASKS_DISABLED : "daemon returned no task projection.";
        return textResult(`Unable to list autorun tasks: ${reason}`, {
          tasks: [], total: 0, truncated: false, error: "task projection unavailable",
        });
      }
      const lines = operation.tasks.map(
        (task: any) => `${task.id} [${task.status}] ${task.subject}`,
      );
      return textResult(lines.join("\n") || "No tracked tasks", operation);
    },
  });

  pi.registerTool({
    name: "TaskGet",
    label: "Get task",
    description: "Read one tracked autorun task from the current Pi session.",
    parameters: TaskGetParameters as any,
    executionMode: "sequential",
    async execute(_callId, params: any, signal, _onUpdate, ctx) {
      throwIfAborted(signal);
      const response = await bridge.askDaemon({
        ...operationFrame(ctx, "task_get_v1", pi),
        task_id: params.taskId,
      });
      throwIfAborted(signal);
      const operation = response?._autorun_bridge;
      if (operation?.operation !== "task_get_v1" || !operation.task) {
        const text = autorunDisabled()
          ? `Unable to read task ${params.taskId}: ${TASKS_DISABLED}`
          : `Task ${params.taskId} was not found`;
        return textResult(text, {
          taskId: params.taskId, task: null, error: "task not found",
        });
      }
      return textResult(confirmedTaskText(operation.task), operation);
    },
  });

  pi.registerCommand("ar", {
    description: "Run an autorun control command, for example /ar status or /ar go <task>",
    handler: async (args, ctx) => {
      // Pi runs a registered command before any input handler and passes it
      // no source, so a typed /ar and one sent over RPC look the same here.
      // It is taken as the user's; the README states that limit.
      const response = await bridge.runCommandResponse(
        args, ctx.cwd, sessionId(ctx), runtimeMetadata(ctx, pi), "user",
      );
      deliverCommandResponse(response, ctx);
    },
  });

  pi.on("input", async (event, ctx) => {
    // Recorded before the prefix test: `ar ok` (a space) fails it and reaches
    // autorun only through before_agent_start, which has no source of its own.
    pendingPromptAuthor = promptAuthorOf(event.source);
    pendingPromptResponse = undefined;
    if (/^\/?ar[:\-]/i.test(event.text.trim())) {
      const response = await bridge.runCommandResponse(
        event.text, ctx.cwd, sessionId(ctx), runtimeMetadata(ctx, pi), pendingPromptAuthor,
      );
      // A prefix is not a command. `ar-` is a registered spelling here, so the
      // guard is right to look, but claiming the input on the prefix alone
      // swallowed ordinary prose: `ar-archive the release notes` never reached
      // the model and the user got an unknown-command notice instead.
      //
      // Only the command registry can tell the two apart, and it already does:
      // `response_projection_v2` attaches `_autorun_bridge` exactly when
      // `_find_command` matched, so its absence means this was just text.
      if (response?._autorun_bridge !== undefined) {
        pendingPromptAuthor = undefined;
        deliverCommandResponse(response, ctx);
        return { action: "handled" };
      }
    }
    // A steer or follow-up joins the running turn: no before_agent_start
    // follows it, and a turn in progress means the cache is warm.
    if (event.streamingBehavior !== undefined) {
      pendingPromptAuthor = undefined;
      return { action: "continue" };
    }
    // Only this event can still stop a prompt (before_agent_start cannot), so
    // the user's own prompt is checked here, where the autorun cost saver may
    // hold it on an expired prompt cache. RPC and extension input never is.
    if (pendingPromptAuthor !== "user") return { action: "continue" };
    try {
      const response = await bridge.askDaemon({
        ...frame(ctx, "UserPromptSubmit", pi),
        prompt: event.text,
        prompt_author: "user",
        // Pi's run mode: "tui" is where a person types (Platform.human_prompt_entrypoints).
        harness_entrypoint: ctx.mode,
      });
      const held = denialReason(response);
      if (!held) {
        pendingPromptResponse = response ?? null;
        return { action: "continue" };
      }
      pendingPromptAuthor = undefined;
      showUser(held, ctx, "warning");
      try {
        // Put the text back so Enter resends it; the resend passes the hold.
        if (ctx.mode === "tui") ctx.ui.setEditorText(event.text);
      } catch {
        // The notice already says to send the same text again.
      }
      return { action: "handled" };
    } catch {
      // Fail open, and before_agent_start does not ask again: it cannot hold.
      pendingPromptResponse = null;
      return { action: "continue" };
    }
  });

  pi.on("session_start", async (event, ctx) => {
    continuationInFlight = false;
    disposeChildBridgeRegistration();
    if (__AUTORUN_CLI_TYPE__ === "pi" && !autorunDisabled() && process.env.PI_SUBAGENT_CHILD !== "1") {
      try {
        const subagentSource = pi.getAllTools?.().find((tool) => tool.name === "subagent")?.sourceInfo?.path;
        // Resolve against the loaded copy, which may be installed per project.
        const entry = subagentSource && isAbsolute(subagentSource) ? resolveChildBridgeEntry(subagentSource) : undefined;
        if (entry) {
          const { registerRequiredChildExtensions } = await import(pathToFileURL(entry).href);
          childBridgeRegistration = registerRequiredChildExtensions({
            sessionId: sessionId(ctx),
            extensions: [{ id: "autorun", path: fileURLToPath(import.meta.url) }],
          });
        }
      } catch {
        ctx.ui.notify("Autorun could not require its bridge in Pi subagents. Native child tool calls may not be protected.", "warning");
      }
    }
    await reprojectTaskReceipts(ctx, event.reason);
    const response = await bridge.askDaemon({
      ...frame(ctx, "SessionStart", pi), source: event.reason,
    });
    const content = responseMessage(response);
    if (!content) return;
    pi.sendMessage(
      { customType: "autorun-session-start", content, display: true },
      { triggerTurn: false, deliverAs: "nextTurn" },
    );
  });

  pi.on("before_agent_start", async (event, ctx) => {
    // Used once: a prompt that arrives without its own input event is not
    // credited to the user who typed the one before.
    const promptAuthor = pendingPromptAuthor ?? "automation";
    const answered = pendingPromptResponse;
    pendingPromptAuthor = undefined;
    pendingPromptResponse = undefined;
    const response = answered !== undefined ? answered : await bridge.askDaemon({
      ...frame(ctx, "UserPromptSubmit", pi),
      prompt: event.prompt,
      prompt_author: promptAuthor,
    });
    const content = response?.hookSpecificOutput?.additionalContext;
    const forUser = response?.systemMessage;
    if (typeof forUser === "string" && forUser && forUser !== content) {
      // For the user alone. A headless run's stdout is its answer, so not there.
      if (ctx.mode === "print" || ctx.mode === "json") process.stderr.write(forUser + "\n");
      else ctx.ui?.notify(forUser, "warning");
    }
    if (!content) return undefined;
    return { message: { customType: "autorun", content, display: true } };
  });

  const toolNotices = new Map<string, string>();

  pi.on("tool_call", async (event, ctx) => {
    const response = await bridge.askToolGate({
      ...frame(ctx, "PreToolUse", pi),
      tool_name: event.toolName,
      tool_input: event.input,
    });
    const reason = denialReason(response);
    if (reason) return { block: true, reason };
    const notice = allowNotice(response);
    // The model reads a warning with this call's own result (tool_result).
    if (notice && !isDegraded(notice)) toolNotices.set(event.toolCallId, notice);
    else if (notice) {
      try {
        pi.sendMessage(
          { customType: "autorun-degraded", content: notice, display: true },
          { triggerTurn: false, deliverAs: "nextTurn" },
        );
      } catch {
        // A failed notice must not turn this allow into a blocked tool.
      }
    }
    return undefined;
  });

  pi.on("tool_result", async (event, ctx) => {
    const taskResult =
      event.toolName === "TaskCreate" || event.toolName === "TaskUpdate"
        ? event.details
        : undefined;
    const response = await bridge.askDaemon({
      ...frame(ctx, "PostToolUse", pi),
      tool_name: event.toolName,
      tool_input: event.input,
      tool_result: taskResult ?? {
        content: event.content,
        details: event.details,
        isError: event.isError,
        usage: event.usage,
      },
    });
    const content = [toolNotices.get(event.toolCallId), responseMessage(response)].filter(Boolean).join("\n\n");
    toolNotices.delete(event.toolCallId);
    const taskSnapshot = response?._autorun_bridge?.task_snapshot;
    const taskSnapshots = response?._autorun_bridge?.task_snapshots;
    const confirmedSnapshots = Array.isArray(taskSnapshots) ? taskSnapshots : [];
    const hasConfirmation = Boolean(taskSnapshot) || confirmedSnapshots.length > 0;
    if (taskResult && !hasConfirmation) {
      return {
        content: [
          ...event.content,
          {
            type: "text",
            text: autorunDisabled()
              ? `${event.toolName} was not recorded: ${TASKS_DISABLED}`
              : `autorun did not confirm ${event.toolName}; task state may be unchanged. ` +
                "Run `autorun --restart-daemon`, then retry the task operation.",
          },
        ],
        details: event.details,
        isError: true,
        usage: event.usage,
      };
    }
    if (!content && !hasConfirmation) return undefined;
    const confirmedContent = hasConfirmation
      ? (taskSnapshot
        ? [{ type: "text" as const, text: confirmedTaskText(taskSnapshot) }]
        : confirmedSnapshots.map((item: any) => ({
          type: "text" as const,
          text: confirmedTaskText(item),
        })))
      : event.content;
    return {
      content: content
        ? [...confirmedContent, { type: "text", text: content }]
        : confirmedContent,
      details: taskSnapshot
        ? { ...event.details, taskSnapshot }
        : confirmedSnapshots.length > 0
          ? { ...event.details, taskSnapshots: confirmedSnapshots }
          : event.details,
      isError: event.isError,
      usage: event.usage,
    };
  });

  pi.on("session_before_compact", async (_event, ctx) => {
    await bridge.askDaemon(frame(ctx, "PreCompact", pi));
  });

  pi.on("session_compact", async (_event, ctx) => {
    continuationInFlight = false;
    await bridge.askDaemon(frame(ctx, "PostCompact", pi));
  });

  pi.on("session_tree", async (_event, ctx) => {
    continuationInFlight = false;
    await reprojectTaskReceipts(ctx);
  });

  pi.on("agent_start", async () => {
    continuationInFlight = false;
  });

  pi.on("agent_settled", async (settled, ctx) => {
    // Pi 1.5.2 marks a user-cancelled turn as aborted. Treating that settle as
    // Stop can immediately restart the turn autorun was just asked to cancel.
    if (settled.aborted || continuationInFlight || ctx.hasPendingMessages()) return;
    const event = process.env.PI_SUBAGENT_CHILD === "1" ? "SubagentStop" : "Stop";
    const response = await bridge.askDaemon(frame(ctx, event, pi));
    const reason = responseMessage(response);
    if (response?.decision !== "block") {
      if (event === "Stop" && reason) ctx.ui.notify(reason, "info");
      return;
    }
    if (!reason || ctx.hasPendingMessages()) return;
    continuationInFlight = true;
    pi.sendMessage(
      { customType: "autorun-continuation", content: reason, display: false },
      { triggerTurn: true, ...(ctx.isIdle() ? {} : { deliverAs: "followUp" }) },
    );
  });

  pi.on("session_shutdown", async (_event, ctx) => {
    continuationInFlight = false;
    disposeChildBridgeRegistration();
    await bridge.askDaemon(frame(ctx, "SessionEnd", pi));
  });
}
