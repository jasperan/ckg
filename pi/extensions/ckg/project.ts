/** Which project a directory belongs to, and where its graph is. */
import { createHash } from "node:crypto";
import { existsSync, realpathSync, statSync } from "node:fs";
import { homedir, tmpdir } from "node:os";
import { basename, dirname, join } from "node:path";

const MANIFESTS: readonly string[] = ["pyproject.toml", "package.json"];

/**
 * The project around cwd: the git work tree, or without git the nearest
 * directory with a manifest. The home directory, the temporary directory and
 * the filesystem root never count. Mirrors src/ckg/project.py.
 */
export function detectProject(cwd: string): string | null {
  const shared = [homedir(), tmpdir()];
  let nearest: string | null = null;
  for (let dir = cwd; !shared.includes(dir) && dirname(dir) !== dir; dir = dirname(dir)) {
    if (existsSync(join(dir, ".git"))) return dir; // a file in worktrees and submodules
    if (nearest === null && MANIFESTS.some((name) => existsSync(join(dir, name)))) nearest = dir;
  }
  return nearest;
}

/** Where the graph of a project is cached. Mirrors src/ckg/graph/cache.py. */
export function graphCachePath(root: string): string {
  const env = process.env;
  const home = env.CKG_CACHE_DIR || join(env.XDG_CACHE_HOME || join(homedir(), ".cache"), "ckg");
  const path = realpathSync(root);
  const name = basename(path).replace(/[^A-Za-z0-9._-]/gu, "_").slice(0, 40);
  const digest = createHash("sha256").update(path).digest("hex").slice(0, 12);
  return join(home, `${name}-${digest}`, "code_graph.json");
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
