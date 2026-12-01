import uuid
from datetime import UTC, datetime

from sqlalchemy import delete, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.models.ai_lesson import AiLesson
from app.models.enums import AiLessonKind

# Teto de lições guardadas por site numa conta: as de pior placar saem primeiro
MAX_PER_HOST = 60


class AiLessonRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def list_for_host(self, owner_id: uuid.UUID, host: str) -> list[AiLesson]:
        # O placar muda por instruções diretas no banco (add_result): relê em vez de confiar
        # na cópia que a sessão já carregou
        return list(
            self.session.scalars(
                select(AiLesson)
                .where(AiLesson.owner_id == owner_id, AiLesson.host == host)
                .execution_options(populate_existing=True)
            )
        )

    def list_owned(self, owner_id: uuid.UUID, limit: int, offset: int) -> list[AiLesson]:
        return list(
            self.session.scalars(
                select(AiLesson)
                .where(AiLesson.owner_id == owner_id)
                .order_by(AiLesson.host, AiLesson.updated_at.desc())
                .limit(limit)
                .offset(offset)
            )
        )

    def get_owned(self, lesson_id: uuid.UUID, owner_id: uuid.UUID) -> AiLesson | None:
        return self.session.scalar(
            select(AiLesson).where(AiLesson.id == lesson_id, AiLesson.owner_id == owner_id)
        )

    def get_by_key(
        self, owner_id: uuid.UUID, host: str, kind: AiLessonKind, key: str
    ) -> AiLesson | None:
        return self.session.scalar(
            select(AiLesson)
            .where(
                AiLesson.owner_id == owner_id,
                AiLesson.host == host,
                AiLesson.kind == kind,
                AiLesson.key == key,
            )
            .execution_options(populate_existing=True)
        )

    def add_result(
        self,
        *,
        owner_id: uuid.UUID,
        host: str,
        kind: AiLessonKind,
        key: str,
        text: str,
        success: bool,
        answer: str | None = None,
        flow_id: uuid.UUID | None = None,
    ) -> None:
        """Cria a lição ou soma um resultado no placar, numa instrução só: dois workers somando
        ao mesmo tempo não perdem nenhum resultado."""
        values = {
            "id": uuid.uuid4(),
            "owner_id": owner_id,
            "host": host,
            "kind": kind.value,
            "key": key,
            "text": text,
            "answer": answer,
            "successes": int(success),
            "failures": int(not success),
            "confirmed": False,
            "flow_id": flow_id,
        }
        table = AiLesson.__table__
        statement = insert(table).values(**values)
        changes = {
            "text": statement.excluded.text,
            "successes": table.c.successes + int(success),
            "failures": table.c.failures + int(not success),
            "updated_at": datetime.now(UTC),
        }
        if flow_id is not None:
            changes["flow_id"] = flow_id
        self.session.execute(
            statement.on_conflict_do_update(
                constraint="uq_ai_lessons_owner_host_kind_key", set_=changes
            )
        )

    def replace_answer(self, lesson: AiLesson, answer: str, text: str) -> None:
        """A pessoa mudou de ideia: a resposta nova começa o placar do zero."""
        lesson.answer = answer
        lesson.text = text
        lesson.successes = 1
        lesson.failures = 0

    def add_failures(self, lesson_ids: list[uuid.UUID]) -> None:
        if lesson_ids:
            self.session.execute(
                update(AiLesson)
                .where(AiLesson.id.in_(lesson_ids))
                .values(failures=AiLesson.failures + 1)
            )

    def mark_used(self, lesson_ids: list[uuid.UUID]) -> None:
        if lesson_ids:
            self.session.execute(
                update(AiLesson)
                .where(AiLesson.id.in_(lesson_ids))
                .values(last_used_at=datetime.now(UTC))
            )

    def confirm_flow(self, flow_id: uuid.UUID) -> None:
        self.session.execute(
            update(AiLesson).where(AiLesson.flow_id == flow_id).values(confirmed=True)
        )

    def add_flow_result(self, flow_id: uuid.UUID, success: bool) -> None:
        column = AiLesson.successes if success else AiLesson.failures
        self.session.execute(
            update(AiLesson).where(AiLesson.flow_id == flow_id).values({column: column + 1})
        )

    def trim_host(self, owner_id: uuid.UUID, host: str) -> None:
        """Mantém o site com no máximo MAX_PER_HOST lições, tirando as de pior placar."""
        keep = (
            select(AiLesson.id)
            .where(AiLesson.owner_id == owner_id, AiLesson.host == host)
            .order_by(
                AiLesson.confirmed.desc(),
                (AiLesson.successes - AiLesson.failures).desc(),
                AiLesson.updated_at.desc(),
            )
            .limit(MAX_PER_HOST)
        )
        self.session.execute(
            delete(AiLesson).where(
                AiLesson.owner_id == owner_id, AiLesson.host == host, AiLesson.id.not_in(keep)
            )
        )

    def delete(self, lesson: AiLesson) -> None:
        self.session.delete(lesson)
