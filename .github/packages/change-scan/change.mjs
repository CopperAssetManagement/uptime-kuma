// What Platform's committed-tree guards share (the test-double guard, the silent-error guard): reading a
// caller's committed blobs, classifying test and support paths, running a language adapter, comparing
// findings with the base, and resolving the exact change GitHub tested. Dependency-free, so a guard can
// import it before or without installing its own parser.
import { execFileSync } from "node:child_process";

export function git(root, ...args) {
  try {
    return execFileSync("git", args, {
      cwd: root, encoding: "utf8", maxBuffer: 64 * 1024 * 1024, stdio: ["ignore", "pipe", "pipe"],
    });
  } catch (error) {
    const reason = error.stderr?.toString().trim() || error.code || error.message;
    throw new Error(`git ${args[0]} failed (status ${error.status ?? "unavailable"}): ${reason}`);
  }
}

const javascriptFile = /\.(?:[cm]?js|[cm]?ts|jsx|tsx)$/;
const javascriptTestRoot = /^(?:__mocks__|__tests__|test|tests|testing|test-helpers|test-support|test-utils)$/i;

export function isJavaScriptTestFile(path) {
  if (!javascriptFile.test(path) || /\.d\.[cm]?ts$/.test(path)) return false;
  const parts = path.split("/");
  const file = parts.pop();
  return parts.some(part => javascriptTestRoot.test(part)) ||
    /(?:^|[.-])(?:test|spec)[.-]/.test(file) ||
    /^(?:vitest|jest|playwright|test|global)[.-](?:setup|config)(?:\.|-)/.test(file);
}

export function isPythonTestFile(path) {
  if (!path.endsWith(".py")) return false;
  const parts = path.split("/");
  const file = parts.pop();
  return parts.some(part => /^(?:__mocks__|test|tests|testing|test[-_]helpers|test[-_]support|test[-_]utils)$/.test(part)) ||
    /^(?:conftest\.py$|test[-_])|[_-]test\.py$/.test(file);
}

export function isGoTestFile(path) {
  if (!path.endsWith(".go")) return false;
  const parts = path.split("/");
  const file = parts.pop();
  return file.endsWith("_test.go") ||
    parts.some(part => /^(?:__mocks__|test|tests|testing|testutil|testsupport|mocks|fakes|stubs)$/.test(part));
}

// {path: blob object} for the regular files (no symlinks, no submodules) at `ref` that `include` accepts.
export function treeFiles(root, ref, include) {
  const tree = git(root, "rev-parse", "--verify", "--end-of-options", `${ref}^{tree}`).trim();
  const listed = git(root, "ls-tree", "-r", "-z", tree);
  return new Map(listed.split("\0").filter(Boolean).flatMap(record => {
    const tab = record.indexOf("\t");
    const [mode, type, object] = record.slice(0, tab).split(" ");
    const path = record.slice(tab + 1);
    return type === "blob" && mode !== "120000" && include(path) ? [[path, object]] : [];
  }));
}

// The findings of `after` that `before` does not account for, matched by kind and signature, each
// earlier finding accounting for at most one later one.
export function difference(before, after) {
  const matching = new Map();
  const key = ({ kind, signature }) => JSON.stringify([kind, signature]);
  for (const finding of before) {
    const id = key(finding);
    matching.set(id, (matching.get(id) ?? 0) + 1);
  }
  return after.filter(finding => {
    const id = key(finding);
    const count = matching.get(id) ?? 0;
    if (count === 0) return true;
    matching.set(id, count - 1);
    return false;
  });
}

// Runs a language adapter that reads [[path, source], ...] as JSON on standard input and writes one
// findings array per source; returns [[path, findings], ...].
export function readAdapter(command, args, sources, options = {}) {
  let output;
  try {
    output = execFileSync(command, args, {
      input: JSON.stringify(sources), encoding: "utf8", maxBuffer: 256 * 1024 * 1024,
      stdio: ["pipe", "pipe", "pipe"], ...options,
    });
  } catch (error) {
    const reason = error.stderr?.toString().trim() || error.code || error.message;
    throw new Error(`${command} scanner failed (status ${error.status ?? "unavailable"}): ${reason}`);
  }
  const findings = JSON.parse(output);
  return sources.map(([path], index) => [path, findings[index]]);
}

const sha = /^[0-9a-f]{40}$/;
const none = "0".repeat(40);

// The (base, head) of the exact change tested: for a pull request, the checked-out two-parent merge
// commit whose second parent is the proposed PR head (either GitHub's event merge matching `head`, or
// a current-main test-merge whose first parent matches `env.TEST_MERGE_BASE`, PLAT-322); for a merge
// group, the event's base and head.
export function testedChange(root, head, name, event, env = process.env) {
  const checkedOut = git(root, "rev-parse", "--verify", "HEAD").trim();
  const mergeBase = env?.TEST_MERGE_BASE?.trim() ?? "";

  if (name === "pull_request") {
    const proposedHead = event.pull_request?.head?.sha;
    const isTestMerge = sha.test(mergeBase) && mergeBase !== none && sha.test(checkedOut) && checkedOut !== none;
    if (!isTestMerge && (!sha.test(head ?? "") || head === none || checkedOut !== head)) {
      throw new Error("Checkout HEAD does not match the exact GitHub-tested commit.");
    }
    const headers = git(root, "cat-file", "commit", checkedOut).split("\n\n", 1)[0];
    const parents = [...headers.matchAll(/^parent ([a-f0-9]{40})$/gm)].map(match => match[1]);
    if (parents.length !== 2 || parents[1] !== proposedHead) {
      throw new Error("Pull request checkout is not GitHub's tested merge for the proposed head.");
    }
    if (isTestMerge && parents[0] !== mergeBase) {
      throw new Error(`Pull request test-merge parent ${parents[0]} does not match TEST_MERGE_BASE ${mergeBase}.`);
    }
    return { base: parents[0], head: checkedOut };
  }

  if (!sha.test(head ?? "") || head === none || checkedOut !== head) {
    throw new Error("Checkout HEAD does not match the exact GitHub-tested commit.");
  }
  if (name === "merge_group" && head === event.merge_group?.head_sha) {
    const base = event.merge_group.base_sha;
    if (!sha.test(base ?? "") || base === none || base === head) {
      throw new Error("Merge queue event lacks a distinct exact base commit.");
    }
    git(root, "merge-base", "--is-ancestor", base, head);
    return { base, head: checkedOut };
  }
  throw new Error("Expected a pull_request or merge_group event for the tested checkout.");
}

// Backwards-compatible wrapper returning only the verified base commit.
export function testedBase(root, head, name, event, env = process.env) {
  return testedChange(root, head, name, event, env).base;
}
