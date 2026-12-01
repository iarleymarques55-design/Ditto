import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from app.models.enums import AiLessonKind


class AiLessonResponse(BaseModel):
    model_config = ConfigDict(
        from_attributes=True,
        json_schema_extra={
            "examples": [
                {
                    "id": "0b6f8a3e-2c1d-4f5e-9a7b-1c2d3e4f5a6b",
                    "host": "calendar.google.com",
                    "kind": "path",
                    "text": '"Criar evento": clicar "Criar" → digitar em "Adicionar título" '
                    '→ clicar "Salvar"',
                    "successes": 3,
                    "failures": 0,
                    "confirmed": True,
                    "updated_at": "2026-11-27T12:00:00Z",
                }
            ]
        },
    )

    id: uuid.UUID = Field(description="Identificador do aprendizado.")
    host: str = Field(description="O site em que a IA aprendeu.")
    kind: AiLessonKind = Field(
        description="`path` (caminho que deu certo), `dead_end` (botão que não faz nada) ou "
        "`answer` (resposta que você já deu)."
    )
    text: str = Field(description="O que a IA lê nos próximos pedidos neste site.")
    successes: int = Field(description="Quantas vezes deu certo.")
    failures: int = Field(description="Quantas vezes deu errado.")
    confirmed: bool = Field(description="Você aprovou na revisão a tarefa que nasceu dele.")
    updated_at: datetime = Field(description="Última vez que o placar mudou.")
