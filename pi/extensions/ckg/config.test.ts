import { test } from "node:test";
import assert from "node:assert/strict";
import { mkdirSync, mkdtempSync, readFileSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

test("settings precedence, clamping, and persistence", async () => {
  const home = mkdtempSync(join(tmpdir(), "ckg-home-"));
  const project = mkdtempSync(join(tmpdir(), "ckg-settings-"));
  const previousHome = process.env.HOME;
  const previousInject = process.env.CKG_INJECT;
  const previousSemantic = process.env.CKG_SEMANTIC;
  process.env.HOME = home;
  delete process.env.CKG_INJECT;
  delete process.env.CKG_SEMANTIC;
  try {
    // Static import cannot work: config.ts resolves ~/.config/ckg/pi.json at
    // module load, so HOME must point at the temp dir first.
    const { loadSettings, saveSettings } = await import("./config.ts");
    const defaults = loadSettings(project);
    assert.equal(defaults.inject, true);
    assert.equal(defaults.autoBuild, true);
    assert.equal(defaults.keywordGate, true);
    assert.equal(defaults.semantic, false);
    assert.equal(defaults.injectTimeoutMs, 6000);

    mkdirSync(join(project, ".ckg"), { recursive: true });
    writeFileSync(
      join(project, ".ckg", "pi.json"),
      JSON.stringify({ inject: false, semantic: true, injectTimeoutMs: 999999 }),
    );
    const projectSettings = loadSettings(project);
    assert.equal(projectSettings.inject, false);
    assert.equal(projectSettings.semantic, true);
    assert.equal(projectSettings.injectTimeoutMs, 30000);

    process.env.CKG_INJECT = "1";
    process.env.CKG_SEMANTIC = "off";
    const envSettings = loadSettings(project);
    assert.equal(envSettings.inject, true);
    assert.equal(envSettings.semantic, false);

    const other = mkdtempSync(join(tmpdir(), "ckg-save-"));
    assert.equal(saveSettings(other, { inject: false }), true);
    const saved = JSON.parse(readFileSync(join(other, ".ckg", "pi.json"), "utf8"));
    assert.equal(saved.inject, false);
    assert.equal(readFileSync(join(other, ".ckg", ".gitignore"), "utf8"), "*\n");
  } finally {
    if (previousHome === undefined) delete process.env.HOME;
    else process.env.HOME = previousHome;
    if (previousInject === undefined) delete process.env.CKG_INJECT;
    else process.env.CKG_INJECT = previousInject;
    if (previousSemantic === undefined) delete process.env.CKG_SEMANTIC;
    else process.env.CKG_SEMANTIC = previousSemantic;
  }
});
