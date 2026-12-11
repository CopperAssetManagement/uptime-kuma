import { execFileSync } from "node:child_process";
import { accessSync, constants, existsSync, realpathSync } from "node:fs";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { git, isJavaScriptTestFile, isPythonTestFile, treeFiles } from "../change-scan/change.mjs";

const GUARD_DIR = dirname(fileURLToPath(import.meta.url));
const PLATFORM_ROOT = resolve(GUARD_DIR, "../..");
const ANALYZER = join(GUARD_DIR, "analyze.py");

export function systemPython() {
  try {
    accessSync("/usr/bin/python3", constants.X_OK);
    return "/usr/bin/python3";
  } catch {
    return "python3";
  }
}

const EXCLUDED_DIRS = /(?:^|\/)(?:node_modules|vendor|dist|build|out|coverage|\.next|e2e|__fixtures__|fixtures|docs|skills|generated|tests)\//;
const CODE_OR_CONFIG = /\.(?:py|ya?ml|json|[cm]?[jt]sx?|sh|bash|files)$/;

export const ADVICE = {
  "handwritten-repo-path-list":
    "mount or run from the whole release (BindReadOnlyPaths=), or derive files from code/the filesystem instead of listing repository paths by hand",
  "handwritten-dockerfile-copy-list":
    "copy the whole directory (COPY <dir>/ <dest>/) instead of enumerating individual files from the same subdirectory",
  "hardcoded-catalog-entities":
    "read products, repositories, guests, guest roles, and monitors from Platform's contracts instead of hardcoding a list",
  "handwritten-manifest-file":
    "run from the whole release or derive from the entrypoint instead of maintaining a .files manifest",
  "ansible-repo-file-copy":
    "run directly from /opt/platform-release (delivered as a whole tree by ansible/tasks/install-platform-release.yml) instead of copying individual repository files",
};

function isDockerfile(path) {
  const parts = path.split("/");
  const file = parts.pop();
  if (parts.some(part => /^(?:test|tests|__tests__)$/.test(part))) return false;
  if (/\.ya?ml$/i.test(file)) return false;
  return /^Dockerfile(?:[._-].+)?$/i.test(file) || /\.dockerfile$/i.test(file);
}

function isShellTestFile(path) {
  const parts = path.split("/");
  const file = parts.pop();
  return parts.some(part => /^(?:test|tests|__tests__)$/.test(part)) ||
    /^test[-_]|[._-]test\.(?:sh|bash)$/.test(file);
}

function isCandidate(path) {
  if (EXCLUDED_DIRS.test(path)) return false;
  if (path.endsWith(".md") || path.endsWith(".d.ts") || path.endsWith(".min.js")) return false;
  if (path === "package-lock.json" || path.endsWith("/package-lock.json")) return false;
  const file = path.split("/").pop();
  if (/^(?:vitest|jest|playwright)\.[^/]+\.[cm]?[jt]s$/.test(file)) return false;
  if (isJavaScriptTestFile(path) || isPythonTestFile(path) || isShellTestFile(path)) return false;
  if (isDockerfile(path)) return true;
  if (CODE_OR_CONFIG.test(path)) return true;
  // Extensionless executables in bin/ or scripts/ (e.g., shell scripts or Python CLIs).
  return !file.includes(".") && (path.startsWith("bin/") || path.startsWith("scripts/"));
}

// Dynamically read authoritative entity sets from Platform's own contracts (never hardcoded here).
function loadCatalog(platformRoot) {
  const loader = `
import json, pathlib, sys, yaml
root = pathlib.Path(sys.argv[1])
loader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
products, org_repos, guests, guest_roles, monitors = set(), set(), set(), set(), set()
org_owner = None

products_dir = root / "contracts/products"
if products_dir.is_dir():
    for p in products_dir.glob("*.yaml"):
        products.add(p.stem)

catalog_path = root / "contracts/toolchain/catalog.yaml"
if catalog_path.is_file():
    cat = yaml.load(catalog_path.read_text(encoding="utf-8"), Loader=loader) or {}
    gh_registry = (cat.get("org_registry") or {}).get("github") or {}
    if isinstance(gh_registry.get("organization"), str) and gh_registry["organization"].strip():
        org_owner = gh_registry["organization"].strip()
    repo_sources = [
        cat.get("repositories") or {},
        (cat.get("inventory") or {}).get("repositories") or {},
        gh_registry.get("repositories") or {},
    ]
    for repo_map in repo_sources:
        if isinstance(repo_map, dict):
            for repo_name in repo_map:
                if isinstance(repo_name, str) and repo_name.strip():
                    cleaned = repo_name.strip()
                    if "/" in cleaned:
                        org_repos.add(cleaned)
                        products.add(cleaned.split("/")[-1])
                        if org_owner is None:
                            org_owner = cleaned.split("/", 1)[0]
                    else:
                        products.add(cleaned)
    if org_owner:
        for prod in list(products):
            org_repos.add(f"{org_owner}/{prod}")
    for env in (cat.get("environments") or {}).values():
        if isinstance(env, dict):
            for role_key, vm in (env.get("vms") or {}).items():
                vm_name = vm.get("name") if isinstance(vm, dict) and isinstance(vm.get("name"), str) else None
                if vm_name:
                    guests.add(vm_name)
                    if vm_name.endswith("-vm") and len(vm_name) > 3:
                        guest_roles.add(vm_name[:-3])
                if isinstance(role_key, str):
                    rk = role_key.strip()
                    if len(rk) >= 3 or (vm_name and rk == vm_name.removesuffix("-vm")):
                        guest_roles.add(rk)

kuma_path = root / "deployment/monitoring/kuma-monitors.yaml"
if kuma_path.is_file():
    kuma = yaml.load(kuma_path.read_text(encoding="utf-8"), Loader=loader) or {}
    for m in (kuma.get("monitors") or []):
        if isinstance(m, dict) and isinstance(m.get("name"), str):
            monitors.add(m["name"])

print(json.dumps({
    "org_owner": org_owner,
    "products": sorted(products),
    "org_repositories": sorted(org_repos),
    "guests": sorted(guests),
    "guest_roles": sorted(guest_roles),
    "monitors": sorted(monitors),
}))
`;
  let output;
  try {
    output = execFileSync(systemPython(), ["-I", "-c", loader, platformRoot], {
      encoding: "utf8", maxBuffer: 16 * 1024 * 1024, stdio: ["ignore", "pipe", "pipe"],
    });
  } catch (error) {
    const reason = error.stderr?.toString().trim() || error.code || error.message;
    throw new Error(`load catalog from ${platformRoot} failed (status ${error.status ?? "unavailable"}): ${reason}`);
  }
  return JSON.parse(output);
}

function collectDirs(trackedFiles) {
  const dirs = new Set();
  for (const path of trackedFiles) {
    const parts = path.split("/");
    parts.pop();
    let acc = "";
    for (const part of parts) {
      acc = acc ? `${acc}/${part}` : part;
      dirs.add(acc);
    }
  }
  return [...dirs];
}

function runAnalyzer(trackedFiles, catalog, sources) {
  if (sources.length === 0) return [];
  const payload = JSON.stringify({
    tracked_files: trackedFiles,
    tracked_dirs: collectDirs(trackedFiles),
    catalog,
    sources,
  });
  let output;
  try {
    output = execFileSync(systemPython(), ["-I", ANALYZER], {
      input: payload, encoding: "utf8", maxBuffer: 256 * 1024 * 1024, stdio: ["pipe", "pipe", "pipe"],
    });
  } catch (error) {
    const reason = error.stderr?.toString().trim() || error.code || error.message;
    throw new Error(`handwritten-list analyzer failed (status ${error.status ?? "unavailable"}): ${reason}`);
  }
  const findings = JSON.parse(output);
  return sources.map(([path], index) => [path, findings[index]]);
}

function isSubset(items, superset) {
  return items.every(item => superset.has(item));
}

// Match each after finding against an unused before finding of the same kind whose items are a
// superset (so untouched lists, moved lists, and shrunk lists pass, while new lists or added items fail).
function newOrExpanded(beforeFindings, afterFindings) {
  const pool = beforeFindings.map(f => ({ kind: f.kind, items: new Set(f.items), used: false }));
  const fresh = [];
  for (const finding of afterFindings) {
    const match = pool.find(prev => !prev.used && prev.kind === finding.kind && isSubset(finding.items, prev.items));
    if (match) {
      match.used = true;
    } else {
      fresh.push(finding);
    }
  }
  return fresh;
}

function blobs(root, objects) {
  if (objects.length === 0) return [];
  const input = `${objects.map(([, object]) => object).join("\n")}\n`;
  let raw;
  try {
    raw = execFileSync("git", ["cat-file", "--batch"], {
      cwd: root, input, maxBuffer: 256 * 1024 * 1024, stdio: ["pipe", "pipe", "pipe"],
    });
  } catch (error) {
    const reason = error.stderr?.toString().trim() || error.code || error.message;
    throw new Error(`git cat-file --batch failed (status ${error.status ?? "unavailable"}): ${reason}`);
  }
  const out = [];
  let offset = 0;
  for (const [path] of objects) {
    const nl = raw.indexOf(0x0a, offset);
    if (nl === -1) throw new Error(`git cat-file --batch returned truncated header for ${path}`);
    const header = raw.subarray(offset, nl).toString("utf8").split(" ");
    const size = Number(header[2]);
    if (!Number.isInteger(size) || size < 0) {
      throw new Error(`git cat-file --batch could not read ${path}: ${header.join(" ")}`);
    }
    const start = nl + 1;
    out.push([path, raw.subarray(start, start + size).toString("utf8")]);
    offset = start + size + 1;
  }
  return out;
}

export function scan(root, head, base, { catalogRoot = PLATFORM_ROOT } = {}) {
  for (const ref of base === undefined ? [head] : [head, base]) {
    git(root, "rev-parse", "--verify", "--end-of-options", `${ref}^{commit}`);
  }
  const allHeadFiles = treeFiles(root, head, () => true);
  const trackedHead = [...allHeadFiles.keys()];
  const current = new Map([...allHeadFiles].filter(([path]) => isCandidate(path)));
  const previous = base === undefined ? new Map() : treeFiles(root, base, isCandidate);
  const changed = [...current].filter(([path, object]) => previous.get(path) !== object);
  if (changed.length === 0) return { files: current.size, findings: [] };
  const catalog = loadCatalog(catalogRoot);

  const after = runAnalyzer(trackedHead, catalog, blobs(root, changed));
  const findings = [];
  if (base === undefined) {
    for (const [path, found] of after) {
      for (const f of found) findings.push({ path, ...f });
    }
  } else if (after.some(([, found]) => found.length > 0)) {
    const allBaseFiles = treeFiles(root, base, () => true);
    const trackedBase = [...allBaseFiles.keys()];
    const removedOrEdited = [...previous].filter(([path, object]) => current.get(path) !== object);
    const beforeMap = new Map(runAnalyzer(trackedBase, catalog, blobs(root, removedOrEdited)));

    const leftover = [];
    const unmatchedBefore = [];
    for (const [path, found] of after) {
      const prev = beforeMap.get(path) ?? [];
      for (const f of newOrExpanded(prev, found)) leftover.push({ path, ...f });
    }
    for (const [path, prev] of beforeMap) {
      const now = after.find(([afterPath]) => afterPath === path)?.[1] ?? [];
      // Track any before lists not consumed in-place (for moved lists).
      const used = new Set();
      for (const f of now) {
        const idx = prev.findIndex((p, i) => !used.has(i) && p.kind === f.kind && isSubset(f.items, new Set(p.items)));
        if (idx !== -1) used.add(idx);
      }
      prev.forEach((p, i) => { if (!used.has(i)) unmatchedBefore.push(p); });
    }
    for (const f of newOrExpanded(unmatchedBefore, leftover)) {
      findings.push(f);
    }
  }
  findings.sort((a, b) => a.path.localeCompare(b.path) || a.line - b.line);
  return { files: current.size, findings };
}

export function report({ path, line, kind, detail }) {
  return `${JSON.stringify(path)}:${line}: ${kind}: ${detail} — ${ADVICE[kind]}`;
}

function main([mode, root, head, base, ...extra]) {
  if (!root || !head || extra.length || (mode === "census" ? base !== undefined : mode !== "check" || !base)) {
    throw new Error("Usage: node scan.mjs census <repo> <head> | check <repo> <head> <base>");
  }
  const { files: count, findings } = scan(root, head, base);
  for (const finding of findings) process.stdout.write(`${report(finding)}\n`);
  process.stdout.write(
    `Handwritten-list guard: ${findings.length} ${mode === "check" ? "new" : "total"} findings in ${count} candidate files.\n`,
  );
  if (mode === "check" && findings.length > 0) process.exitCode = 1;
}

if (process.argv[1] && existsSync(process.argv[1]) && realpathSync(process.argv[1]) === realpathSync(fileURLToPath(import.meta.url))) {
  try {
    main(process.argv.slice(2));
  } catch (error) {
    process.stderr.write(`Handwritten-list guard: ${error.message}\n`);
    process.exitCode = 2;
  }
}
