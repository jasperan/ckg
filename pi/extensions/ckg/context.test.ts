import { test } from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { abortBackground, countAnchors, newSessionState } from "./context.ts";
import { ServeWorker } from "./serve.ts";

test("countAnchors counts anchor file lines only", () => {
  const map = [
    "### Anchor Files (lexical match)",
    "- `a.py` — A",
    "    - `f` (L1) — def f()",
    "- `b.py`",
    "### Dependency Reach (2-hop imports, calls, co-edits)",
    "- `c.py` — C",
  ].join("\n");
  assert.equal(countAnchors(map), 2);
  assert.equal(countAnchors("no anchors here"), 0);
});

test("abortBackground aborts pending controllers and stops the worker", () => {
  const state = newSessionState();
  const controller = new AbortController();
  state.background.add(controller);
  let killed = 0;
  state.worker = {
    kill: () => {
      killed += 1;
    },
  } as unknown as NonNullable<typeof state.worker>;
  abortBackground(state);
  assert.equal(controller.signal.aborted, true);
  assert.equal(state.background.size, 0);
  assert.equal(killed, 1);
  assert.equal(state.worker, null);
});

test("ServeWorker frames JSON requests over a persistent process", async () => {
  const dir = mkdtempSync(join(tmpdir(), "ckg-worker-"));
  const bin = join(dir, "fake-ckg");
  writeFileSync(
    bin,
    `#!/usr/bin/env node
const readline = require("node:readline");
readline.createInterface({ input: process.stdin }).on("line", (line) => {
  const req = JSON.parse(line);
  process.stdout.write(JSON.stringify({ id: req.id, ok: true, map: "mapped " + req.query }) + "\\n");
});
`,
    { mode: 0o755 },
  );
  const worker = new ServeWorker({ bin, source: "test" }, dir);
  try {
    const reply = await worker.request({ cmd: "inject", query: "q" }, 5000);
    assert.deepEqual(reply, { id: 1, ok: true, map: "mapped q" });
    const second = await worker.request({ cmd: "inject", query: "again" }, 5000);
    assert.deepEqual(second, { id: 2, ok: true, map: "mapped again" });
  } finally {
    worker.kill();
  }
});

test("ServeWorker resolves null when the worker is missing", async () => {
  const worker = new ServeWorker({ bin: "/nonexistent/ckg", source: "test" }, tmpdir());
  try {
    assert.equal(await worker.request({ cmd: "ping" }, 2000), null);
  } finally {
    worker.kill();
  }
});
