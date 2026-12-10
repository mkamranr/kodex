---
name: unit-testing
description: Writing focused, reliable tests
keywords: [test, tests, unit-test, unittest, coverage, regression]
---
- Find the existing test framework, layout and helpers first; new tests should look like their neighbours.
- For a bug fix, write a test that fails on the current code, confirm it fails for the right reason, then fix the code and watch it pass.
- Test behaviour through public interfaces, not private implementation details. One clear reason to fail per test; descriptive test names.
- Keep tests deterministic: no real network, no sleeping for timing, fixed seeds and clocks, temporary directories instead of real paths.
- Cover the edge cases that matter: empty inputs, boundaries, error paths, and the specific scenario from the task.
- Run the narrowest set first (single file or test), then the broader suite, and report real results including any failures you did not fix.
