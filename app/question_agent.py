"""Questions-for-the-owner tools for the assistant connector (scope "board").

Claude queues a question when it needs the owner's answer, reads his answers back, and marks
each one picked up once it has acted on it. Every change is logged in agent_actions.
Nothing here contacts anyone. See app/owner_questions.py.
"""
from datetime import datetime, timedelta

from fastapi import HTTPException
from pydantic import BaseModel, Field, model_validator
from sqlalchemy.orm import Session

from app import agent_keys, owner_questions


class QuestionAsk(BaseModel):
    question: str = Field(min_length=4, max_length=1000, description="The question, written so it makes sense on its "
                          "own, with the one fact that makes it easy to answer. Shows on his dashboard Home.")
    about: str | None = Field(default=None, max_length=120, description="What it's about in a few words, like "
                              "\"Explorer job #12\" or \"PartsTech connect\".")
    options: list[str] = Field(default_factory=list, max_length=owner_questions.MAX_OPTIONS,
                               description="Up to 4 tap-to-answer buttons, the one you'd suggest first, like "
                               "[\"Yes\", \"Not yet\"]. He can always type his own answer instead.")
    task_key: str | None = Field(default=None, max_length=64, description="The Tasks-page task this is for. The same "
                                 "question again returns the one already waiting; a new question on the same task "
                                 "replaces the older one.")


class QuestionList(BaseModel):
    answered_since: datetime | None = Field(default=None, description="Also list answers given since this ISO time. "
                                            "Blank lists only answers not yet picked up; at most 14 days back.")


class QuestionRef(BaseModel):
    question_id: int | None = Field(default=None, gt=0)
    task_key: str | None = Field(default=None, max_length=64, description="Or the task's key: the newest question on it.")

    @model_validator(mode="after")
    def _one(self):
        if not (self.question_id or (self.task_key or "").strip()):
            raise ValueError("Send question_id or task_key.")
        return self


class QuestionWithdraw(QuestionRef):
    reason: str | None = Field(default=None, max_length=200, description="Why it no longer holds, in a few words.")


def _on():
    from app.routes.imperial_tasks import enabled

    if not enabled():
        raise HTTPException(503, "The questions queue isn't turned on.")


def _actor(key) -> str:
    return f"agent:{key.id}"


def ask(db: Session, key, args: QuestionAsk) -> dict:
    _on()
    try:
        task, created = owner_questions.ask(db, _actor(key), args.question, args.about, args.options, args.task_key)
    except ValueError as exc:
        db.rollback()
        raise HTTPException(422, str(exc)) from None
    if created:
        agent_keys.record(db, key, "question_asked", "imperial_task", task.id, task.title)
        db.commit()
    return {"question": owner_questions.to_json(task), "created": created,
            "waiting_total": owner_questions.waiting_count(db),
            "note": "It shows on his dashboard Home and the Questions page. Nothing was sent to anyone."}


def list_questions(db: Session, args: QuestionList) -> dict:
    _on()
    now = owner_questions.utc_now()
    answers = owner_questions._query(db).filter(owner_questions.ImperialTask.status == owner_questions.ANSWERED,
                                                owner_questions.ImperialTask.source != owner_questions.STAFF_SOURCE) \
        .order_by(owner_questions.ImperialTask.updated_at).all()
    out = {"waiting_on_owner": [owner_questions.to_json(t, now) for t in owner_questions.waiting(db)],
           "answers_to_pick_up": [owner_questions.to_json(t, now) for t in answers]}
    if args.answered_since:
        since = max(owner_questions._aware(args.answered_since), now - timedelta(days=14))
        out["answered_since"] = [owner_questions.to_json(t, now)
                                 for t in owner_questions.recently_answered(db, since, limit=100)]
    return out


def _find(db: Session, args: QuestionRef):
    task = owner_questions.find(db, args.question_id, args.task_key)
    if task is None:
        raise HTTPException(404, "That question isn't in the queue.")
    return task


def pick_up(db: Session, key, args: QuestionRef) -> dict:
    _on()
    task = _find(db, args)
    changed = owner_questions.pick_up(db, task, _actor(key))
    if changed:
        agent_keys.record(db, key, "answer_picked_up", "imperial_task", task.id, task.title)
        db.commit()
    db.refresh(task)
    return {"question": owner_questions.to_json(task), "changed": changed}


def withdraw(db: Session, key, args: QuestionWithdraw) -> dict:
    _on()
    task = _find(db, args)
    changed = owner_questions.withdraw(db, task, _actor(key), args.reason)
    if changed:
        agent_keys.record(db, key, "question_withdrawn", "imperial_task", task.id, task.title)
        db.commit()
    db.refresh(task)
    return {"question": owner_questions.to_json(task), "changed": changed}
