import { readFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";

const backend = "lfb-claude-cli";
const tools = ["lfb_read_task", "lfb_read_release_document"];

// OpenClaw owns the session, the CLI invocation and its loopback MCP server.
// No auth profile is imported into OpenClaw's own model-provider registry.
export function registerSubscription(api, subscription) {
  api.registerCliBackend({
    id: backend,
    modelProvider: "anthropic",
    subscriptionAuthDispatch: true,
    bundleMcp: true,
    bundleMcpMode: "claude-config-file",
    nativeToolMode: "selectable",
    toolAvailabilityEnforcement: "execution-args",
    isolatesInstructionsWithExactTools: true,
    sideQuestionToolMode: "disabled",
    autoSelectAuthProfile: false,
    config: {
      command: subscription.command,
      args: [
        "-p", "--output-format", "json", "--setting-sources", "",
        // The run directory may be inside a checkout containing outcomes.
        "--settings", JSON.stringify({ disableAllHooks: true, includeGitInstructions: false }),
        "--disable-slash-commands", "--no-session-persistence", "--effort", "high",
      ],
      output: "json",
      input: "stdin",
      modelArg: "--model",
      sessionArgs: ["--session-id", "{sessionId}"],
      sessionMode: "always",
      sessionIdFields: ["session_id", "sessionId"],
      systemPromptFileArg: "--append-system-prompt-file",
      systemPromptMode: "append",
      systemPromptWhen: "always",
      serialize: true,
    },
    resolveExecutionArgs({ baseArgs, toolAvailability }) {
      if (!toolAvailability || toolAvailability.native.length
          || toolAvailability.openClaw.length !== tools.length
          || !tools.every(name => toolAvailability.openClaw.includes(name))) {
        throw new Error("Expected only the two release document tools");
      }
      return [
        ...baseArgs, "--tools", "", "--allowedTools",
        tools.map(name => "mcp__openclaw__" + name).join(","),
      ];
    },
    prepareExecution() {
      return { env: {
        CLAUDE_CONFIG_DIR: subscription.configDir,
        CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC: "1",
        CLAUDE_CODE_DISABLE_AUTO_MEMORY: "1",
        CLAUDE_CODE_DISABLE_CLAUDE_MDS: "1",
        DISABLE_AUTOUPDATER: "1",
        ENABLE_TOOL_SEARCH: "false",
      } };
    },
  });

  api.registerCli(({ program }) => {
    program.command("lfb-subscription")
      .description("Run one release forecast through the pinned Claude Code CLI")
      .action(() => runForecast(api.runtime, subscription));
  }, { commands: ["lfb-subscription"] });
}

async function runForecast(runtime, { model, timeoutMs }) {
  const cwd = process.cwd();
  const agentDir = join(cwd, "../state/agent");
  const cfg = runtime.config.current();
  const { agentId, sessionId, key } = await runtime.agent.session.createSessionEntry({
    cfg, key: "plugin:lfb-container-tool:forecast", agentId: "main", spawnedCwd: cwd,
    initialEntry: { cliBackendId: backend, model, modelSelectionLocked: true },
  });
  const storePath = runtime.agent.session.resolveStorePath(undefined, { agentId });
  const result = await runtime.agent.runEmbeddedAgent({
    sessionPersistence: "detached",
    sessionId,
    sessionKey: key,
    sessionTarget: { agentId, sessionId, sessionKey: key, storePath },
    // The pinned dispatch checks sessionFile even for detached sessions.
    // Omitting it would select the ordinary API-backed agent instead.
    sessionFile: key,
    runId: sessionId,
    agentId, agentDir, workspaceDir: cwd, cwd,
    prompt: readFileSync(join(cwd, "../prompt.txt"), "utf8"),
    provider: backend,
    model, timeoutMs,
    toolsAllow: tools,
    disableMessageTool: true,
    cliBackendDispatch: "subscription-auth",
    authProfileFailurePolicy: "local",
  });
  const meta = result.meta?.agentMeta;
  const final = result.meta?.finalAssistantVisibleText;
  if (result.meta?.aborted || result.meta?.error || result.payloads?.some(p => p.isError)
      || meta?.provider !== backend || meta?.model !== model || typeof final !== "string" || !final) {
    throw new Error("OpenClaw did not return a completed subscription turn");
  }
  // OpenClaw can mix startup diagnostics into stdout. Use a private result file.
  writeFileSync(join(cwd, "../subscription-result.json"), JSON.stringify({
    backend, model, final, usage: meta.usage ?? null,
  }), { mode: 0o600, flag: "wx" });
}
