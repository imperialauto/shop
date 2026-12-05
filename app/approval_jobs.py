"""Jobs on an estimate: lines whose description starts "[Job name] " belong to that job.

The customer approves or declines a job as a whole (its parts, labor and supplies together), never one
part or one labor line on its own. Lines without a "[...]" prefix are answered one by one, as before."""
import re

JOB = re.compile(r"^\s*\[([^\[\]]{1,60})\]\s*")


def job_of(description: str | None) -> str | None:
    match = JOB.match(description or "")
    return " ".join(match.group(1).split()) if match else None


def display(description: str | None) -> str:
    """The description as the customer reads it: the job name is shown once as the job's heading."""
    return JOB.sub("", description or "", count=1)


def groups(lines, no_charge_ids=frozenset()) -> list[dict]:
    """[{"name": "Air ride delete", "key": 202, "ids": [202, 241, 242], "charged_ids": [...], "total": 742.94}, ...]

    Only the lines given (the ones waiting on the customer) are grouped. "key" is the first charged line's id
    and names the job's one Approve or Decline choice on the form. A job of only no-charge lines has key None:
    there is nothing to decide, so it is recorded as approved like any other no-charge line."""
    found: dict[str, dict] = {}
    for li in lines:
        name = job_of(li.description)
        if not name:
            continue
        g = found.setdefault(name.casefold(), {"name": name, "key": None, "ids": [], "charged_ids": [], "total": 0.0})
        g["ids"].append(li.id)
        if li.id not in no_charge_ids:
            g["charged_ids"].append(li.id)
            g["key"] = g["key"] or li.id
            g["total"] = round(g["total"] + (li.total or 0), 2)
    return list(found.values())


def decisions(lines, form, no_charge_ids=frozenset()) -> dict:
    """One decision per line. A job's lines all take the job's answer; the server never takes a
    per-line answer for a line that belongs to a job, so a job can't be split however the form is sent."""
    jobs = groups(lines, no_charge_ids)
    job_of_line = {i: g for g in jobs for i in g["ids"]}
    out = {}
    for li in lines:
        g = job_of_line.get(li.id)
        if g is not None and g["key"] is not None:
            out[li.id] = form.get(f"job_{g['key']}")
        elif li.id in no_charge_ids or g is not None:
            out[li.id] = "approved"
        else:
            out[li.id] = form.get(f"line_{li.id}")
    return out
