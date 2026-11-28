#!/usr/bin/env python3
"""Claude Code and Codex hook: label the bead a skill invocation acts on.

label_bead_on_skill_invocation.sh runs this file with stdin and argv passed
through. That path stays, because settings.json here and in every consumer
repository names it. Wired to four events, it dispatches on hook_event_name:

    PreToolUse (matcher Skill)  Claude invoked the Skill tool, naming a skill
                                or a command.
    PreToolUse (matcher Agent)  Claude started the acceptance-verifier or
                                fresh-eyes-reviewer agent with the Agent tool.
                                Same flow as the skill that agent runs.
    UserPromptSubmit            A person typed a Claude slash command or a
                                Codex dollar-prefixed skill name. Same flow,
                                keyed on the command or skill name.
    Stop                        Resolves labels that needed an outcome.
    SubagentStop                Says when the acceptance-verifier agent
                                finished and wrote no report.

All three entry points converge on run_label_flow, so a skill labels the same
whichever way it was started.

Three modes, because a PreToolUse hook fires BEFORE the skill runs. Measured: the
PostToolUse hook for the same call fires ~30ms later, so it is equally blind.
Only Stop fires after the work.

    apply   The label describes the invocation itself, so it is written
            immediately. /simplify, /code-review, /tadw:fresh-eyes-cr.

    gate    The label describes an outcome that leaves a readable artifact.
            /qa writes .gstack/qa-reports/*.md, /quality-gates writes
            <git-dir>/quality-gates-report.json carrying its verdict verbatim,
            and /tadw:implement writes <git-dir>/build-report.json carrying its
            counts.
            PreToolUse drops a pending marker naming the skill; Stop reads that
            skill's report and applies the label only if the report is newer
            than the marker and clears the gate. Deterministic, no model
            involvement in the decision.

            The artifact is also a COMPLETION TOKEN. Stop fires whenever Claude
            yields, not when the work finishes, so an interrupted run reaches
            Stop looking much like a finished one. Gate mode leaves its marker
            in place while the artifact is absent and waits across as many Stop
            events as it takes, so such a run is abandoned at the TTL rather
            than labeled early.

    inject  The label describes an outcome with no artifact. PreToolUse emits
            an instruction naming the bead, the gate, and the command, and
            Claude applies the label at the end. Weaker than gate, and honest
            about being weaker: measured across this log, inject landed 12 of 31
            labels and gate landed 2 of 2.

            NO SKILL USES THIS MODE. /verify-acceptance was the last one and
            moved to gate on 2026-09-09, where it had landed 5 of 15. The code
            stays for one reason: markers written before that date carry inject
            on their fourth line, and Stop still has to resolve them. Do not add
            a new inject entry. A verdict that exists only in prose is a verdict
            the hook cannot check, so give the skill an artifact instead.

Status is separate from labels, and only /tadw:implement sets it. A label
records what a run DID and can need the run's verdict first; a status records
what is HAPPENING and is known at invocation. So /tadw:implement moves an open
bead to in_progress immediately, and still defers "implemented" to the report
Phase 6 writes. It claims under a per-session actor, and it REFUSES
/tadw:implement on a bead another session or tool already holds, and on an
epic or a milestone, which groups other beads and holds no work of its own.
Those refusals are the only paths that stop a skill.

Every failure path logs to stderr and exits 0, so a skill runs whether or not
the bead could be labeled. Stdout carries only well-formed hook JSON: the
/tadw:implement refusal, the /tadw:implement claim notice, and inject mode.

Because exiting 0 hides an outage, every invocation with a job to do also
appends its outcome to <git-common-dir>/bead-label.log, and `--doctor` answers
the same question ahead of time for the current branch, writing nothing.

It needs git and bd. Stdlib only, and Python 3.9, since /usr/bin/python3 is what
a consumer repository is guaranteed to have.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

BEADS_FILE = ".beads/issues.jsonl"
EXPORT_OVERRIDE = "TADW_BEAD_LABEL_EXPORT=1"

# The durable log is truncated to its last this-many lines. The hook fires on
# every /simplify and /code-review in a long-lived checkout, so the file has to
# be bounded; a rotation scheme is more machinery than reading back the last few
# hundred outcomes ever needs.
LOG_MAX_LINES = 1000

# The agent /verify-acceptance sends the grading to. SubagentStop names it in
# agent_type as tadw:acceptance-verifier, and PreToolUse names it the same way
# in tool_input.subagent_type, so it is matched as a suffix.
ACCEPTANCE_AGENT = "acceptance-verifier"

# The skill that agent grades for. A marker the agent's start writes names this
# skill, so Stop reads the same report whichever way the grading began.
ACCEPTANCE_SKILL = "tadw:verify-acceptance"

# The agents whose direct start earns a label, each keyed to the skill whose rule
# applies. The fresh-eyes-reviewer is how outrigger's review phase runs a review,
# with no Skill call before it.
AGENT_START_SKILLS = {
    ACCEPTANCE_AGENT: ACCEPTANCE_SKILL,
    "fresh-eyes-reviewer": "tadw:review-fresh-eyes",
}

# The /tadw:implement claim decision and the bead candidate list, resolved as a
# sibling of this file. The installer copies it alongside.
CLAIM_MODULE = "claim_bead_for_build.py"

# What Stop and SubagentStop do with each pending marker, resolved as a sibling
# of this file. It owns the marker TTL and reads each report through
# REPORTS_MODULE, the rules each report format must meet to earn its label. The
# installer copies both alongside.
STOP_MODULE = "resolve_stop_markers.py"
# Set by `tadw-hooks hook`, and passed to the Stop module as its last argument.
REPORT_MINIMUMS_VARIABLE = "TADW_HOOKS_REPORT_MINIMUMS"
REPORTS_MODULE = "bead_label_reports.py"

# The validation invocation helper, resolved as a sibling of this file. A
# quality-gates or acceptance marker records the run ID it reserves, so Stop
# consumes the report of that run alone. Without it the marker is a legacy one.
INVOCATION_MODULE = "validation_invocation.py"

NO_RUN_ID_NOTE = f", with no run ID because python3, {INVOCATION_MODULE}, or the git dir is missing"

# Each record the Stop module prints is this many NUL-terminated fields.
STOP_RECORD_FIELDS = 11

CLAIM_EXIT_REFUSED = 2

APPLY = "apply"
GATE = "gate"
INJECT = "inject"

# What a mode does, in the words a person would use for it.
DOCTOR_VERB = {APPLY: "add", GATE: "wait for its report, then add", INJECT: "ask the run to add"}

DOCTOR_CLAIM_NOTE = "claim it if open (refuse it if another session holds it), then "

# The commands a person types, in the order --doctor reports them.
DOCTOR_COMMANDS = (
    "tadw:implement",
    "simplify",
    "code-review",
    "fresh-eyes-cr",
    "qa",
    "quality-gates",
    "verify-acceptance",
)

# Twelve hex characters of the file's sha256, which is what the installer prints
# beside each copy.
HASH_LENGTH = 12

PULL_REQUEST_NUMBER = re.compile(r"#?[0-9]+")
PULL_REQUEST_URL = re.compile(r"github\.com.*/pull/([0-9]+)")
RUN_ID_ARGUMENT = re.compile(r"--run-id[= \t\n\r\f\v]+([0-9A-Za-z-]+)")
RESERVED_RUN_ID = re.compile(r"[0-9a-f-]{36}")
CONFIGURED_PREFIX = re.compile(r"issue-prefix:[ \t]*(.*)")
EXPORTED_PREFIX = re.compile(r'.*"id"[ \t]*:[ \t]*"([a-z][a-z0-9]*)-')
ID_PREFIX = re.compile(r"[a-z][a-z0-9]*")

# A JSON escape can carry half of a surrogate pair, as a truncated emoji does, and no
# UTF-8 stream can hold that. The range around U+DC80-DCFF stays, because
# surrogateescape uses those to carry bytes that are not UTF-8.
LONE_SURROGATE = re.compile("[\ud800-\udc7f\udd00-\udfff]")

# Only a prompt that STARTS with the command or skill name counts. A prompt
# merely mentioning /qa or $qa is talking about it, not running it. The class
# holds exactly two characters: a prompt opening with a backslash-escaped word,
# which a paste of escaped shell text produces, once resolved to the
# implementing skill, claimed the bead, and dropped a gate marker for a
# run that never happened.
TYPED_COMMAND = re.compile(r"[ \t\n\r\f\v]*[/$]([A-Za-z0-9_:-]+)[ \t\n\r\f\v]*(.*)", re.DOTALL)


@dataclass(frozen=True)
class Rule:
    """What a skill's run does to its bead. `claim` is true for tadw:implement alone.

    `gate` is the condition an inject instruction names, and is empty otherwise.
    """

    label: str
    mode: str
    claim: bool = False
    gate: str = ""


# These are SKILL names, never command names. The PreToolUse payload field is
# tool_input.skill, so a skill reaches this map under the name it was resolved
# to. Where the command name differs it never matches here: /tadw:fresh-eyes-cr
# invokes tadw:review-fresh-eyes, and /tadw:code-review dispatches through the
# code-reviewer agent to a per-language review skill. Before adding an entry,
# confirm the name against the plugin's skills/ directory rather than its
# commands/ directory. To map a command name, use COMMAND_SKILLS below instead.
#
# Both the plugin-qualified and bare forms, since the payload may carry either
# depending on how the skill was resolved.
#
# Ordered the way the work moves: implemented, simplified, reviewed, qa-d,
# accepted.
SKILL_RULES = {
    # "implemented" is an outcome, not an invocation: /tadw:implement stops at
    # Ground when the spec is too thin, and a label applied up front would call
    # that run implemented. So it waits for <git-dir>/build-report.json, which Phase 6
    # writes and bead_label_reports.py reads.
    #
    # This was inject mode until 2026-09-08, and it landed on 41% of runs (7
    # applied, 10 owed). Two properties of Stop made that unfixable in place:
    # Stop fires whenever Claude yields rather than at completion (measured
    # start-to-first-Stop gaps of 1s, 35s and 8m), and inject mode consumes its
    # marker at that first Stop. Gate mode leaves the marker alone while its
    # artifact is absent, so an interrupted run is abandoned at the TTL instead
    # of being labeled early.
    #
    # tadw:implement is the only name. The old ones claim nothing, and the bare
    # `implement` belongs to mattpocock-skills:implement, which never writes
    # build-report.json.
    "tadw:implement": Rule("implemented", GATE, claim=True),
    "simplify": Rule("simplified", APPLY),
    "tadw:code-simplify": Rule("simplified", APPLY),
    # Three entry points earn "reviewed", and only these three: /code-review,
    # /tadw:fresh-eyes-cr, and the mattpocock-skills:code-review skill. Each is a
    # review pass over finished code.
    #
    # The language style skills (style-swift, style-frontend, style-go,
    # terraform-iac-expert, agentic-clean-code) and the per-language review
    # skills were listed here once, to catch /tadw:code-review dispatching
    # through the code-reviewer agent. That over-matched: /tadw:implement Phase 2
    # loads the same style skill as the guide to WRITE by, so a plain build labeled its
    # own unreviewed code "reviewed". A label nobody earned is worse than a label
    # a command forgot to apply, so the indirect path is gone. If
    # /tadw:code-review should label again, map it in COMMAND_SKILLS below, where
    # a command name belongs.
    #
    # mattpocock-skills:code-review is named whole, never as *:code-review. A
    # pattern would label for any plugin's skill of that name, read or not.
    "code-review": Rule("reviewed", APPLY),
    "code-review:code-review": Rule("reviewed", APPLY),
    "mattpocock-skills:code-review": Rule("reviewed", APPLY),
    "review-fresh-eyes": Rule("reviewed", APPLY),
    "tadw:review-fresh-eyes": Rule("reviewed", APPLY),
    # Both leave an artifact Stop can read, one each; the marker records which
    # skill ran, and Stop picks the reader from that.
    "qa": Rule("qa-d", GATE),
    "gstack:qa": Rule("qa-d", GATE),
    "quality-gates": Rule("qa-d", GATE),
    "tadw:quality-gates": Rule("qa-d", GATE),
    # "accepted" is the verdict pipeline B ends on, and the acceptance-verifier
    # agent that produces it is pinned to sonnet by ADR 0008 precisely because
    # nobody downstream re-checks a grade. So the grade has to reach the bead.
    #
    # This was inject mode until 2026-09-09, and it landed on 5 of 15 decided
    # runs. It failed the same way "implemented" did, for the same two reasons:
    # Stop fires whenever Claude yields rather than at completion, and inject
    # mode consumes its marker at that first yield. It waits for
    # <git-dir>/acceptance-report.json, which the agent writes and
    # bead_label_reports.py reads.
    "verify-acceptance": Rule("accepted", GATE),
    "tadw:verify-acceptance": Rule("accepted", GATE),
}

# Maps a command or explicit Codex skill name to the skill it invokes.
#
# This map exists because PreToolUse cannot see a typed slash command. It fires
# on the Skill TOOL, and typing /foo calls no tool, so without this the run
# finishes unlabeled. Worse for quality-gates and verify-acceptance, whose
# command files tell the reader to open SKILL.md directly rather than invoke the
# skill by name, making the documented path the unlabeled one.
#
# Keep this keyed on COMMAND names, the opposite of SKILL_RULES. Where the two
# differ, only the mapping below is correct.
#
# `ship` and `tadw:ship` are deliberately absent, and this is the record of that
# decision rather than an oversight. /tadw:ship CLOSES the bead, so a label
# applied at the same moment carries no information the closed state does not
# already carry. Adding an entry here would buy a label nobody reads and a marker
# Stop then has to resolve.
COMMAND_SKILLS = {
    # /tadw:implement is the only name that claims a bead. Every older name
    # claims nothing. Never map the bare `implement`: mattpocock-skills:implement
    # owns that name, and mapping it would claim a bead and drop a gate marker for
    # a skill that never writes build-report.json.
    "tadw:implement": "tadw:implement",
    "simplify": "tadw:code-simplify",
    "tadw:code-simplify": "tadw:code-simplify",
    # /tadw:code-review belongs here rather than in SKILL_RULES, because it is a
    # command name and that map takes skill names only. It dispatches through the
    # code-reviewer agent to a per-language review skill, so there is no one
    # skill to name; every path it takes is a review pass, so it resolves to the
    # same skill the other code-review spellings do and earns the same label.
    "code-review": "code-review:code-review",
    "code-review:code-review": "code-review:code-review",
    "tadw:code-review": "code-review:code-review",
    "fresh-eyes-cr": "tadw:review-fresh-eyes",
    "tadw:fresh-eyes-cr": "tadw:review-fresh-eyes",
    "review-fresh-eyes": "tadw:review-fresh-eyes",
    "tadw:review-fresh-eyes": "tadw:review-fresh-eyes",
    "qa": "gstack:qa",
    "gstack:qa": "gstack:qa",
    "quality-gates": "tadw:quality-gates",
    "tadw:quality-gates": "tadw:quality-gates",
    "verify-acceptance": "tadw:verify-acceptance",
    "tadw:verify-acceptance": "tadw:verify-acceptance",
}

# The report kind a validation skill writes.
VALIDATION_KINDS = {
    "quality-gates": "quality-gates",
    "tadw:quality-gates": "quality-gates",
    "verify-acceptance": "acceptance",
    "tadw:verify-acceptance": "acceptance",
}


@dataclass(frozen=True)
class Repo:
    """Where this repository keeps the things the hook reads and writes."""

    root: str
    common: str
    main_root: str

    @property
    def marker_dir(self) -> str:
        # Markers live inside the git common dir: never tracked, never dirty the
        # tree, and shared across worktrees.
        return str(Path(self.common) / "pending-bead-labels")

    def marker_path(self, label: str, bead_id: str) -> Path:
        return Path(self.marker_dir) / f"{label}__{bead_id}"


@dataclass(frozen=True)
class Hook:
    """The payload one event delivered: parsed, and as the bytes the claim module needs."""

    payload: dict
    text: str

    def field(self, *path: str) -> str:
        return LONE_SURROGATE.sub("\ufffd", text_at(self.payload, *path))

    @property
    def session(self) -> str:
        session = self.payload.get("session_id")
        if isinstance(session, bool) or not isinstance(session, (str, int)):
            return ""
        return str(session)

    @property
    def invocation_owner(self) -> str:
        return f"bead-label-hook session {self.session}" if self.session else "bead-label-hook"


@dataclass(frozen=True)
class Outcomes:
    """The durable log, for one event on one branch.

    Every failure path here exits 0 by design, so a skill runs whether or not its
    bead could be labeled. That is right, and it is also why a total outage is
    invisible: the only record was stderr, which nothing shows in normal use. It
    has now hidden one twice. Between the 2026-08-12 tracker cutover and the fix
    for it, every label attempt logged a failure nobody read and no bead was
    labeled. Then a full build-and-ship session on 2026-08-22 ran three labeled
    skills against an unresolvable branch and shipped the bead unlabeled, found
    afterwards by inspection rather than by anything in the session.

    So the outcome also goes somewhere a person can read later. Exiting 0 is
    unchanged; this adds visibility, not a failure mode. One tab-separated line
    per invocation that got as far as HAVING a job to do: timestamp, event,
    skill, branch, resolved id or "unresolved", action, and the hash of the copy
    of this file that wrote it. An unmapped skill writes nothing, since a hook
    correctly declining to label /adr is not an outcome and logging it would bury
    the ones that are.
    """

    common: str
    event: str
    branch: str

    def record(self, skill: str, bead: str, action: str) -> None:
        if self.common:
            append_log_line(Path(self.common) / "bead-label.log", self.line(skill, bead, action))

    def line(self, skill: str, bead: str, action: str) -> str:
        timestamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        fields = (timestamp, self.event, skill or "-", self.branch or "-", bead or "unresolved")
        return "\t".join((*fields, action)) + f"\tscript={script_hash()}\n"


@dataclass(frozen=True)
class ResolvedBead:
    """The first candidate `bd show` knew, and what it reported."""

    id: str
    record: dict

    def field(self, name: str) -> str:
        return text_at(self.record, name)

    def has_label(self, label: str) -> bool:
        labels = self.record.get("labels")
        return isinstance(labels, list) and label in labels


@dataclass(frozen=True)
class Resolution:
    """The bead, or nothing. `failure` is set when a broken install is why."""

    bead: ResolvedBead | None = None
    failure: str = ""


@dataclass(frozen=True)
class LabelRequest:
    """One skill run the hook was told about, whichever entry point saw it."""

    hook: Hook
    skill: str
    rule: Rule
    event: str
    args: str = ""
    # Text that can name the bead, such as the prompt an agent was started with.
    prose: str = ""


@dataclass(frozen=True)
class Job:
    """One skill run, in the repository it acts on, with the log it reports to."""

    request: LabelRequest
    repo: Repo
    outcomes: Outcomes

    def record(self, bead: str, action: str) -> None:
        self.outcomes.record(self.request.skill, bead, action)


@dataclass(frozen=True)
class ClaimReply:
    """What the claim module said, or an empty outcome when it said nothing readable."""

    code: int
    outcome: str
    hook_output: str = ""

    @property
    def refused(self) -> bool:
        # python3 itself exits 2 when it cannot open the module, so only an outcome
        # the module wrote counts as a refusal.
        return self.code == CLAIM_EXIT_REFUSED and self.outcome.startswith("REFUSED")


@dataclass(frozen=True)
class Invocation:
    """The marker lines that tie a validation run to one invocation, and why they may be absent."""

    lines: str = ""
    note: str = ""


@dataclass(frozen=True)
class StopRun:
    """What Stop and SubagentStop both need once there are markers to resolve."""

    repo: Repo
    outcomes: Outcomes
    git_dir: str


@dataclass(frozen=True)
class MarkerDecision:
    """One record from the Stop module."""

    action: str
    marker: str
    label: str
    bead: str
    skill: str
    remove: str
    message: str
    outcome: str
    claim_kind: str
    claim_run: str
    claim_owner: str

    @property
    def run_name(self) -> str:
        return f"{self.claim_kind} run {self.claim_run}"


def main(argv: Sequence[str]) -> int:
    # Guarded ahead of the payload read on purpose. Everything below blocks on
    # stdin, and --doctor is run from a terminal where no hook payload is coming.
    sys.stdout.reconfigure(errors="surrogateescape")
    if argv[:1] == ["--doctor"]:
        run_doctor()
        return 0
    dispatch(read_hook(sys.stdin.buffer.read()))
    return 0


def read_hook(raw: bytes) -> Hook:
    text = raw.decode("utf-8", errors="surrogateescape")
    try:
        parsed = json.loads(text)
    except ValueError:
        parsed = {}
    return Hook(parsed if isinstance(parsed, dict) else {}, text)


def dispatch(hook: Hook) -> None:
    handler = EVENT_HANDLERS.get(hook.field("hook_event_name"))
    if handler:
        handler(hook)


# ---------------------------------------------------------------------
# PreToolUse
# ---------------------------------------------------------------------


def handle_pre(hook: Hook) -> None:
    skill = hook.field("tool_input", "skill")
    if not skill:
        handle_agent_start(hook)
        return
    if skill not in SKILL_RULES:
        skill = COMMAND_SKILLS.get(skill, "")
    rule = SKILL_RULES.get(skill)
    if rule:
        run_label_flow(
            LabelRequest(hook, skill, rule, "PreToolUse", hook.field("tool_input", "args"))
        )


def handle_agent_start(hook: Hook) -> None:
    """A PreToolUse payload that names no skill: the Agent tool, or nothing we label.

    A session can start the acceptance-verifier with the Agent tool directly,
    with no Skill call and no typed command. On 2026-10-11 a grading of atlas-5fum
    returned ACCEPTED that way. No marker had been written, so Stop had nothing to
    resolve, and the label was applied by hand.

    Measured on Claude Code 2.1.296: tool_name is "Agent", and tool_input carries
    description, prompt and subagent_type. This reads subagent_type and never
    tool_name, so the tool's older name, Task, is read the same way.

    The usual path fires twice: the Skill call writes the marker, then the agent's
    start writes it again. The second write is the same file with a later time,
    and the report is written after both.

    The fresh-eyes-reviewer starts the same way. Its label is apply mode, so the
    start applies it at once and leaves no marker.
    """
    subagent_type = hook.field("tool_input", "subagent_type")
    skill = next(
        (skill for agent, skill in AGENT_START_SKILLS.items() if subagent_type.endswith(agent)),
        "",
    )
    if not skill:
        return
    run_label_flow(
        LabelRequest(
            hook,
            skill,
            SKILL_RULES[skill],
            hook.field("hook_event_name"),
            prose=hook.field("tool_input", "prompt"),
        )
    )


# ---------------------------------------------------------------------
# UserPromptSubmit
# ---------------------------------------------------------------------


def handle_prompt(hook: Hook) -> None:
    typed = TYPED_COMMAND.fullmatch(hook.field("prompt").rstrip("\n"))
    if not typed:
        return
    skill = COMMAND_SKILLS.get(typed.group(1), "")
    rule = SKILL_RULES.get(skill)
    if rule:
        run_label_flow(LabelRequest(hook, skill, rule, "UserPromptSubmit", typed.group(2)))


# ---------------------------------------------------------------------
# The shared flow
# ---------------------------------------------------------------------


def run_label_flow(request: LabelRequest) -> None:
    """The shared flow, once a skill name is known."""
    repo = open_repo()
    if repo is not None:
        run_flow_in(repo, request)


def run_flow_in(repo: Repo, request: LabelRequest) -> None:
    branch = current_branch()
    job = Job(request, repo, Outcomes(repo.common, request.event, branch))
    bead = find_bead(job, branch)

    # The claim runs ahead of the label short-circuit on purpose. A bead that
    # already carries the label can still have been reopened, and a re-run must
    # move it back to in_progress rather than return early over the top of it.
    #
    # A refusal exits before the marker is written, so a run that never started
    # leaves no pending label behind. That covers a container too: the module
    # refuses it before either bd write.
    if bead is not None and not (request.rule.claim and claim_refused(job, bead)):
        label_bead(job, bead)


def find_bead(job: Job, branch: str) -> ResolvedBead | None:
    request = job.request
    resolution = resolve_bead(job.repo, request.args, branch, request.prose)
    if resolution.bead is None:
        report_no_bead(job, branch, resolution.failure)
    return resolution.bead


def report_no_bead(job: Job, branch: str, failure: str) -> None:
    label = job.request.rule.label
    if failure:
        job.record("", f"FAILED, {failure}; wanted {label}")
        return
    log(f"no candidate resolved to a bead (branch '{branch}')")
    job.record("", f"wanted {label}, no candidate resolved to a bead")


def label_bead(job: Job, bead: ResolvedBead) -> None:
    label = job.request.rule.label
    if bead.has_label(label):
        log(f"{bead.id} already labeled {label}")
        job.record(bead.id, f"already labeled {label}")
    else:
        MODE_ACTIONS[job.request.rule.mode](job, bead)


def apply_label(job: Job, bead: ResolvedBead) -> None:
    label = job.request.rule.label
    applied = add_label(bead.id, label)
    job.record(bead.id, f"applied {label}" if applied else f"FAILED to apply {label}")


def claim_refused(job: Job, bead: ResolvedBead) -> bool:
    """Claim the bead, print any hook JSON, and return True when the claim was refused."""
    reply = claim_bead(job.request.hook, bead)
    report_claim(job, bead, reply)
    # Inject mode writes its own hook JSON to stdout, and two objects there is
    # malformed output. No claiming skill uses inject today.
    if reply.hook_output and (job.request.rule.mode != INJECT or reply.refused):
        print(reply.hook_output)
    return reply.refused


def report_claim(job: Job, bead: ResolvedBead, reply: ClaimReply) -> None:
    if reply.outcome.startswith("claimed"):
        refresh_export()
    job.record(bead.id, reply.outcome or "claim produced no outcome")


def claim_bead(hook: Hook, bead: ResolvedBead) -> ClaimReply:
    """Move the bead to in_progress as the work starts, and say what happened.

    Deliberately not a label, and deliberately not deferred. A label records what
    a run DID, so /tadw:implement's "implemented" has to wait for the run's own
    verdict. A status records what is HAPPENING, and that is known at invocation.
    Deferring it would leave the bead reading `open` for the whole run, so `bd ready` would
    go on offering work already underway.

    The decision, the two bd writes, and the hook JSON live in
    claim_bead_for_build.py beside this file. Status, assignee and issue type come
    from the resolved bead, so this costs no extra `bd show`.

    The module exits 0 when this session holds the bead or its status was left
    alone, 1 when the claim failed, and 2 when /tadw:implement must not run:
    another holder has the bead, or it is a container. A missing module is a
    failed claim, never a refusal.
    """
    module = sibling(CLAIM_MODULE)
    if not module.is_file():
        log(f"python3 or {CLAIM_MODULE} is missing; /tadw:implement runs without a claim")
        return ClaimReply(1, f"FAILED, python3 or {CLAIM_MODULE} is missing")
    arguments = [bead.id, bead.field("status"), bead.field("assignee"), bead.field("issue_type")]
    completed = run_python(module, ["claim", *arguments], stdin=hook.text)
    return read_claim_reply(completed)


def read_claim_reply(completed: subprocess.CompletedProcess[str] | None) -> ClaimReply:
    if completed is None:
        return ClaimReply(1, "")
    try:
        reply = json.loads(completed.stdout)
    except ValueError:
        return ClaimReply(completed.returncode, "")
    if not isinstance(reply, dict):
        return ClaimReply(completed.returncode, "")
    hook_output = reply.get("hook_output")
    return ClaimReply(
        completed.returncode,
        text_at(reply, "outcome"),
        json.dumps(hook_output, separators=(",", ":"), ensure_ascii=False) if hook_output else "",
    )


def leave_gate_marker(job: Job, bead: ResolvedBead) -> None:
    label = job.request.rule.label
    invocation = write_gate_marker(job, bead)
    if invocation is None:
        job.record(bead.id, f"FAILED to write a {label} marker")
        return
    log(f"pending {label} for {bead.id}; Stop will check the run's report")
    job.record(bead.id, f"pending {label}, Stop reads the report{invocation.note}")


def inject_instruction(job: Job, bead: ResolvedBead) -> None:
    label = job.request.rule.label
    leave_inject_marker(job, bead)
    print(json.dumps(inject_output(job.request, bead.id), indent=2, ensure_ascii=False))
    log(f"deferred {label} for {bead.id} to the run's verdict")
    job.record(bead.id, f"deferred {label} to the run's verdict")


def inject_output(request: LabelRequest, bead_id: str) -> dict:
    # The command in this string is for someone to run later. bd resolves its own
    # workspace, so it is one bare word with no path to quote.
    rule = request.rule
    context = (
        f"When this /{request.skill} run is complete, add the `{rule.label}` label to bead "
        f"{bead_id}, but ONLY if {rule.gate}. If it does not clear that gate, add no label and "
        f"say so. The command is: bd update {bead_id} --add-label {rule.label}"
    )
    return {"hookSpecificOutput": {"hookEventName": request.event, "additionalContext": context}}


def leave_inject_marker(job: Job, bead: ResolvedBead) -> None:
    # A marker beside gate's, and its fourth line is what tells them apart. Stop
    # cannot DECIDE an inject label, because inject mode exists exactly where there
    # is no artifact to read. What it can do is say afterwards whether the label
    # the run was asked for ever appeared. Without this a dropped inject label
    # leaves no trace at all: the instruction went to Claude, Claude did not act on
    # it, and nothing recorded a debt.
    label = job.request.rule.label
    try:
        Path(job.repo.marker_dir).mkdir(parents=True, exist_ok=True)
        job.repo.marker_path(label, bead.id).write_text(
            inject_marker_text(job.request.skill, bead.id), encoding="utf-8"
        )
    except OSError:
        log(f"could not record that {label} was asked for; Stop will not miss it")


def inject_marker_text(skill: str, bead_id: str) -> str:
    return f"{int(time.time())}\n{bead_id}\n{skill}\ninject\n"


def write_gate_marker(job: Job, bead: ResolvedBead) -> Invocation | None:
    request = job.request
    try:
        Path(job.repo.marker_dir).mkdir(parents=True, exist_ok=True)
        invocation = reserve_invocation(request, bead.id)
        job.repo.marker_path(request.rule.label, bead.id).write_text(
            gate_marker_text(request, bead.id, invocation),
            encoding="utf-8",
            errors="surrogateescape",
        )
    except OSError:
        return None
    return invocation


def gate_marker_text(request: LabelRequest, bead_id: str, invocation: Invocation) -> str:
    # The fifth line names the session that started the run. Markers are shared by
    # every worktree and session, and handle_subagent_stop must clear only the
    # marker of the run whose agent just finished. A validation run adds three
    # lines: its kind, its run ID, and its git dir.
    header = f"{int(time.time())}\n{bead_id}\n{request.skill}\ngate\n"
    return f"{header}{request.hook.session}\n{invocation.lines}"


def requested_run_id(text: str) -> str:
    """The run ID a caller passed as `--run-id <id>`, or "".

    It sits in the skill's arguments or in the prose an agent was started with.
    Outrigger passes one per cold attempt.
    """
    found = RUN_ID_ARGUMENT.search(text)
    return found.group(1) if found else ""


def reserve_invocation(request: LabelRequest, bead_id: str) -> Invocation:
    """The marker lines for a validation run: the kind, the run ID, and the git dir.

    The helper reserves the ID in <git-dir>/validation-runs/pending-<kind>.json,
    where the skill's `prepare --pending` finds it, so no process changes
    another's environment.

    Empty for any other skill, and when the helper is missing or refuses. That
    marker is a legacy one, which Stop resolves as before, and the note says why
    in the log line.
    """
    kind = VALIDATION_KINDS.get(request.skill)
    if not kind:
        return Invocation()
    git_dir = git_directory()
    if git_dir and sibling(INVOCATION_MODULE).is_file():
        return reserve_run_id(request, bead_id, kind, git_dir)
    return Invocation(note=NO_RUN_ID_NOTE)


def reserve_run_id(request: LabelRequest, bead_id: str, kind: str, git_dir: str) -> Invocation:
    arguments = reserve_arguments(request, bead_id, kind, git_dir)
    completed = run_python(sibling(INVOCATION_MODULE), arguments, merge_stderr=True)
    reserved = completed.stdout.rstrip("\n") if completed else ""
    if completed and completed.returncode == 0 and RESERVED_RUN_ID.fullmatch(reserved):
        return Invocation(f"{kind}\n{reserved}\n{git_dir}\n", f" of run {reserved}")
    log(f"could not reserve a {kind} run ID: {reserved}")
    return Invocation(note=", with no run ID because the reservation failed")


def reserve_arguments(request: LabelRequest, bead_id: str, kind: str, git_dir: str) -> list[str]:
    run_id = requested_run_id(request.args) or requested_run_id(request.prose)
    return [
        "reserve",
        *("--git-dir", git_dir, "--kind", kind, "--bead", bead_id),
        *("--owner", request.hook.invocation_owner),
        *(("--run-id", run_id) if run_id else ()),
    ]


# ---------------------------------------------------------------------
# Stop
# ---------------------------------------------------------------------


def handle_stop(hook: Hook) -> None:
    """Resolve every pending marker.

    The git dir, never the common dir, holds each report, so a worktree reads its
    own run and not a sibling's. The /qa reports are relative to the repository
    root, which open_repo made the working directory. HEAD and that root are the
    facts a version 3 report must be current against, since the module runs no
    git.
    """
    stop = prepare_stop("Stop", "*")
    if stop:
        act_on_marker_decisions(stop, stop_arguments(stop))


def stop_arguments(stop: StopRun) -> list[str]:
    head = git_output("rev-parse", "HEAD")
    facts = (".gstack/qa-reports", str(int(time.time())), head, stop.repo.root)
    return ["stop", stop.repo.marker_dir, stop.git_dir, *facts, *report_minimums()]


def report_minimums() -> list[str]:
    """The effective report minimums the tadw-hooks package read, when it started this script.

    The package reads the project and clone policies under their lock, and passes the result in
    the environment. A copied install has neither, and keeps the Stop module's own minimum.
    """
    minimums = os.environ.get(REPORT_MINIMUMS_VARIABLE, "")
    return [minimums] if minimums else []


# ---------------------------------------------------------------------
# SubagentStop
# ---------------------------------------------------------------------


def handle_subagent_stop(hook: Hook) -> None:
    """Say so when the acceptance-verifier agent finished and wrote no report.

    A session loads its agents from the plugin cache, and an agent older than
    plugin 4.3.1 writes no acceptance-report.json. handle_stop cannot tell that
    from a run still going, so it kept the marker and logged nothing until the
    TTL. On 2026-09-09 a grading of tadw-rai returned ACCEPTED that way and the
    label was applied by hand.

    Measured on Claude Code 2.1.295: this event fires in the calling session's
    directory when a subagent finishes, and never for a session killed mid-run.
    last_assistant_message arrived empty, so the verdict is not read from it.

    It applies no label. A report that did arrive is handle_stop's to read.

    Only a marker this session wrote is cleared. Measured on 2026-10-09: the
    payload carries the calling session's session_id, the same one PreToolUse and
    UserPromptSubmit carry. Without the match, one agent finishing would clear the
    marker of a run interrupted earlier, or of a run in another worktree, and log
    this cause for a run it knows nothing about. A marker with no session line
    predates that line and is left for the TTL.
    """
    if not hook.field("agent_type").endswith(ACCEPTANCE_AGENT) or not hook.session:
        return
    bead_filter = []
    if os.environ.get("TADW_HOOK_CLIENT") == "codex":
        # Codex siblings share a session ID. Verify-acceptance identifies the
        # bead in its summary, while only the saved report can earn the label.
        beads = re.findall(r"^\*\*Unit of work:\*\* (\S+) - ", hook.field("last_assistant_message"), re.M)
        if len(beads) != 1:
            return
        bead_filter = beads
    stop = prepare_stop("SubagentStop", "accepted__*")
    if stop:
        arguments = ["subagent-stop", stop.repo.marker_dir, stop.git_dir, hook.session, *bead_filter]
        act_on_marker_decisions(stop, arguments)


def prepare_stop(event: str, marker_pattern: str) -> StopRun | None:
    """What a stop event needs, or None when it has no marker to act on or cannot act."""
    repo = open_repo()
    if repo is None or not any_marker(repo.marker_dir, marker_pattern):
        return None
    outcomes = Outcomes(repo.common, event, current_branch())
    return StopRun(repo, outcomes, git_directory()) if stop_modules_present(outcomes) else None


def stop_modules_present(outcomes: Outcomes) -> bool:
    """Fail closed when either module is missing.

    No marker is decided, so none is labeled, discarded, or abandoned, and each
    waits for a repaired install. Said in the log as well as on stderr, since an
    outage that only stderr records is one nobody finds.
    """
    missing = [name for name in (STOP_MODULE, REPORTS_MODULE) if not sibling(name).is_file()]
    for name in missing:
        log(f"python3 or {name} is missing; no pending label resolves until it is installed")
        outcomes.record("", "", f"FAILED, python3 or {name} is missing; pending labels wait")
    return not missing


def any_marker(directory: str, pattern: str) -> bool:
    # Hidden files are not markers, and Path.glob would offer them.
    return any(not found.name.startswith(".") for found in Path(directory).glob(pattern))


def act_on_marker_decisions(stop: StopRun, arguments: Sequence[str]) -> None:
    """Run the Stop module and act on each marker decision it prints.

    The module decides every marker: which report it waits for, whether that
    report is newer than the marker, whose bead it names, whether it passes, and
    when a marker is past its TTL or unreadable. This function makes the tracker
    writes, logs the outcomes, and removes the markers it is told to.
    """
    completed = run_python(sibling(STOP_MODULE), arguments)
    for decision in parse_marker_decisions(completed.stdout if completed else ""):
        act_on_decision(decision, stop)


def parse_marker_decisions(output: str) -> list[MarkerDecision]:
    """Each record is eleven NUL-terminated fields, since a marker can hold any text.

    The last three name the invocation claim a consumed run report ends, and are
    empty for every other record. A truncated last record is dropped.
    """
    fields = output.split("\0")[:-1]
    records = range(0, len(fields) - STOP_RECORD_FIELDS + 1, STOP_RECORD_FIELDS)
    return [MarkerDecision(*fields[start : start + STOP_RECORD_FIELDS]) for start in records]


def act_on_decision(decision: MarkerDecision, stop: StopRun) -> None:
    if decision.message:
        log(decision.message)
    record_decision(decision, stop.outcomes)
    if decision.remove == "1":
        retire_marker(decision, stop)


def record_decision(decision: MarkerDecision, outcomes: Outcomes) -> None:
    outcome = carry_out(decision, outcomes)
    if outcome:
        outcomes.record(decision.skill, decision.bead, outcome)


def carry_out(decision: MarkerDecision, outcomes: Outcomes) -> str:
    """Do what the decision says, and return the outcome left to log."""
    if decision.action == "label" and not add_label(decision.bead, decision.label):
        return f"FAILED to apply {decision.label}"
    if decision.action == "confirm":
        resolve_inject_marker(decision, outcomes)
        return ""
    return decision.outcome


def retire_marker(decision: MarkerDecision, stop: StopRun) -> None:
    remove_file(Path(decision.marker))
    if decision.claim_run and not finish_invocation(stop.git_dir, decision):
        stop.outcomes.record(decision.skill, decision.bead, f"FAILED to finish {decision.run_name}")


def remove_file(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError as error:
        log(f"could not remove {path}: {error}")


def resolve_inject_marker(decision: MarkerDecision, outcomes: Outcomes) -> None:
    """Say whether an inject label ever landed.

    It applies nothing: the run was asked to, and either did or did not. Reading
    the bead is the only way to know, since inject mode has no artifact by
    definition.
    """
    found = bd_show(decision.bead)
    # An empty read is not the same as a missing label. bd writes its errors to
    # stderr and leaves stdout empty, so calling that "owed" would report a debt
    # that may not exist.
    if found:
        report_inject_label(decision, ResolvedBead(decision.bead, first_record(found)), outcomes)
    else:
        report_unread_bead(decision, outcomes)


def report_unread_bead(decision: MarkerDecision, outcomes: Outcomes) -> None:
    bead, label = decision.bead, decision.label
    log(f"could not read {bead} to confirm {label}")
    outcomes.record(decision.skill, bead, f"could not confirm {label}, {bead} would not read")


def report_inject_label(decision: MarkerDecision, bead: ResolvedBead, outcomes: Outcomes) -> None:
    note, action = inject_label_wording(decision.label, bead.has_label(decision.label))
    log(f"{bead.id} {note}")
    outcomes.record(decision.skill, bead.id, action)


def inject_label_wording(label: str, carried: bool) -> tuple[str, str]:
    """The stderr note and the log action for an inject label."""
    if carried:
        return f"carries {label}; the run applied it", f"confirmed {label}, the run applied it"
    return f"was owed {label} and does not carry it", f"OWED {label}, the run never applied it"


def finish_invocation(git_dir: str, decision: MarkerDecision) -> bool:
    """End the claim of a run whose report Stop just consumed.

    The next run of that kind can then claim it. Only the owner that reserved the
    run may end it; a refusal is logged, and the claim stays for its owner to
    finish or abandon.
    """
    module = sibling(INVOCATION_MODULE)
    if not module.is_file():
        log(f"{INVOCATION_MODULE} is missing; {decision.run_name} keeps its claim")
        return False
    completed = run_python(module, finish_arguments(git_dir, decision), merge_stderr=True)
    return read_finish(decision, completed)


def finish_arguments(git_dir: str, decision: MarkerDecision) -> list[str]:
    identity = ("--kind", decision.claim_kind, "--run-id", decision.claim_run)
    return ["finish", "--git-dir", git_dir, *identity, "--owner", decision.claim_owner]


def read_finish(
    decision: MarkerDecision, completed: subprocess.CompletedProcess[str] | None
) -> bool:
    result = completed.stdout.rstrip("\n") if completed else ""
    if completed is None or completed.returncode != 0:
        log(f"could not finish {decision.run_name}: {result}")
        return False
    log(result)
    return True


# ---------------------------------------------------------------------
# --doctor
# ---------------------------------------------------------------------


def run_doctor() -> None:
    """Answer the question the log answers after the fact, before the fact.

    On this branch, right now, would a labeled skill find its bead? It resolves
    and prints, and writes nothing at all: no label, no export, no marker, no log
    line. bd show is the only tracker call it makes, and that is read-only.

    Each command is put through the same COMMAND_SKILLS and SKILL_RULES the hook
    uses, so a command that has stopped mapping reports "not labeled" here rather
    than quietly diverging from a second list kept in step by hand.
    """
    repo = open_repo()
    if repo is not None:
        print_doctor_report(repo)


def print_doctor_report(repo: Repo) -> None:
    branch = current_branch()
    print_doctor_header(repo, branch)
    print_resolution(resolve_bead(repo, "", branch))


def print_resolution(resolution: Resolution) -> None:
    if resolution.bead:
        print_doctor_bead(resolution.bead)
    else:
        print_no_bead(resolution.failure)


def print_doctor_header(repo: Repo, branch: str) -> None:
    print(f"repository: {repo.root}")
    print(f"script:     {sibling(Path(__file__).name)} ({script_hash()})")
    print(f"branch:     {branch or '<none, detached HEAD>'}")


def print_doctor_bead(bead: ResolvedBead) -> None:
    print(f"bead:       {bead.id}")
    print(f"labels:     {doctor_labels(bead)}")
    print(f"status:     {bead.field('status') or '<unreadable>'}")
    print("\nWhat each labeled command would do here:")
    for command in DOCTOR_COMMANDS:
        print(f"  /{command:<18} {doctor_plan(command, bead)}")


def print_no_bead(failure: str) -> None:
    if failure:
        print(f"bead:       FAILED, {failure}.")
        print("            No bead can be resolved until that is fixed,")
    else:
        print("bead:       none. No candidate from this branch resolved to a bead,")
    print("            so every labeled skill run here would label nothing.")


def doctor_labels(bead: ResolvedBead) -> str:
    labels = bead.record.get("labels")
    return ", ".join(map(str, labels)) if isinstance(labels, list) and labels else "<none>"


def doctor_plan(command: str, bead: ResolvedBead) -> str:
    skill = COMMAND_SKILLS.get(command)
    rule = SKILL_RULES.get(skill or "")
    if rule is None:
        return f"not labeled ({skill} is unmapped)" if skill else "not labeled"
    return plan_for_rule(rule, bead)


def plan_for_rule(rule: Rule, bead: ResolvedBead) -> str:
    if bead.has_label(rule.label):
        first = "claim it if open" if rule.claim else "nothing"
        return f'{first}; {bead.id} already carries "{rule.label}"'
    claim_note = DOCTOR_CLAIM_NOTE if rule.claim else ""
    return f'{claim_note}{DOCTOR_VERB[rule.mode]} "{rule.label}"'


# ---------------------------------------------------------------------
# Bead resolution
# ---------------------------------------------------------------------


def resolve_bead(repo: Repo, args: str, branch: str, prose: str = "") -> Resolution:
    """The bead a skill run acts on.

    Bead ids here range from a bare three-character suffix to a full slug, so
    shape alone cannot tell an id from an ordinary word. Every candidate is
    verified against the tracker: the module narrows the search, and bd decides.

    The candidate list comes from bead_candidates in claim_bead_for_build.py,
    which owns the token pattern, the ordering, both filters and the probe cap. It
    is handed everything it needs and runs no command, so this function is the
    only place a candidate costs a tracker call. Three things stay here because
    they reach outside the process: the pull request lookup, the id prefixes read
    from local files, and the bd show probes.

    Each surviving candidate costs a bd show subprocess, and this hook BLOCKS
    UserPromptSubmit. Measured against fathom's tracker on 2026-08-23, one bd show
    takes 0.53s.

    A missing module offers no candidates, and neither does a module that fails
    the `candidates` call, so nothing is labeled and the skill still runs. Both
    set `failure`, so a caller can tell a broken install from a branch that names
    no bead. It stays empty when the module answered and no candidate matched.

    `prose` is text that can name the bead, such as the prompt an agent was
    started with. It is searched for ids and never for a pull request: a pull
    request is named by a bare number, and prose is full of those.
    """
    text = searchable_text(args, prose)
    if not sibling(CLAIM_MODULE).is_file():
        failure = f"python3 or {CLAIM_MODULE} is missing"
        log(f"{failure}; no bead candidates to probe")
        return Resolution(failure=failure)
    return resolve_candidates(repo, text, branch)


def searchable_text(args: str, prose: str) -> str:
    pull_request = pull_request_text(pull_request_number(args))
    return "\n".join((args, *filter(None, (prose, pull_request))))


def resolve_candidates(repo: Repo, text: str, branch: str) -> Resolution:
    arguments = ["candidates", branch, known_id_prefixes(repo.main_root)]
    completed = run_python(sibling(CLAIM_MODULE), arguments, stdin=text)
    # A module older than the subcommand prints its usage and exits nonzero.
    code = completed.returncode if completed else 1
    if code != 0:
        return failed_candidates(code)
    return Resolution(probe_candidates(completed.stdout.split("\n")))


def failed_candidates(code: int) -> Resolution:
    failure = (
        f"{CLAIM_MODULE} candidates exited {code}; the installed copy can predate the "
        "candidates subcommand, so run the installer again"
    )
    log(failure)
    return Resolution(failure=failure)


def probe_candidates(candidates: Iterable[str]) -> ResolvedBead | None:
    for candidate in candidates:
        found = bd_show(candidate) if candidate else ""
        record = first_record(found)
        bead_id = text_at(record, "id")
        if bead_id:
            return ResolvedBead(bead_id, record)
    return None


def pull_request_number(args: str) -> str:
    """The first argument that names a pull request, by number or by URL, or ""."""
    for token in re.split("[ \n]", args):
        if PULL_REQUEST_NUMBER.fullmatch(token):
            return token.replace("#", "")
        url = PULL_REQUEST_URL.search(token)
        if url:
            return url.group(1)
    return ""


def pull_request_text(number: str) -> str:
    """The title, branch, and body of a pull request, or "" when gh cannot say."""
    view_fields = "title,headRefName,body"
    completed = run_command(["gh", "pr", "view", number, "--json", view_fields]) if number else None
    view = first_record(completed.stdout) if completed else {}
    if not view:
        return ""
    head = text_at(view, "headRefName").replace("/", " ")
    return "\n".join((text_at(view, "title"), head, text_at(view, "body")))


def known_id_prefixes(main_root: str) -> str:
    """The id prefixes this repository uses, as a regex alternation, or "".

    Two sources, both local files, because the whole point is to decide without a
    tracker call: the configured `issue-prefix` in .beads/config.yaml, and the
    leading token of every id already in the tracked export. The export supplies
    the HISTORICAL prefixes the config no longer names, which fathom needs: issues
    created before its 2026-08-12 cutover carry `life-os-` and new ones carry
    `fathom-`.

    Returning "" DISABLES the filter rather than rejecting everything, so a
    repository with no export and no configured prefix behaves exactly as it did
    before this existed.

    Read from the main checkout, not the working directory: a worktree checks out
    tracked files only, so its own .beads/ carries neither file.
    """
    root = Path(main_root)
    configured = matched_groups(root / ".beads" / "config.yaml", CONFIGURED_PREFIX.match)
    exported = matched_groups(root / BEADS_FILE, EXPORTED_PREFIX.match)
    prefixes = {found.replace('"', "") for found in (*configured, *exported)}
    return "|".join(sorted(filter(ID_PREFIX.fullmatch, prefixes)))


def matched_groups(path: Path, match) -> list[str]:
    try:
        with path.open(encoding="utf-8", errors="replace") as lines:
            return [found.group(1).strip() for found in map(match, lines) if found]
    except OSError:
        return []


# ---------------------------------------------------------------------
# Shared setup
# ---------------------------------------------------------------------


def open_repo() -> Repo | None:
    """Enter the repository root, or None when the hook has nothing to do here."""
    root = git_output("rev-parse", "--show-toplevel")
    if not root or not entered(root):
        return None
    common = git_output("rev-parse", "--path-format=absolute", "--git-common-dir")
    main_root = str(Path(common).parent)
    return Repo(root, common, main_root) if has_workspace(main_root) and has_tools() else None


def entered(directory: str) -> bool:
    try:
        os.chdir(directory)
    except OSError:
        return False
    return True


def has_workspace(main_root: str) -> bool:
    # bd is the only tracker this hook supports. It takes no --db pin: it resolves
    # one workspace per repository through the git common dir, so it finds the
    # same database from a worktree as from the main checkout.
    beads_dir = Path(main_root) / ".beads"
    if not beads_dir.is_dir():
        log(f"no beads workspace under {beads_dir}")
    return beads_dir.is_dir()


def has_tools() -> bool:
    missing = next((tool for tool in ("bd", "git") if shutil.which(tool) is None), "")
    if missing:
        log(f"{missing} not on PATH")
    return not missing


def current_branch() -> str:
    return git_output("branch", "--show-current")


def add_label(bead_id: str, label: str) -> bool:
    completed = run_command(["bd", "update", bead_id, "--add-label", label])
    if completed is None or completed.returncode != 0:
        log(f"bd update {bead_id} --add-label {label} failed")
        return False
    log(f"labeled {bead_id} {label}")
    refresh_export()
    return True


def refresh_export() -> None:
    """Leave the working tree exactly as clean as it was found.

    .beads/issues.jsonl is a passive export bd never refreshes on its own, and
    committing it would carry a stale file into the diff. So this used to refresh
    it after every label. That cost landed on two other tools, both of which
    refuse to run on a dirty tree: outrigger aborts its pre-flight with "tracked
    files are modified (uncommitted changes)", and /tadw:ship Step 4 found the
    file already modified before its squash-merge and had to back it up and
    discard it. Both fired in the 2026-08-22 fathom session while this hook was
    labeling nothing at all; apply mode runs on every /simplify, /code-review and
    /tadw:fresh-eyes-cr, so a working hook would have collided on every review
    pass.

    The default flipped rather than the feature going away. Refreshing an export
    that is ALREADY modified dirties nothing further, so that case still runs. bv
    reads the bd database directly and loses nothing either way. Manifest's reader
    is unconfirmed, and TADW_BEAD_LABEL_EXPORT=1 restores the old behavior for it,
    or for anyone who genuinely needs the file fresh mid-session.
    """
    if os.environ.get("TADW_BEAD_LABEL_EXPORT") != "1" and not git_output(
        "status", "--porcelain", "--", BEADS_FILE
    ):
        log(f"left {BEADS_FILE} alone to keep the tree clean ({EXPORT_OVERRIDE} to refresh it)")
        return
    completed = run_command(["bd", "export", "-o", BEADS_FILE])
    if completed is None or completed.returncode != 0:
        log("export refresh failed; bv and Manifest will lag")


def bd_show(bead_id: str) -> str:
    completed = run_command(["bd", "show", bead_id, "--json"])
    return completed.stdout if completed else ""


def first_record(show_json: str) -> dict:
    """The bead a `bd show --json` printed, which is either an object or a list of one."""
    try:
        parsed = json.loads(show_json)
    except ValueError:
        return {}
    if isinstance(parsed, list):
        parsed = parsed[0] if parsed else {}
    return parsed if isinstance(parsed, dict) else {}


def text_at(record: dict, *path: str) -> str:
    """The string at a key path, or "" when any step of it is missing or not that shape."""
    value: object = record
    for key in path:
        value = value.get(key) if isinstance(value, dict) else None
    return value if isinstance(value, str) else ""


# ---------------------------------------------------------------------
# The log line
# ---------------------------------------------------------------------


def append_log_line(path: Path, line: str) -> None:
    try:
        with path.open("a", encoding="utf-8", errors="surrogateescape") as log_file:
            log_file.write(line)
    except OSError:
        return
    trim_log(path)


def trim_log(path: Path) -> None:
    content = read_log(path)
    if content.count(b"\n") > LOG_MAX_LINES:
        replace_log(path, last_lines(content, LOG_MAX_LINES))


def read_log(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except OSError:
        return b""


def last_lines(content: bytes, count: int) -> bytes:
    ending = b"\n" if content.endswith(b"\n") else b""
    lines = content[: len(content) - len(ending)].split(b"\n")
    return b"\n".join(lines[-count:]) + ending


def replace_log(path: Path, content: bytes) -> None:
    # Written whole and then moved, so a run interrupted mid-trim leaves the log
    # intact rather than half a file.
    trimmed = path.with_name(f"{path.name}.trimming")
    try:
        trimmed.write_bytes(content)
        trimmed.replace(path)
    except OSError:
        remove_file(trimmed)


@lru_cache(maxsize=1)
def script_hash() -> str:
    """Twelve hex characters of this file's sha256, or "unknown".

    Deployed copies drift from the source in scripts/, and a log line that does
    not say WHICH copy wrote it cannot tell a stale copy from a broken one. This
    file holds the logic, so it is the one hashed: the entry point beside it stays
    the same across every change here.

    The hash is read from the file at run time rather than stamped in at install
    time. Stamping would make every installed copy differ from its source by
    exactly the line asserting they are the same, which is the drift this exists
    to detect.
    """
    try:
        return hashlib.sha256(Path(__file__).read_bytes()).hexdigest()[:HASH_LENGTH]
    except OSError:
        return "unknown"


# ---------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------


def sibling(name: str) -> Path:
    return Path(__file__).parent / name


def log(message: str) -> None:
    print(f"[bead-label] {message}", file=sys.stderr)


def git_directory() -> str:
    return git_output("rev-parse", "--path-format=absolute", "--git-dir")


def git_output(*arguments: str) -> str:
    """Git's stdout without its final newline, or "" when the command failed."""
    completed = run_command(["git", *arguments])
    if completed is None or completed.returncode != 0:
        return ""
    return completed.stdout.rstrip("\n")


def run_python(
    module: Path, arguments: Sequence[str], stdin: str = "", merge_stderr: bool = False
) -> subprocess.CompletedProcess[str] | None:
    """Run a sibling module in its own process.

    A process rather than an import, so an installed copy older than a subcommand
    still fails the way the log can name, and a sibling that does not parse fails
    alone. Its stderr joins this hook's unless the caller wants it in the output.
    """
    argv = [sys.executable, str(module), *arguments]
    return run_process(argv, stdin, subprocess.STDOUT if merge_stderr else None)


def run_command(argv: Sequence[str]) -> subprocess.CompletedProcess[str] | None:
    """Run one fixed command, or None when its program is missing.

    Its stderr is dropped, since the caller logs the failure in its own words.
    """
    program = shutil.which(argv[0])
    if program is None:
        return None
    return run_process([program, *argv[1:]], "", subprocess.DEVNULL)


def run_process(
    argv: Sequence[str], stdin: str, stderr: int | None
) -> subprocess.CompletedProcess[str] | None:
    # Every argument is a literal, a path, or an id this hook read from git, bd or
    # the payload, and no shell is involved, so the call takes no command line.
    # Bytes that are not UTF-8 survive the trip, since a branch name can hold them.
    try:
        return subprocess.run(  # noqa: S603
            argv,
            input=stdin,
            stdout=subprocess.PIPE,
            stderr=stderr,
            encoding="utf-8",
            errors="surrogateescape",
            check=False,
        )
    except OSError:
        return None


MODE_ACTIONS = {APPLY: apply_label, GATE: leave_gate_marker, INJECT: inject_instruction}

EVENT_HANDLERS = {
    "PreToolUse": handle_pre,
    "PostToolUse": handle_agent_start,
    "UserPromptSubmit": handle_prompt,
    "Stop": handle_stop,
    "SubagentStop": handle_subagent_stop,
}


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
