/**
 * CKG context-map building for pi.
 *
 * Transparent injection strategy (same as the Claude Code hook):
 *   - Only act inside a detected project, when injection is enabled and the
 *     prompt is about the code.
 *   - With a graph cache present, ask the `ckg serve` worker for the map, with
 *     a short timeout. The CLI itself notices a stale cache: it
 *     serves the map from it and rebuilds in the background.
 *   - Without a cache (and autoBuild on), start a background build and skip
 *     this turn — the next prompt gets the map.
 *   - Without a CLI, set the bundled Python environment up in the background
 *     once (installs that skipped npm scripts never ran postinstall).
 *
 * The Python side uses Oracle PGQ automatically when CKG_ORACLE_DSN is set.
 */
import { existsSync } from "node:fs";
import { join } from "node:path";
import {
  discoverCli,
  installGuidance,
  needsPythonSetup,
  packageRoot,
  runCli,
  runFile,
  type CliSpec,
} from "./cli.ts";
import { loadSettings } from "./config.ts";
import { detectProject, graphCacheStamp } from "./project.ts";
import { ServeWorker } from "./serve.ts";

const MAX_QUERY_CHARS = 8000;
const MEMO_MAX = 32;
const RETRY_TIMEOUT_MS = 4_000;
const BUILD_TIMEOUT_MS = 10 * 60_000;
const SETUP_TIMEOUT_MS = 10 * 60_000;

/** Per-session state. */
export interface CkgSessionState {
  /** Discovered CLI; `undefined` = not looked up yet, `null` = none found. */
  cli: CliSpec | null | undefined;
  /** Projects whose background build was already started this session. */
  buildsStarted: Set<string>;
  /** The Python environment setup was already attempted this session. */
  setupStarted: boolean;
  /** Abort handles of background processes, cancelled on session shutdown. */
  background: Set<AbortController>;
  /** Recent structure maps, keyed by project, graph cache identity and query. */
  memo: Map<string, string>;
  /** Warm `ckg serve` worker (started lazily on the first map request). */
  worker: ServeWorker | null;
}

export function newSessionState(): CkgSessionState {
  return {
    cli: undefined,
    buildsStarted: new Set(),
    setupStarted: false,
    background: new Set(),
    memo: new Map(),
    worker: null,
  };
}

/** Stop every background process of the session. */
export function abortBackground(state: CkgSessionState): void {
  for (const controller of state.background) controller.abort();
  state.background.clear();
  state.worker?.kill();
  state.worker = null;
}

/** The CLI for this session, discovered once (discovery spawns a process). */
export function sessionCli(state: CkgSessionState): CliSpec | null {
  if (state.cli === undefined) state.cli = discoverCli();
  return state.cli;
}

/** Activity hooks so the caller can surface background work in the HUD. */
export interface BuildHooks {
  onInjectStart?: () => void;
  /** The map is there, listing this many files to start with; 0 = no map. */
  onInjectDone?: (files: number) => void;
  onBuildStarted?: () => void;
  onBuildDone?: (ok: boolean) => void;
  onSetupStarted?: () => void;
  onSetupDone?: (ok: boolean) => void;
}

/** Number of files a structure map lists under "Start here". */
export function countFiles(map: string): number {
  const section = map.split("### Start here\n")[1]?.split("\n### ")[0] ?? "";
  return section.split("\n").filter((line) => line.startsWith("- `")).length;
}

function inBackground(
  state: CkgSessionState,
  start: (signal: AbortSignal) => Promise<boolean>,
  done?: (ok: boolean) => void,
): void {
  const controller = new AbortController();
  state.background.add(controller);
  void start(controller.signal).then((ok) => {
    state.background.delete(controller);
    if (!controller.signal.aborted) done?.(ok);
  });
}

/** Set up the bundled Python environment once per session, in the background. */
function startPythonSetup(state: CkgSessionState, hooks?: BuildHooks): void {
  if (state.setupStarted || process.env.CKG_SKIP_SETUP === "1" || !needsPythonSetup()) return;
  const script = join(packageRoot(), "scripts", "postinstall.js");
  if (!existsSync(script)) return;
  state.setupStarted = true;
  hooks?.onSetupStarted?.();
  inBackground(
    state,
    async (signal) => {
      const result = await runFile(process.execPath, [script], {
        cwd: packageRoot(),
        timeoutMs: SETUP_TIMEOUT_MS,
        signal,
      });
      state.worker?.kill();
      state.worker = null;
      state.cli = undefined; // look again: the venv may exist now
      return result.outcome === "ok" && sessionCli(state) !== null;
    },
    hooks?.onSetupDone,
  );
}

/**
 * Build a structure map for the current prompt, or null when unavailable.
 * Never throws — returns null on any failure so the agent loop is untouched.
 */
export async function buildMap(
  state: CkgSessionState,
  prompt: string,
  cwd: string,
  hooks?: BuildHooks,
): Promise<string | null> {
  try {
    const project = detectProject(cwd);
    if (!project) return null;

    const settings = loadSettings(project);
    if (!settings.inject) return null;

    const cli = sessionCli(state);
    if (!cli) {
      startPythonSetup(state, hooks);
      return null;
    }

    const stamp = graphCacheStamp(project);
    if (stamp === null) {
      if (settings.autoBuild && !state.buildsStarted.has(project)) {
        state.buildsStarted.add(project);
        hooks?.onBuildStarted?.();
        inBackground(
          state,
          async (signal) =>
            (await runCli(cli, ["build", project, "--quiet"], {
              timeoutMs: BUILD_TIMEOUT_MS,
              cwd: project,
              signal,
            })).outcome === "ok",
          hooks?.onBuildDone,
        );
      }
      return null;
    }

    const task = prompt.trim().slice(0, MAX_QUERY_CHARS);
    const key = `${project}\0${stamp}\0${task}`;
    const cached = state.memo.get(key);
    if (cached !== undefined) {
      hooks?.onInjectDone?.(countFiles(cached));
      return cached;
    }

    hooks?.onInjectStart?.();
    let map = "";
    if (!state.worker) state.worker = new ServeWorker(cli, project);
    const reply = await state.worker.request(
      { cmd: "map", root: project, task, refresh: "background", semantic: settings.semantic },
      settings.injectTimeoutMs,
    );
    if (reply) {
      map = reply.ok === true && typeof reply.map === "string" ? reply.map.trim() : "";
    } else {
      // Worker unavailable or timed out: one call without the database.
      const args = ["map", "--root", project, "--refresh", "background", "--no-pgq"];
      if (settings.semantic) args.push("--semantic");
      const result = await runCli(cli, [...args, "--", task], {
        timeoutMs: Math.max(RETRY_TIMEOUT_MS, settings.injectTimeoutMs),
        cwd: project,
      });
      map = result.outcome === "ok" ? result.stdout.trim() : "";
    }
    if (!map) {
      hooks?.onInjectDone?.(0);
      return null;
    }

    if (state.memo.size >= MEMO_MAX) {
      const oldest = state.memo.keys().next().value;
      if (oldest !== undefined) state.memo.delete(oldest);
    }
    state.memo.set(key, map);
    hooks?.onInjectDone?.(countFiles(map));
    return map;
  } catch {
    hooks?.onInjectDone?.(0);
    return null;
  }
}

/** Human-readable status block for the /ckg command and ckg_status tool. */
export async function statusBlock(state: CkgSessionState, cwd: string, signal?: AbortSignal): Promise<string> {
  const cli = sessionCli(state);
  const project = detectProject(cwd);
  const settings = loadSettings(project ?? undefined);
  const lines: string[] = ["CKG — Code Knowledge Graph", ""];
  lines.push(`CLI:            ${cli ? `${cli.bin} (${cli.source})` : "NOT FOUND"}`);
  if (!cli) {
    lines.push(...installGuidance().split("\n").map((l) => `  ${l}`));
    return lines.join("\n");
  }
  lines.push(`Injection:      ${settings.inject ? "on" : "off"} (/ckg on|off · CKG_INJECT · .ckg/pi.json)`);
  lines.push(`Auto-build:     ${settings.autoBuild ? "on" : "off"}`);
  lines.push(`Project:        ${project ? project : "none detected"}`);
  lines.push(`Graph cache:    ${project ? (graphCacheStamp(project) ? "present" : "missing") : "n/a"}`);

  const oracle = await runCli(cli, ["oracle-status"], { timeoutMs: 15_000, cwd, signal });
  const report = oracle.stdout
    .split("\n")
    .filter((l) => /oracle pgq:|version:|nodes:|edges:|connect|retrieval mode:/i.test(l));
  if (report.length > 0) {
    lines.push("Oracle PGQ:");
    for (const l of report) lines.push(`  ${l.trim()}`);
  } else {
    lines.push(`Oracle PGQ:     status unavailable (${oracle.outcome})`);
  }

  lines.push("");
  lines.push("Tools: ckg_map · ckg_impact · ckg_symbol · ckg_status · ckg_load");
  lines.push("Command: /ckg [on|off]  ·  Transparent injection on prompts about the code");
  return lines.join("\n");
}
