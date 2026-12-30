# Local tasks, specs and tickets

This project uses local Markdown files as its issue tracker. Skills such as
`to-spec`, `to-tickets`, `triage` and `wayfinder` read and write these files.
There is no external issue tracker; a GitHub Git remote does not change that.

## Task directory

Grill documents use `.scratch/<task>/` in this repository: discussion drafts,
design and terminology notes, and derived specs, tickets and maps. Keep
existing grill documents at their current paths.

All other temporary artifacts use `<account-workspace>/<task>/`, including
those produced while implementing or verifying a grill task: logs, debugging
and verification scripts, experiment output, downloaded sources, review
reports, patches and manifests. A Markdown extension alone does not make an
artifact a grill document. Ordinary temporary tasks also use this workspace.
Resolve the account workspace from the session/account context; the local
layout is in [local-wsl.md](../local-wsl.md#临时任务目录). A user-specified task
directory takes precedence.

Use the same task name in both roots when a grill task needs working artifacts.
Link its `.scratch/` documents to the workspace evidence instead of duplicating
files. For example, `.scratch/<task>/spec.md` stays in the
repository, while verification logs and scripts use
`<account-workspace>/<task>/`. Set output paths explicitly when
running from the repository or reading a `.scratch/` ticket.

## Placement

Keep each artifact in its assigned root above; a grill document's location
does not determine where its implementation or verification output is written.
New isolated source worktrees default to the account workspace; edit deliverable
code in the selected repository checkout or worktree. Reusable product code
and regression tests belong in that repository.

Test databases, synthetic accounts, provider output and other mutable runtime
state use the separate roots required by [testing.md](../testing.md). A source
worktree under the account workspace does not make its task directory a valid
isolated test-state root. Test launchers must still select independent state and
provider homes. `~/.cache/octopus-tests/` is a local testing location, not the
default for source worktrees or general task materials.

Preserve existing artifacts while processes, review links or recovery depend
on their paths. Move older non-document artifacts from `.scratch/` or
`docs/review/` to the workspace once those consumers can be updated safely;
write new artifacts to the assigned root immediately. Moving an active task
requires updating its scripts and references, not just moving files. Managed
application output and private publication resources keep their owners.

## Files and operations

- A spec, when needed: `<task-directory>/spec.md`.
- Separate implementation tickets, when needed: `issues/01-<slug>.md`, numbered
  from `01` in dependency order, one file per ticket.
- Record `Status:`, `Blocked by:`, intended behavior and acceptance criteria
  near the top. Reference the relevant source revision. `Blocked by:` names
  exact ticket paths, relative to the task directory or absolute when needed.
- “Publish to the issue tracker” means save these local files. “Fetch a ticket”
  means read its file. A bare number resolves only within an identified task;
  ask when the task or file reference is ambiguous.
- Maintain current decisions, acceptance criteria and blocking facts in the
  same ticket. Link necessary evidence; do not copy conversation logs into
  durable project knowledge.
- Use the triage states in [triage-labels.md](triage-labels.md). For triage,
  record one category (`bug` or `enhancement`) and one triage state.
- Small, well-defined work can proceed directly from the conversation. Creating
  a spec, tickets or a map is not an acceptance requirement for every task.

## Wayfinding and execution

- A map, when needed, is `<task-directory>/map.md`, linking its child tickets
  under `issues/`. Use `Type: research`, `prototype`, `grilling` or `task`.
- A ticket is unblocked when all tickets named by `Blocked by:` are `resolved`.
  Read blocker status before starting; missing references are unresolved.
- The frontier contains open, unblocked and unclaimed tickets. Select the first
  eligible ticket by number unless the user chooses one.
- Claim by saving `Status: claimed` before work. Resolve by recording the
  answer and evidence under `## Answer`, setting `Status: resolved`, and adding
  a context pointer to the map when one exists.
- `claimed` and `resolved` are execution states, in addition to the five triage
  labels. `needs-info` records a missing prerequisite; `wontfix` closes a task
  without implementation. Status changes do not grant implementation,
  publication or production authority.

### Skill phases

Start each phase when the user requests it and reuse the design context.
`grill-with-docs` ends with design questions, answers and notes. `to-spec`
ends with the spec in the local issue tracker. `to-tickets` ends with the
approved tickets in that tracker. Register and claim a batch after the user
authorizes implementation.

### Implement tickets

One Octo main session implements an authorized batch in dependency order,
one ticket at a time. Octo owns the tracker, integration and final delivery.

1. **Claim.** Register the authorized batch in the main chat with
   `mcp__ask_agent__begin_ticket_batch` before working on its first ticket.
   Read the spec and ticket, confirm its blockers are resolved in the
   current candidate, and state the ticket title. On resumption, check the
   existing claim, worktree, checks and delegations. Before claiming another
   ticket or starting final acceptance, use the previous ticket's handoff ID
   to check whether its continuation started and where to resume it.
2. **Implement and pin.** Use the [handbook](defensive-patterns.md) to trace
   the promised effect back to its owner and the consumers most likely to
   disagree. Use `implement` and, where possible, `tdd` at the agreed seams.
   Choose [regression evidence](../testing.md#choosing-regression-evidence).
   Pin the baseline, execution checkout and recoverable candidate, including
   new files and extra check inputs, as described in
   [Fixed candidates and parallel acceptance](#fixed-candidates-and-parallel-acceptance).
3. **Review.** Follow [Ticket review](#ticket-review) and the order in
   [Fixed candidates and parallel acceptance](#fixed-candidates-and-parallel-acceptance).
   Record the checks and Vera's verdict against the same fixed candidate.
4. **Accept.** Keep the ticket `claimed` until its criteria are met, its checks
   pass and Vera's independent review is complete for the accepted version.
   In one ticket update, set `Status: resolved` and record the integrated
   revision or snapshot, acceptance basis, applicable passing checks, and Vera's
   `delegation_id`, `work_id` and explicit conclusion on that candidate under
   `## Answer`.
   Read the verdict before accepting the ticket. A completed delegation round
   can also contain a request for corrections. If the user authorized further work, include the next
   eligible ticket within that scope or the agreed final acceptance and a
   stable handoff ID marked pending. Otherwise stop at this ticket.
   A user directive to stop after acceptance keeps this ticket's review in
   scope. Apply it with `mcp__ask_agent__limit_ticket_batch` and the exact
   human message. Record acceptance, call `mcp__ask_agent__finish_ticket_batch`,
   and report the outcome.
5. **Start the next phase.** Use the recorded ID with the
   [ticket handoff tool](../implemented/input-reliability.md#ticket-handoffs).
   Before handing off the last ticket, complete its formal review and focused
   checks on the fixed integrated candidate. Pass
   `pointers.next_phase="final_acceptance"` and point `next_work` to the batch
   acceptance record.
   If the installation lacks automatic clearing, leave the handoff pending.
   When available, the runtime starts the named
   phase automatically in a fresh model context in the same Octo chat. Apply
   human updates to the current ticket by default. Leave updates with unclear
   scope in that ticket and continue. For clear cross-ticket requirements, use
   `pointers.human_scope` with the exact original `message` and the exact
   clauses in `carry`, including their conditions. Use `batch` for requirements
   that apply to the batch and `next` for requirements limited to the next
   ticket. Further authorization must come from the user.
   Query the handoff by its original ID and locate that ID in the accepted ticket
   to record `started`. Work from the next ticket, its relevant spec and the
   accepted candidate. Open previous acceptance evidence for a dependency,
   check reuse, recovery or final acceptance. Reconcile an interruption or lost
   receipt by the same ID before advancing. An unknown result stays pending.
   Honor Stop and new human instructions before continuing the batch. If a
   confirmed inline steer withdraws the pending handoff, process the update,
   revisit acceptance and record a new handoff ID. Keep the original receipt.
   Manual compact waits in the current batch. Independent human requests
   supersede the automatic batch. To resume after closing, Stop or an
   unconfirmed handoff, reconcile any outstanding receipt and register under
   new human authorization.
6. **Deliver and close the batch.** After confirmed handoff to final acceptance,
   Octo settles pending human input and checks the scope of authorized delivery.
   Adopt any supplement with `mcp__ask_agent__adopt_ticket_batch_update` using
   its exact text before acting on it. Immediately before each commit, push
   and deployment, resolve any new human input and verify that the current
   authorization still covers that action. If instructions changed during
   review, checks or hooks, apply them before proceeding and revisit any
   affected acceptance criteria.

   - **Review before the full gate.** For Octopus, run the `code-review` step
     of `implement` on the fixed integrated diff before committing. This
     overrides the skill's post-commit order. Cover Standards and Spec from
     the batch baseline through the candidate. Reuse applicable review and
     focused checks. If Vera's review does not yet cover the candidate, open
     an ordinary delegation to Vera alongside missing checks. Formal reviews belong to
     active tickets. Reuse the ordinary delegation ID for replacement reviews.
     Resolve findings and verify fixes with [follow-up review](#review-stages).
   - **Verify and commit.** Once review and focused checks pass, run the
     [full gate](../testing.md#full-checks-before-code-commits) once. When
     [release checks](../testing.md#release-and-documentation-checks) apply,
     one `--release` run covers both gates. Commit the accepted tree with
     the required hooks enabled so they can reuse the verification evidence.
   - **Check identity and deliver.** Compare the commit's parent and tree
     with the expected parent and accepted tree. A match preserves the
     pre-commit verdict. On a mismatch, pause delivery, reconcile the
     difference and repeat review and checks for affected changes.
     Complete the authorized push and deployment. Record the final checks and
     delivery outcome, call `mcp__ask_agent__finish_ticket_batch` and confirm
     the close receipt before reporting completion.

### Fixed candidates and parallel acceptance

Pin a recoverable candidate in a dedicated execution checkout before formal review and focused checks, recording revision/snapshot, checkout/cwd paths and any extra inputs Git does not track. Keep inputs fixed throughout execution; before/after hashes detect drift.

Use the same candidate for [ticket review](#ticket-review) and focused checks. Record which checks block review and which run in parallel.

- Run affected Ruff, ESLint, docs indexes and `test-imports` (static dependencies on test case modules; separate from pytest collection) before formal review by default, reusing valid passing evidence. For docs-only edits, run [documentation checks](../testing.md#release-and-documentation-checks) and inspect real consumers.
- Fix mechanical blockers before review (type errors, import/collection failures, contract mismatches affecting reviewed behavior).
- Longer type checks, contract checks and behavior regressions may run alongside Vera when no known failure undermines review; record reason and executor in the acceptance record and finish before acceptance.

Octo owns routine check results and briefs Vera with completed evidence plus pending check locations. Vera returns her verdict from available evidence while noting any judgments waiting on pending checks; Octo sends back only results that could change or resolve those judgments. Review and applicable checks must pass on the integrated candidate before the [full commit gate](../testing.md#full-checks-before-code-commits) or [release checks](../testing.md#release-and-documentation-checks).

### Ticket review

Vera independently selects the relevant sections of the
[development and review handbook](defensive-patterns.md) from the requirements
and actual diff. Use its questions to find omitted consumers and its stopping
conditions to bound the review. Apply the [verdict criteria](#verdict-and-evidence)
to the ticket, current contracts and repository standards. An example in
the guide cannot expand the promised behavior.

Formal review uses a
[named delegation](../implemented/agent-collaboration.md#invocation-and-identity)
with `name="Vera"` and `purpose="ticket_review"` for the authorized, confirmed
active ticket. Bind each round to its ticket/spec and the version or fixed
reference for the applicable rules. Reassess obligations when requirements,
rules, consumers or recovery paths change. Apply the agreed ticket and rules
in force. Each round follows the
[parallel acceptance handoff](#fixed-candidates-and-parallel-acceptance).
Drafts, retrospectives and personal preferences can inform discussion.

#### Review stages

1. **Early design review.** For consequential decisions, Octo gives Vera the
   open decision, the strongest counterexample and the applicable contract.
   Vera reviews directly. Check sources first for uncertain external behavior.
   If needed, isolate one variable in a minimal probe. Pause only work that depends on an
   unresolved fact, responsibility or point of irreversible effect. Continue
   independent work. Cite settled decisions without adding an approval step.
   Before a ticket is authorized and confirmed active, use an ordinary
   consultation. It stays separate from the ticket's formal review.
2. **First formal review.** After the prerequisite checks pass, Octo gives Vera
   the requirements, applicable contracts and rules, baseline, fixed candidate,
   diff and a neutral coverage checklist. Include check results, pending checks
   and open questions. Map each key behavior to its deciding owner, write point,
   entry points, consumers and public contract, covering applicable normal,
   failure, cancellation and recovery paths.

   Keep the author's diagnosis, reasons for dropping tests and prior findings
   separate from this brief. Vera first inspects the candidate and diff.
   **Standards** checks ownership, failure handling, maintenance cost and
   whether fixtures bypass the relevant boundary. **Spec** gives a result
   for each promised behavior, including consumers missing from the brief.
   Identify the assertion or other evidence for each result. Record gaps or
   state that the independent pass found no issues.

   Then compare with the author's reasoning and prior findings. Verify any
   additional claims on the same candidate. After finding a blocker, finish
   all other judgments the evidence permits, including adjacent paths that
   rely on the same decision. Group findings by cause in one verdict,
   with each affected path, distinct consequence and
   any judgment still blocked. A simple ticket can cover both steps in a few lines.
3. **Follow-up review.** Octo verifies each counterexample. Trace who creates,
   uses, replaces, restores and clears the affected fact. Fix the common
   decision and check each distinct adaptation. If the fix introduces a
   writer, async step, persistent state or failure path, revisit the changed
   responsibilities before resubmission. If the same assumption fails again,
   reconsider the representation and ownership first.

   Preserve evidence and [retire the old checks](../implemented/check-runner.md#retiring-a-candidates-checks)
   before replacing the candidate. Identify both fixed candidates and
   provide the exact diff from the last reviewed version,
   how the old counterexamples were closed and which evidence still applies.
   Vera checks the fix, neighboring consumers and new risks against both
   versions. Keep unaffected conclusions. Expand coverage for changed shared
   decisions, authorization, persistence, ownership or a coverage gap. A redesign or substantial
   rewrite returns to first-review coverage and repeats both review axes.
   Rebuild missing context from the ticket's candidates, verdicts and coverage.
4. **Optional fresh review before acceptance.** For high risk in persistence,
   concurrency or lifecycle, permissions or security, or state shared by
   multiple consumers, Vera can request one fresh independent check of a
   specific blind spot beyond first-review coverage. Scope this check to
   reachable P0/P1 defects. Vera applies the normal verdict criteria to the
   main review and handles any verified blocker discovered later.

On the same active ticket, use the same formal `delegation_id` from early
design through first review and follow-ups, including a review reset.
Before continuing, wait for the preceding round to end and read its reply
or error. Record missing judgments after an error. Each continuation opens a
new round with a new `work_id` in the same child session. Open a replacement
only after the authoritative record confirms the original cannot be reused, such as a deleted
child or a binding to another ticket. Open it under the current authorized,
confirmed ticket and reference the original delegation, candidate and verdict.
If admission is unknown, reconcile the original identity first.

Vera may use the external `code-review` skill for a first formal review or a
review reset after a redesign or substantial rewrite. Give its independent
Standards and Spec reviewers the checked candidate, diff and relevant rule
references so they can use the same source without pinning it again. Include
the repository's verdict criteria and coverage requirements. For a large
ticket, the repository's requirement to return every Spec coverage row
overrides the skill's 400-word limit for that axis. State this in the brief.
Vera verifies that every required row has a result and owns the overall
verdict. Keep the external skill as published. Early and routine follow-up
reviews use Vera's direct review.

If one axis cannot complete, retain any successful axis. Vera verifies the
missing axis directly, or retries only the failed axis once if needed. The
verdict identifies the failed axis and how it was covered. If Vera still lacks
required evidence, record the gap and withhold acceptance.

#### Verdict and evidence

| Finding | Required basis | Effect on acceptance |
| --- | --- | --- |
| Demonstrated defect or regression against a current standard | Trigger, reachable path, direct impact, applicable obligation or standard, and the smallest evidence that would close it. A reliable source trace can establish the defect. | Blocks when it violates a current obligation, including an applicable P2. |
| Missing required evidence | What must be shown, why, and the smallest check that would show it. | Acceptance waits for the evidence. |
| Optional improvement or concern without a supported path | Record it as an observation or unresolved question. | The observation alone does not block acceptance. |

Identify the candidate, `delegation_id` and `work_id` in the verdict. Record
which mapped behaviors passed, which are blocked and which remain unverified
with the reason. If Octo and Vera repeat a disagreement without new evidence,
state one question about fact, contract or trade-off. Use a source trace or a
minimal probe to resolve factual disputes. Seek a targeted independent view
when it would resolve the question. Escalate a new product or authorization
decision to the user. Keep applying the verdict criteria to late findings.

#### Verify rule consumption

When adopting revised review rules, verify what the participating Octo and Vera
sessions actually read. Record the backend, installed CLI version, working
directory and start or resume mode for the paths used. Use context inspection,
load evidence or an explicit read of the changed sections, including in
already-running sessions. Identify the version read and check its use in the
ticket's review and acceptance record.

For a requested workflow comparison, use existing ticket and delivery records.
Match routine follow-ups and shared decision or recovery changes separately
by scope, risk, checks and delivery mode. From first formal review to ticket
acceptance, count each revision resubmitted to address verified findings
once. Identify repeated fixes to the same decision
that missed an existing consumer or timing window. Separate newly introduced
defects, check failures, scope changes, evidence-only replies and tool retries.

Separate ticket rework from later omissions and fixes through the same batch
or standalone delivery milestone. Count overlapping stages once. Compare
dispatches, admitted rounds, verdicts, unknown or failed rounds and early
consultations separately. Track time from first pin to acceptance and from
first formal dispatch to final verdict, including pauses, external waits and
interruptions. Include preparation, record keeping and repeated checks.
Missing delivery records leave overall benefit unverified. Claim an improvement only for a
comparable sample with fewer total revisions, preserved coverage, no increase
in repeated fixes or missed defects and no cost shifted elsewhere. Restore
missed coverage and remove unhelpful overhead. Round counts never limit review.

## Lifecycle

`.scratch/`, `docs/review/` and the account workspace are temporary. Before
cleanup, put current rules, necessary reasons and regression entry points in
the owning project document. Current contracts belong
in `docs/implemented/`; unmet needs and active-specification pointers belong in `docs/plans/`;
verification policy belongs in `docs/testing.md`. A confirmed grill decision
does not establish implemented behavior. Follow [domain.md](domain.md) for
document consumption and placement.

Final durable links point to those owners. Do not remove material still needed
by running work, an active review or recovery. Machine-specific publication
tools and unfinished release evidence stay in their managed operations location,
as described in [local-wsl.md](../local-wsl.md).
