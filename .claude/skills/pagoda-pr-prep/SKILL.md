---
name: pagoda-pr-prep
description: Prepare a Pagoda/AirOne branch so a human can review it quickly. Use before opening or updating a pull request, when a branch feels too large, when deciding how to split work into PRs, or when writing the PR body and attaching evidence. Trigger on requests like "open a PR", "prepare this for review", "split this branch", "is this PR too big", "write the PR description", or Japanese phrases like "PR を出す", "PR にまとめて", "レビューしやすく".
---

# Prepare a branch for review

Reviewer time is the scarce resource. Machines check formatting, types and
tests; the author proves the change works; the reviewer judges what is left:
whether the intent is right, whether the design fits, and what could break.
Everything below moves work off the reviewer and onto the author or a tool.

## 1. Keep one purpose per PR

Commit the candidate, then measure it against the PR target:

```sh
uv run python -m tools.pr_shape --base upstream/master
```

- Aim for at most about 400 changed lines of hand-written code (the `code`
  row). Tests, docs and generated files are reported separately and do not
  count against it, but a reviewer still reads tests.
- If it is over budget or spans unrelated areas, split along these lines and
  land them in order: preparatory refactors or moves with no behaviour change,
  then a new helper with its tests, then the behaviour change that uses it.
- Do not split below the context a reviewer needs to judge the change. A
  schema change, its generated client and the first caller belong together.
- Put whitespace, formatting, renames and file moves in their own commit, and
  in their own PR when they are large. The tool flags whitespace-only commits.
- Leave unrelated fixes you noticed for a follow-up branch.

## 2. Prove it works before asking

Run the checks for the areas you touched (see CLAUDE.md for details):

- Python: `uv run ruff check .`, `tools/lite.sh test <apps>`, and the mypy
  ratchet against the target.
- Frontend: `npm run lint`, `npm run test`; for changed behaviour, the
  mutation runner on the changed files.
- UI flows: the mock Playwright suite in `e2e/`; for permissions, jobs or
  validation, the live suite in `e2e/live/`.
- Schema changes: `npm run generate:client` and commit the result.

Then exercise the change the way a user would (the `pagoda-e2e-verify` skill),
and ask an independent reviewer, such as a fresh agent session or another
model, to read the diff against the stated intent. Reproduce each finding;
fix confirmed defects with a regression test; keep counterevidence for false
positives.

## 3. Attach evidence a reviewer can check in seconds

- Backend behaviour: name the test that fails without the change.
- UI change: a screenshot, or a short video when the interaction matters.
  `E2E_RECORD=1` makes Playwright keep `video.webm` and `trace.zip` for passing
  tests; run only the specs that cover the change and attach the video.
- Performance or query counts: before and after numbers from the same command.

## 4. Write the body for the reader

Follow `.github/pull_request_template.md` and the Pull Requests section of
CLAUDE.md: English Why and What, How only for decisions the diff cannot show.

- Why: the problem in one or two sentences, with the issue link.
- What: the behaviour change, then one line on how it was verified with the
  evidence from step 3.
- When more than a handful of files change, add one line naming where to
  start reading and which files are mechanical.
- Name the part you are least sure of, so review effort goes there.

## 5. During review

Push follow-up commits instead of rewriting history, so the reviewer can see
what changed since their last pass. Rerun `tools.pr_shape` and the checks
after each round, and keep the body in sync with the diff.
