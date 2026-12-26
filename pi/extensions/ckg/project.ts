/**
 * CKG activation + project detection helpers.
 *
 * Mirrors the Claude Code hook's activation heuristics: only inject a
 * structure map when the user's prompt looks like a coding task and we are
 * inside a project (`.git`, `pyproject.toml`, or `package.json`).
 */
import { existsSync, statSync } from "node:fs";
import { homedir } from "node:os";
import { dirname, join } from "node:path";
import gate from "./gate.json" with { type: "json" };

// Shared with the Claude Code hook (hooks/before_prompt.py reads the same file).
const CODING_KEYWORDS: readonly string[] = gate.codingKeywords;
const CODING_PATTERNS: readonly RegExp[] = gate.codingPatterns.map((p) => new RegExp(p, "i"));

export function isCodingPrompt(prompt: string): boolean {
  if (CODING_KEYWORDS.length === 0 && CODING_PATTERNS.length === 0) return true;
  const lower = prompt.toLowerCase();
  const keywordHits = CODING_KEYWORDS.filter((k) => lower.includes(k)).length;
  if (keywordHits >= 2) return true;
  return CODING_PATTERNS.some((re) => re.test(prompt));
}

export interface DetectedProject {
  root: string;
  marker: string;
}

const MARKERS: readonly string[] = gate.markers;

/**
 * Walk upward from cwd looking for a project root marker. The home directory
 * and the filesystem root never count as a project.
 */
export function detectProject(cwd: string): DetectedProject | null {
  const home = homedir();
  let dir = cwd;
  for (;;) {
    const parent = dirname(dir);
    if (dir === home || parent === dir) return null;
    for (const marker of MARKERS) {
      try {
        if (existsSync(join(dir, marker))) return { root: dir, marker };
      } catch {
        return null;
      }
    }
    dir = parent;
  }
}

/** Graph cache location for a project. */
export function graphCachePath(root: string): string {
  return join(root, ".ckg", "code_graph.json");
}

/**
 * Identity of the current graph cache (mtime + size), or null when there is
 * none. A rebuild changes it, which is what invalidates memoized maps.
 */
export function graphCacheStamp(root: string): string | null {
  try {
    const st = statSync(graphCachePath(root));
    return `${st.mtimeMs}:${st.size}`;
  } catch {
    return null;
  }
}
