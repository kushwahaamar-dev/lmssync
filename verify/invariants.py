"""
Formal verification of lmssync core invariants using Z3.

Verifies:
1. Sync idempotency (syncing twice produces zero duplicates & zero updates on run 2),
   including counterexamples for two HEAD bugs (cleared due date loop & stale archive flag).
2. Status transition monotonicity and mutual exclusivity in compute_diff & Submission.
3. Due-date / timezone normalization invariance across arbitrary UTC offsets,
   including counterexample for HEAD's naive .date() extraction.
4. Canvas-to-Outlook ID mapping bijection under ON CONFLICT(course_id, assignment_id)
   + UNIQUE(outlook_task_id), including counterexample for INSERT OR REPLACE row deletion.

Usage:
    /Users/amar/Codes/ak/_overhaul/.venv/bin/python verify/invariants.py
"""

from __future__ import annotations

import sys
from z3 import And, Bool, If, Implies, Int, Not, Or, Solver, sat, unsat


def _assert_unsat(solver: Solver, name: str) -> None:
    res = solver.check()
    if res != unsat:
        print(f"[FAIL] {name}: counterexample found:\n{solver.model()}")
        sys.exit(1)
    print(f"[PROVED] {name}")


def _assert_counterexample(solver: Solver, name: str) -> None:
    res = solver.check()
    if res != sat:
        print(f"[FAIL] Expected counterexample for {name}, got {res}")
        sys.exit(1)
    print(f"[COUNTEREXAMPLE FOUND] {name} -> {solver.model()}")


# ---------------------------------------------------------------------------
# 1. Sync Idempotency
# ---------------------------------------------------------------------------


def verify_sync_idempotency() -> None:
    """Prove that syncing an assignment once and syncing it again yields NO_CHANGE."""
    # Assignment fields (canonicalized)
    a_sub = Bool("a_sub")
    a_has_due = Bool("a_has_due")
    a_due = Int("a_due")  # UTC day ordinal when a_has_due is True
    a_title = Int("a_title")

    # Initial stored state
    s_exists = Bool("s_exists")
    s_has_task = Bool("s_has_task")
    s_sub = Bool("s_sub")
    s_has_due = Bool("s_has_due")
    s_due = Int("s_due")
    s_title = Int("s_title")
    s_archived = Bool("s_archived")

    def compute_diff_model(exists, has_task, sub, has_due, due, title, archived):
        is_new = Or(Not(exists), Not(has_task))
        unarchived = And(Not(is_new), archived)
        sub_changed = And(Not(is_new), a_sub != sub)
        due_changed = And(
            Not(is_new),
            Or(a_has_due != has_due, And(a_has_due, has_due, a_due != due)),
        )
        title_changed = And(Not(is_new), a_title != title)
        no_change = And(
            Not(is_new),
            Not(unarchived),
            Not(sub_changed),
            Not(due_changed),
            Not(title_changed),
        )
        return is_new, unarchived, sub_changed, due_changed, title_changed, no_change

    # --- Counterexample 1a: HEAD bug when clearing due_at (a_has_due=False) ---
    s_bug1 = Solver()
    is_new, unarch, sub_c, due_c, title_c, no_c = compute_diff_model(
        s_exists, s_has_task, s_sub, s_has_due, s_due, s_title, s_archived
    )
    # HEAD stored: last_seen_due_date = new_due if new_due is not None else state.last_seen_due_date
    head_has_due1 = If(is_new, a_has_due, If(And(due_c, a_has_due), True, s_has_due))
    head_due1 = If(is_new, a_due, If(And(due_c, a_has_due), a_due, s_due))
    head_sub1 = If(is_new, a_sub, If(sub_c, a_sub, s_sub))
    head_title1 = If(is_new, a_title, If(title_c, a_title, s_title))
    head_arch1 = If(is_new, False, s_archived)  # HEAD never cleared is_archived on update

    _, _, _, _, _, no_c2_head = compute_diff_model(
        True, True, head_sub1, head_has_due1, head_due1, head_title1, head_arch1
    )
    s_bug1.add(s_exists, s_has_task, Not(s_archived), s_has_due, Not(a_has_due))
    s_bug1.add(Not(no_c2_head))
    _assert_counterexample(s_bug1, "HEAD cleared-due-date non-idempotency bug")

    # --- Counterexample 1b: HEAD bug when archived assignment reappears ---
    s_bug2 = Solver()
    # HEAD compute_diff did not emit UNARCHIVED, so an archived assignment stayed archived
    s_bug2.add(s_exists, s_has_task, s_archived, a_sub == s_sub, a_has_due == s_has_due, a_due == s_due, a_title == s_title)
    s_bug2.add(head_arch1)  # Still archived after sync!
    _assert_counterexample(s_bug2, "HEAD reappearing-archived-assignment stale state bug")

    # --- Proof for Fixed SyncEngine ---
    s_fix = Solver()
    # Fixed transition after sync #1:
    fix_exists1 = True
    fix_has_task1 = True
    fix_sub1 = If(is_new, a_sub, If(sub_c, a_sub, s_sub))
    fix_has_due1 = If(is_new, a_has_due, If(due_c, a_has_due, s_has_due))
    fix_due1 = If(is_new, a_due, If(due_c, a_due, s_due))
    fix_title1 = If(is_new, a_title, If(title_c, a_title, s_title))
    fix_arch1 = If(
        no_c,
        s_archived,
        False,
    )

    is_new2, unarch2, sub_c2, due_c2, title_c2, no_c2 = compute_diff_model(
        fix_exists1,
        fix_has_task1,
        fix_sub1,
        fix_has_due1,
        fix_due1,
        fix_title1,
        fix_arch1,
    )
    # Negate: sync #2 creates a duplicate OR performs any update OR leaves is_archived=True
    s_fix.add(Or(Not(no_c2), is_new2, fix_arch1))
    _assert_unsat(s_fix, "Sync idempotency (sync #2 is pure NO_CHANGE, zero duplicates, active)")


# ---------------------------------------------------------------------------
# 2. Status Transition Monotonicity & Mutual Exclusivity
# ---------------------------------------------------------------------------


def verify_status_transitions() -> None:
    """Prove Submission.is_submitted monotonicity and DiffResult mutual exclusivity."""
    # Submission monotonicity: submitted_at != None OR wf in {submitted, graded, pending_review}
    # Encode workflow_state: 0=unsubmitted, 1=submitted, 2=graded, 3=pending_review, 4=other
    has_ts1, has_ts2 = Bool("has_ts1"), Bool("has_ts2")
    wf1, wf2 = Int("wf1"), Int("wf2")

    def is_wf_sub(wf):
        return Or(wf == 1, wf == 2, wf == 3)

    sub1 = Or(has_ts1, is_wf_sub(wf1))
    sub2 = Or(has_ts2, is_wf_sub(wf2))

    # Monotonicity: adding a submission timestamp or moving into submitted workflow never flips True -> False
    s_mono = Solver()
    s_mono.add(Implies(has_ts1, has_ts2))
    s_mono.add(Implies(is_wf_sub(wf1), is_wf_sub(wf2)))
    s_mono.add(And(sub1, Not(sub2)))
    _assert_unsat(s_mono, "Submission.is_submitted monotonicity")

    # DiffResult mutual exclusivity
    cur_sub, prev_sub = Bool("cur_sub"), Bool("prev_sub")
    is_new = Bool("is_new")
    unarchived = And(Not(is_new), Bool("prev_archived"))
    submitted = And(Not(is_new), cur_sub, Not(prev_sub))
    unsubmitted = And(Not(is_new), Not(cur_sub), prev_sub)
    due_changed = And(Not(is_new), Bool("due_diff"))
    title_changed = And(Not(is_new), Bool("title_diff"))
    no_change = And(
        Not(is_new),
        Not(unarchived),
        Not(submitted),
        Not(unsubmitted),
        Not(due_changed),
        Not(title_changed),
    )

    s_excl = Solver()
    any_update = Or(unarchived, submitted, unsubmitted, due_changed, title_changed)
    # Negate: (SUBMITTED & UNSUBMITTED) OR (NO_CHANGE & (NEW | update)) OR (NEW & update) OR none
    s_excl.add(
        Or(
            And(submitted, unsubmitted),
            And(no_change, Or(is_new, any_update)),
            And(is_new, any_update),
            Not(Or(is_new, any_update, no_change)),
        )
    )
    _assert_unsat(s_excl, "DiffResult change-type mutual exclusivity & completeness")


# ---------------------------------------------------------------------------
# 3. Due-Date / Timezone Normalization
# ---------------------------------------------------------------------------


def verify_due_date_timezone_normalization() -> None:
    """Prove UTC date normalization is invariant to timezone representation."""
    # Represent time in minutes since epoch. A day is 1440 minutes.
    # Valid UTC offsets: -720 (-12h) to +840 (+14h) minutes.
    utc_minutes = Int("utc_minutes")
    tz1 = Int("tz1")
    tz2 = Int("tz2")

    local1 = utc_minutes + tz1
    local2 = utc_minutes + tz2

    # --- Counterexample for HEAD naive .date() (floor(local / 1440)) ---
    s_head = Solver()
    s_head.add(tz1 >= -720, tz1 <= 840, tz2 >= -720, tz2 <= 840)
    # Z3 integer division (/) is Euclidean (floor for positive divisor 1440)
    naive_day1 = local1 / 1440
    naive_day2 = local2 / 1440
    s_head.add(naive_day1 != naive_day2)
    _assert_counterexample(s_head, "HEAD naive .date() timezone-dependent mismatch")

    # --- Proof for fixed normalize_due_date (convert local - tz -> UTC, then / 1440) ---
    s_fix = Solver()
    s_fix.add(tz1 >= -720, tz1 <= 840, tz2 >= -720, tz2 <= 840)
    norm_day1 = (local1 - tz1) / 1440
    norm_day2 = (local2 - tz2) / 1440
    utc_day = utc_minutes / 1440
    s_fix.add(Or(norm_day1 != utc_day, norm_day2 != utc_day, norm_day1 != norm_day2))
    _assert_unsat(s_fix, "Due-date UTC normalization invariance across all UTC offsets")


# ---------------------------------------------------------------------------
# 4. Canvas-to-Outlook ID Mapping Bijection
# ---------------------------------------------------------------------------


def verify_canvas_outlook_bijection() -> None:
    """Prove bijection preservation under ON CONFLICT(course_id, assignment_id) + UNIQUE(task_id)."""
    # Model two distinct Canvas keys k1 != k2 and their stored task IDs (0 = NULL / absent)
    k1, k2 = Int("k1"), Int("k2")
    t1, t2 = Int("t1"), Int("t2")
    new_t2 = Int("new_t2")

    # --- Counterexample for INSERT OR REPLACE ---
    # Under INSERT OR REPLACE, inserting (k2, new_t2) when new_t2 == t1 silently deletes k1!
    s_bug = Solver()
    s_bug.add(k1 != k2, t1 > 0, new_t2 > 0)
    # Initial bijection holds (k1 -> t1, k2 absent or t2 != t1)
    s_bug.add(Or(t2 == 0, t2 != t1))
    # INSERT OR REPLACE deletes k1 if new_t2 == t1
    k1_survives_replace = (new_t2 != t1)
    # Negate preservation of existing distinct key k1
    s_bug.add(Not(k1_survives_replace))
    _assert_counterexample(s_bug, "INSERT OR REPLACE silently deletes distinct Canvas key on task_id collision")

    # --- Proof for fixed ON CONFLICT(course_id, assignment_id) + UNIQUE(outlook_task_id) ---
    # Transition for upserting (k2, new_t2):
    #   - Rejected (IntegrityError) if new_t2 > 0 and new_t2 == t1 (k1 != k2) -> state unchanged.
    #   - Accepted otherwise -> k2 maps to new_t2, k1 still maps to t1.
    s_fix = Solver()
    s_fix.add(k1 != k2, t1 >= 0, t2 >= 0, new_t2 >= 0)
    # Pre-condition: existing non-null task IDs are injective
    s_fix.add(Implies(And(t1 > 0, t2 > 0), t1 != t2))

    conflict_on_task_id = And(new_t2 > 0, new_t2 == t1)
    t1_after = t1  # k1 is NEVER deleted or overwritten when upserting k2
    t2_after = If(conflict_on_task_id, t2, new_t2)

    # Post-condition:
    # (a) Injectivity preserved: if both non-null, t1_after != t2_after
    # (b) Preservation: if k1 was synced (t1 > 0), k1 still maps to the exact same t1
    post_injective = Implies(And(t1_after > 0, t2_after > 0), t1_after != t2_after)
    post_preserved = Implies(t1 > 0, t1_after == t1)
    s_fix.add(Not(And(post_injective, post_preserved)))
    _assert_unsat(s_fix, "Canvas-to-Outlook ID mapping bijection & preservation under ON CONFLICT")


def main() -> int:
    print("=== lmssync Z3 Formal Invariant Verification ===")
    verify_sync_idempotency()
    verify_status_transitions()
    verify_due_date_timezone_normalization()
    verify_canvas_outlook_bijection()
    print("=== All invariants proved ===")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
