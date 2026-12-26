import { test } from "node:test";
import assert from "node:assert/strict";
import { mkdirSync, mkdtempSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { detectProject, graphCachePath, graphCacheStamp, isCodingPrompt } from "./project.ts";

test("coding prompts pass the shared gate", () => {
  assert.equal(isCodingPrompt("implement a fix for the rate limiter bug"), true);
  assert.equal(isCodingPrompt("write a migration script"), true);
  assert.equal(isCodingPrompt("what is the capital of France?"), false);
  assert.equal(isCodingPrompt("update the docs"), false);
});

test("detectProject walks up to the marker", () => {
  const root = mkdtempSync(join(tmpdir(), "ckg-proj-"));
  mkdirSync(join(root, "src", "deep"), { recursive: true });
  writeFileSync(join(root, "package.json"), "{}");
  assert.deepEqual(detectProject(join(root, "src", "deep")), {
    root,
    marker: "package.json",
  });
});

test("detectProject returns null without a marker", () => {
  const root = mkdtempSync(join(tmpdir(), "ckg-none-"));
  const nested = join(root, "a");
  mkdirSync(nested);
  assert.equal(detectProject(nested), null);
});

test("graphCacheStamp is null until the graph file exists and changes on rewrite", () => {
  const root = mkdtempSync(join(tmpdir(), "ckg-stamp-"));
  assert.equal(graphCacheStamp(root), null);
  mkdirSync(join(root, ".ckg"), { recursive: true });
  writeFileSync(graphCachePath(root), "{}");
  const first = graphCacheStamp(root);
  assert.notEqual(first, null);
  writeFileSync(graphCachePath(root), '{"nodes":{}}');
  assert.notEqual(graphCacheStamp(root), first);
});
