# Pending integration — 2026-12-03

Status: all takeover PRs, the workspace-owner PR and the scoped harness PR are merged. Post-merge `main` acceptance runs are still finishing.

## Pull requests

| PR | Head commit | Exact-head CI | Result | Merge commit |
| --- | --- | --- | --- | --- |
| [#267](https://github.com/forkcommons/CuePorch/pull/267) macos exact package retest | `9a4d380d6433df591e1a45fad7dc09745c4cdeca` | [47008927254](https://github.com/forkcommons/CuePorch/actions/runs/47008927254) success | merged | `aa56f6e` |
| [#272](https://github.com/forkcommons/CuePorch/pull/272) visual highlights | `489920883c92b41f902496c014880ad4fa936dae` | [47009286949](https://github.com/forkcommons/CuePorch/actions/runs/47009286949) success | merged | `9a9ce1c` |
| [#274](https://github.com/forkcommons/CuePorch/pull/274) workspace media audit | `8cf09db0d64cf9256c3cf0f23bef60063eec278c` | [47011108154](https://github.com/forkcommons/CuePorch/actions/runs/47011108154) success | merged | `df1bc61` |
| [#275](https://github.com/forkcommons/CuePorch/pull/275) workspace owner creation | `f8baed7ede2eb102a9c9c9b734dbfb82f146d8e9` | [47030460774](https://github.com/forkcommons/CuePorch/actions/runs/47030460774) success | merged | `a4c7746` |
| [#273](https://github.com/forkcommons/CuePorch/pull/273) Vimeo event schedule recovery | `950f36fe79da44adf673460d6d4535bbb88e2090` (fix) | [47031804398](https://github.com/forkcommons/CuePorch/actions/runs/47031804398) success | merged | `7afa05f` |
| [#276](https://github.com/forkcommons/CuePorch/pull/276) scoped archived-package harness | `c45c4bf48c01cb9153a480135c4c1405c0368cbf` | [47032123310](https://github.com/forkcommons/CuePorch/actions/runs/47032123310) success | merged | `b795b24` |

`main` after the six merges: `b795b24` (`Merge pull request #276`). All merges were clean against the then-current `main`; the repo has no branch protection, rulesets or required reviews, and no review comments were present. The gate used was a green `Acceptance tests` run on the exact PR head. PR 275 was merged after rechecking its unchanged reviewed head, a clean merge against `df1bc61`, and the same policy.

Post-merge push acceptance runs: 47034929845 (`a4c7746`, PR 275), 47035035493 (`7afa05f`, PR 273) and 47036204335 (`b795b24`, PR 276) were in progress when this report was written. The `dynamic` companion runs completed successfully.

## PR 273 failure and fix

The first exact-head rerun ([47009799440](https://github.com/forkcommons/CuePorch/actions/runs/47009799440), head `412f771`) failed the full acceptance suite, 1 failure out of 423 tests:

- `acceptance/test_vimeo_folder_migration.py::VimeoFolderMigration::test_vimeo_event_cutover_reopens_saved_recurring_event` — `AssertionError: 409 != 201`.

The PR intentionally lets an archived Vimeo event with an unsupported schedule open in Live Events with a date notice. Event `802` is exactly that case, so the old assertion that posting it returns 409 was stale; the PR's new `check_vimeo_event_reconstruction` helper already creates `802` successfully. The rejection path still needs coverage, so the test now posts the never-archived event `999` and keeps the 409 assertion. No product code changed.

- Fix commit: `950f36f` “Keep the unknown Vimeo event rejection covered”.
- Targeted run of only that test: 1 passed in 11.56 s.
- Pushed to `parity-vimeo-event-schedule-recovery` as a fast-forward; the full acceptance suite reruns in 47031804398.

## PR 276 scoped harness

The presets branch (`parity-portable-presets-native`) was not merged wholesale. Its ancestry has multiple merge bases and carries product commits already superseded by #267/#272/#274. The intended delta was extracted onto a branch from current `main` (`df1bc61`) by applying the net changes of `9d433cc` and `9cadd8d`; both applied cleanly. The PR contains only:

- `.github/workflows/native.yml` — archived macOS PKG or Linux DEB retest inputs (`archived_run`, `archived_candidate`, `archived_sha256`), receipt/tree/size/hash verification, `visual-presets-retest` and `archived-host-retest` suites, presented-frame highlight sampling, hosted Linux cases for archived DEBs, and a system FFmpeg on Linux.
- `acceptance/installed_portable_presets.py` (new) — two-installation preset transfer and negative cases.
- `acceptance/installed_package.py`, `acceptance/installed_matrix.py`, `acceptance/run_signed_windows_acceptance.ps1` — the `portable-presets` case.
- `acceptance/test_portable_presets.py` — shared transfer helper, no duplicated browser steps.

Excluded from the PR: stale branch ancestry, `USER-MANUAL.md` and product files from the superseded commits, and candidate D itself. Verified before push: `py_compile` on changed modules, `native.yml` parses, and `pytest acceptance/test_portable_presets.py` 3 passed.

## Remaining

- Confirm the three post-merge push acceptance runs above. No cancelled check was counted as green.
- After #273 landed, main includes the Vimeo schedule-recovery product change. Candidate D (`121ebbb`) already includes #269 and #274 but not #273 or #275, so a retest of D must use a checkout whose product tree matches D; the harness refuses a candidate-to-HEAD diff outside its exclusion list.
- The new `visual-presets-retest` and `archived-host-retest` suites are dispatch-only; the normal PR CI validates syntax and the product tests, not the archive retrieval path. No archive-retrieval run has exercised the new suites yet.
- Workspace creation review follow-ups remain tracked for the next lifecycle slice: fail closed on malformed owner headers, align listing/opening with the workspace path policy, clarify nested workspace/backups, and qualify staging cleanup and origin-check documentation. The operator header is not a separate principal from a desktop launch session.
