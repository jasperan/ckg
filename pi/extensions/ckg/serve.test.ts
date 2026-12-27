import { test } from "node:test";
import assert from "node:assert/strict";
import { chmodSync, mkdtempSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { ServeWorker } from "./serve.ts";

function command(script: string) {
  const bin = join(mkdtempSync(join(tmpdir(), "ckg-serve-")), "ckg");
  writeFileSync(bin, `#!/bin/sh\n${script}\n`);
  chmodSync(bin, 0o755);
  return { bin, source: "path" } as unknown as ConstructorParameters<typeof ServeWorker>[0];
}

test("a worker that dies at once answers null instead of crashing the host", async () => {
  for (let i = 0; i < 5; i++) {
    const worker = new ServeWorker(command("exit 1"), tmpdir());
    assert.equal(await worker.request({ cmd: "map", task: "x".repeat(200_000) }, 5000), null);
  }
});

test("a request right after kill reaches the new worker", async () => {
  const worker = new ServeWorker(command(`read line; echo '{"id":1}'; read line; exit 0`), tmpdir());
  assert.deepEqual(await worker.request({ cmd: "map" }, 5000), { id: 1 });
  worker.kill();
  const next = new ServeWorker(command(`while read line; do echo '{"id":2}'; done`), tmpdir());
  void next.request({ cmd: "map" }, 5000);
  next.kill();
  assert.deepEqual(await next.request({ cmd: "map" }, 5000), { id: 2 });
  next.kill();
});
