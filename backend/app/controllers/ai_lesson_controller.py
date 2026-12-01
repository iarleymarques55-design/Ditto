import uuid
from typing import Annotated

from fastapi import APIRouter, Path, Query, status

from app.controllers.dependencies import (
    NOT_FOUND_RESPONSE,
    UNAUTHORIZED_RESPONSE,
    CurrentUser,
    DbSession,
)
from app.schemas.ai_lesson import AiLessonResponse
from app.services.ai_lesson_service import MAX_LISTED, AiLessonService

router = APIRouter(
    prefix="/ai-lessons", tags=["Aprendizado da IA"], responses=UNAUTHORIZED_RESPONSE
)

LessonId = Annotated[uuid.UUID, Path(description="Identificador do aprendizado.")]


@router.get(
    "",
    response_model=list[AiLessonResponse],
    summary="Ver o que a IA aprendeu",
    description=(
        "Caminhos que deram certo, botões que não fazem nada e respostas que você já deu, "
        "por site. Só a sua conta usa estes aprendizados."
    ),
)
def list_lessons(
    user: CurrentUser,
    session: DbSession,
    limit: Annotated[
        int, Query(ge=1, le=MAX_LISTED, description="Quantos aprendizados devolver.")
    ] = 50,
    offset: Annotated[int, Query(ge=0, description="Quantos pular, para paginar.")] = 0,
) -> list[AiLessonResponse]:
    return AiLessonService(session).list(user.id, limit, offset)


@router.delete(
    "/{lesson_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Esquecer um aprendizado",
    description="A IA deixa de usar este aprendizado nos próximos pedidos.",
    responses=NOT_FOUND_RESPONSE,
)
def delete_lesson(lesson_id: LessonId, user: CurrentUser, session: DbSession) -> None:
    AiLessonService(session).delete(lesson_id, user.id)
