#!/usr/bin/env node

const [packagePath, codexVersion, semverPath] = process.argv.slice(2);

if (!packagePath || !codexVersion || !semverPath) {
  console.error(
    "usage: verify_codex_acp_compatibility.cjs PACKAGE_JSON CODEX_VERSION SEMVER_PATH",
  );
  process.exit(2);
}

let packageMetadata;
let semver;
try {
  packageMetadata = require(packagePath);
  semver = require(semverPath);
} catch (error) {
  console.error(`Unable to read Codex compatibility metadata: ${error.message}`);
  process.exit(2);
}

const supportedRange = packageMetadata.dependencies?.["@openai/codex"];
if (typeof supportedRange !== "string") {
  console.error(`${packagePath} does not declare an @openai/codex dependency`);
  process.exit(1);
}

if (!semver.valid(codexVersion)) {
  console.error(`Invalid Codex CLI version: ${codexVersion}`);
  process.exit(2);
}

if (!semver.satisfies(codexVersion, supportedRange, { includePrerelease: true })) {
  console.error(
    `Codex CLI ${codexVersion} is outside codex-acp's supported range ${supportedRange}`,
  );
  process.exit(1);
}

console.log(`Codex CLI ${codexVersion} satisfies codex-acp ${supportedRange}`);
