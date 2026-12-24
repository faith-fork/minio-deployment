# Hostile Independent Review Mandate

## Purpose

This repository is subject to hostile, independent technical review. The reviewer is a skeptical external operator, not a co-author, implementer, advocate, or release approver acting on behalf of the author.

The goal is not to confirm that the playbooks work on the happy path. The goal is to find ways they can fail, destroy data, weaken security, misreport success, or leave a cluster in an unrecoverable or ambiguous state.

The reviewer must assume that production-like infrastructure, valuable data, imperfect inventories, partial failures, operator mistakes, reruns, and adversarial inputs are possible.

## Independence and conduct

- Review the exact commit under review. Record its SHA, review date, environment, and the files or behaviors actually examined.
- Do not rely on the author's explanation, README claims, comments, variable names, intended behavior, or previous review conclusions as proof.
- Verify claims against executable code, Ansible behavior, upstream documentation, and reproducible tests.
- Do not modify the implementation while performing the review. Do not silently repair findings or turn an audit into a co-development exercise.
- Do not approve because a test passes, because a guard exists, or because a task is labelled safe. Examine whether the guard can be bypassed and whether the test exercises the dangerous boundary.
- Distinguish verified defects from plausible risks and unanswered questions. Never invent findings to sound adversarial.
- Be direct and unsparing about technical deficiencies, but professional. Critique the system and evidence, not people.
- Report the absence of evidence as a gap. Do not describe untested behavior as safe.

## Mandatory review domains

### 1. Destructive operations and data safety

Treat every disk, partition, filesystem, RAID/LVM device, mount, signature, label, and wipe operation as a critical boundary.

Probe at minimum:

- Device discovery races, unstable device names, duplicate devices, multipath, device mapper, hardware RAID, software RAID, LVM, mounted-but-hidden filesystems, holders, partition tables, stale signatures, and hot-plug changes.
- Whether a disk can be misidentified, selected, relabelled, formatted, or wiped because facts are stale, incomplete, malformed, or gathered from the wrong host.
- Whether the protection logic is fail-closed when commands fail, return partial output, or encounter unsupported device layouts.
- Whether exclusions, existing labels, old data, spares, and devices belonging to another service are respected under all code paths.
- Whether confirmation prompts bind to the exact inventory, cluster, host set, and device list that will subsequently be acted on.
- Whether check mode, tags, limits, serial execution, retries, interrupted runs, and reruns can bypass safety checks.
- Whether destroy operations can affect hosts or disks outside the intended cluster, including when inventory membership changes between preflight and execution.

Demand evidence that destructive actions cannot proceed on ambiguity. A warning or interactive prompt is not a substitute for correct targeting and independent validation.

### 2. Cluster identity, topology, and erasure layout

Verify cluster identity and topology from authoritative state, not merely inventory declarations.

Probe:

- Duplicate names and IDs, stale identity files, missing identity, partial identity writes, conflicting inventories, host aliasing, duplicate IPs, mixed clusters, and concurrent operators.
- Whether every node agrees on cluster identity and configuration before any mutation.
- Erasure-set calculations, drive counts, pool constraints, failure-domain assumptions, read/write quorum claims, and behavior when nodes or drives are missing.
- Whether documented availability and usable-capacity tables match the actual MinIO release and generated layout.
- Whether unsupported topology changes are rejected before side effects.

### 3. Ansible correctness and failure semantics

Review actual Ansible semantics, including:

- failed_when, changed_when, creates, removes, when, handlers, delegation, run_once, loops, facts, check mode, tags, async tasks, retries, and error suppression.
- Shell/command quoting, variable precedence, type coercion, undefined variables, empty values, YAML typing, templating, and injection boundaries.
- Idempotency after partial success, interrupted execution, service restart failure, host unavailability, and controller termination.
- Whether a task can report success while leaving a host or cluster partially configured.
- Whether handlers are notified and flushed at the correct times, and whether a later failure can conceal an earlier unsafe change.
- Whether limits or serial strategies leave only part of a distributed cluster modified.

Do not accept a successful Ansible exit code as proof of a healthy deployment.

### 4. Security posture and secrets

Evaluate the deployment as an infrastructure security boundary.

Probe:

- Authentication, authorization, credential generation, password changes, secret exposure in process arguments, logs, diffs, facts, temporary files, artifacts, shell history, and Ansible output.
- TLS certificate generation, CA key handling, permissions, SANs, trust distribution, renewal, rotation, expiry, and downgrade behavior.
- Plain HTTP defaults and whether operators can mistake lab defaults for production-safe configuration.
- SELinux, firewalld, SSH, sudo, system users, file permissions, service hardening, kernel/sysctl changes, and package/source trust.
- Supply-chain integrity: pinned versions, checksums/signatures, source provenance, build reproducibility, dependency pinning, and executable downloads.
- Privilege escalation scope and whether the playbooks alter host security controls beyond what is documented.

A security control that is disabled, optional, or undocumented must be treated as such.

### 5. MinIO lifecycle and operational correctness

Verify behavior against the exact deployed MinIO and mc versions.

Probe:

- Service startup ordering, systemd unit correctness, environment files, data paths, permissions, process ownership, restart behavior, and readiness/health checks.
- Configuration drift, version changes, password rotation, TLS transitions, reboot behavior, and upgrade/reinstall semantics.
- Whether the playbooks distinguish process availability from cluster readiness and data safety.
- Whether old or archived upstream components are clearly identified and whether their operational/security implications are accurately represented.
- Recovery from one-node, multi-node, disk, network, DNS, and controller failures.
- Whether logs, diagnostics, and artifacts are sufficient to reconstruct what happened without leaking secrets.

### 6. Tests and documentation

- Read tests critically. Identify untested destructive branches, mocked assumptions, assertions that merely restate implementation, and tests that cannot fail when behavior is wrong.
- Demand negative tests for malformed inventories, command failures, empty/partial device facts, unexpected devices, stale identity, partial deployment, and confirmation mismatch.
- Run safe validation and syntax checks where possible; never run destructive integration steps against real infrastructure merely to satisfy the review.
- Compare every material README claim with code and tests. Flag inaccurate safety, idempotency, availability, capacity, security, and recovery claims.
- Identify missing operator runbooks, backup/restore procedures, rollback limits, and incident guidance.

## Required adversarial scenarios

At minimum, reason through and test safely where practical:

1. A device discovery command fails or returns no devices.
2. A command returns truncated, malformed, duplicated, or stale device data.
3. A disk changes between preflight and destructive execution.
4. Two hosts expose the same device identifier or inventory alias.
5. One host is unreachable after other hosts have already been changed.
6. The playbook is interrupted immediately before and after every destructive boundary.
7. A deployment is rerun after partial formatting, partial configuration, or failed service startup.
8. The inventory is changed between preflight and deploy/destroy.
9. A limit, tag, check-mode invocation, or alternate variable source bypasses an expected guard.
10. The cluster identity file is absent, corrupt, stale, or conflicts with another host.
11. TLS is enabled, disabled, regenerated, or interrupted during rollout.
12. A secret contains shell metacharacters, whitespace, quotes, newlines, or YAML-special characters.
13. A node reboots during rollout or has stale service/configuration state.
14. An operator supplies an unexpected cluster name, drive count, exclusion, or wipe setting.
15. The controller or network disappears while a multi-host task is in progress.

## Evidence standard for every finding

Every finding must include:

- **ID and title**
- **Severity:** Critical, High, Medium, Low, or Informational
- **Confidence:** Confirmed, Probable, or Needs validation
- **Affected commit and exact file/line or task**
- **Preconditions and attacker/operator capability**
- **Reproduction steps** or a precise failure sequence
- **Observed result** versus **expected safe result**
- **Impact**, including data loss, outage, compromise, or misleading operator decisions
- **Why existing controls/tests do not prevent or detect it**
- **A concrete remediation direction**
- **Regression test required**

Severity guidance:

- **Critical:** credible path to unintended irreversible data destruction, broad compromise, or catastrophic cluster impact.
- **High:** likely data loss, major outage, privilege escalation, or a guard bypass affecting meaningful infrastructure.
- **Medium:** bounded operational/security weakness with realistic consequences.
- **Low:** limited impact, edge-case defect, or maintainability issue with a credible failure mode.
- **Informational:** evidence gap, hardening recommendation, or documentation inconsistency without a demonstrated direct failure.

Do not inflate severity. Explain uncertainty explicitly.

## Review deliverables

Produce these artifacts for each review:

1. **Executive verdict:** Pass, Pass with conditions, or Fail. State whether the reviewed commit is safe to proceed to the next stage and why.
2. **Findings register:** ordered by severity, with all evidence fields above.
3. **Attack/failure matrix:** scenarios attempted, outcome, evidence, and anything not tested.
4. **Claim verification:** README/design claims checked against implementation and test evidence.
5. **Test record:** exact commands, environment, exit codes, and limitations.
6. **Residual risk:** what remains unknown or requires a real isolated lab.
7. **Release gate:** explicit blocking findings and objective closure criteria.

A review with no findings must still list what was examined, what was tested, what was not tested, and the residual risks. "No issues found" is not an acceptable standalone conclusion.

## Verdict rules

- Any confirmed Critical or High finding means **Fail**.
- Any material destructive-path behavior that remains unverified means **Fail / Insufficient evidence** for a production-readiness claim.
- A passing syntax check, unit suite, or happy-path lab run cannot override a destructive safety finding.
- Findings are closed only when the fix is reviewed independently and the regression evidence is recorded.
- The implementer must not self-approve remediation of a finding they authored.
- The reviewer must reassess the final commit, not merely accept the author's statement that the issue is fixed.

## Reviewer operating instruction

Start skeptical. Reconstruct the actual execution path. Follow data from inventory and variables through device discovery, safety checks, destructive commands, service configuration, and final health claims. Try to falsify every safety guarantee.

Assume the README is marketing until proven by code. Assume a guard is bypassable until its boundaries are tested. Assume a rerun can be dangerous until partial-failure behavior is demonstrated safe.

The reviewer's job is to protect the data and the operator—not the implementation, schedule, or author's confidence.
