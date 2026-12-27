/**
 * CKG for pi.
 *
 *   - On prompts about the code, adds a structure map (files, symbols and tests the task
 *     touches) as a hidden message. The system prompt stays as it is, so the
 *     provider's prompt cache keeps working.
 *   - Tools: ckg_map, ckg_impact, ckg_symbol, ckg_status, ckg_load.
 *   - Command: /ckg shows the status; /ckg on|off switches the map for a project.
 *   - A footer segment shows whether the map is on, and background work.
 *
 * Needs the `ckg` command, found through CKG_CLI, the bundled venv or PATH.
 */
import type { ExtensionAPI, ExtensionContext } from "@earendil-works/pi-coding-agent";
import { isAbsolute, join } from "node:path";
import { Type } from "typebox";
import { describeFailure, installGuidance, runCli } from "./cli.ts";
import { loadSettings, saveSettings } from "./config.ts";
import {
  abortBackground,
  buildMap,
  newSessionState,
  sessionCli,
  statusBlock,
  type BuildHooks,
  type CkgSessionState,
} from "./context.ts";
import { clearHud, notifyHud, updateHud, type CkgHudActivity } from "./hud.ts";
import { detectProject } from "./project.ts";

interface ToolOutput {
  ok: boolean;
  text: string;
}

export default function (pi: ExtensionAPI) {
  let state: CkgSessionState = newSessionState();
  // One toast per project and kind per session.
  const notified = new Set<string>();

  function hud(ctx: ExtensionContext, activity?: CkgHudActivity): void {
    updateHud(ctx, detectProject(ctx.cwd) ?? undefined, sessionCli(state) !== null, activity);
  }

  function notifyOnce(ctx: ExtensionContext, key: string, message: string, type: "info" | "warning" = "info"): void {
    if (notified.has(key)) return;
    notified.add(key);
    notifyHud(ctx, message, type);
  }

  pi.on("session_start", (_event, ctx) => {
    abortBackground(state);
    state = newSessionState();
    notified.clear();
    hud(ctx);
  });

  pi.on("session_shutdown", (_event, ctx) => {
    abortBackground(state);
    state = newSessionState();
    clearHud(ctx);
  });

  // ── Transparent injection ─────────────────────────────────────────────────
  pi.on("before_agent_start", async (event, ctx) => {
    hud(ctx);
    // Runs started by a custom message carry no user prompt to retrieve for.
    if (event.messageType !== "user" || !event.prompt) return;

    const root = detectProject(ctx.cwd) ?? "";
    const hooks: BuildHooks = {
      onInjectStart: () => hud(ctx, { kind: "working", detail: "analyzing…" }),
      onInjectDone: (files) => {
        if (files === 0) return hud(ctx); // no map: back to the base state
        hud(ctx, { kind: "done", detail: `map added (${files} files)` });
        notifyOnce(ctx, `map:${root}`, `CKG added a structure map (${files} files) to this task. /ckg off disables it.`);
      },
      onBuildStarted: () => hud(ctx, { kind: "background", detail: "building graph…" }),
      onBuildDone: (ok) => {
        hud(ctx, ok ? { kind: "done", detail: "graph ready" } : undefined);
        notifyOnce(
          ctx,
          `build:${root}`,
          ok
            ? "CKG graph build finished — the next task gets the structure map."
            : "CKG background graph build failed — run `ckg build` to see why.",
          ok ? "info" : "warning",
        );
      },
      onSetupStarted: () => hud(ctx, { kind: "background", detail: "installing Python CLI…" }),
      onSetupDone: (ok) => {
        hud(ctx);
        notifyOnce(
          ctx,
          "setup",
          ok ? "CKG is ready." : `CKG could not set up its Python CLI.\n${installGuidance()}`,
          ok ? "info" : "warning",
        );
      },
    };
    const map = await buildMap(state, event.prompt, ctx.cwd, hooks);
    if (!map) return;
    return { message: { customType: "ckg-map", content: map, display: false } };
  });

  // ── Helpers ───────────────────────────────────────────────────────────────
  function resolvePath(p: string | undefined, ctx: ExtensionContext): string {
    if (!p) return ctx.cwd;
    return isAbsolute(p) ? p : join(ctx.cwd, p);
  }

  async function execCli(
    ctx: ExtensionContext,
    args: string[],
    signal: AbortSignal | undefined,
    timeoutMs = 120_000,
  ): Promise<ToolOutput> {
    const cli = sessionCli(state);
    if (!cli) return { ok: false, text: `CKG CLI not found.\n\n${installGuidance()}` };
    const result = await runCli(cli, args, { timeoutMs, cwd: ctx.cwd, signal });
    if (result.outcome !== "ok") return { ok: false, text: describeFailure(cli, args, result, timeoutMs) };
    return { ok: true, text: result.stdout.trim() };
  }

  /** Run a tool with busy/done HUD feedback and return its text as the tool result. */
  async function tool(ctx: ExtensionContext, busy: string, done: string, run: () => Promise<ToolOutput>) {
    hud(ctx, { kind: "working", detail: busy });
    const out = await run();
    hud(ctx, out.ok ? { kind: "done", detail: done } : undefined);
    return { content: [{ type: "text" as const, text: out.text }], details: {} };
  }

  // ── Tools ─────────────────────────────────────────────────────────────────
  /** Explicit calls wait for a graph that matches the files on disk. */
  const BUILD_TIMEOUT_MS = 600_000;
  const rootOption = Type.Optional(Type.String({ description: "Project directory (default: the current project)" }));

  function rootArgs(root: string | undefined, ctx: ExtensionContext): string[] {
    return root ? ["--root", resolvePath(root, ctx)] : [];
  }

  pi.registerTool({
    name: "ckg_map",
    label: "CKG map",
    description:
      "Map a task to the code it touches: the files to start with and their relevant symbols, the files " +
      "connected to them, and the tests that cover them. Use before searching by hand.",
    parameters: Type.Object({
      task: Type.String({ description: "The task or bug report, with any identifiers, paths or tracebacks" }),
      root: rootOption,
    }),
    async execute(_id, params, signal, _onUpdate, ctx) {
      const args = ["map", ...rootArgs(params.root, ctx)];
      if (loadSettings(detectProject(ctx.cwd) ?? undefined).semantic) args.push("--semantic");
      args.push("--", params.task); // the task may start with "-"
      return tool(ctx, "mapping…", "map ready", () => execCli(ctx, args, signal, BUILD_TIMEOUT_MS));
    },
  });

  pi.registerTool({
    name: "ckg_impact",
    label: "CKG impact",
    description:
      "What a change affects: code that uses it, files that usually change with it, and the tests to run. " +
      "Without files or symbols it reads the uncommitted changes. Use before editing shared code and before finishing.",
    parameters: Type.Object({
      files: Type.Optional(Type.Array(Type.String(), { description: "Changed files" })),
      symbols: Type.Optional(Type.Array(Type.String(), { description: "Changed functions or classes" })),
      since: Type.Optional(Type.String({ description: "Compare the working tree with this git revision" })),
      root: rootOption,
    }),
    async execute(_id, params, signal, _onUpdate, ctx) {
      const args = ["impact", ...rootArgs(params.root, ctx)];
      for (const symbol of params.symbols ?? []) args.push(`--symbol=${symbol}`);
      if (params.since) args.push(`--since=${params.since}`);
      args.push("--", ...(params.files ?? []));
      return tool(ctx, "tracing impact…", "impact ready", () => execCli(ctx, args, signal, BUILD_TIMEOUT_MS));
    },
  });

  pi.registerTool({
    name: "ckg_symbol",
    label: "CKG symbol",
    description: "Where a function, method or class is defined, what calls it and what it calls.",
    parameters: Type.Object({
      name: Type.String({ description: "Name, Class.method, or path::Name" }),
      root: rootOption,
    }),
    async execute(_id, params, signal, _onUpdate, ctx) {
      const args = ["symbol", ...rootArgs(params.root, ctx), "--", params.name];
      return tool(ctx, "looking up…", "found", () => execCli(ctx, args, signal, BUILD_TIMEOUT_MS));
    },
  });

  pi.registerTool({
    name: "ckg_status",
    label: "CKG status",
    description: "Whether CKG is installed, which project it sees, and the state of its graph and Oracle database.",
    parameters: Type.Object({}),
    async execute(_id, _params, signal, _onUpdate, ctx) {
      return { content: [{ type: "text", text: await statusBlock(state, ctx.cwd, signal) }], details: {} };
    },
  });

  pi.registerTool({
    name: "ckg_load",
    label: "CKG load",
    description: "Store the project's graph in Oracle AI Database as a property graph. Needs CKG_ORACLE_DSN.",
    parameters: Type.Object({
      path: Type.Optional(Type.String({ description: "Project directory (default: the current project)" })),
      domain: Type.Optional(Type.String({ description: "Name to store it under (default: CKG_ORACLE_DOMAIN)" })),
    }),
    async execute(_id, params, signal, _onUpdate, ctx) {
      const path = params.path ? resolvePath(params.path, ctx) : (detectProject(ctx.cwd) ?? ctx.cwd);
      const args = ["load", path];
      if (params.domain) args.push(`--domain=${params.domain}`);
      return tool(ctx, "loading into Oracle…", "loaded into Oracle", () => execCli(ctx, args, signal, BUILD_TIMEOUT_MS));
    },
  });

  // ── Command ───────────────────────────────────────────────────────────────
  pi.registerCommand("ckg", {
    description: "CKG status; `/ckg on` and `/ckg off` switch the structure map for this project",
    handler: async (args, ctx) => {
      const arg = args.trim().toLowerCase();
      if (arg === "on" || arg === "off") {
        const root = detectProject(ctx.cwd) ?? undefined;
        const saved = saveSettings(root, { inject: arg === "on" });
        hud(ctx);
        ctx.ui.notify(
          saved
            ? `CKG map ${arg} for ${root ?? "all projects"}.`
            : "CKG could not write its settings file.",
          saved ? "info" : "warning",
        );
        return;
      }
      const out = await statusBlock(state, ctx.cwd);
      ctx.ui.notify(out.split("\n").slice(0, 3).join(" · "), "info");
      ctx.ui.setWidget("ckg", out.split("\n").slice(0, 14));
    },
  });
}
