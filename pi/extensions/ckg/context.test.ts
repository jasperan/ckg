import { test } from "node:test";
import assert from "node:assert/strict";
import { mkdirSync, mkdtempSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { abortBackground, buildMap, countFiles, newSessionState } from "./context.ts";
import { graphCachePath } from "./project.ts";
import { ServeWorker } from "./serve.ts";

test("countFiles counts the files to start with", () => {
  const map = [
    "## CKG structure map for `x`",
    "### Start here",
    "",
    "- `a.py` — A",
    "    - L1 `def f()`",
    "- `b.py`",
    "",
    "### Connected files",
    "",
    "- `c.py` (calls)",
  ].join("\n");
  assert.equal(countFiles(map), 2);
  assert.equal(countFiles("no map here"), 0);
});

/** A stand-in for the ckg command: `serve` answers, or exits when told to. */
function fakeCli(dir: string, serve: "answers" | "exits"): string {
  const bin = join(dir, "fake-ckg");
  writeFileSync(
    bin,
    `#!/usr/bin/env node
const args = process.argv.slice(2);
const map = (via, task) => "### Start here\\n\\n- \`" + via + ".py\` " + JSON.stringify(task);
if (args[0] === "serve") {
  if (${JSON.stringify(serve)} === "exits") process.exit(3);
  require("node:readline").createInterface({ input: process.stdin }).on("line", (line) => {
    const req = JSON.parse(line);
    process.stdout.write(JSON.stringify({ id: req.id, ok: req.cmd === "map", map: map("worker", req.task) }) + "\\n");
  });
} else {
  process.stdout.write(map(args[0], args.at(-1)));
}
`,
    { mode: 0o755 },
  );
  return bin;
}

for (const [serve, via] of [["answers", "worker"], ["exits", "map"]] as const) {
  test(`buildMap gets the map when the worker ${serve}`, async () => {
    const root = mkdtempSync(join(tmpdir(), "ckg-map-"));
    process.env.CKG_CACHE_DIR = join(root, "cache");
    mkdirSync(dirname(graphCachePath(root)), { recursive: true });
    writeFileSync(join(root, "package.json"), "{}");
    writeFileSync(graphCachePath(root), "{}");
    const state = newSessionState();
    state.cli = { bin: fakeCli(root, serve), source: "test" };
    const counts: number[] = [];
    const prompt = "fix the login bug\n\nin function check()";
    try {
      const hooks = { onInjectDone: (n: number) => counts.push(n) };
      const map = await buildMap(state, prompt, root, hooks);
      // The first line of a prompt matters more: line breaks must survive.
      assert.equal(map, `### Start here\n\n- \`${via}.py\` ${JSON.stringify(prompt)}`);
      assert.equal(await buildMap(state, prompt, root, hooks), map);
      assert.deepEqual(counts, [1, 1]);
    } finally {
      abortBackground(state);
    }
  });
}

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
  process.stdout.write(JSON.stringify({ id: req.id, ok: true, map: "mapped " + req.task }) + "\\n");
});
`,
    { mode: 0o755 },
  );
  const worker = new ServeWorker({ bin, source: "test" }, dir);
  try {
    const reply = await worker.request({ cmd: "map", task: "q" }, 5000);
    assert.deepEqual(reply, { id: 1, ok: true, map: "mapped q" });
    const second = await worker.request({ cmd: "map", task: "again" }, 5000);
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
