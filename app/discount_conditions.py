"""When a shop discount counts: discounts that depend on the customer's answer to a job.

A discount line can depend on jobs ("[Job name] ..." lines, approved or declined whole):
- A discount inside a job ("[Oil pan gasket] Labor discount ...") counts only once that job is approved.
- A discount that says "if you approve" counts only once the jobs it names after those words are approved:
  "Bundle discount if you approve all of: Air ride delete, Oil pan gasket, Shift cable" needs all three;
  "... if you approve any of: ..." (or "either", "one", "at least one") needs one of them.
Both can be on one line: "[Front wheel bearings] Labor discount if you approve any of: ..." needs the
wheel bearing job and one of the others.

A discount that depends on nothing counts as it always has (an inspection credit, a referral).
Found Dec 6 on Michaela's link: "Approved so far" counted the discounts of jobs still waiting on her.
"""
import re

from app import approval_jobs, money_rules

IF_APPROVE = re.compile(r"\bif\s+(?:you\s+)?approve(?:d)?\b(.*)$", re.I | re.S)
ANY = re.compile(r"\b(?:any|either|one|at\s+least\s+one)\b", re.I)

MET, WAITING, FAILED = "met", "waiting", "failed"


def _charged(li) -> bool:
    return not money_rules.is_shop_credit(li) and not money_rules.no_charge(li)


def job_states(ro) -> dict:
    """{"oil pan gasket": "approved" | "pending" | "declined"} for each job on the estimate, by its lines
    that charge something. A job is answered whole, so any waiting line means the job is waiting."""
    found: dict[str, list] = {}
    for li in ro.line_items:
        name = approval_jobs.job_of(li.description)
        if not name or not _charged(li):
            continue
        found.setdefault(name.casefold(), []).append(li.approval)
    out = {}
    for key, answers in found.items():
        if "pending" in answers:
            out[key] = "pending"
        elif "approved" in answers:
            out[key] = "approved"
        else:
            out[key] = "declined"
    return out


def job_names(ro) -> list[str]:
    seen, out = set(), []
    for li in ro.line_items:
        name = approval_jobs.job_of(li.description)
        if name and _charged(li) and name.casefold() not in seen:
            seen.add(name.casefold())
            out.append(name)
    return out


def clauses(li, names) -> list[dict]:
    """[{"mode": "all" | "any", "jobs": ["Oil pan gasket", ...]}, ...]: what the discount waits on. [] = nothing."""
    if not money_rules.is_shop_credit(li):
        return []
    out = []
    own = approval_jobs.job_of(li.description)
    if own and own.casefold() in {n.casefold() for n in names}:
        out.append({"mode": "all", "jobs": [own]})
    match = IF_APPROVE.search(approval_jobs.display(li.description))
    if match:
        tail = match.group(1).casefold()
        named = [n for n in names if n.casefold() in tail and (not own or n.casefold() != own.casefold())]
        if named:
            out.append({"mode": "any" if ANY.search(match.group(1)) else "all", "jobs": named})
    return out


def _clause_state(clause, states) -> str:
    answers = [states.get(n.casefold(), "declined") for n in clause["jobs"]]
    if clause["mode"] == "any":
        if "approved" in answers:
            return MET
        return WAITING if "pending" in answers else FAILED
    if "declined" in answers:
        return FAILED
    return WAITING if "pending" in answers else MET


def state(li, ro, states=None, names=None) -> str:
    """met (counts now), waiting (counts once the customer approves what it names) or failed (can't count)."""
    names = job_names(ro) if names is None else names
    states = job_states(ro) if states is None else states
    found = [_clause_state(c, states) for c in clauses(li, names)]
    if FAILED in found:
        return FAILED
    return WAITING if WAITING in found else MET


def split(ro, credits) -> dict:
    """{"met": [...], "waiting": [...], "failed": [...]} of the given discount lines."""
    names, states = job_names(ro), job_states(ro)
    out = {MET: [], WAITING: [], FAILED: []}
    for li in credits:
        out[state(li, ro, states, names)].append(li)
    return out


def follow_decisions(ro) -> None:
    """After the customer answers: a shop discount whose jobs they declined is declined with them, so the
    bill never keeps money off for work they turned down. Caller commits."""
    from datetime import datetime, timezone
    names, states = job_names(ro), job_states(ro)
    now = datetime.now(timezone.utc)
    for li in ro.line_items:
        if (money_rules.is_shop_credit(li) and li.approval == "approved"
                and state(li, ro, states, names) == FAILED):
            li.approval, li.decided_at = "declined", now


def for_page(ro, pending) -> list[dict]:
    """What the approval page's running total needs to count each discount that depends on a job:
    [{"id": 257, "amount": -135.0, "clauses": [{"mode": "any", "jobs": [{"field": "job_202"} | {"state": "approved"}]}]}].
    A job still waiting is named by its form field, so the total follows the customer's choices."""
    names, states = job_names(ro), job_states(ro)
    fields = {g["name"].casefold(): f"job_{g['key']}" for g in approval_jobs.groups(
        pending, {li.id for li in pending if money_rules.no_charge(li)}) if g["key"] is not None}
    out = []
    for li in ro.line_items:
        if not money_rules.is_shop_credit(li) or li.approval == "declined":
            continue
        found = clauses(li, names)
        if not found:
            continue
        out.append({"id": li.id, "amount": round(li.total or 0, 2), "clauses": [
            {"mode": c["mode"], "jobs": [
                {"field": fields[n.casefold()]} if states.get(n.casefold()) == "pending" and n.casefold() in fields
                else {"state": states.get(n.casefold(), "declined")} for n in c["jobs"]]}
            for c in found]})
    return out
