#!/usr/bin/env node

const fs = require("node:fs");
const path = require("node:path");

const args = process.argv.slice(2);
if (args.length < 3 || args.length > 4 || !args[0] || !args[1] || !args[2]) {
  console.error(
    "usage: verify_codex_acp_compatibility.cjs PACKAGE_JSON CODEX_VERSION SEMVER_PATH [RANGE_EXCEPTION]",
  );
  process.exit(2);
}

const [packagePath, codexVersion, semverPath, rangeException = ""] = args;

let packageMetadata;
let semver;
try {
  const rawMetadata = fs.readFileSync(path.resolve(packagePath), "utf8");
  packageMetadata = JSON.parse(rawMetadata);
  const resolvedSemver =
    path.isAbsolute(semverPath) || semverPath.startsWith(".")
      ? path.resolve(semverPath)
      : semverPath;
  semver = require(resolvedSemver);
  if (
    typeof semver?.valid !== "function" ||
    typeof semver?.validRange !== "function" ||
    typeof semver?.satisfies !== "function"
  ) {
    throw new Error(`${semverPath} does not export valid, validRange, and satisfies`);
  }
} catch (error) {
  console.error(`Unable to read Codex compatibility metadata: ${error.message}`);
  process.exit(2);
}

if (
  !packageMetadata ||
  typeof packageMetadata !== "object" ||
  Array.isArray(packageMetadata)
) {
  console.error(`Unable to read Codex compatibility metadata: ${packagePath} is not a JSON object`);
  process.exit(2);
}

if (!semver.valid(codexVersion)) {
  console.error(`Invalid Codex CLI version: ${codexVersion}`);
  process.exit(2);
}

const supportedRange = packageMetadata.dependencies?.["@openai/codex"];
if (typeof supportedRange !== "string") {
  console.error(`${packagePath} does not declare an @openai/codex dependency`);
  process.exit(1);
}

const trimmedRange = supportedRange.trim();
const normalizedRange = semver.validRange(trimmedRange);
if (!trimmedRange || !normalizedRange || normalizedRange === "*") {
  console.error(
    `${packagePath} declares an invalid or unbounded @openai/codex range: ${JSON.stringify(supportedRange)}`,
  );
  process.exit(1);
}

if (!semver.satisfies(codexVersion, trimmedRange)) {
  if (rangeException === codexVersion) {
    console.warn(
      `WARNING: Allowing Codex CLI ${codexVersion} outside codex-acp's supported range ${trimmedRange} via CODEX_ACP_RANGE_EXCEPTION`,
    );
    process.exit(0);
  }
  const suffix = rangeException
    ? ` (CODEX_ACP_RANGE_EXCEPTION=${rangeException} does not match ${codexVersion})`
    : "";
  console.error(
    `Codex CLI ${codexVersion} is outside codex-acp's supported range ${trimmedRange}${suffix}`,
  );
  process.exit(1);
}

if (rangeException) {
  console.warn(
    `NOTE: CODEX_ACP_RANGE_EXCEPTION=${rangeException} is unnecessary because Codex CLI ${codexVersion} satisfies ${trimmedRange}`,
  );
}

console.log(`Codex CLI ${codexVersion} satisfies codex-acp ${trimmedRange}`);
