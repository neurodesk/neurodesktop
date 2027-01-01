---
title: Test behavior audit, 1 January 2027
description: Coverage decisions and examples of faults caught by the revised tests
parent: index.md
status: applied
last-reviewed: "2027-01-01"
---

# Test behavior audit, 1 January 2027

The audit covered the 173 checkout and 67 installed-image test modules at
`d5d8e52`. For each group of similar checks, the question was which
regression each check could catch on its own. The changes reduced the number
of Python test functions from 2,141 to 2,033. A parameterized function can
exercise multiple cases, so these counts differ from pytest collection totals.

## Coverage decisions

- The storage test already creates, reads, updates and removes a file on the
  mounted volume. A second assertion that the directory exists added no
  coverage. The same reasoning applied to import checks for tools already
  used to execute notebooks.
- The FSL workflows share input and expected voxel values. Each runner still
  exercises its own module loading, task execution and output handling.
  A missing module must produce the relevant diagnostic and stop execution
  before the task writes output.
- A JSON string can fit its budget while discarding useful text. The
  [prompt tests](../../tests/unit/test_agentic_context.py) also check
  whether another character would fit, including when escaping changes
  the encoded size.
- Invalid redirects, private file permissions and preservation of user
  configuration have observable security or data-loss consequences. Those
  cases remain covered even when a guard in the implementation enforces them.
- Four simultaneous OpenCode launches used to receive the same model list.
  Their results agreed even if all four failed discovery. Each launch now
  has a different [Ollama endpoint and model](../../tests/unit/test_opencode_ollama.py),
  and must report its own pair.

## Fault checks

Two changes in a disposable image demonstrated false positives in the old
checks. The three affected cases passed with both faults present. The revised
cases failed on the altered image and passed on the original.

| Injected fault | Observation that exposed it |
| --- | --- |
| Leave a stale VNC password file after initialization | [The stored password](../../tests/container/test_desktops.py) differs from the installed encoder's output for the generated secret |
| Comment out the PRIMARY clipboard bridge while leaving the command text in the file | [An X client](../../tests/container/test_additional_components.py) cannot paste the copied text from PRIMARY |

Ten further changes in isolated checkout copies each caused the intended
test to fail. These covered redirect destinations, inherited Apptainer
settings, Ollama model families, backup rotation, clipboard key order,
prompt truncation, kernel name collisions, stale extension archives,
surviving child processes and a blocking Jupyter startup hook.

Two more comparisons used local services. When the OpenCode launcher skipped
discovery for `serve`, the old concurrency test passed and the revised one
failed. With two loopback CVMFS mirrors, the
[startup check](../../tests/container/test_startup_modes.py) passed with
the selector's generated files, failed when the active server order was
reversed and skipped the cache check for an externally mounted repository.

This sample establishes sensitivity to those specific faults. Native image
and live CVMFS acceptance remain separate checks described in
[Testing](../testing.md).
