import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, IdTimestampMixin, enum_column
from app.models.enums import AiLessonKind


class AiLesson(IdTimestampMixin, Base):
    """O que o Criar com IA aprendeu numa conta, num site: caminhos que deram certo, botões que
    não fazem nada e respostas que a pessoa já deu. Cada conta só aprende com as próprias tarefas.

    Uma lição só é mostrada à IA enquanto deu mais certo do que errado: o placar é o que impede
    o aprendizado de piorar o resultado."""

    __tablename__ = "ai_lessons"
    __table_args__ = (
        UniqueConstraint(
            "owner_id", "host", "kind", "key", name="uq_ai_lessons_owner_host_kind_key"
        ),
    )

    owner_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    host: Mapped[str] = mapped_column(String(255))
    kind: Mapped[AiLessonKind] = mapped_column(enum_column(AiLessonKind))
    # Impressão digital do conteúdo (sha256): o mesmo caminho, de pedidos diferentes, soma no
    # mesmo placar
    key: Mapped[str] = mapped_column(String(64))
    # A frase que a IA lê, já sem valores digitados
    text: Mapped[str] = mapped_column(String(400))
    # Só nas respostas: o que a pessoa respondeu, para usar de novo sem perguntar
    answer: Mapped[str | None] = mapped_column(String(300))
    successes: Mapped[int] = mapped_column(Integer, default=0)
    failures: Mapped[int] = mapped_column(Integer, default=0)
    # A pessoa aprovou na revisão a tarefa que nasceu deste caminho
    confirmed: Mapped[bool] = mapped_column(Boolean, default=False)
    # A tarefa criada pelo caminho: as execuções dela também contam no placar
    flow_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("flows.id", ondelete="SET NULL"), index=True
    )
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
