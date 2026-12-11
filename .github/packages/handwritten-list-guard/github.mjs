// Shared CI entry point: checks the exact change GitHub tested (its merge commit against the
// verified base) and prints each new or expanded handwritten list as path:line: rule.
import { readFileSync } from "node:fs";
import { testedChange } from "../change-scan/change.mjs";
import { report, scan } from "./scan.mjs";

function main() {
  const { GITHUB_WORKSPACE: root, GITHUB_SHA: eventHead, GITHUB_EVENT_NAME: name, GITHUB_EVENT_PATH: path } = process.env;
  if (!root || !path) throw new Error("GitHub workspace or event path is missing.");
  const { base, head } = testedChange(root, eventHead, name, JSON.parse(readFileSync(path, "utf8")), process.env);
  const { findings } = scan(root, head, base);
  console.log(`Handwritten-list comparison ${base}..${head}: ${findings.length} new findings.`);
  for (const finding of findings) console.log(report(finding));
  if (findings.length > 0) process.exitCode = 1;
}

try {
  main();
} catch (error) {
  console.error(`Handwritten-list check could not complete: ${error.message}`);
  process.exitCode = 2;
}
