// Generated from Platform scripts/ci/check_committed_data.mjs at f747d68be94de6bfa39dc931dad9204076e548f5.
// Regenerate from the approved Platform revision. Edit the source there.
import { execFileSync } from "node:child_process";
import { existsSync, mkdtempSync, readdirSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

const maxBuffer = 256 * 1024 * 1024;
const documentExtension = /\.(?:xlsx|xls|xlsm|xlsb|xltx|xlt|xla|csv|tsv|pdf|doc|docx|dot|dotx|rtf|ppt|pptx|numbers|pages|key|ods|odt|parquet|avro)$/i;
const sha = /^[a-f0-9]{40}$/;
const uuid = /\b[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}\b/gi;
const emptyTree = "4b825dc642cb6eb9a060e54bf8d69288fbee4904";
// Email-allowlisted contracts are derived from Platform's own code-owned contracts/ tree
// (relative to this script, never from the scanned repository). Each contract whose purpose is
// naming authorized person emails declares `# committed-data-policy: allow-emails` in its header.
const contractsRoot = fileURLToPath(new URL("../../contracts", import.meta.url));
const emailAllowlistDirective = /^#\s*committed-data-policy:\s*allow-emails\s*$/;
let emailAllowlistPaths = null;

class ScanError extends Error {}

let gitDirectory;
let gitEnvironment = process.env;

function git(...args) {
  return execFileSync("git", args, {
    cwd: gitDirectory,
    env: gitEnvironment,
    encoding: "utf8",
    maxBuffer,
    stdio: ["ignore", "pipe", "pipe"],
  });
}

// Nine digits written without a separator are the fraction of a measured duration, not an SSN, only
// where the text says so: directly after "0." that begins a number (no digit, letter or point before
// the zero), or after a number that is the value of a time or duration attribute or key; and only
// when nothing carries the number on (no point or word character after the nine digits). Anything
// else in that shape is still judged: a separated number, a dotted identifier, a figure such as 7.x
// with no such context.
const measuredFraction = /(?:(?:^|[^\w.])0|(?:time|duration)[\w-]*["']?\s*[=:]\s*["']?\d+)\.$/i;

function validSsn(value, preceding = "", following = "") {
  if (/^\d+$/.test(value) && measuredFraction.test(preceding) && !/^[.\w]/.test(following)) return false;
  const digits = value.replace(/\D/g, "");
  const area = Number(digits.slice(0, 3));
  return digits.length === 9 && area > 0 && area !== 666 && area < 900
    && Number(digits.slice(3, 5)) > 0 && Number(digits.slice(5)) > 0
    && !/^(?:123456789|999999999)$/.test(digits) && !/^\d{5}-\d{4}$/.test(value);
}

function luhn(value) {
  let sum = 0;
  let double = false;
  for (const part of [...value.replace(/\D/g, "")].reverse()) {
    const digit = Number(part) * (double ? 2 : 1);
    sum += digit > 9 ? digit - 9 : digit;
    double = !double;
  }
  return sum % 10 === 0;
}

// A templated systemd unit name (name, at sign, instance, dot, unit type) has
// the shape of an address but is not one: none of these unit types is a
// top-level domain in IANA's root zone (checked 2026-11-25; remove any that is
// ever delegated). "target" is a unit type and also a real top-level domain,
// so it is deliberately absent and such names are reported.
const systemdUnitType = /\.(?:service|socket|timer|mount|automount|swap|path|slice|scope|device)$/;
// Text after a match that carries an address on. The pattern knows only ASCII
// domain characters and ends at its last complete label, so a match can be a
// longer real domain cut short, or the start of an address whose own at sign
// follows. A unit's drop-in directory (unit name, then ".d", then a path
// separator or other non-domain character) does not carry it on.
const addressContinues = /^(?:[^\x00-\x7F]|[@-]|\.(?!d(?![\w.-]|[^\x00-\x7F]))(?:[\w-]|[^\x00-\x7F]))/;

function systemdUnitName(value, preceding, following) {
  if (!systemdUnitType.test(value) || addressContinues.test(following)) return false;
  // An at sign joined to the match by domain characters before it, or by a
  // closing quote after it, means the match may be only part of an address,
  // or have one as its instance: still reported.
  if (/@(?:[\w.-]|[^\x00-\x7F])*$/.test(preceding) || /^["']@/.test(following)) return false;
  // A matched instance holding anything that could end a domain (a dot and
  // two or more letters) may be an address in front of the unit type: still
  // reported.
  const instance = value.slice(value.lastIndexOf("@") + 1).replace(systemdUnitType, "");
  return !/\.[A-Za-z]{2,}/.test(instance);
}

// In text that holds code as a string, a newline, return or tab escape directly before an at
// sign (a decorator on the next line) reads as a one-letter username. The letter belongs to
// the escape: what the text says is the escape and then a name with no username, which is
// not an address. An even run of backslashes is escaped backslashes, so the letter is a real
// one and the match is still judged; so is any longer username.
function escapeBeforeAtSign(value, preceding) {
  return /^[nrt]@/.test(value) && /(?<!\\)(?:\\\\)*\\$/.test(preceding);
}

// RFC 2142-style role mailboxes (and common equivalents): published contact points for a
// function, not a person. One at a domain we own is public by design, so it is not personal data.
const roleLocalParts = new Set([
  "security", "abuse", "postmaster", "hostmaster", "webmaster", "noc", "support", "privacy",
  "legal", "info", "hello", "contact", "noreply", "no-reply", "sales", "billing",
]);

// The domains we own come only from the zones in Platform's DNS contract, found relative to
// this script (the scanner runs from a Platform checkout, never from the scanned repository).
const zonesContract = fileURLToPath(new URL("../../contracts/dns/cloudflare-zones.yaml", import.meta.url));
let ownedZones = null;

// Read zones[].zone without a YAML dependency (CI runs this with bare node): the entries are
// "  - key: ..." items under the top-level "zones:" with a "    zone: <domain>" field.
function loadOwnedZones() {
  let text;
  try {
    text = readFileSync(zonesContract, "utf8");
  } catch (error) {
    throw new ScanError(`Cannot read the owned-domain contract contracts/dns/cloudflare-zones.yaml (${error.code ?? error.name}).`);
  }
  const section = text.match(/^zones:[ \t]*\r?\n((?:[ \t]+.*\r?\n?|[ \t]*\r?\n)*)/m);
  const zones = new Set();
  for (const line of (section?.[1] ?? "").split(/\r?\n/)) {
    const field = line.match(/^ {4}zone:\s*([^\s#]+)\s*(?:#.*)?$/);
    if (!field) continue;
    if (!/^(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,}$/.test(field[1])) {
      throw new ScanError("The owned-domain contract contracts/dns/cloudflare-zones.yaml has an invalid zone name.");
    }
    zones.add(field[1]);
  }
  if (!zones.size) throw new ScanError("The owned-domain contract contracts/dns/cloudflare-zones.yaml lists no zones.");
  return zones;
}

function hasEmailAllowlistHeader(text) {
  for (const raw of text.split(/\r?\n/)) {
    const line = raw.trim();
    if (!line || line === "---" || /^version:\s*\d+\s*(?:#.*)?$/.test(line)) continue;
    if (emailAllowlistDirective.test(line)) return true;
    if (line.startsWith("#")) continue;
    return false;
  }
  return false;
}

function loadEmailAllowlistPaths() {
  const paths = new Set();
  const walk = (directory, prefix) => {
    let entries;
    try {
      entries = readdirSync(directory, { withFileTypes: true });
    } catch (error) {
      throw new ScanError(`Cannot read Platform's contracts directory to derive email-allowlist policy (${error.code ?? error.name}).`);
    }
    for (const entry of entries) {
      if (entry.isSymbolicLink()) continue;
      const relative = prefix ? `${prefix}/${entry.name}` : entry.name;
      const fullPath = join(directory, entry.name);
      if (entry.isDirectory()) {
        walk(fullPath, relative);
      } else if (entry.isFile() && /\.ya?ml$/i.test(entry.name)) {
        let text;
        try {
          text = readFileSync(fullPath, "utf8");
        } catch (error) {
          throw new ScanError(`Cannot read Platform contract contracts/${relative} (${error.code ?? error.name}).`);
        }
        if (hasEmailAllowlistHeader(text)) paths.add(`contracts/${relative}`);
      }
    }
  };
  walk(contractsRoot, "");
  if (!paths.size) {
    throw new ScanError("Platform's contracts directory declares no email-allowlist contracts (# committed-data-policy: allow-emails).");
  }
  return paths;
}

function ownedRoleMailbox(value) {
  const [local, domain] = value.toLowerCase().split("@");
  return roleLocalParts.has(local)
    && [...ownedZones].some(zone => domain === zone || domain.endsWith("." + zone));
}

function personalEmail(value, preceding, following) {
  return !(ownedRoleMailbox(value)
    || systemdUnitName(value, preceding, following)
    || escapeBeforeAtSign(value, preceding)
    || /@(?:example|test)\.(?:com|org|net)$/i.test(value)
    || /@[^@\s]+\.(?:test|example|invalid|localhost)$/i.test(value)
    || /@users\.noreply\.github\.com$/i.test(value)
    || /^git@(?:github\.com|gitlab\.com|bitbucket\.org|ssh\.github\.com)$/i.test(value));
}

function validIban(value) {
  let remainder = 0;
  for (const character of value.slice(4) + value.slice(0, 4)) {
    const code = character.charCodeAt(0);
    remainder = (code < 65 ? remainder * 10 + code - 48 : remainder * 100 + code - 55) % 97;
  }
  return remainder === 1;
}

// Check the same four categories as the existing repository guards.
const patterns = [
  ["email", /\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b/gi, personalEmail],
  ["SSN", /\b\d{3}[-.\s]?\d{2}[-.\s]?\d{4}\b/g, validSsn],
  ["credit card", /\b(?:4[0-9]{12}(?:[0-9]{3})?|5[1-5][0-9]{14}|3[47][0-9]{13}|6(?:011|5[0-9]{2})[0-9]{12})\b/g, luhn],
  ["credit card", /\b(?:\d{4}[-\s]?){3}\d{4}\b/g, luhn],
  ["IBAN", /\b[A-Z]{2}[0-9]{2}[A-Z0-9]{10,30}\b/g, validIban],
];

// A value is identified by its data class and its digits for the classes that
// are written with optional separators (an SSN or card number is the same
// number however it is spaced or dashed, as validSsn and luhn already treat
// it). Emails and IBANs are compared exactly: folding case or anything else
// could make two different values equal, and re-wrapping never changes them.
function valueKey(kind, value) {
  return kind + "\0" + (kind === "SSN" || kind === "credit card" ? value.replace(/\D/g, "") : value);
}

// Every high-risk match in one line of text, as { kind, key }.
function piiValues(text) {
  const identifiers = [...text.matchAll(uuid)];
  const found = [];
  for (const [kind, expression, validate] of patterns) {
    for (const match of text.matchAll(expression)) {
      const containsMatch = identifier => identifier.index <= match.index
        && match.index + match[0].length <= identifier.index + identifier[0].length;
      if (validate(match[0], text.slice(0, match.index), text.slice(match.index + match[0].length)) && !identifiers.some(containsMatch)) {
        found.push({ kind, key: valueKey(kind, match[0]) });
      }
    }
  }
  return found;
}

function displayedPath(path) {
  return JSON.stringify(piiValues(path).length ? "<path redacted>" : path);
}

function changeBase(head, event) {
  switch (process.env.GITHUB_EVENT_NAME) {
    case "push":
      if (event.after !== head || !sha.test(event.before ?? "")) throw new ScanError("Cannot identify the pushed range.");
      return /^0{40}$/.test(event.before) ? emptyTree : event.before;
    case "pull_request": {
      const [base, proposed, ...other] = commitParents(head);
      if (other.length || !proposed || proposed !== event.pull_request?.head?.sha || !sha.test(base ?? "")) {
        throw new ScanError("Cannot verify the pull request's tested merge.");
      }
      return base;
    }
    case "merge_group":
      if (event.merge_group?.head_sha !== head || !sha.test(event.merge_group?.base_sha ?? "")) {
        throw new ScanError("Cannot identify the merge queue range.");
      }
      return event.merge_group.base_sha;
    case "workflow_dispatch":
      return commitParents(head)[0] ?? emptyTree;
    default:
      throw new ScanError("Data protection does not support this GitHub event.");
  }
}

function commitParents(head) {
  const headers = git("cat-file", "commit", head).split("\n\n", 1)[0];
  return [...headers.matchAll(/^parent ([a-f0-9]{40})$/gm)].map(match => match[1]);
}

function scanGitHubChange() {
  const head = process.env.GITHUB_SHA;
  const repository = process.env.GITHUB_REPOSITORY;
  const server = process.env.GITHUB_SERVER_URL;
  const token = process.env.DATA_SCAN_TOKEN;
  if (!sha.test(head ?? "") || !/^[\w.-]+\/[\w.-]+$/.test(repository ?? "") || server !== "https://github.com" || !token) {
    throw new ScanError("Cannot establish the GitHub repository and commit for this scan.");
  }
  const event = JSON.parse(readFileSync(process.env.GITHUB_EVENT_PATH, "utf8"));
  gitDirectory = mkdtempSync(join(process.env.RUNNER_TEMP || tmpdir(), "data-protection-"));
  try {
    // This is a read-only fetch. Do not materialize or execute any repository files.
    gitEnvironment = {
      ...process.env,
      GIT_CONFIG_GLOBAL: "/dev/null",
      GIT_CONFIG_NOSYSTEM: "1",
      GIT_ATTR_NOSYSTEM: "1",
      GIT_TERMINAL_PROMPT: "0",
      GIT_CONFIG_COUNT: "1",
      GIT_CONFIG_KEY_0: `http.${server}/.extraheader`,
      GIT_CONFIG_VALUE_0: `AUTHORIZATION: basic ${Buffer.from(`x-access-token:${token}`).toString("base64")}`,
    };
    git("init", "--bare", "--quiet");
    git("remote", "add", "origin", `${server}/${repository}.git`);
    git("config", "remote.origin.promisor", "true");
    git("config", "remote.origin.partialclonefilter", "blob:none");
    const fetch = revision => git("fetch", "--no-tags", "--filter=blob:none", "origin", revision);
    fetch(head);
    const base = changeBase(head, event);
    if (base !== emptyTree && base !== head) {
      try {
        git("cat-file", "-e", base + "^{commit}");
      } catch {
        fetch(base);
      }
    }
    scan(head, base);
  } finally {
    rmSync(gitDirectory, { recursive: true, force: true });
  }
}

// A failed read of the base revision must stop the scan: treating an unread
// base as "nothing there" or "everything there" would change what is reported.
function baseFailure(step, error, paths = []) {
  let detail = String(error?.stderr ?? "").split("\n")[0];
  for (const path of paths) detail = detail.split(path).join("<path>");
  if (piiValues(detail).length) detail = "<redacted>";
  const code = error?.status ?? error?.code ?? error?.name ?? "unknown";
  return new ScanError(`Cannot compare against the base revision: step "${step}" failed (git exit status or error ${code})${detail ? `: ${detail}` : ""}`);
}

// Paths changed between base and head, mapped to the path the file had at
// base (the same path, or the old path of a rename). A path absent from the
// map, or added by the change, has no base version.
function changedPaths(base, head) {
  const listing = git(`--attr-source=${emptyTree}`, "diff", "--name-status", "-M", "-z", "--no-color", "--no-ext-diff", "--no-textconv", base, head, "--").split("\0");
  const changes = new Map();
  for (let index = 0; index < listing.length - 1;) {
    const status = listing[index++];
    if (/^[RC]/.test(status)) {
      const oldPath = listing[index++];
      changes.set(listing[index++], status[0] === "R" ? oldPath : undefined);
    } else if (status === "A") {
      changes.set(listing[index++], undefined);
    } else {
      const path = listing[index++];
      changes.set(path, path);
    }
  }
  return changes;
}

// The high-risk values already present in one file at base, read with the
// same per-line scan the added text gets. Matching whole extracted values (not
// substrings of the text) means a longer or shorter value than one already
// present is still a different, new value.
function valuesAtBase(base, oldPath, path) {
  let content;
  try {
    content = git("cat-file", "blob", `${base}:${oldPath}`);
  } catch (error) {
    throw baseFailure("read the file at the base revision", error, [oldPath, path]);
  }
  const keys = new Set();
  for (const line of content.split("\n")) {
    for (const { key } of piiValues(line)) keys.add(key);
  }
  return keys;
}

function scanChange(head, base, findings) {
  if (base !== emptyTree) {
    try {
      git("cat-file", "-e", base + "^{commit}");
    } catch (error) {
      throw baseFailure("find the base commit", error);
    }
  }
  const changes = changedPaths(base, head);
  let baseKeys;
  const paths = git("diff", "--name-only", "--diff-filter=ACMR", "--no-renames", "-z", base, head, "--");
  for (const path of paths.split("\0").filter(Boolean)) {
    if (documentExtension.test(path)) {
      findings.add(`Data document added or changed at ${displayedPath(path)}`);
    }
  }

  let path = "<unknown>";
  let lineNumber = 0;
  let inHunk = false;
  // Candidate-controlled attributes must not be able to disable text diffs.
  const patch = git(`--attr-source=${emptyTree}`, "-c", "core.quotePath=false", "diff", "--unified=0", "--no-color", "--no-ext-diff", "--no-textconv", "--no-renames", base, head, "--");
  for (const line of patch.split("\n")) {
    if (line.startsWith("diff --git ")) {
      inHunk = false;
      baseKeys = undefined;
      path = "<unknown>";
      continue;
    }
    if (!inHunk && line.startsWith("+++ ")) {
      path = line.slice(4).replace(/\t$/, "").replace(/^b\//, "");
      continue;
    }
    const hunk = /^@@ -\d+(?:,\d+)? \+(\d+)/.exec(line);
    if (hunk) {
      inHunk = true;
      lineNumber = Number(hunk[1]);
      continue;
    }
    if (!inHunk || line.startsWith("-") || line.startsWith("\\")) continue;
    if (line.startsWith("+")) {
      for (const { kind, key } of piiValues(line.slice(1))) {
        if (kind === "email" && emailAllowlistPaths.has(path)) continue;
        // The check stops NEW high-risk data from being committed. A value
        // already present in this same file at base (at its path there, for a
        // rename) is not new: a formatter or refactor that moves its line
        // shows it as added, but discloses nothing that was not already
        // committed. Further occurrences of an already-present value are not
        // new either, since another copy of the same value in the same file
        // adds no information to what the file already holds. A value found
        // only in some other file is still new to this one.
        const oldPath = changes.get(path);
        if (oldPath !== undefined) {
          baseKeys ??= valuesAtBase(base, oldPath, path);
          if (baseKeys.has(key)) continue;
        }
        findings.add(`High-risk ${kind} added at ${displayedPath(path)}:${lineNumber} (value not present in this file at the base revision)`);
      }
    }
    lineNumber++;
  }
}

function scan(head, base) {
  const findings = new Set();
  scanChange(head, base, findings);
  if (base !== emptyTree) {
    // A merge retains the introduced commits even if a later commit deleted
    // a file or line. Also check their patches, excluding work already on base.
    const commits = git("rev-list", "--parents", head, "^" + base).trim();
    for (const row of commits.split("\n").filter(Boolean)) {
      const [commit, parent = emptyTree, ...otherParents] = row.split(" ");
      if (commit === head && parent === base) continue;
      if (otherParents.length === 0) {
        scanChange(commit, parent, findings);
      } else {
        // An introduced merge can contain conflict-resolution edits. Only
        // report findings absent from all parents, so inherited work is not
        // reclassified as an addition by the selected parent.
        const parentFindings = new Set();
        scanChange(commit, parent, parentFindings);
        for (const other of otherParents) {
          if (!parentFindings.size) break;
          const otherFindings = new Set();
          scanChange(commit, other, otherFindings);
          for (const finding of parentFindings) {
            if (!otherFindings.has(finding)) parentFindings.delete(finding);
          }
        }
        for (const finding of parentFindings) findings.add(finding);
      }
    }
  }
  if (findings.size) {
    for (const finding of findings) console.error(finding);
    process.exitCode = 1;
  } else {
    console.log("Passed data-document and high-risk text checks.");
  }
}

try {
  // Standalone public fork has no Platform contracts/ tree; keep empty sets when absent.
  ownedZones = existsSync(zonesContract) ? loadOwnedZones() : new Set();
  emailAllowlistPaths = existsSync(contractsRoot) ? loadEmailAllowlistPaths() : new Set();
  if (process.argv.length === 2) {
    scanGitHubChange();
  } else {
    const [base, head = git("rev-parse", "HEAD").trim()] = process.argv.slice(2);
    if (!sha.test(base) || !sha.test(head) || process.argv.length > 4) {
      throw new ScanError("Expected exact base and head commit SHAs.");
    }
    scan(head, base);
  }
} catch (error) {
  // Git stderr and event bodies may contain raw paths or sensitive values.
  console.error(error instanceof ScanError ? error.message : "Could not read or scan the expected change range.");
  process.exitCode = 2;
}
