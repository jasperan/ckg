/**
 * CKG warm worker client — a long-lived `ckg serve` process over JSON lines.
 *
 * The first structure-map request in a session starts the worker; later
 * prompts reuse it, so the graph JSON and lexical/semantic indexes are parsed
 * once per process instead of once per prompt. Every failure (spawn error,
 * timeout, malformed line) resolves to null and the caller falls back to the
 * one-shot `ckg map` command.
 */
import { spawn, type ChildProcessWithoutNullStreams } from "node:child_process";
import { createInterface } from "node:readline";
import type { CliSpec } from "./cli.ts";

interface Pending {
  resolve: (value: Record<string, unknown> | null) => void;
  timer: NodeJS.Timeout;
}

export class ServeWorker {
  private child: ChildProcessWithoutNullStreams | null = null;
  private pending = new Map<number, Pending>();
  private nextId = 1;
  private readonly cli: CliSpec;
  private readonly cwd: string;

  constructor(cli: CliSpec, cwd: string) {
    this.cli = cli;
    this.cwd = cwd;
  }

  private start(): boolean {
    if (this.child) return true;
    try {
      const child = spawn(this.cli.bin, ["serve"], {
        cwd: this.cwd,
        stdio: ["pipe", "pipe", "pipe"],
      });
      this.child = child;
      child.stderr.resume(); // drain; the worker reports errors in-band
      const lines = createInterface({ input: child.stdout });
      lines.on("line", (line) => this.onLine(line));
      // A child that was replaced must not take its successor down.
      const gone = () => {
        if (this.child === child) this.failAll();
      };
      child.on("exit", gone);
      child.on("error", gone);
      child.stdin.on("error", gone); // EPIPE, when it dies before reading a request
      return true;
    } catch {
      this.child = null;
      return false;
    }
  }

  private onLine(line: string): void {
    let data: Record<string, unknown>;
    try {
      const parsed: unknown = JSON.parse(line);
      if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return;
      data = parsed as Record<string, unknown>;
    } catch {
      return;
    }
    const id = typeof data.id === "number" ? data.id : undefined;
    if (id === undefined) return;
    const pending = this.pending.get(id);
    if (!pending) return;
    clearTimeout(pending.timer);
    this.pending.delete(id);
    pending.resolve(data);
  }

  private failAll(): void {
    this.child = null;
    for (const [id, pending] of this.pending) {
      clearTimeout(pending.timer);
      pending.resolve(null);
      this.pending.delete(id);
    }
  }

  /** Send one request; resolves to the response object, or null on failure/timeout. */
  request(
    payload: Record<string, unknown>,
    timeoutMs: number,
  ): Promise<Record<string, unknown> | null> {
    if (!this.start() || !this.child) return Promise.resolve(null);
    const id = this.nextId++;
    const { promise, resolve } = Promise.withResolvers<Record<string, unknown> | null>();
    const timer = setTimeout(() => {
      this.pending.delete(id);
      this.kill();
      resolve(null);
    }, timeoutMs);
    this.pending.set(id, { resolve, timer });
    try {
      this.child.stdin.write(`${JSON.stringify({ id, ...payload })}\n`);
    } catch {
      clearTimeout(timer);
      this.pending.delete(id);
      resolve(null);
    }
    return promise;
  }

  /** Stop the worker and fail every in-flight request. */
  kill(): void {
    const child = this.child;
    this.child = null;
    if (child) {
      try {
        child.kill();
      } catch {
        /* already gone */
      }
    }
    this.failAll();
  }
}
