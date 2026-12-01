"""O aprendizado do Criar com IA. A cada pedido, o Ditto anota o que funcionou e o que não
funcionou naquele site, e mostra à IA no pedido seguinte.

Para nunca piorar:
- cada conta só aprende com as próprias tarefas, e cada site com o que aconteceu nele;
- toda lição tem placar. Ela só volta para a IA enquanto deu mais certo do que errado, e uma
  lição que atrapalhou some sozinha;
- só pedidos que terminaram contam como acerto, e só erros da própria IA contam como erro (falta
  de resposta da IA, aba fechada ou pessoa que cancelou não contam);
- a revisão da pessoa e as execuções da tarefa criada valem mais que a opinião da IA;
- o que vai para a IA tem teto de tamanho: aprender não pode encarecer cada passo.
"""

import hashlib
import re
import uuid
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy.orm import Session

from app.core.exceptions import NotFoundError
from app.models.ai_lesson import AiLesson
from app.models.enums import AiLessonKind, StepAction
from app.repositories.ai_lesson_repository import AiLessonRepository
from app.schemas.ai_lesson import AiLessonResponse
from app.services.sanitizer import mask_personal_data

MAX_HINTS_PER_KIND = 3
MAX_HINTS_CHARS = 1200
MAX_NAME_CHARS = 40
MAX_LESSON_CHARS = 400
# Um botão só vira "não use" depois de não fazer nada duas vezes
DEAD_END_MIN_FAILURES = 2
# Uma resposta só é repetida sem perguntar quando a pessoa já deu a mesma duas vezes
AUTO_ANSWER_MIN_TIMES = 2
# Duas dúvidas são a mesma quando dividem quase todas as palavras
SAME_QUESTION = 0.6
MAX_LISTED = 100

_WORD = re.compile(r"\w+")
_STOPWORDS = {
    "a", "o", "as", "os", "de", "da", "do", "das", "dos", "e", "em", "no", "na", "nos", "nas",
    "um", "uma", "para", "por", "com", "que", "qual", "quais", "se", "ou", "eu", "voce", "você",
}  # fmt: skip


def host_of(url: str) -> str:
    return (urlsplit(url).hostname or "").lower()


def _words(text: str) -> set[str]:
    return {word for word in _WORD.findall(text.casefold()) if word not in _STOPWORDS}


def _similarity(first: str, second: str) -> float:
    a, b = _words(first), _words(second)
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def _key(*parts: str) -> str:
    joined = "\n".join(" ".join(part.casefold().split()) for part in parts)
    return hashlib.sha256(joined.encode()).hexdigest()


def _clip(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _target_name(target: dict[str, Any]) -> str:
    for field in ("text", "label", "placeholder", "name", "role"):
        if target.get(field):
            return _clip(str(target[field]), MAX_NAME_CHARS)
    return "elemento"


def _step_part(step: dict[str, Any]) -> str | None:
    """O passo sem o valor digitado: o caminho ensina onde clicar, não o que escrever."""
    action = step.get("action")
    if step.get("spreadsheet_cell"):
        return "escrever as células na planilha"
    name = _target_name(step.get("target") or {})
    if action == StepAction.CLICK:
        return f'clicar "{name}"'
    if action == StepAction.FILL:
        return f'digitar em "{name}"'
    if action == StepAction.SELECT:
        return f'escolher em "{name}"'
    if action == StepAction.CHECK:
        return f'marcar "{name}"'
    if action == StepAction.PRESS:
        return f'apertar {step.get("value") or "Enter"} em "{name}"'
    if action == StepAction.CAPTURE:
        return f'guardar "{_clip(str(step.get("capture_name") or "dado"), MAX_NAME_CHARS)}"'
    return None


def path_parts(steps: list[dict[str, Any]]) -> list[str]:
    parts: list[str] = []
    for step in steps:
        part = _step_part(step)
        if part and (not parts or parts[-1] != part):
            parts.append(part)
    return parts


def _path_text(task_name: str, parts: list[str]) -> str:
    body = " → ".join(parts)
    head = f'"{_clip(task_name, 60)}": '
    room = MAX_LESSON_CHARS - len(head)
    if len(body) > room and len(parts) > 2:
        # O começo e o fim dizem mais que o meio
        body = f"{parts[0]} → … → {' → '.join(parts[-2:])}"
    return mask_personal_data(_clip(head + body, MAX_LESSON_CHARS))


_ANSWER_MARK = " → "


def _question_of(lesson: AiLesson) -> str:
    """Só a pergunta: a resposta, se entrasse na comparação, separaria perguntas iguais."""
    return lesson.text.split(_ANSWER_MARK, 1)[0].strip('"')


def _healthy(lesson: AiLesson) -> bool:
    """Deu mais certo do que errado."""
    if lesson.kind == AiLessonKind.DEAD_END:
        return lesson.failures >= DEAD_END_MIN_FAILURES and lesson.successes == 0
    return (lesson.confirmed or lesson.successes >= 1) and lesson.failures < lesson.successes


class DraftLearning:
    """O aprendizado durante um pedido: o que mostrar à IA e o que anotar no fim."""

    def __init__(self, session: Session, owner_id: uuid.UUID, start_url: str, prompt: str) -> None:
        self.session = session
        self.lessons = AiLessonRepository(session)
        self.owner_id = owner_id
        self.host = host_of(start_url)
        self.prompt = prompt
        # Lições que a IA viu ou que o Ditto usou: se a IA errar, elas perdem ponto
        self.used: set[uuid.UUID] = set()

    def hints(self) -> list[str]:
        """As melhores lições deste site, em frases curtas para a IA."""
        if not self.host:
            return []
        healthy = [
            item for item in self.lessons.list_for_host(self.owner_id, self.host) if _healthy(item)
        ]

        def rank(lesson: AiLesson) -> tuple:
            return (
                lesson.confirmed,
                _similarity(self.prompt, lesson.text),
                lesson.successes - lesson.failures,
                lesson.updated_at,
            )

        chosen: list[tuple[AiLesson, str]] = []
        for kind in (AiLessonKind.PATH, AiLessonKind.ANSWER, AiLessonKind.DEAD_END):
            best = sorted((item for item in healthy if item.kind == kind), key=rank, reverse=True)
            chosen += [(lesson, self._hint(lesson)) for lesson in best[:MAX_HINTS_PER_KIND]]

        hints: list[str] = []
        room = MAX_HINTS_CHARS
        for lesson, hint in chosen:
            if len(hint) > room:
                continue
            hints.append(hint)
            room -= len(hint)
            if lesson.kind != AiLessonKind.DEAD_END:
                self.used.add(lesson.id)
        self.lessons.mark_used(list(self.used))
        return hints

    @staticmethod
    def _hint(lesson: AiLesson) -> str:
        if lesson.kind == AiLessonKind.PATH:
            approved = " (aprovado pela pessoa)" if lesson.confirmed else ""
            return f"Caminho que já deu certo{approved}: {lesson.text}"
        if lesson.kind == AiLessonKind.ANSWER:
            return f"Preferência da pessoa: {lesson.text}"
        return lesson.text

    # ---------- respostas ----------

    def _similar_answer(self, question: str) -> AiLesson | None:
        candidates = [
            (_similarity(question, _question_of(lesson)), lesson)
            for lesson in self.lessons.list_for_host(self.owner_id, self.host)
            if lesson.kind == AiLessonKind.ANSWER
        ]
        score, lesson = max(candidates, key=lambda item: item[0], default=(0.0, None))
        return lesson if score >= SAME_QUESTION else None

    def known_answer(self, question: str) -> str | None:
        """A resposta que a pessoa já deu do mesmo jeito em pedidos anteriores, e que nunca
        levou a um erro: o Ditto usa de novo em vez de perguntar."""
        if not self.host:
            return None
        lesson = self._similar_answer(question)
        if (
            lesson is None
            or lesson.answer is None
            or lesson.successes < AUTO_ANSWER_MIN_TIMES
            or lesson.failures
        ):
            return None
        self.used.add(lesson.id)
        return lesson.answer

    def remember_answer(self, question: str, answer: str) -> None:
        if not self.host or not answer.strip():
            return
        answer = _clip(answer, 300)
        text = _clip(
            f'"{_clip(question, 200)}"{_ANSWER_MARK}"{_clip(answer, 120)}"', MAX_LESSON_CHARS
        )
        lesson = self._similar_answer(question)
        if lesson is not None and (lesson.answer or "").casefold() != answer.casefold():
            self.lessons.replace_answer(lesson, answer, text)
            return
        key = lesson.key if lesson is not None else _key(question)
        self.lessons.add_result(
            owner_id=self.owner_id,
            host=self.host,
            kind=AiLessonKind.ANSWER,
            key=key,
            text=text,
            answer=answer,
            success=True,
        )

    # ---------- cliques ----------

    def click_result(self, url: str, name: str, changed: bool) -> None:
        """Um botão que não muda nada, duas vezes, vira aviso para a IA. Se um dia funcionar,
        o aviso some."""
        host = host_of(url)
        if not host or not name.strip():
            return
        name = _clip(name, MAX_NAME_CHARS)
        key = _key(name)
        if changed:
            # Só mexe no placar de quem já foi anotado como morto
            if self.lessons.get_by_key(self.owner_id, host, AiLessonKind.DEAD_END, key) is None:
                return
        self.lessons.add_result(
            owner_id=self.owner_id,
            host=host,
            kind=AiLessonKind.DEAD_END,
            key=key,
            text=f'Clicar em "{name}" não mudou nada na tela. Procure outro caminho.',
            success=changed,
        )

    # ---------- fim do pedido ----------

    def succeeded(self, steps: list[dict[str, Any]], task_name: str, flow_id: uuid.UUID) -> None:
        parts = path_parts(steps)
        if self.host and parts:
            self.lessons.add_result(
                owner_id=self.owner_id,
                host=self.host,
                kind=AiLessonKind.PATH,
                key=_key(*parts),
                text=_path_text(task_name, parts),
                success=True,
                flow_id=flow_id,
            )
        self._trim()

    def failed(self) -> None:
        """A IA errou: o que ela viu de lição perde um ponto."""
        self.lessons.add_failures(list(self.used))
        self._trim()

    def _trim(self) -> None:
        if self.host:
            self.lessons.trim_host(self.owner_id, self.host)


def record_flow_confirmed(session: Session, flow_id: uuid.UUID) -> None:
    """A pessoa aprovou na revisão a tarefa criada pela IA: o caminho dela vira referência."""
    AiLessonRepository(session).confirm_flow(flow_id)


def record_flow_run(session: Session, flow_id: uuid.UUID, success: bool) -> None:
    """Cada execução da tarefa criada pela IA conta no placar do caminho que a criou."""
    AiLessonRepository(session).add_flow_result(flow_id, success)


class AiLessonService:
    """O que a IA aprendeu, para a pessoa conferir e apagar o que não quiser."""

    def __init__(self, session: Session) -> None:
        self.session = session
        self.lessons = AiLessonRepository(session)

    def list(self, owner_id: uuid.UUID, limit: int, offset: int) -> list[AiLessonResponse]:
        return [
            AiLessonResponse.model_validate(lesson)
            for lesson in self.lessons.list_owned(owner_id, min(limit, MAX_LISTED), offset)
        ]

    def delete(self, lesson_id: uuid.UUID, owner_id: uuid.UUID) -> None:
        lesson = self.lessons.get_owned(lesson_id, owner_id)
        if lesson is None:
            raise NotFoundError("Este aprendizado não foi encontrado.")
        self.lessons.delete(lesson)
        self.session.commit()
