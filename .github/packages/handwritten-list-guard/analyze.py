#!/usr/bin/env python3
"""Static analyzer for packages/handwritten-list-guard.

Reads JSON on stdin:
  {
    "tracked_files": ["scripts/foo.py", ...],
    "tracked_dirs": ["scripts", "scripts/lib", ...],
    "catalog": {
      "org_owner": "CopperAssetManagement" | null,
      "products": [...],
      "org_repositories": [...],
      "guests": [...],
      "guest_roles": [...],
      "monitors": [...]
    },
    "sources": [[path, text], ...]
  }

Writes JSON on stdout: one findings list per input source. Each finding is:
  {"line": int, "kind": str, "items": [str, ...], "detail": str}
"""
from __future__ import annotations

import ast
import json
import posixpath
import re
import shlex
import sys

import yaml

try:
    _YAML_LOADER = yaml.CSafeLoader
except AttributeError:
    _YAML_LOADER = yaml.SafeLoader


# Authoritative security-policy, CI-policy, exception-manifest, and estate-catalog contract classes
# (never derived from code), matched by class rather than a handwritten list of filenames.
def _is_authoritative_path_policy(path: str) -> bool:
    parts = path.split("/")
    if parts[0] == ".ci":
        return True
    if len(parts) >= 3 and parts[0] == "contracts" and parts[1] in ("access", "secrets", "ci"):
        return True
    return (
        path == "contracts/toolchain/catalog.yaml"
        or parts[-1] in ("exceptions.yaml", "exceptions.yml")
    )


def _is_dockerfile(path: str) -> bool:
    file = path.rsplit("/", 1)[-1]
    if file.lower().endswith((".yml", ".yaml")):
        return False
    return bool(re.match(r"^Dockerfile(?:[._-].+)?$", file, re.IGNORECASE) or file.lower().endswith(".dockerfile"))


# Only strings matching these repo-file shapes (and existing in git ls-tree) count as repo paths.
_PATH_PREFIX_STRIP = re.compile(r"^(?:\./|/+)")
_JINJA_LIST_RE = re.compile(r"\[([^\[\]\n]{8,}(?:\n[^\[\]]{0,200}){0,25})\]")
_QUOTED_STR_RE = re.compile(r"""(?:'([^'\n\\]{3,200})'|"([^"\n\\]{3,200})")""")
_JS_ARRAY_RE = re.compile(r"\[([^\[\]]{6,4000})\]")
_SH_ARRAY_RE = re.compile(r"=\(\s*([^()]{6,4000})\s*\)")
_SH_FOR_RE = re.compile(r"\bfor\s+[A-Za-z_][A-Za-z0-9_]*\s+in\s+([^\n;#]+)")
_DICT_PATH_KEYS = frozenset({"src", "source", "path", "file", "dest", "target"})
_YAML_EXPR_KEYS = frozenset({"when", "if", "that", "failed_when", "changed_when", "until"})
_ANSIBLE_ITEM_RE = re.compile(
    r"\{\{\s*item(?:\.([A-Za-z_][A-Za-z0-9_]*)|\[['\"]([A-Za-z_][A-Za-z0-9_]*)['\"]\])?\s*\}\}"
)
_LEADING_JINJA_VAR_RE = re.compile(r"^\{\{([^}]+)\}\}(.*)$")
_ANSIBLE_ROLE_DIR_RE = re.compile(r"^((?:.+/)?roles/[^/]+)/")
_REL_CODE_EXTS = (".py", ".sh", ".json", ".yml", ".yaml", ".mjs")
_DOCKER_GLOB_CHARS = frozenset("*?[")
_LAYER_CACHE_MANIFESTS = frozenset("package.json package-lock.json tsconfig.json .npmrc".split())
_ANSIBLE_REPO_DIR_RE = re.compile(r"(?:^|/)(scripts|packages|contracts|infrastructure|generated)/")
_ANSIBLE_REPO_ANCHOR_RE = re.compile(r"(?:\.\./|\bplaybook_dir\b|\brole_path\b)")
_ANSIBLE_RELEASE_ROOT_VAR_RE = re.compile(r"^\{\{\s*(?:platform_release_root|_release_dest)\b")
_ANSIBLE_COPY_REMEDIATION = (
    "run from /opt/platform-release (whole-release delivery via ansible/tasks/install-platform-release.yml)"
)


class _LineLoader(_YAML_LOADER):
    """YAML loader that attaches 1-based start line numbers to sequences and mappings."""


class _TrackedList(list):
    def __init__(self, items, line: int, item_lines: list[int] | None = None):
        super().__init__(items)
        self.line = line
        self.item_lines = item_lines if item_lines is not None else [line] * len(items)


class _TrackedDict(dict):
    def __init__(self, pairs, line: int, value_lines: dict[str, int] | None = None):
        hashable_pairs = []
        for k, v in pairs:
            try:
                hash(k)
            except TypeError:
                continue
            hashable_pairs.append((k, v))
        super().__init__(hashable_pairs)
        self.line = line
        self.value_lines = value_lines if value_lines is not None else {}
        self.all_pairs = pairs


def _construct_sequence(loader, node):
    items = [loader.construct_object(child, deep=True) for child in node.value]
    item_lines = [child.start_mark.line + 1 for child in node.value]
    return _TrackedList(items, node.start_mark.line + 1, item_lines)


def _construct_mapping(loader, node):
    loader.flatten_mapping(node)
    pairs = []
    value_lines: dict[str, int] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=True)
        val = loader.construct_object(value_node, deep=True)
        pairs.append((key, val))
        if isinstance(key, str):
            value_lines[key] = value_node.start_mark.line + 1
    return _TrackedDict(pairs, node.start_mark.line + 1, value_lines)


_LineLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_SEQUENCE_TAG, _construct_sequence)
_LineLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_mapping)


def normalize_repo_path(value: str, tracked_files: set[str], tracked_dirs: set[str]) -> str | None:
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw or " " in raw or "\t" in raw or "\n" in raw:
        return None
    if raw.startswith(("http://", "https://", "git@", "mailto:", "$", "{{", "{%")):
        return None
    # Strip a leading / or ./ (e.g. sparse-checkout "/contracts/toolchain/catalog.yaml").
    cleaned = _PATH_PREFIX_STRIP.sub("", raw)
    if not cleaned or cleaned.startswith(".."):
        return None
    normalized = posixpath.normpath(cleaned)
    if normalized in tracked_files:
        return normalized
    # Also recognize explicit repo-rooted paths embedded in a host install path like
    # "/opt/platform/scripts/node1-kuma-converge.py" or "{{ release }}/scripts/foo.py".
    for marker in ("/scripts/", "/contracts/", "/deployment/", "/packages/", "/ansible/", "/bin/", "/templates/", "/ops/"):
        idx = raw.find(marker)
        if idx != -1:
            tail = posixpath.normpath(raw[idx + 1 :])
            if tail in tracked_files:
                return tail
    # Recognize a trailing-slash tracked directory only when it lives under a code/contract root
    # (never a single generic word like "docs/"), or an explicit ansible role directory prefix.
    if raw.endswith("/") and normalized in tracked_dirs and "/" in normalized:
        return normalized + "/"
    if normalized in tracked_dirs and normalized.startswith("ansible/roles/"):
        return normalized + "/"
    return None


def catalog_matches(
    strings: list[str],
    catalog: dict[str, set[str]],
    org_owner: str | None,
) -> tuple[str, list[str]] | None:
    org_repo_re = re.compile(rf"^{re.escape(org_owner)}/[A-Za-z0-9._-]+$", re.IGNORECASE) if org_owner else None

    known_org_repos_lower = {r.lower() for r in (catalog.get("org_repositories") or ())}
    if known_org_repos_lower or org_repo_re is not None:
        matched_by_lower: dict[str, str] = {}
        for s in strings:
            if not isinstance(s, str):
                continue
            cleaned = s.strip()
            low = cleaned.lower()
            if low in known_org_repos_lower or (org_repo_re is not None and org_repo_re.match(cleaned) is not None):
                matched_by_lower.setdefault(low, cleaned)
        found = sorted(matched_by_lower.values())
        if len(found) >= 3:
            return "org_repositories", found

    for category in ("products", "guests", "guest_roles", "monitors"):
        known = catalog.get(category)
        if not known:
            continue
        found = sorted({s.strip() for s in strings if isinstance(s, str) and s.strip() in known})
        if len(found) >= 3:
            return category, found
    return None


def _looks_like_argv(strings: list[str]) -> bool:
    """Command invocations like ['/usr/bin/python3', 'scripts/foo.py', '--contract', 'contracts/a.yaml'] are not file lists."""
    if not strings:
        return False
    first = strings[0].strip()
    if first in ("python", "python3", "/usr/bin/python3", "node", "bash", "/bin/bash", "sh", "/bin/sh", "git", "ansible-playbook"):
        return True
    return any(s.startswith("--") for s in strings)


def _format_preview(items: list[str]) -> str:
    return ", ".join(items[:4]) + (f", +{len(items) - 4} more" if len(items) > 4 else "")


def check_path_mapping(
    path: str,
    line: int,
    strings: list[str],
    tracked_files: set[str],
    tracked_dirs: set[str],
    findings: list[dict],
    *,
    min_hits: int = 3,
) -> bool:
    if _is_authoritative_path_policy(path):
        return False
    matched_paths = sorted({
        p for s in strings
        if (p := normalize_repo_path(s, tracked_files, tracked_dirs)) is not None
    })
    if len(matched_paths) >= min_hits:
        findings.append({
            "line": line,
            "kind": "handwritten-repo-path-list",
            "items": matched_paths,
            "detail": f"{len(matched_paths)} tracked repository paths ({_format_preview(matched_paths)})",
        })
        return True
    return False


def check_catalog_only(
    path: str,
    line: int,
    strings: list[str],
    catalog: dict[str, set[str]],
    org_owner: str | None,
    findings: list[dict],
) -> None:
    if (
        path.startswith(("contracts/", "ops/requests/"))
        or path == "deployment/monitoring/kuma-monitors.yaml"
    ):
        return
    cat_hit = catalog_matches(strings, catalog, org_owner)
    if cat_hit is not None:
        category, found = cat_hit
        findings.append({
            "line": line,
            "kind": "hardcoded-catalog-entities",
            "items": [f"{category}:{item}" for item in found],
            "detail": f"{len(found)} {category} ({_format_preview(found)})",
        })


def check_strings(
    path: str,
    line: int,
    strings: list[str],
    tracked_files: set[str],
    tracked_dirs: set[str],
    catalog: dict[str, set[str]],
    org_owner: str | None,
    findings: list[dict],
) -> None:
    if _looks_like_argv(strings):
        return
    if not _is_authoritative_path_policy(path):
        matched_paths = sorted({
            p for s in strings
            if (p := normalize_repo_path(s, tracked_files, tracked_dirs)) is not None
        })
        # Require at least 2 distinct tracked repo file paths, or >= 3 tracked subdir prefixes.
        file_hits = [p for p in matched_paths if not p.endswith("/")]
        if len(file_hits) >= 2:
            findings.append({
                "line": line,
                "kind": "handwritten-repo-path-list",
                "items": matched_paths,
                "detail": f"{len(file_hits)} tracked repository paths ({_format_preview(file_hits)})",
            })
            return
        if len(matched_paths) >= 3:
            findings.append({
                "line": line,
                "kind": "handwritten-repo-path-list",
                "items": matched_paths,
                "detail": f"{len(matched_paths)} tracked repository paths ({_format_preview(matched_paths)})",
            })
            return

    check_catalog_only(path, line, strings, catalog, org_owner, findings)


def analyze_python(
    path: str,
    source: str,
    tracked_files: set[str],
    tracked_dirs: set[str],
    catalog: dict[str, set[str]],
    org_owner: str | None,
) -> list[dict]:
    try:
        tree = ast.parse(source, filename=path)
    except SyntaxError:
        return []
    findings: list[dict] = []

    def extract_strings(node: ast.AST) -> list[str]:
        if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
            out: list[str] = []
            for elt in node.elts:
                if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                    out.append(elt.value)
                elif isinstance(elt, ast.Dict):
                    for k, v in zip(elt.keys, elt.values):
                        if isinstance(k, ast.Constant) and k.value in _DICT_PATH_KEYS and isinstance(v, ast.Constant) and isinstance(v.value, str):
                            out.append(v.value)
            return out
        return []

    for node in ast.walk(tree):
        if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
            strings = extract_strings(node)
            if len(strings) >= 2:
                check_strings(path, node.lineno, strings, tracked_files, tracked_dirs, catalog, org_owner, findings)
            # Also catch pair/record sequences like ROLE_PREFIXES = (("ansible/roles/foo/", ...), ...).
            if isinstance(node, (ast.List, ast.Tuple)):
                pair_keys = [
                    elt.elts[0].value
                    for elt in node.elts
                    if isinstance(elt, (ast.Tuple, ast.List))
                    and elt.elts
                    and isinstance(elt.elts[0], ast.Constant)
                    and isinstance(elt.elts[0].value, str)
                ]
                if len(pair_keys) >= 3:
                    if not check_path_mapping(path, node.lineno, pair_keys, tracked_files, tracked_dirs, findings, min_hits=3):
                        check_catalog_only(path, node.lineno, pair_keys, catalog, org_owner, findings)
        elif isinstance(node, ast.Dict):
            keys = [k.value for k in node.keys if isinstance(k, ast.Constant) and isinstance(k.value, str)]
            vals = [v.value for v in node.values if isinstance(v, ast.Constant) and isinstance(v.value, str)]
            if len(keys) >= 3:
                if not check_path_mapping(path, node.lineno, keys, tracked_files, tracked_dirs, findings, min_hits=3):
                    check_catalog_only(path, node.lineno, keys, catalog, org_owner, findings)
            if len(vals) >= 3:
                check_path_mapping(path, node.lineno, vals, tracked_files, tracked_dirs, findings, min_hits=3)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            text = node.value.strip()
            if len(text) >= 8 and text.startswith("[") and text.endswith("]"):
                try:
                    parsed = json.loads(text)
                except json.JSONDecodeError:
                    parsed = None
                if isinstance(parsed, list):
                    str_items = [x for x in parsed if isinstance(x, str)]
                    if len(str_items) >= 2:
                        check_strings(path, node.lineno, str_items, tracked_files, tracked_dirs, catalog, org_owner, findings)
    return findings


def _scan_embedded_lists(
    path: str,
    text: str,
    base_line: int,
    parent_key: str | None,
    tracked_files: set[str],
    tracked_dirs: set[str],
    catalog: dict[str, set[str]],
    org_owner: str | None,
    findings: list[dict],
) -> None:
    if "[" not in text:
        return
    if not (
        "{{" in text
        or "{%" in text
        or "fromJSON(" in text
        or parent_key in _YAML_EXPR_KEYS
    ):
        return
    for match in _JINJA_LIST_RE.finditer(text):
        body = match.group(1)
        strings = [a or b for a, b in _QUOTED_STR_RE.findall(body)]
        if len(strings) >= 2:
            line_offset = text[: match.start()].count("\n")
            check_strings(path, base_line + line_offset, strings, tracked_files, tracked_dirs, catalog, org_owner, findings)


def _ansible_copy_candidate_bases(path: str, prefix: str) -> list[str]:
    """Derive plausible repo-relative base directories from an Ansible copy src prefix."""
    bases: list[str] = []

    def add_base(candidate: str) -> None:
        norm = posixpath.normpath(candidate) if candidate else ""
        if norm == ".":
            norm = ""
        if not norm.startswith("..") and norm not in bases:
            bases.append(norm)

    role_match = _ANSIBLE_ROLE_DIR_RE.match(path)
    role_dir = role_match.group(1) if role_match else None
    file_dir = posixpath.dirname(path)

    m = _LEADING_JINJA_VAR_RE.match(prefix.strip())
    if m:
        var_expr = m.group(1)
        tail = m.group(2)
        if "playbook_dir" in var_expr:
            if path.startswith("ansible/"):
                add_base(posixpath.join("ansible", tail.lstrip("/")))
            if file_dir:
                add_base(posixpath.join(file_dir, tail.lstrip("/")))
            top = path.split("/", 1)[0]
            if "/" in path:
                add_base(posixpath.join(top, tail.lstrip("/")))
        if "role_path" in var_expr and role_dir:
            add_base(posixpath.join(role_dir, tail.lstrip("/")))
        # Also try stripping leading / and ../ segments from tail directly against repo root
        # (e.g. "{{ anything }}/../scripts/" -> "scripts").
        parts = [p for p in tail.split("/") if p and p != "."]
        while parts and parts[0] == "..":
            parts.pop(0)
        if parts:
            add_base("/".join(parts))
    else:
        cleaned = _PATH_PREFIX_STRIP.sub("", prefix.strip())
        if cleaned:
            add_base(cleaned)
            if file_dir:
                add_base(posixpath.join(file_dir, cleaned))
            if role_dir:
                add_base(posixpath.join(role_dir, "files", cleaned))
        else:
            if role_dir:
                add_base(posixpath.join(role_dir, "files"))
            add_base("")
    return bases


def _extract_ansible_loop_items(loop_node: _TrackedList, attr: str | None) -> list[str]:
    raw_items: list[str] = []
    for entry in loop_node:
        if attr is None:
            if isinstance(entry, str) and entry.strip():
                raw_items.append(entry.strip())
        elif isinstance(entry, dict):
            val = entry.get(attr)
            if isinstance(val, str) and val.strip():
                raw_items.append(val.strip())
    return raw_items


def _is_ansible_truthy(value) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in ("true", "yes", "on", "1")
    return False


def _is_platform_release_src(src: str) -> bool:
    if ".." in src.split("/"):
        return False
    if src == "/opt/platform-release" or src.startswith("/opt/platform-release/"):
        return True
    return bool(_ANSIBLE_RELEASE_ROOT_VAR_RE.match(src))


def _normalize_ansible_repo_src(candidate: str) -> str | None:
    match = _ANSIBLE_REPO_DIR_RE.search(candidate)
    if match is None:
        return None
    start = match.start() + 1 if match.group(0).startswith("/") else match.start()
    tail = candidate[start:]
    if "{{" in tail:
        return tail
    norm = posixpath.normpath(tail)
    return None if norm.startswith("..") else norm


def _check_ansible_copy_loop(
    path: str,
    task: _TrackedDict,
    tracked_files: set[str],
    findings: list[dict],
) -> bool:
    if _is_authoritative_path_policy(path):
        return False
    copy_key = "ansible.builtin.copy" if "ansible.builtin.copy" in task else ("copy" if "copy" in task else None)
    loop_key = "loop" if "loop" in task else ("with_items" if "with_items" in task else None)
    if not copy_key or not loop_key:
        return False
    copy_args = task.get(copy_key)
    loop_node = task.get(loop_key)
    if not isinstance(copy_args, dict) or not isinstance(loop_node, _TrackedList):
        return False
    src_expr = copy_args.get("src")
    if not isinstance(src_expr, str):
        return False
    item_match = _ANSIBLE_ITEM_RE.search(src_expr)
    if item_match is None:
        return False

    attr = item_match.group(1) or item_match.group(2)
    prefix = src_expr[: item_match.start()]
    suffix = src_expr[item_match.end() :]

    raw_items = _extract_ansible_loop_items(loop_node, attr)
    if len(raw_items) < 3:
        return False

    best_resolved: list[str] = []
    for base in _ansible_copy_candidate_bases(path, prefix):
        hits: set[str] = set()
        for item in raw_items:
            if " " in item or "\t" in item or "\n" in item or "{{" in item:
                continue
            rel = f"{item}{suffix}"
            joined = posixpath.normpath(f"{base}/{rel}" if base else rel)
            if not joined.startswith("..") and joined in tracked_files:
                hits.add(joined)
        if len(hits) > len(best_resolved):
            best_resolved = sorted(hits)

    if len(best_resolved) >= 3:
        findings.append({
            "line": loop_node.line,
            "kind": "handwritten-repo-path-list",
            "items": best_resolved,
            "detail": f"{len(best_resolved)} tracked repository paths in Ansible copy loop ({_format_preview(best_resolved)})",
        })
        return True

    # Fallback when src uses a templated/subdir prefix that cannot be anchored in this tree
    # (e.g. an external release directory variable), but the loop enumerates >= 3 relative code/config files.
    if "{{" in prefix or "/" in prefix:
        rel_hits = sorted({
            f"{item}{suffix}"
            for item in raw_items
            if " " not in item
            and not item.startswith(("/", "http://", "https://", "{{"))
            and f"{item}{suffix}".lower().endswith(_REL_CODE_EXTS)
        })
        if len(rel_hits) >= 3:
            findings.append({
                "line": loop_node.line,
                "kind": "handwritten-repo-path-list",
                "items": rel_hits,
                "detail": f"{len(rel_hits)} relative file paths in Ansible copy loop ({_format_preview(rel_hits)})",
            })
            return True
    return False


def _check_ansible_copy_task(task: _TrackedDict, findings: list[dict]) -> None:
    """Detector 6: flag Ansible copy tasks copying repo code/contracts/infra/generated files."""
    copy_key = "ansible.builtin.copy" if "ansible.builtin.copy" in task else ("copy" if "copy" in task else None)
    if not copy_key:
        return
    copy_args = task.get(copy_key)
    if not isinstance(copy_args, dict):
        return
    if _is_ansible_truthy(copy_args.get("remote_src")):
        return
    src_raw = copy_args.get("src")
    if not isinstance(src_raw, str):
        return
    src = src_raw.strip()
    if not src or _is_platform_release_src(src):
        return

    direct_norm = _normalize_ansible_repo_src(src)
    has_repo_anchor = bool(_ANSIBLE_REPO_ANCHOR_RE.search(src))
    if direct_norm is None and not has_repo_anchor:
        return

    matched_items: list[str] = []
    item_match = _ANSIBLE_ITEM_RE.search(src)
    loop_key = "loop" if "loop" in task else ("with_items" if "with_items" in task else None)
    loop_node = task.get(loop_key) if loop_key else None
    if item_match is not None and isinstance(loop_node, _TrackedList):
        attr = item_match.group(1) or item_match.group(2)
        prefix = src[: item_match.start()]
        suffix = src[item_match.end() :]
        for raw_item in _extract_ansible_loop_items(loop_node, attr):
            candidate = f"{prefix}{raw_item}{suffix}"
            norm = _normalize_ansible_repo_src(candidate)
            if norm is not None and norm not in matched_items:
                matched_items.append(norm)

    if not matched_items and direct_norm is not None:
        matched_items.append(direct_norm)
    if not matched_items:
        return

    matched_items.sort()
    line = (
        copy_args.value_lines.get("src", getattr(copy_args, "line", task.line))
        if isinstance(copy_args, _TrackedDict)
        else task.line
    )
    if len(matched_items) == 1:
        detail = f"copies repository file {matched_items[0]} via {copy_key}; {_ANSIBLE_COPY_REMEDIATION}"
    else:
        detail = (
            f"copies {len(matched_items)} repository files via {copy_key} "
            f"({_format_preview(matched_items)}); {_ANSIBLE_COPY_REMEDIATION}"
        )
    findings.append({
        "line": line,
        "kind": "ansible-repo-file-copy",
        "items": matched_items,
        "detail": detail,
    })


def _check_ansible_repo_file_copies(
    path: str,
    docs: list,
    flagged_copy_tasks: set[int],
    findings: list[dict],
) -> None:
    if _is_authoritative_path_policy(path):
        return
    if not (path.startswith("ansible/") and path.lower().endswith((".yml", ".yaml"))):
        return

    def inspect_task_list(items) -> None:
        if not isinstance(items, list):
            return
        for task in items:
            if not isinstance(task, _TrackedDict):
                continue
            if id(task) not in flagged_copy_tasks:
                _check_ansible_copy_task(task, findings)
            for nested_key in ("block", "rescue", "always"):
                nested = task.get(nested_key)
                if isinstance(nested, list):
                    inspect_task_list(nested)

    for doc in docs:
        if not isinstance(doc, list):
            continue
        for entry in doc:
            if not isinstance(entry, _TrackedDict):
                continue
            if any(k in entry for k in ("tasks", "pre_tasks", "post_tasks", "handlers")):
                for play_key in ("pre_tasks", "tasks", "post_tasks", "handlers"):
                    section = entry.get(play_key)
                    if isinstance(section, list):
                        inspect_task_list(section)
            elif "hosts" not in entry and "import_playbook" not in entry:
                inspect_task_list([entry])


def analyze_yaml(
    path: str,
    source: str,
    tracked_files: set[str],
    tracked_dirs: set[str],
    catalog: dict[str, set[str]],
    org_owner: str | None,
) -> list[dict]:
    findings: list[dict] = []
    try:
        docs = list(yaml.load_all(source, Loader=_LineLoader))
    except yaml.YAMLError:
        return findings

    flagged_copy_tasks: set[int] = set()

    def walk(node, parent_key: str | None = None, parent_line: int = 1):
        if isinstance(node, _TrackedList):
            if parent_key == "argv":
                return
            strings: list[str] = []
            for item in node:
                if isinstance(item, str):
                    strings.append(item)
                elif isinstance(item, dict):
                    for k, v in item.items():
                        if isinstance(k, str) and k in _DICT_PATH_KEYS and isinstance(v, str):
                            strings.append(v)
            if len(strings) >= 2:
                check_strings(path, node.line, strings, tracked_files, tracked_dirs, catalog, org_owner, findings)
            for idx, item in enumerate(node):
                if isinstance(item, (_TrackedList, _TrackedDict, str)):
                    item_line = node.item_lines[idx] if idx < len(node.item_lines) else node.line
                    walk(item, parent_key, item_line)
        elif isinstance(node, _TrackedDict):
            if _check_ansible_copy_loop(path, node, tracked_files, findings):
                flagged_copy_tasks.add(id(node))
            for k, v in node.all_pairs:
                if isinstance(k, (_TrackedList, _TrackedDict)):
                    walk(k, parent_key, node.line)
                key_str = str(k) if isinstance(k, str) else None
                val_line = node.value_lines.get(key_str, node.line) if key_str is not None else node.line
                if key_str == "sparse-checkout" and isinstance(v, str):
                    lines = [ln.strip() for ln in v.splitlines() if ln.strip() and not ln.strip().startswith("#")]
                    if len(lines) >= 2:
                        check_strings(path, val_line, lines, tracked_files, tracked_dirs, catalog, org_owner, findings)
                else:
                    walk(v, key_str, val_line)
        elif isinstance(node, str):
            _scan_embedded_lists(path, node, parent_line, parent_key, tracked_files, tracked_dirs, catalog, org_owner, findings)

    for doc in docs:
        if doc is not None:
            walk(doc)
    _check_ansible_repo_file_copies(path, docs, flagged_copy_tasks, findings)
    return findings


def analyze_json(
    path: str,
    source: str,
    tracked_files: set[str],
    tracked_dirs: set[str],
    catalog: dict[str, set[str]],
    org_owner: str | None,
) -> list[dict]:
    try:
        data = json.loads(source)
    except json.JSONDecodeError:
        return []
    findings: list[dict] = []

    def walk(node):
        if isinstance(node, list):
            strings: list[str] = []
            for item in node:
                if isinstance(item, str):
                    strings.append(item)
                elif isinstance(item, dict):
                    for k, v in item.items():
                        if k in _DICT_PATH_KEYS and isinstance(v, str):
                            strings.append(v)
            if len(strings) >= 2:
                line = 1
                for s in strings:
                    idx = source.find(json.dumps(s))
                    if idx != -1:
                        line = source[:idx].count("\n") + 1
                        break
                check_strings(path, line, strings, tracked_files, tracked_dirs, catalog, org_owner, findings)
            for item in node:
                if isinstance(item, (list, dict)):
                    walk(item)
        elif isinstance(node, dict):
            for v in node.values():
                if isinstance(v, (list, dict)):
                    walk(v)

    walk(data)
    return findings


def _strip_js_comments(source: str) -> str:
    # Preserve newlines so line numbers stay accurate.
    def _blank(match: re.Match) -> str:
        return "\n" * match.group(0).count("\n")

    no_block = re.sub(r"/\*[\s\S]*?\*/", _blank, source)
    return re.sub(r"(^|[^\S\n])//[^\n]*", lambda m: m.group(1), no_block, flags=re.M)


def _extract_js_object_literals(cleaned: str) -> list[tuple[int, list[str], list[str]]]:
    """Single-pass brace-balanced extractor for JS/TS object literals.

    Returns (1-based line, string keys, direct string-literal values) for each
    object-like `{ ... }` literal (excluding statement blocks containing `;`).
    """
    n = len(cleaned)
    i = 0
    line = 1
    results: list[tuple[int, list[str], list[str]]] = []

    # Stack of open delimiters: each entry is either ("(", ...) / ("[", ...) or
    # ("{", frame_dict).
    stack: list[tuple[str, dict | None]] = []

    def top_brace() -> dict | None:
        if stack and stack[-1][0] == "{":
            return stack[-1][1]
        return None

    def flush_entry(frame: dict) -> None:
        if frame["saw_colon"]:
            if frame["key"] is not None:
                frame["keys"].append(frame["key"])
            if frame["val"] is not None and frame["val_tokens"] == 1:
                frame["vals"].append(frame["val"])
        frame["key"] = None
        frame["saw_colon"] = False
        frame["val"] = None
        frame["val_tokens"] = 0
        frame["key_tokens"] = 0

    while i < n:
        ch = cleaned[i]
        if ch == "\n":
            line += 1
            i += 1
            continue
        if ch in " \t\r":
            i += 1
            continue

        # String or template literal.
        if ch in ("'", '"', "`"):
            quote = ch
            start_i = i + 1
            i += 1
            escaped = False
            while i < n:
                c = cleaned[i]
                if c == "\n":
                    line += 1
                if escaped:
                    escaped = False
                elif c == "\\":
                    escaped = True
                elif c == quote:
                    break
                i += 1
            raw_val = cleaned[start_i:i]
            i += 1
            frame = top_brace()
            if frame is not None and quote in ("'", '"'):
                if not frame["saw_colon"]:
                    frame["key_tokens"] += 1
                    frame["key"] = raw_val if frame["key_tokens"] == 1 else None
                else:
                    frame["val_tokens"] += 1
                    frame["val"] = raw_val if frame["val_tokens"] == 1 else None
            elif frame is not None:
                if not frame["saw_colon"]:
                    frame["key_tokens"] += 1
                    frame["key"] = None
                else:
                    frame["val_tokens"] += 1
                    frame["val"] = None
            continue

        if ch == "{":
            frame = top_brace()
            if frame is not None and frame["saw_colon"]:
                frame["val_tokens"] += 2  # nested object value is not a direct string literal
                frame["val"] = None
            stack.append((
                "{",
                {
                    "line": line,
                    "has_semicolon": False,
                    "keys": [],
                    "vals": [],
                    "key": None,
                    "key_tokens": 0,
                    "saw_colon": False,
                    "val": None,
                    "val_tokens": 0,
                },
            ))
            i += 1
            continue

        if ch == "}":
            if stack and stack[-1][0] == "{":
                _, frame = stack.pop()
                assert frame is not None
                flush_entry(frame)
                if not frame["has_semicolon"] and (len(frame["keys"]) >= 3 or len(frame["vals"]) >= 3):
                    results.append((frame["line"], frame["keys"], frame["vals"]))
            i += 1
            continue

        if ch in ("(", "["):
            frame = top_brace()
            if frame is not None:
                if frame["saw_colon"]:
                    frame["val_tokens"] += 2
                    frame["val"] = None
                else:
                    frame["key_tokens"] += 2
                    frame["key"] = None
            stack.append((ch, None))
            i += 1
            continue

        if ch in (")", "]"):
            expected = "(" if ch == ")" else "["
            if stack and stack[-1][0] == expected:
                stack.pop()
            i += 1
            continue

        frame = top_brace()
        if frame is not None:
            if ch == ";":
                frame["has_semicolon"] = True
            elif ch == ",":
                flush_entry(frame)
            elif ch == ":" and not frame["saw_colon"]:
                frame["saw_colon"] = True
            else:
                # Consume identifier or punctuation token.
                if ch.isalnum() or ch in "_$":
                    while i + 1 < n and (cleaned[i + 1].isalnum() or cleaned[i + 1] in "_$"):
                        i += 1
                if not frame["saw_colon"]:
                    frame["key_tokens"] += 1
                    frame["key"] = None
                else:
                    frame["val_tokens"] += 1
                    frame["val"] = None
        i += 1

    return results


def analyze_js(
    path: str,
    source: str,
    tracked_files: set[str],
    tracked_dirs: set[str],
    catalog: dict[str, set[str]],
    org_owner: str | None,
) -> list[dict]:
    cleaned = _strip_js_comments(source)
    findings: list[dict] = []
    for match in _JS_ARRAY_RE.finditer(cleaned):
        body = match.group(1)
        strings = [a or b for a, b in _QUOTED_STR_RE.findall(body)]
        if len(strings) >= 2:
            line = cleaned[: match.start()].count("\n") + 1
            check_strings(path, line, strings, tracked_files, tracked_dirs, catalog, org_owner, findings)

    for obj_line, keys, vals in _extract_js_object_literals(cleaned):
        if len(keys) >= 3:
            if not check_path_mapping(path, obj_line, keys, tracked_files, tracked_dirs, findings, min_hits=3):
                check_catalog_only(path, obj_line, keys, catalog, org_owner, findings)
        if len(vals) >= 3:
            check_path_mapping(path, obj_line, vals, tracked_files, tracked_dirs, findings, min_hits=3)
    return findings


def analyze_shell(
    path: str,
    source: str,
    tracked_files: set[str],
    tracked_dirs: set[str],
    catalog: dict[str, set[str]],
    org_owner: str | None,
) -> list[dict]:
    findings: list[dict] = []
    # Strip full-line comments while preserving line count.
    lines = ["" if ln.lstrip().startswith("#") else ln for ln in source.splitlines()]
    cleaned = "\n".join(lines)
    for regex in (_SH_ARRAY_RE, _SH_FOR_RE):
        for match in regex.finditer(cleaned):
            body = match.group(1)
            tokens = [t.strip("'\"") for t in re.split(r"\s+", body.strip()) if t.strip("'\"")]
            if len(tokens) >= 2:
                line = cleaned[: match.start()].count("\n") + 1
                check_strings(path, line, tokens, tracked_files, tracked_dirs, catalog, org_owner, findings)
    return findings


def analyze_dockerfile(path: str, source: str, tracked_files: set[str]) -> list[dict]:
    """Detect >= 3 tracked files copied individually from the same subdirectory in a build stage."""
    # Candidate build-context prefixes: repo root plus every ancestor directory of the Dockerfile.
    dir_parts = posixpath.dirname(path).split("/") if "/" in path else []
    ctx_prefixes = [""]
    acc = ""
    for part in dir_parts:
        acc = f"{acc}/{part}" if acc else part
        ctx_prefixes.append(acc)

    # Join backslash-continued lines into logical instructions with their starting 1-based line.
    instructions: list[tuple[int, str]] = []
    raw_lines = source.splitlines()
    idx = 0
    while idx < len(raw_lines):
        stripped = raw_lines[idx].strip()
        if not stripped or stripped.startswith("#"):
            idx += 1
            continue
        start_line = idx + 1
        parts = [stripped]
        while parts[-1].endswith("\\") and idx + 1 < len(raw_lines):
            parts[-1] = parts[-1][:-1].rstrip()
            idx += 1
            nxt = raw_lines[idx].strip()
            if nxt.startswith("#"):
                continue
            parts.append(nxt)
        instructions.append((start_line, " ".join(parts)))
        idx += 1

    findings: list[dict] = []
    stage_copies: dict[tuple[str, str], list[tuple[int, str]]] = {}
    workdir = "."

    def flush_stage() -> None:
        for (parent, _dest_dir), hits in sorted(stage_copies.items()):
            files = sorted({f for _, f in hits})
            if len(files) >= 3:
                first_line = min(ln for ln, _ in hits)
                findings.append({
                    "line": first_line,
                    "kind": "handwritten-dockerfile-copy-list",
                    "items": files,
                    "detail": f"{len(files)} files copied individually from {parent}/ ({_format_preview(files)})",
                })
        stage_copies.clear()

    for line_no, instr in instructions:
        head, _, rest = instr.partition(" ")
        cmd = head.upper()
        if cmd == "FROM":
            flush_stage()
            workdir = "."
            continue
        if cmd == "WORKDIR":
            target = rest.strip()
            if target:
                try:
                    target_parts = shlex.split(target)
                    target_dir = target_parts[0] if target_parts else target
                except ValueError:
                    target_dir = target.split()[0]
                if target_dir.startswith("/"):
                    workdir = posixpath.normpath(target_dir)
                else:
                    workdir = posixpath.normpath(posixpath.join(workdir, target_dir))
            continue
        if cmd not in ("COPY", "ADD"):
            continue
        rest = rest.strip()
        if not rest or "<<" in rest:
            continue

        # Parse leading --flags before source/dest arguments.
        from_stage = False
        while rest.startswith("--"):
            flag, _, tail = rest.partition(" ")
            if flag.lower().startswith("--from="):
                from_stage = True
                break
            rest = tail.strip()
        if from_stage or not rest:
            continue

        if rest.startswith("["):
            try:
                args = json.loads(rest)
            except json.JSONDecodeError:
                continue
            if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
                continue
        else:
            try:
                args = shlex.split(rest)
            except ValueError:
                args = rest.split()

        if len(args) < 2:
            continue
        srcs = args[:-1]
        dest = args[-1].strip()
        dest_is_dir = (
            len(srcs) > 1
            or dest.endswith("/")
            or dest in (".", "..")
            or dest.endswith(("/.", "/.."))
        )
        for src in srcs:
            raw_src = src.strip()
            if (
                not raw_src
                or raw_src.endswith("/")
                or raw_src.startswith(("http://", "https://"))
                or any(c in raw_src for c in _DOCKER_GLOB_CHARS)
            ):
                continue
            cleaned = _PATH_PREFIX_STRIP.sub("", raw_src)
            # Only flag files copied from a subdirectory (never layer-caching manifests like package.json).
            if not cleaned or "/" not in cleaned or cleaned.startswith(".."):
                continue
            if posixpath.basename(cleaned) in _LAYER_CACHE_MANIFESTS:
                continue
            # Per-file renamed fixed install paths (e.g. COPY a.pl /usr/local/bin/a) cannot be replaced by COPY <dir>/ <dest>/.
            if not dest_is_dir and posixpath.basename(dest) != posixpath.basename(cleaned):
                continue
            raw_dest_dir = dest if dest_is_dir else posixpath.dirname(dest)
            if raw_dest_dir.startswith("/"):
                norm_dest_dir = posixpath.normpath(raw_dest_dir)
            else:
                norm_dest_dir = posixpath.normpath(posixpath.join(workdir, raw_dest_dir) if raw_dest_dir else workdir)
            resolved = None
            for prefix in ctx_prefixes:
                candidate = posixpath.normpath(f"{prefix}/{cleaned}" if prefix else cleaned)
                if candidate in tracked_files:
                    resolved = candidate
                    break
            if resolved is not None:
                parent = posixpath.dirname(resolved)
                if parent:
                    stage_copies.setdefault((parent, norm_dest_dir), []).append((line_no, resolved))

    flush_stage()
    return findings


def analyze_manifest(path: str, source: str, tracked_files: set[str], tracked_dirs: set[str]) -> list[dict]:
    lines = [ln.strip() for ln in source.splitlines() if ln.strip() and not ln.strip().startswith("#")]
    matched = sorted({
        p for ln in lines
        if (p := normalize_repo_path(ln, tracked_files, tracked_dirs)) is not None
    })
    file_hits = [p for p in matched if not p.endswith("/")]
    if len(file_hits) >= 2:
        return [{
            "line": 1,
            "kind": "handwritten-manifest-file",
            "items": matched,
            "detail": f"manifest lists {len(file_hits)} tracked repository paths ({_format_preview(file_hits)})",
        }]
    return []


def analyze_one(
    path: str,
    source: str,
    tracked_files: set[str],
    tracked_dirs: set[str],
    catalog: dict[str, set[str]],
    org_owner: str | None,
) -> list[dict]:
    if path.endswith(".files"):
        return analyze_manifest(path, source, tracked_files, tracked_dirs)
    if path.endswith(".py"):
        return analyze_python(path, source, tracked_files, tracked_dirs, catalog, org_owner)
    if path.lower().endswith((".yml", ".yaml")):
        return analyze_yaml(path, source, tracked_files, tracked_dirs, catalog, org_owner)
    if _is_dockerfile(path):
        return analyze_dockerfile(path, source, tracked_files)
    if path.endswith(".json"):
        return analyze_json(path, source, tracked_files, tracked_dirs, catalog, org_owner)
    if path.endswith((".js", ".mjs", ".cjs", ".ts", ".mts", ".cts", ".jsx", ".tsx")):
        return analyze_js(path, source, tracked_files, tracked_dirs, catalog, org_owner)
    if path.endswith((".sh", ".bash")) or (source.startswith("#!") and "sh" in source.splitlines()[0]):
        return analyze_shell(path, source, tracked_files, tracked_dirs, catalog, org_owner)
    return []


def dedupe(findings: list[dict]) -> list[dict]:
    seen: set[tuple[int, str, tuple[str, ...]]] = set()
    out: list[dict] = []
    for f in findings:
        key = (f["line"], f["kind"], tuple(f["items"]))
        if key not in seen:
            seen.add(key)
            out.append(f)
    return out


def main() -> None:
    payload = json.load(sys.stdin)
    tracked_files = set(payload["tracked_files"])
    tracked_dirs = set(payload["tracked_dirs"])
    raw_catalog = payload["catalog"]
    org_owner = raw_catalog.get("org_owner")
    if not isinstance(org_owner, str) or not org_owner.strip():
        org_owner = None
    catalog = {
        k: set(v)
        for k, v in raw_catalog.items()
        if isinstance(v, list)
    }
    results = [
        dedupe(analyze_one(path, source, tracked_files, tracked_dirs, catalog, org_owner))
        for path, source in payload["sources"]
    ]
    json.dump(results, sys.stdout)


if __name__ == "__main__":
    main()
