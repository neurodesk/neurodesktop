const { createHash } = require("node:crypto");

const OPERATIONAL_WORKFLOWS = new Set([
  "Agentic issue repair",
  "Agentic maintenance",
  "Agentic PR review",
  "Agentic runner readiness",
]);

// Self-hosted Runner Test is deliberately absent: it probes the cluster's runner
// pool, so its failures belong to the cluster team, not to a repository repair.
const WORKFLOWS = new Set([
  "Build neurodesktop",
  "Build and publish Kasm image",
  "Build neurodesktop-test",
  "Build neurodesktop-dev",
  "Backfill neurodesktop history",
  "Unit tests",
  "Code quality",
  "PR image acceptance",
  "Codespell",
  "Test Objectstorage",
  "Test cvmfs",
  "JupyterHub API Testing (All instances)",
  "JupyterHub Notebook Testing (All instances)",
  ...OPERATIONAL_WORKFLOWS,
]);

const FAILED = new Set(["failure", "timed_out"]);
const BOT = "github-actions[bot]";
const DISPATCH_RECEIPT = "<!-- neurodesktop-workflow-failure-dispatched:";
// Image check logs reach 6.8 MB. The log is untrusted, so no part of the diagnosis may take quadratic time.
const MAX_LOG_BYTES = 16 * 1024 * 1024;
// A larger log holds the output of too many steps to diagnose it without step times or its end.
const LARGE_LOG_BYTES = 1024 * 1024;
// The only output that can come between a report and the exit line. After any other output, the step can have failed
// for another reason. validate_image_runtime.sh prints this group.
const CONTAINER_LOG_GROUP = "##[group]Image test container log tail";
const TRIVY_NOTICE_RE = /^(?:📣 Notices:|  - Version \S+ of Trivy is now available, current version is \S+|To suppress version checks, run Trivy scans with the --skip-version-check flag)?$/;
const CVMFS_WORKFLOW = "Test cvmfs";
const CVMFS_MOUNT_ERROR_RE = /^##\[error\]Cannot read a mounted CVMFS repository at \/cvmfs\/(\S+); inventory comparison was not run\.$/;
const CVMFS_CLIENT_FAILURE_RE = /\bcvmfs2(?:\[\d+\])?: \((\S+)\) (failed to [\s\S]+)/i;
const CVMFS_HOST_FAILURE_RE = /^failed to download repository manifest \(\d+ - host [^()]+\)$/;
const NOTEBOOK_WORKFLOW = "JupyterHub Notebook Testing (All instances)";
const NOTEBOOK_EXECUTION_STEP = "Create and Execute FSL Notebook";
const NOTEBOOK_REPORT_STEP = "Generate Test Report";
const NOTEBOOK_POST_EXIT_ERROR_RE = /(?:##\[error\]|^\s*(?:ERROR|FATAL|\w*Error|Exception)\s*:|^\s*FAILED |^\s*=+ (?:FAILURES|ERRORS) =+$)/i;
const NOTEBOOK_EXECUTION_HEADER_RE = /^##\[group\]Run python scripts\/check_fsl_notebook\.py(?:\s.*)?$/;
const NOTEBOOK_REPORT_HEADER_RE = /^##\[group\]Run echo "Server start: \$\{SERVER_START_SUCCEEDED:-false\}"$/;
const NOTEBOOK_DIAGNOSTIC_PATTERNS = [
  /^cell [1-9]\d* failed: \S.*$/,
  /^cell [1-9]\d* timed out$/,
  /^Jupyter (?:HTTP transport failed|(?:GET|POST|PUT|DELETE) request failed with HTTP [1-5]\d{2}|returned invalid JSON|kernel protocol failed \([^)]+\)|transport failed)$/,
  /^could not remove previous notebook$/,
  /^saved notebook (?:cell count differs|cell [1-9]\d* (?:differs|was not executed|contains an error|execution result differs)|execution counts are invalid)$/,
];

function extractNotebookStepBody(lines, headerStartPattern) {
  const headerShellPattern = /^shell: \/\S.*$/;
  const headerEnvEntryPattern = /^  [A-Za-z_][A-Za-z0-9_]*:.*$/;
  const headerForbiddenEnvPattern = /^  (?:ERROR|FATAL):/;
  const matches = [];
  for (let index = 0; index < lines.length; index++) {
    if (headerStartPattern.test(lines[index])) matches.push(index);
  }
  if (matches.length > 1) return null;

  let bodyStart = 0;
  if (matches.length === 1) {
    let stage = "command";
    let endGroup = -1;
    for (let index = matches[0] + 1; index < lines.length; index++) {
      const line = lines[index];
      if (line === "##[endgroup]") {
        if (stage !== "after_shell" && stage !== "env") return null;
        endGroup = index;
        break;
      }
      if (stage === "command") {
        if (headerShellPattern.test(line)) {
          stage = "after_shell";
          continue;
        }
        if (line.startsWith("##[group]") || NOTEBOOK_POST_EXIT_ERROR_RE.test(line)) return null;
        continue;
      }
      if (stage === "after_shell" && line === "env:") {
        stage = "env";
        continue;
      }
      if (stage === "env" && headerEnvEntryPattern.test(line) && !headerForbiddenEnvPattern.test(line)) {
        continue;
      }
      return null;
    }
    if (endGroup < 0) return null;
    bodyStart = endGroup + 1;
  } else if (lines.some((line) => line.startsWith("##[group]"))) {
    return null;
  }

  let bodyExit = -1;
  const body = [];
  for (let index = bodyStart; index < lines.length; index++) {
    const line = lines[index];
    if (line === "##[error]Process completed with exit code 1.") {
      bodyExit = index;
      break;
    }
    if (!line.trim()) continue;
    if (line.startsWith("##[group]") || line === "##[endgroup]" || line.startsWith("##[error]")) {
      return null;
    }
    body.push(line);
  }
  if (bodyExit < 0) return null;

  for (let index = bodyExit + 1; index < lines.length; index++) {
    const line = lines[index];
    if (!line.trim()) continue;
    if (line.startsWith("##[group]")) break;
    if (line === "Post job cleanup.") {
      for (let cleanupIndex = index + 1; cleanupIndex < lines.length; cleanupIndex++) {
        if (NOTEBOOK_POST_EXIT_ERROR_RE.test(lines[cleanupIndex])) return null;
      }
      break;
    }
    return null;
  }
  return body;
}

function notebookDiagnosis(rawLines, stepName) {
  const lines = rawLines.map((line) => line.replace(/\r$/, ""));
  if (stepName === NOTEBOOK_EXECUTION_STEP || !stepName) {
    const body = extractNotebookStepBody(lines, NOTEBOOK_EXECUTION_HEADER_RE);
    if (body && body.length === 1) {
      const raw = body[0].trim();
      if (NOTEBOOK_DIAGNOSTIC_PATTERNS.some((pattern) => pattern.test(raw))) {
        const diagnostic = raw.replace(
          /neurodesktop-bet(-phantom)?-[A-Za-z0-9_]+/g,
          "neurodesktop-bet$1-<tmp>",
        );
        return {notebookExecution: {diagnostic}};
      }
    }
    if (stepName === NOTEBOOK_EXECUTION_STEP) return null;
  }
  if (stepName === NOTEBOOK_REPORT_STEP || !stepName) {
    const body = extractNotebookStepBody(lines, NOTEBOOK_REPORT_HEADER_RE);
    if (!body || (body.length !== 3 && body.length !== 4)) return null;
    const startMatch = body[0].match(/^Server start: (true|false)$/);
    const stopMatch = body[1].match(/^Server stop: (true|false|not required)$/);
    const notebookMatch = body[2].match(/^Executed notebook and numerical BET validation: (true|false)$/);
    if (!startMatch || !stopMatch || !notebookMatch) return null;
    const serverStart = startMatch[1];
    const serverStop = stopMatch[1];
    const notebookSuccess = notebookMatch[1];
    let primaryDiagnostic = null;
    if (body.length === 4) {
      if (serverStart !== "false") return null;
      const diagMatch = body[3].match(/^Primary diagnostic: ([a-z0-9-]+)$/);
      if (!diagMatch) return null;
      primaryDiagnostic = diagMatch[1];
    } else if (serverStart !== "true") {
      return null;
    }
    if (serverStart !== "false" && serverStop !== "false" && notebookSuccess !== "false") {
      return null;
    }
    return {notebookReport: {serverStart, serverStop, notebookSuccess, primaryDiagnostic}};
  }
  return null;
}

// A "host" error groups repeats of one symptom. It does not prove an external
// cause: a wrong port in the mirror list also returns an HTTP error.
function cvmfsMountDiagnosis(lines) {
  const errors = lines.filter((line) => line.startsWith("##[error]"));
  const repository = errors[0]?.match(CVMFS_MOUNT_ERROR_RE)?.[1];
  if (!repository || errors.length !== 2 || errors[1] !== "##[error]Process completed with exit code 1.") return null;
  const causes = new Set(lines.map((line) => line.match(CVMFS_CLIENT_FAILURE_RE))
    .filter((match) => match?.[1] === repository).map((match) => match[2]));
  causes.delete("Failed to initialize root file catalog (16 - file catalog failure)");
  const [cause] = causes;
  return causes.size === 1 && CVMFS_HOST_FAILURE_RE.test(cause) ? {cvmfsMount: {repository, cause}} : null;
}

function ownsMarker(item, marker) {
  return item.user?.login === BOT && item.body?.split("\n")[0] === marker;
}

function inline(value) {
  const escaped = String(value)
    .replace(/\\/g, "\\\\")
    .replace(/[\[\]()]/g, "\\$&")
    .replace(/[\r\n`]/g, " ");
  let limited = escaped.slice(0, 300);
  const trailingBackslashes = limited.match(/\\+$/)?.[0].length || 0;
  if (trailingBackslashes % 2) limited = limited.slice(0, -1);
  return limited;
}

function canonical(value) {
  if (Array.isArray(value)) return `[${value.map(canonical).join(",")}]`;
  if (value && typeof value === "object") {
    return `{${Object.keys(value).sort().map((key) => `${JSON.stringify(key)}:${canonical(value[key])}`).join(",")}}`;
  }
  return JSON.stringify(value);
}

function digest(value) {
  return createHash("sha256").update(value).digest("hex");
}

// Repeats of a "remote:" diagnosis match across commits, so the revision is
// evidence rather than identity.
function revisionBound(bundle) {
  return !bundle.failures.every((failure) => failure.diagnosis.startsWith("remote:"));
}

function episodeKey(bundle) {
  return digest(canonical(revisionBound(bundle) ? bundle : {scope: bundle.scope, failures: bundle.failures}));
}

function scopeOf(run) {
  if (!Number.isSafeInteger(run.workflow_id) || run.workflow_id <= 0 ||
      !/^[\w.-]+\/[\w.-]+$/.test(run.head_repository?.full_name || "") ||
      typeof run.head_branch !== "string" || !run.head_branch ||
      !/^[a-f0-9]{40}$/.test(run.head_sha || "")) return null;
  const scope = {
    workflowId: run.workflow_id, headRepository: run.head_repository.full_name.toLowerCase(),
    exactRef: run.head_branch,
  };
  if (run.event === "pull_request" || run.event === "pull_request_target") {
    if (!Array.isArray(run.pull_requests) || !run.pull_requests.length ||
        run.pull_requests.some((pr) => !Number.isSafeInteger(pr.number) || pr.number <= 0)) return null;
    scope.prNumbers = [...new Set(run.pull_requests.map((pr) => pr.number))].sort((a, b) => a - b);
  } else {
    if (!["push", "schedule", "workflow_dispatch", "repository_dispatch"].includes(run.event) ||
        !Array.isArray(run.pull_requests) || run.pull_requests.length) return null;
    scope.branchScope = true;
  }
  return scope;
}

function recordLine(kind, value) {
  return `<!-- neurodesktop-${kind}:v1 ${JSON.stringify(value).replace(/</g, "\\u003c").replace(/>/g, "\\u003e")} -->`;
}

function readRecord(item, kind) {
  if (item.user?.login !== BOT) return null;
  const line = item.body?.split("\n")[1] || "";
  const prefix = `<!-- neurodesktop-${kind}:v1 `;
  if (!line.startsWith(prefix) || !line.endsWith(" -->")) return null;
  try { return JSON.parse(line.slice(prefix.length, -4)); } catch { return null; }
}

function readEpisode(issue) {
  const first = issue.body?.split("\n")[0].match(/^<!-- neurodesktop-workflow-failure: run=(\d+) -->$/);
  if (!first) return null;
  const episode = readRecord(issue, "incident");
  if (!episode || !/^[a-f0-9]{64}$/.test(episode.key || "") ||
      episode.origin?.runId !== Number(first[1]) || !Number.isSafeInteger(episode.origin?.attempt) || episode.origin.attempt <= 0 ||
      !episode.bundle?.scope || !/^[a-f0-9]{40}$/.test(episode.bundle.sourceSHA || "") ||
      !Array.isArray(episode.bundle.failures) || !episode.bundle.failures.length ||
      !Array.isArray(episode.observations)) return null;
  const scope = episode.bundle.scope;
  if (canonical(scopeOf({
    workflow_id: scope.workflowId, head_repository: {full_name: scope.headRepository},
    head_branch: scope.exactRef, head_sha: episode.bundle.sourceSHA,
    event: scope.branchScope === true ? "push" : "pull_request",
    pull_requests: Array.isArray(scope.prNumbers) ? scope.prNumbers.map((number) => ({number})) : [],
  })) !== canonical(scope)) return null;
  if (episode.bundle.failures.some((failure) =>
    typeof failure.check?.jobName !== "string" || !Array.isArray(failure.check.failedStepNames) ||
    failure.check.failedStepNames.some((step) => typeof step !== "string") ||
    !FAILED.has(failure.conclusion) || !/^(?:(?:remote:)?[a-f0-9]{64}|opaque:[1-9]\d*\/[1-9]\d*\/[1-9]\d*)$/.test(failure.diagnosis || ""))) return null;
  if (episode.key !== episodeKey(episode.bundle)) return null;
  if (episode.recovery && (!Number.isSafeInteger(episode.recovery.runId) || episode.recovery.runId <= 0 ||
      !Number.isSafeInteger(episode.recovery.attempt) || episode.recovery.attempt <= 0 ||
      !/^[a-f0-9]{40}$/.test(episode.recovery.sha || "") ||
      !["identical", "descendant"].includes(episode.recovery.relation) ||
      !Number.isFinite(episode.recovery.startedAt) || !Number.isFinite(episode.recovery.completedAt) ||
      episode.recovery.completedAt < episode.recovery.startedAt ||
      canonical(episode.recovery.covered) !== canonical(episode.observations) ||
      episode.observations.some((observation) => !observation.completedAt || observation.completedAt >= episode.recovery.startedAt))) return null;
  if (!episode.observations.length || episode.observations.some((observation) =>
    !Number.isSafeInteger(observation.runId) || observation.runId <= 0 ||
    !Number.isSafeInteger(observation.attempt) || observation.attempt <= 0 ||
    !/^[a-f0-9]{40}$/.test(observation.sha || "") ||
    (revisionBound(episode.bundle) && observation.sha !== episode.bundle.sourceSHA))) return null;
  if (!episode.observations.some((item) => item.runId === episode.origin.runId && item.attempt === episode.origin.attempt)) return null;
  return episode;
}

function observationOf(run, jobs) {
  const startedAt = Date.parse(run.run_started_at);
  const completed = jobs.map((job) => Date.parse(job.completed_at));
  return {
    runId: run.id, attempt: run.run_attempt, sha: run.head_sha,
    startedAt: Number.isFinite(startedAt) ? startedAt : null,
    completedAt: completed.length && completed.every(Number.isFinite) ? Math.max(...completed) : null,
  };
}

// Scans by line because one expression over the whole text takes quadratic time on hostile output.
function pytestSections(lines, exit) {
  const start = lines.findIndex((line) => /^=+ (?:FAILURES|ERRORS) =+$/.test(line));
  const summary = lines.findIndex((line, index) => index > start && /^=+ short test summary info =+$/.test(line));
  const end = lines.findIndex((line, index) => index > summary && line.endsWith("=") && /^=+ .*\b(?:failed|errors?)\b/.test(line));
  if (start < 0 || summary < 0 || end < 0) return null;
  // A complete report lists as many failures as it counts. Pytest exits with 1, or with 2 if it was interrupted.
  const listed = lines.slice(summary, end).filter((line) => /^(?:FAILED|SUBFAILED|ERROR)\b/.test(line)).length;
  const counted = [...lines[end].matchAll(/ (\d+) (?:failed|errors?)\b/g)].reduce((sum, [, count]) => sum + Number(count), 0);
  const after = lines.slice(end + 1).filter((line) => line.trim());
  const next = after[after[0] === CONTAINER_LOG_GROUP ? after.indexOf("##[endgroup]") + 1 : 0] || "";
  const errors = [...lines.slice(0, start), ...after].filter((line) => line.startsWith("##[error]"));
  if (!counted || counted !== listed || next !== exit || !/^(?:##\[error\]Process completed with exit code [12]\.)?$/.test(exit) ||
    errors.join("\n") !== exit) return null;
  // test_slurm_multiuser.py gives its accounts a new random name in every run.
  const report = lines.slice(start, end).join("\n").trim().replace(/\bndenv[0-9a-f]{12}\b/g, "ndenv<random>");
  return exit.endsWith(" 2.") ? `${report}\n${exit}` : report;
}

function timeOf(line) {
  return Date.parse(line.match(/^\d{4}-\d\d-\d\dT[\d:.]+Z(?= |$)/)?.[0]);
}

function isDuring(step, line) {
  const at = timeOf(line);
  return at >= Date.parse(step.started_at) && at < Date.parse(step.completed_at) + 1000;
}

// GitHub reports step times in whole seconds, so a time window also holds output of the steps around it.
// Every step that ran prints one top-level Run header, so the n-th of these steps owns the n-th header.
// The runner's own steps print none, and composite actions print theirs between start and end markers.
// If the counts or times disagree, or a marker has no partner, no boundary is certain.
function stepSections(lines, steps) {
  const ran = steps.filter(({conclusion, name}) => conclusion !== "skipped" &&
    !/^(?:Set up job|Initialize containers|Stop containers|Complete job|(?:Pre|Post) .+|(?:Build|Pull) [^\s/]+\/\S+)$/.test(name));
  const headers = [], open = [];
  let paired = true;
  lines.forEach((line, index) => {
    if (/^(?:\S+Z )?##\[(?:start|end)-action\b/.test(line)) {
      const [, started, ended] = line.match(/^\S+Z ##\[(?:start-action .*;id=([^;\]]+)|end-action id=([^;\]]+);.*)\]$/) || [];
      if (started) open.push(started);
      else if (!ended || open.pop() !== ended) paired = false;
    } else if (!open.length && /^\S+Z ##\[group\]Run /.test(line)) headers.push(index);
  });
  if (!paired || open.length || ran.length !== headers.length || !ran.every((step, index) => isDuring(step, lines[headers[index]]))) return new Map();
  return new Map(ran.map((step, index) => [step, lines.slice(headers[index], headers[index + 1])]));
}

// A step's output is complete if it has an exit line and no text without a time from the step.
// Later lines can follow, such as the output of the runner's own steps.
// In a composite action, all parts around the last exit line must have failed the step, and no other part.
function completeOutput(section, step) {
  const text = section.filter((line) => line.trim());
  const end = text.findLastIndex((line) => isDuring(step, line)) + 1;
  const output = text.slice(0, end);
  const exit = output.findLastIndex((line) => /^\S+Z ##\[error\]Process completed with exit code [1-9]\d*\.$/.test(line));
  const open = [];
  const failedAtExit = output.every((line, index) => {
    if (/^\S+Z ##\[start-action /.test(line)) open.push(index);
    if (!/^\S+Z ##\[end-action /.test(line)) return true;
    const aroundExit = open.pop() < exit && exit < index;
    return (aroundExit ? /;conclusion=failure\b/ : /;conclusion=(?:success|skipped)\b/).test(line);
  });
  return exit >= 0 && failedAtExit && !open.length &&
    output.every((line) => isDuring(step, line)) && text.slice(end).every((line) => timeOf(line) > Date.parse(step.completed_at)) ? output : null;
}

function meaningfulDiagnosis(text, run, stepName = null) {
  const lines = text.split("\n");
  if (run?.name === NOTEBOOK_WORKFLOW) {
    return notebookDiagnosis(lines, stepName);
  }
  if (run?.name === CVMFS_WORKFLOW) return cvmfsMountDiagnosis(lines);
  const exit = lines.findLastIndex((line) => /^##\[error\]Process completed with exit code [1-9]\d*\.$/.test(line));
  const isObjectStorageFragment = lines.some((line) =>
    /^\s*ERROR:\s*(?:object-storage\b|\d+\s+of\s+\d+\s+object-storage\b)/i.test(line) ||
    /^\s*##\[error\]\S+ is missing from https?:\/\//.test(line));
  const isObjectStorageStep = run?.name === "Test Objectstorage" || isObjectStorageFragment;
  if (text.includes("Report Summary")) {
    // The workflows set Trivy to exit with 1 if it finds anything.
    if (isObjectStorageStep || lines[exit] !== "##[error]Process completed with exit code 1.") return null;
    const sections = [];
    let last = 0;
    for (let index = 0; index < exit; index++) {
      const total = lines[index].match(/^Total: (\d+) \(/);
      if (!total) continue;
      if (!/^=+$/.test(lines[index - 1] || "") || !lines[index - 2]) return null;
      const target = lines[index - 2].replace(
        new RegExp(`:run-${run.id}-${run.run_attempt}-(amd64|arm64)(?= |$)`), ":candidate-$1",
      ).replace(/(\/neurodesktop-kasm):[\d.]+-\d{8}\.\d+(?= |$)/, "$1:candidate");
      const table = [];
      let ended = false;
      for (index++; index < exit; index++) {
        if (lines[index].startsWith("└")) { ended = true; break; }
        if (!lines[index].startsWith("│")) continue;
        const cells = lines[index].split("│").slice(1, -1).map((cell) => cell.trim());
        if (cells.length === 7) table.push(cells);
      }
      if (!ended || table[0]?.join("|") !== "Library|Vulnerability|Severity|Status|Installed Version|Fixed Version|Title") return null;
      const rows = table.slice(1);
      const count = rows.filter((cells) => /^(?:CVE-\d{4}-\d+|GHSA-[\w-]+)$/.test(cells[1]) || (cells[0] && cells[4])).length;
      if (count !== Number(total[1])) return null;
      sections.push({target, total: Number(total[1]), rows});
      last = index;
    }
    if (!sections.length || !lines.slice(last + 1, exit).every((line) => TRIVY_NOTICE_RE.test(line))) return null;
    const errors = lines.filter((line) => line.startsWith("##[error]") && line !== lines[exit]);
    return {trivy: sections, errors};
  }
  if (isObjectStorageStep) {
    if (exit < 0 || lines[exit] !== "##[error]Process completed with exit code 2.") return null;
    const headerStartPattern = /^##\[group\]Run \/bin\/bash \.github\/workflows\/test_objectstorage\.sh(?:\s+https?:\/\/\S+)?$/;
    const headerCommandPattern = /^\/bin\/bash \.github\/workflows\/test_objectstorage\.sh(?:\s+https?:\/\/\S+)?$/;
    const headerShellPattern = /^shell: \/\S.*$/;
    const headerEnvEntryPattern = /^  [A-Z][A-Z0-9_]*:.*$/;
    const headerForbiddenEnvPattern = /^  (?:ERROR|FATAL):/;
    const debugPattern = /^\[DEBUG\] \S+\.simg exists in https?:\/\/\S+$/;
    const retryPattern = /^WARNING: retrying [1-9]\d* missing entr(?:y|ies) after \d+ seconds \(attempt [1-9]\d*\/[1-9]\d*\)\.$/;
    const summaryPattern = /^ERROR: ([1-9]\d*) of ([1-9]\d*) object-storage inventory entries are missing\.$/;
    const missingPattern = /^ERROR: object-storage inventory entry is missing: (\S+)$/;
    const annotationPattern = /^##\[error\](\S+) is missing from (https?:\/\/\S+)$/;
    const postExitErrorPattern = /(?:##\[error\]|^\s*(?:ERROR|FATAL|\w*Error|Exception)\s*:|^\s*FAILED |^\s*=+ (?:FAILURES|ERRORS) =+$)/i;
    let summary = null;
    let inHeaderGroup = false;
    let headerStage = "start";
    let sawOutput = false;
    let inPostCleanup = false;
    const missing = [];
    const annotations = [];
    const annotatedEntries = [];
    for (let index = 0; index < lines.length; index++) {
      if (index === exit) continue;
      const line = lines[index];
      if (index > exit) {
        if (!line.trim()) continue;
        if (postExitErrorPattern.test(line)) return null;
        if (!inPostCleanup) {
          if (line === "Post job cleanup.") { inPostCleanup = true; continue; }
          return null;
        }
        continue;
      }
      if (!line.trim()) continue;
      if (!sawOutput && !inHeaderGroup && headerStartPattern.test(line)) {
        inHeaderGroup = true;
        headerStage = "command";
        continue;
      }
      if (inHeaderGroup) {
        if (line === "##[endgroup]") {
          if (headerStage !== "after_shell" && headerStage !== "env") return null;
          inHeaderGroup = false;
          sawOutput = true;
          continue;
        }
        if (headerStage === "command" && headerCommandPattern.test(line)) {
          headerStage = "shell";
          continue;
        }
        if ((headerStage === "command" || headerStage === "shell") && headerShellPattern.test(line)) {
          headerStage = "after_shell";
          continue;
        }
        if (headerStage === "after_shell" && line === "env:") {
          headerStage = "env";
          continue;
        }
        if (headerStage === "env" && headerEnvEntryPattern.test(line) && !headerForbiddenEnvPattern.test(line)) {
          continue;
        }
        return null;
      }
      sawOutput = true;
      if (debugPattern.test(line) || retryPattern.test(line)) continue;
      const summaryMatch = line.match(summaryPattern);
      if (summaryMatch) {
        if (summary) return null;
        summary = summaryMatch;
        continue;
      }
      const missingMatch = line.match(missingPattern);
      if (missingMatch) {
        missing.push(missingMatch[1]);
        continue;
      }
      const annotationMatch = line.match(annotationPattern);
      if (annotationMatch) {
        annotations.push(line);
        annotatedEntries.push(annotationMatch[1]);
        continue;
      }
      return null;
    }
    if (inHeaderGroup || !summary) return null;
    const expectedMissing = Number(summary[1]);
    const total = Number(summary[2]);
    const missingSet = new Set(missing);
    const annotationsConsistent = annotations.length === 0 || (
      annotations.length === missing.length &&
      new Set(annotatedEntries).size === missing.length &&
      annotatedEntries.every((entry) => missingSet.has(entry))
    );
    if (annotationsConsistent && expectedMissing <= total &&
        missing.length === expectedMissing && missingSet.size === expectedMissing) {
      return {
        objectStorage: {
          total,
          missing: [...missing].sort(),
          annotations: [...annotations].sort(),
        },
      };
    }
    return null;
  }
  const pytest = pytestSections(lines, lines[exit] || "");
  if (pytest) return {pytest};
  const nonempty = lines.filter((line) => line.trim());
  if (nonempty.length && nonempty.every((line) =>
    /^(?:CVE-\d{4}-\d+ |GHSA-[\w-]+ |FAILED .+ - .+|E +.+|(?:\w*Error|Exception|ERROR|FATAL): .+)/.test(line) &&
    !/Process completed with exit code/i.test(line) &&
    !/process /i.test(line.split(/failed with exit code/i).slice(0, -1).join("\n")))) return {messages: nonempty};
  return null;
}

function jobDiagnosis(log, job, run) {
  if (Buffer.byteLength(log) > MAX_LOG_BYTES) return null;
  // GitHub joins large logs from parts that each start with a byte order mark.
  const lines = log.replace(/^\ufeff|\x1b\[[0-9;]*m/gm, "").split("\n");
  const steps = (job.steps || []).filter((step) => !["success", "skipped"].includes(step.conclusion));
  // If no recorded step failed, or one was cancelled or never finished, a failure in the log can be one that the job tolerated.
  if (job.steps?.length && !(steps.length && steps.every((step) => FAILED.has(step.conclusion)))) return null;
  // The runner prints this line at the end of every job. Without it, the log is cut off.
  const large = Buffer.byteLength(log) > LARGE_LOG_BYTES;
  if (large && !lines.some((line) => /^\S+Z Cleaning up orphan processes$/.test(line))) return null;
  const sections = steps.length ? steps : [null];
  const ownLines = stepSections(lines, job.steps || []);
  const diagnostics = [];
  for (const step of sections) {
    let selected = lines;
    if (step?.started_at && step?.completed_at) {
      const start = Date.parse(step.started_at), end = Date.parse(step.completed_at) + 1000;
      if (!Number.isFinite(start) || !Number.isFinite(end) || end <= start) return null;
      // Notebook diagnosis finds and validates its own step headers.
      selected = run?.name === NOTEBOOK_WORKFLOW ? lines.filter((line) => isDuring(step, line)) : completeOutput(ownLines.get(step) || [], step);
      if (!selected) return null;
    } else if (sections.length > 1 || large) return null;
    const text = selected.map((line) => line.replace(/^\d{4}-\d\d-\d\dT[\d:.]+Z\s?/, "")).join("\n").trim();
    const diagnosis = meaningfulDiagnosis(text, run, step?.name || null);
    if (!diagnosis) return null;
    diagnostics.push({step: step?.name || null, diagnosis});
  }
  const remote = diagnostics.every(({diagnosis}) => diagnosis.cvmfsMount);
  return `${remote ? "remote:" : ""}${digest(canonical(diagnostics))}`;
}

async function failureBundle(github, params, run, failedJobs) {
  const scope = scopeOf(run);
  if (!scope || !failedJobs.length) return null;
  const failures = [];
  for (const job of failedJobs) {
    let diagnosis = `opaque:${run.id}/${run.run_attempt}/${job.id}`;
    try {
      const response = await github.rest.actions.downloadJobLogsForWorkflowRun({
        ...params, job_id: job.id, request: { timeout: 10000 },
      });
      const log = typeof response.data === "string" ? response.data : Buffer.from(response.data).toString("utf8");
      diagnosis = jobDiagnosis(log, job, run) || diagnosis;
    } catch {}
    failures.push({
      check: {jobName: String(job.name), failedStepNames: (job.steps || [])
        .filter((step) => FAILED.has(step.conclusion)).map((step) => step.name).sort()},
      conclusion: job.conclusion, diagnosis,
    });
  }
  failures.sort((a, b) => canonical(a).localeCompare(canonical(b)));
  const bundle = {scope, sourceSHA: run.head_sha, failures};
  // An oversized identity cannot be safely represented by a partial manifest.
  return recordLine("incident", {bundle}).length < 40000 ? bundle : null;
}

function covers(success, jobs, episode) {
  if (success.status !== "completed" || success.conclusion !== "success" ||
      canonical(scopeOf(success)) !== canonical(episode.bundle.scope)) return false;
  const observation = observationOf(success, jobs);
  if (!observation.startedAt || !observation.completedAt || observation.completedAt < observation.startedAt ||
      episode.observations.some((failure) => !failure.completedAt || observation.startedAt <= failure.completedAt ||
        (failure.runId === success.id && success.run_attempt <= failure.attempt))) return false;
  const names = episode.bundle.failures.map((failure) => failure.check.jobName);
  if (new Set(names).size !== names.length) return false;
  return episode.bundle.failures.every(({check}) => {
    const matches = jobs.filter((job) => job.name === check.jobName);
    if (matches.length !== 1) return false;
    const job = matches[0];
    if (job.status !== "completed" || job.conclusion !== "success" ||
        !Number.isFinite(Date.parse(job.started_at)) || !Number.isFinite(Date.parse(job.completed_at)) ||
        Date.parse(job.started_at) < observation.startedAt || Date.parse(job.completed_at) < Date.parse(job.started_at) ||
        new Set(check.failedStepNames).size !== check.failedStepNames.length) return false;
    return check.failedStepNames.every((name) => {
      const steps = (job.steps || []).filter((step) => step.name === name);
      return steps.length === 1 && steps[0].conclusion === "success";
    });
  });
}

async function saveEpisode(github, params, issue, episode) {
  const lines = issue.body.split("\n");
  if (lines[1]?.startsWith("<!-- neurodesktop-incident:v1 ")) lines[1] = recordLine("incident", episode);
  else lines.splice(1, 0, recordLine("incident", episode));
  const body = lines.join("\n");
  if (body.length > 60000) throw new Error("Incident record capacity exceeded; retaining existing evidence without dispatch or closure");
  await github.rest.issues.update({...params, issue_number: issue.number, body});
  issue.body = body;
}

async function descendsFromAll(github, params, revisions, head) {
  for (const revision of revisions) {
    const comparison = (await github.rest.repos.compareCommitsWithBasehead({
      ...params, basehead: `${revision}...${head}`,
    })).data;
    if (comparison.status !== "ahead") return false;
  }
  return true;
}

async function recover(github, params, issue, episode, candidates) {
  if (!episode.recovery) {
    for (const candidate of candidates) {
      let success, jobs, olderRevisions;
      try {
        success = (await github.rest.actions.getWorkflowRunAttempt({
          ...params, run_id: candidate.id, attempt_number: candidate.run_attempt,
        })).data;
        if (success.id !== candidate.id || success.run_attempt !== candidate.run_attempt ||
            success.repository?.full_name?.toLowerCase() !== `${params.owner}/${params.repo}`.toLowerCase()) continue;
        jobs = await github.paginate(github.rest.actions.listJobsForWorkflowRunAttempt, {
          ...params, run_id: success.id, attempt_number: success.run_attempt, per_page: 100,
        });
        if (!covers(success, jobs, episode)) continue;
        olderRevisions = new Set(episode.observations.map((item) => item.sha));
        olderRevisions.delete(success.head_sha);
        if (!await descendsFromAll(github, params, olderRevisions, success.head_sha)) continue;
      } catch { continue; }
      episode.recovery = {
        ...observationOf(success, jobs), covered: episode.observations.map((item) => ({...item})),
        relation: olderRevisions.size ? "descendant" : "identical",
      };
      await saveEpisode(github, params, issue, episode);
      break;
    }
  }
  if (!episode.recovery) return false;
  const proof = episode.recovery;
  const marker = `<!-- neurodesktop-workflow-recovery: run=${proof.runId} attempt=${proof.attempt} -->`;
  const comments = await github.paginate(github.rest.issues.listComments, {...params, issue_number: issue.number, per_page: 100});
  if (!comments.some((comment) => ownsMarker(comment, marker))) {
    await github.rest.issues.createComment({...params, issue_number: issue.number,
      body: `${marker}\n${recordLine("recovery", {key: episode.key, ...proof})}\nOriginal failed checks passed: https://github.com/${params.owner}/${params.repo}/actions/runs/${proof.runId}/attempts/${proof.attempt}`});
  }
  if (issue.state !== "closed") {
    await github.rest.issues.update({...params, issue_number: issue.number, state: "closed", state_reason: "completed"});
    issue.state = "closed";
  }
  return true;
}

async function recentSuccesses(github, params, run, observations) {
  if (!scopeOf(run) || !observations.every((item) => item.startedAt)) return {runs: [], incomplete: true};
  try {
    const {data} = await github.rest.actions.listWorkflowRuns({
      ...params, workflow_id: run.workflow_id, branch: run.head_branch,
      status: "completed", created: `>=${new Date(Math.min(...observations.map((item) => item.startedAt))).toISOString()}`,
      per_page: 100, page: 1,
    });
    if (!Array.isArray(data.workflow_runs) || !Number.isSafeInteger(data.total_count) ||
        data.total_count > data.workflow_runs.length || data.workflow_runs.length > 100) return {runs: [], incomplete: true};
    const candidates = new Map(data.workflow_runs.map((candidate) => [candidate.id, candidate]));
    // Reruns retain their original creation time, so query known runs directly.
    const known = [...new Set(observations.map((item) => item.runId))];
    if (known.length > 10) return {runs: [], incomplete: true};
    for (const runId of known) {
      const latest = (await github.rest.actions.getWorkflowRun({...params, run_id: runId})).data;
      if (!latest || latest.id !== runId) return {runs: [], incomplete: true};
      candidates.set(runId, latest);
    }
    const scoped = [...candidates.values()].filter((candidate) => canonical(scopeOf(candidate)) === canonical(scopeOf(run)));
    if (scoped.some((candidate) => !Number.isSafeInteger(candidate.run_attempt) || candidate.run_attempt < 1) ||
        scoped.reduce((count, candidate) => count + candidate.run_attempt, 0) > 10) return {runs: [], incomplete: true};
    const runs = [];
    for (const candidate of scoped) {
      for (let attempt = 1; attempt <= candidate.run_attempt; attempt++) {
        const exact = (await github.rest.actions.getWorkflowRunAttempt({...params, run_id: candidate.id, attempt_number: attempt})).data;
        if (exact.id !== candidate.id || exact.run_attempt !== attempt) return {runs: [], incomplete: true};
        if (exact.status === "completed" && exact.conclusion === "success") runs.push(exact);
      }
    }
    runs.sort((a, b) => Date.parse(a.run_started_at) - Date.parse(b.run_started_at));
    return {runs, incomplete: false};
  } catch { return {runs: [], incomplete: true}; }
}

async function adoptLegacy(github, params, issue, run, bundle, observation, comments) {
  if (!bundle || issue.state !== "open") return null;
  const attempts = new Set([run.run_attempt]);
  for (const comment of comments) {
    if (comment.user?.login !== BOT) continue;
    const match = comment.body?.split("\n")[0].match(/^<!-- neurodesktop-workflow-failure-attempt: run=(\d+) attempt=(\d+) -->$/);
    if (match && Number(match[1]) === run.id) attempts.add(Number(match[2]));
  }
  if (attempts.size > 10) return null;
  const observations = [observation];
  for (const attempt of attempts) {
    if (attempt === run.run_attempt) continue;
    try {
      const prior = (await github.rest.actions.getWorkflowRunAttempt({...params, run_id: run.id, attempt_number: attempt})).data;
      if (prior.id !== run.id || prior.run_attempt !== attempt || !FAILED.has(prior.conclusion)) return null;
      const jobs = await github.paginate(github.rest.actions.listJobsForWorkflowRunAttempt, {
        ...params, run_id: run.id, attempt_number: attempt, per_page: 100,
      });
      const priorBundle = await failureBundle(github, params, prior, jobs.filter((job) => FAILED.has(job.conclusion)));
      if (canonical(priorBundle) !== canonical(bundle)) return null;
      observations.push(observationOf(prior, jobs));
    } catch { return null; }
  }
  const episode = {key: episodeKey(bundle), origin: {runId: run.id, attempt: Math.min(...attempts)}, bundle, observations};
  await saveEpisode(github, params, issue, episode);
  return episode;
}

function coveringPull(pr, issue, repository, episode) {
  if (pr.body?.split("\n")[1]?.startsWith("<!-- neurodesktop-incident-binding:")) {
    const expected = episode ? {key: episode.key, origin: episode.origin}
      : {legacyRunId: Number(issue.body.split("\n")[0].match(/run=(\d+)/)?.[1])};
    if (canonical(readRecord(pr, "incident-binding")) !== canonical(expected)) return false;
  }
  return pr.state === "open" && pr.user?.login === BOT &&
    pr.head?.repo?.full_name?.toLowerCase() === repository.toLowerCase() &&
    pr.body?.split("\n")[0] === `<!-- neurodesktop-agentic:issue:${issue.number} -->`;
}

async function reportWorkflowFailure({ github, context, core, repairEnabled = true }) {
  const run = context.payload.workflow_run;
  if (
    !run || run.status !== "completed" || (!FAILED.has(run.conclusion) && run.conclusion !== "success") ||
    !WORKFLOWS.has(run.name)
  ) {
    return { skipped: true };
  }

  const { owner, repo } = context.repo;
  const repository = `${owner}/${repo}`;
  if (run.repository?.full_name?.toLowerCase() !== repository.toLowerCase()) {
    throw new Error("Failure run does not belong to this repository");
  }
  if (!Number.isSafeInteger(run.id) || run.id <= 0 ||
      !Number.isSafeInteger(run.run_attempt) || run.run_attempt <= 0) {
    throw new Error("Failure run has an invalid run ID or attempt");
  }
  const ref = context.payload.repository?.default_branch;
  if (typeof ref !== "string" || !ref) {
    throw new Error("Repository default branch is missing");
  }

  const params = {owner, repo};
  const issues = await github.paginate(github.rest.issues.listForRepo, {
    ...params, state: "all", creator: BOT, per_page: 100,
  });
  const episodes = issues.filter((item) => !item.pull_request).map((issue) => ({issue, episode: readEpisode(issue)}))
    .filter((item) => item.episode);
  if (run.conclusion === "success") {
    const recovered = [];
    for (const {issue, episode} of episodes) {
      if (issue.state === "open" && canonical(episode.bundle.scope) === canonical(scopeOf(run)) &&
          await recover(github, params, issue, episode, [run])) recovered.push(issue.number);
    }
    return {recovered};
  }
  const jobs = await github.paginate(github.rest.actions.listJobsForWorkflowRunAttempt, {
    owner, repo, run_id: run.id, attempt_number: run.run_attempt, per_page: 100,
  });
  const failedJobs = jobs.filter((job) => FAILED.has(job.conclusion));
  const cancelledJobs = failedJobs.length ? [] : jobs.filter((job) => job.conclusion === "cancelled");
  const cancelledWithoutSteps = cancelledJobs.length > 0 && cancelledJobs.every((job) => !job.steps?.length);
  const operational = OPERATIONAL_WORKFLOWS.has(run.name);
  const trustedHead = run.head_repository?.full_name?.toLowerCase() === repository.toLowerCase();
  const defaultBranchRun = run.head_branch === ref;
  let repairNote = "The completed run's failing jobs are recorded below. Automatic issue repair is dispatched explicitly because GITHUB_TOKEN-created issues do not trigger issue-opened workflows.";
  if (!repairEnabled) repairNote = "Automatic repair is not enabled. After runner setup, manually dispatch repair for this issue.";
  if (!trustedHead) repairNote = "This failure came from an untrusted or unavailable head repository. A maintainer must add agentic-approved or manually dispatch repair.";
  if (cancelledWithoutSteps) repairNote = "Cancelled jobs have no recorded steps. Automatic repair is skipped; inspect the run summary before re-running the workflow.";
  if (!defaultBranchRun) repairNote = "This feature-branch failure is recorded without automatic repair because issue repair edits the default branch.";
  if (operational) repairNote = "Agent infrastructure needs attention. Automatic repair is disabled for this report to prevent recursive agent runs.";
  const issueMarker = `<!-- neurodesktop-workflow-failure: run=${run.id} -->`;
  const attemptMarker = `<!-- neurodesktop-workflow-failure-attempt: run=${run.id} attempt=${run.run_attempt} -->`;
  const dispatchMarker = `${DISPATCH_RECEIPT} run=${run.id} attempt=${run.run_attempt} -->`;
  const runUrl = `${context.serverUrl || "https://github.com"}/${repository}/actions/runs/${run.id}`;
  const bundle = await failureBundle(github, params, run, failedJobs);
  const key = bundle && episodeKey(bundle);
  const observation = observationOf(run, jobs);
  let selected = episodes.find(({episode}) => episode.observations.some((item) =>
    item.runId === run.id && item.attempt === run.run_attempt));
  const legacyIssue = issues.filter((item) => !item.pull_request && ownsMarker(item, issueMarker) &&
    !item.body.split("\n")[1]?.startsWith("<!-- neurodesktop-incident:"))
    .sort((a, b) => a.number - b.number)[0];
  const related = selected ? selected.episode.observations : episodes
    .filter(({episode, issue}) => !legacyIssue && episode.key === key && issue.state === "open")
    .flatMap(({episode}) => episode.observations);
  const history = selected?.episode.recovery || legacyIssue?.state === "closed" || !bundle ? {runs: [], incomplete: false}
    : await recentSuccesses(github, params, run, [...related, observation]);
  if (!selected && !legacyIssue && bundle) {
    for (const entry of episodes.filter(({episode, issue}) => episode.key === key && issue.state === "open")) {
      if (!await recover(github, params, entry.issue, entry.episode, history.runs)) { selected = entry; break; }
    }
  }
  let issue = selected?.issue || legacyIssue;
  let episode = selected?.episode;
  const newObservation = !episode?.observations.some((item) => item.runId === run.id && item.attempt === run.run_attempt);
  if (!issue && bundle) episode = {key, origin: {runId: run.id, attempt: run.run_attempt}, bundle, observations: [observation]};

  if (!issue) {
    const pullRequests = (run.pull_requests || [])
      .filter((pr) => Number.isSafeInteger(pr.number) && pr.number > 0)
      .map((pr) => `#${pr.number}`).join(", ");
    issue = (await github.rest.issues.create({
      owner, repo,
      title: `${operational ? "Agent operation failure" : "Job failure"} - ${inline(run.name)} - run ${run.id}`,
      labels: operational ? ["agentic-operations"] : ["bug"],
      body: [
        issueMarker,
        ...(episode ? [recordLine("incident", episode)] : []),
        ...(operational ? ["<!-- neurodesktop-agentic-operations -->"] : []),
        `Workflow **${inline(run.name)}** completed with \`${run.conclusion}\`.`,
        "", runUrl, "",
        `Event: \`${inline(run.event)}\`; branch: \`${inline(run.head_branch)}\`; commit: \`${inline(run.head_sha)}\`.`,
        ...(pullRequests ? [`Related pull requests: ${pullRequests}.`] : []),
        "",
        repairNote,
      ].join("\n"),
    })).data;
  } else if (episode && newObservation) {
    episode.observations.push(observation);
    await saveEpisode(github, params, issue, episode);
  }
  if (episode?.recovery) {
    await recover(github, params, issue, episode, []);
    return {issue: issue.number, dispatched: false, recovered: true};
  }
  if (issue.state === "closed") return {issue: issue.number, dispatched: false};

  const comments = await github.paginate(github.rest.issues.listComments, {
    owner, repo, issue_number: issue.number, per_page: 100,
  });
  if (!episode && bundle) episode = await adoptLegacy(github, params, issue, run, bundle, observation, comments);
  if (!comments.some((comment) => ownsMarker(comment, attemptMarker))) {
    const jobLines = [...failedJobs, ...cancelledJobs].map((job) => {
      const steps = (job.steps || []).filter((step) => FAILED.has(step.conclusion))
        .map((step) => inline(step.name)).join(", ");
      const notStarted = job.conclusion === "cancelled" && !job.steps?.length;
      const detail = steps ? `; steps: ${steps}` : notStarted ? "; no steps recorded" : "";
      return `- [${inline(job.name)}](${runUrl}/job/${job.id}): \`${job.conclusion}\`${detail}`;
    });
    let details = jobLines.join("\n");
    if (details.length > 50000) {
      details = `${details.slice(0, 50000)}\n\nJob detail exceeds the issue comment limit; see the complete run above.`;
    }
    await github.rest.issues.createComment({
      owner, repo, issue_number: issue.number,
      body: [
        attemptMarker,
        ...(episode ? [recordLine("observation", {key: episode.key, ...observation})] : []),
        cancelledJobs.length
          ? `Attempt ${run.run_attempt}: no job failed; ${cancelledJobs.length} cancelled jobs.`
          : `Attempt ${run.run_attempt}: ${failedJobs.length} failed or timed-out jobs.`,
        `${runUrl}/attempts/${run.run_attempt}`, "",
        details || "No failed job details are available. Inspect the workflow-level failure in the run summary.",
        ...(episode?.bundle.failures.some((failure) => failure.diagnosis.startsWith("opaque:"))
          ? ["Complete diagnostic identity is unavailable for one or more jobs; these failures cannot be grouped across runs."] : []),
        ...(history.incomplete ? ["Recovery history is incomplete; this report remains open pending verified coverage."] : []),
      ].join("\n"),
    });
  }

  if (episode && await recover(github, params, issue, episode, history.runs)) {
    return {issue: issue.number, dispatched: false, recovered: true};
  }
  const pulls = await github.paginate(github.rest.pulls.list, {...params, state: "open", per_page: 100});
  if (pulls.some((pr) => coveringPull(pr, issue, repository, episode))) return {issue: issue.number, dispatched: false};

  // Another agent would only repeat the investigation of a "remote:" symptom.
  const repairOnce = episode && !revisionBound(episode.bundle);
  const alreadyDispatched = comments.some((comment) => ownsMarker(comment, dispatchMarker) ||
    (repairOnce && comment.user?.login === BOT && comment.body?.startsWith(DISPATCH_RECEIPT)));
  if (operational || cancelledWithoutSteps || !repairEnabled || !trustedHead || !defaultBranchRun || alreadyDispatched) {
    return { issue: issue.number, dispatched: false, operational };
  }

  await github.rest.actions.createWorkflowDispatch({
    owner, repo, workflow_id: "agentic-issue.yml", ref,
    inputs: { "issue-number": String(issue.number) },
  });
  // A crash here can repeat delivery; issue repair must reuse its existing PR.
  await github.rest.issues.createComment({
    owner, repo, issue_number: issue.number,
    body: `${dispatchMarker}\nDispatched automatic issue repair for attempt ${run.run_attempt}.`,
  });
  core.info(`Reported run ${run.id}, attempt ${run.run_attempt}, on issue #${issue.number}.`);
  return { issue: issue.number, dispatched: true, operational };
}

// GitHub Actions suppresses downstream workflow_run events for runs dispatched
// with GITHUB_TOKEN, so a bot-dispatched operational workflow reports its own
// failure from a hosted job using the same incident markers and deduplication.
async function reportOperationalRunFailure({
  github, context, core, kind = null, subject = null, runAttempt = null,
}) {
  const { owner, repo } = context.repo;
  const runId = context.runId;
  const attempt = Number(runAttempt ?? process.env.GITHUB_RUN_ATTEMPT ?? context.runAttempt ?? 1);
  if (!Number.isSafeInteger(runId) || runId <= 0 || !Number.isSafeInteger(attempt) || attempt <= 0) {
    throw new Error("Operational failure run has an invalid run ID or attempt");
  }
  const run = (await github.rest.actions.getWorkflowRunAttempt({
    owner, repo, run_id: runId, attempt_number: attempt,
  })).data;
  if (!run || run.id !== runId || run.run_attempt !== attempt || !OPERATIONAL_WORKFLOWS.has(run.name)) {
    return { skipped: true };
  }
  const defaultBranch = context.payload?.repository?.default_branch
    || (await github.rest.repos.get({ owner, repo })).data.default_branch;
  if (typeof defaultBranch !== "string" || !defaultBranch) {
    throw new Error("Repository default branch is missing");
  }
  // Exclude the still-running self-reporting job so observationOf computes a
  // finite completion timestamp from the finished jobs in this attempt.
  const wrappedGithub = {
    rest: github.rest,
    async paginate(method, params) {
      const items = await github.paginate(method, params);
      if (method === github.rest.actions.listJobsForWorkflowRunAttempt
          && params.run_id === runId && params.attempt_number === attempt) {
        return items.filter((job) => job.status === "completed"
          && (FAILED.has(job.conclusion) || job.conclusion === "cancelled" || Boolean(job.completed_at)));
      }
      return items;
    },
  };
  const serverUrl = context.serverUrl || "https://github.com";
  const syntheticContext = {
    repo: { owner, repo },
    serverUrl,
    payload: {
      repository: { default_branch: defaultBranch },
      workflow_run: { ...run, status: "completed", conclusion: "failure" },
    },
  };
  const reported = await reportWorkflowFailure({
    github: wrappedGithub, context: syntheticContext, core, repairEnabled: false,
  });
  if (kind === "issue" && /^[1-9]\d*$/.test(String(subject || "")) && reported?.issue) {
    const targetNumber = Number(subject);
    if (targetNumber !== reported.issue) {
      try {
        const target = (await github.rest.issues.get({
          owner, repo, issue_number: targetNumber,
        })).data;
        const operationalTarget = (target.labels || []).some((label) => label.name === "agentic-operations");
        if (target.state === "open" && !target.pull_request && !operationalTarget) {
          const noticeMarker = `<!-- neurodesktop-agentic-failure: run=${runId} attempt=${attempt} -->`;
          const comments = await github.paginate(github.rest.issues.listComments, {
            owner, repo, issue_number: targetNumber, per_page: 100,
          });
          if (!comments.some((comment) => ownsMarker(comment, noticeMarker))) {
            const runUrl = `${serverUrl}/${owner}/${repo}/actions/runs/${runId}/attempts/${attempt}`;
            await github.rest.issues.createComment({
              owner, repo, issue_number: targetNumber,
              body: `${noticeMarker}\nAutomatic issue repair failed in [run ${runId} (attempt ${attempt})](${runUrl}). Operational failure tracked in #${reported.issue}.`,
            });
          }
          return { ...reported, notifiedIssue: targetNumber };
        }
      } catch (error) {
        core.warning?.(`Could not notify issue #${targetNumber} of operational failure: ${error.message}`);
      }
    }
  }
  return reported;
}

module.exports = { reportWorkflowFailure, reportOperationalRunFailure, WORKFLOWS, OPERATIONAL_WORKFLOWS };
