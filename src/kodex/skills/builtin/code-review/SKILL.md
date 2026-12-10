---
name: code-review
description: How to review a diff for correctness, security and maintainability
keywords: [review, code-review, audit, pr, pull-request]
---
- Review the actual diff (`git_diff` for a branch or commit range, `view_changes` for changes made in this session), not the author's summary. Read enough surrounding code to understand each change.
- Look first for correctness: wrong conditions, off-by-one errors, unhandled errors or None/null, broken edge cases, race conditions, resource leaks, changed behaviour for existing callers.
- Then security: injection (SQL, shell, path traversal), missing authorization checks, secrets in code or logs, unsafe deserialization, untrusted input reaching dangerous sinks.
- Then tests: is the new behaviour covered? Would the tests fail if the change were reverted?
- Then maintainability: duplication of existing helpers, misleading names, dead code, overly broad changes.
- Report findings by severity (critical, high, medium, low) with file and line, a concrete failure scenario, and a suggested fix. Do not pad the report with style nits when there are real problems; say clearly when you found nothing significant.
