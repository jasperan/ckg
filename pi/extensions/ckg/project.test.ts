import { test } from "node:test";
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { existsSync, mkdirSync, mkdtempSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { detectProject, graphCachePath, graphCacheStamp } from "./project.ts";

test("detectProject prefers the git work tree over a package inside it", () => {
  const root = mkdtempSync(join(tmpdir(), "ckg-proj-"));
  const pkg = join(root, "packages", "core");
  mkdirSync(join(pkg, "src"), { recursive: true });
  assert.equal(detectProject(join(pkg, "src")), null);
  writeFileSync(join(pkg, "package.json"), "{}");
  assert.equal(detectProject(join(pkg, "src")), pkg);
  mkdirSync(join(root, ".git"));
  assert.equal(detectProject(join(pkg, "src")), root);
});

test("graphCachePath is where the ckg command writes", (t) => {
  const root = mkdtempSync(join(tmpdir(), "ckg näme-"));
  const python = join(import.meta.dirname, "..", "..", "..", ".venv", "bin", "python");
  if (!existsSync(python)) return t.skip("needs the Python environment");
  const script = "import sys; from ckg.graph.cache import cache_path; print(cache_path(sys.argv[1]))";
  const expected = execFileSync(python, ["-c", script, root], { encoding: "utf8" }).trim();
  assert.equal(graphCachePath(root), expected);
});

test("graphCacheStamp is null until the graph file exists and changes on rewrite", () => {
  process.env.CKG_CACHE_DIR = mkdtempSync(join(tmpdir(), "ckg-cache-"));
  const root = mkdtempSync(join(tmpdir(), "ckg-stamp-"));
  assert.equal(graphCacheStamp(root), null);
  mkdirSync(dirname(graphCachePath(root)), { recursive: true });
  writeFileSync(graphCachePath(root), "{}");
  const first = graphCacheStamp(root);
  assert.notEqual(first, null);
  writeFileSync(graphCachePath(root), '{"nodes":{}}');
  assert.notEqual(graphCacheStamp(root), first);
});
