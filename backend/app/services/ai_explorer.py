"""Worker: a IA monta uma tarefa no Chrome da pessoa, um passo por vez, a partir de um pedido
escrito. O resultado é uma gravação comum, que segue para análise e revisão como as da extensão.

As travas não dependem da IA: senha nunca é digitada, botão que parece não ter volta, valor
que não veio do pedido e domínio novo só passam com a resposta da pessoa no painel."""

import logging
import re
import time
import uuid
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

from playwright.sync_api import Browser, Download, Locator, Page
from playwright.sync_api import Error as PlaywrightError
from pydantic import ValidationError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.ai_draft import AiDraft
from app.models.enums import AiDraftStatus, StepAction
from app.repositories.ai_draft_repository import OPEN_STATUSES, AiDraftRepository
from app.schemas.flow import RecordedStep, RecordingCreate
from app.services import sanitizer
from app.services.ai_lesson_service import DraftLearning
from app.services.engine import capture, postcondition, text_input
from app.services.engine.browser import ItemTabs, goto_after_unblock, host_matches
from app.services.engine.llm_explorer import ExplorerDecision, LlmExplorer
from app.services.engine.safety import authorized_by_request, looks_irreversible
from app.services.engine.screen_data import PageReading, ScreenData, read_page
from app.services.engine.snapshot import PageElement, frame_locator_for
from app.services.flow_service import FlowService
from app.services.run_lifecycle import HEARTBEAT_SECONDS
from app.services.templating import slugify

logger = logging.getLogger(__name__)

_POLL_MS = 150
_QUIET_SECONDS = 0.5
_SETTLE_MAX_SECONDS = 4
_DOWNLOAD_WAIT_SECONDS = 3
_ANSWER_POLL_SECONDS = 1.0
_MAX_LLM_FAILURES = 3
_MAX_EVENTS = 300
_ALLOWED_KEYS = {"Enter", "Tab", "Escape"}
_TYPING_DELAY_MS = 10
_PREVIEW_CELLS = 6
# Perguntas que a própria IA decide fazer. Login, CAPTCHA, clique sem volta e site novo não contam
_MAX_AI_QUESTIONS = 2
# Tela sem nada costuma estar carregando: o Ditto espera sozinho em vez de perguntar
_EMPTY_SCREEN_RETRIES = 4
_EMPTY_SCREEN_WAIT_MS = 1500
# Valor curto ("Sim", "10") aparece em qualquer tela por acaso: só a partir daqui conta como copiado
_MIN_COPIED_CHARS = 4
# A pessoa deixou os valores com a IA ("dados de exemplo", "escolha do seu jeito")
_FREE_CHOICE = re.compile(
    r"\b(exemplos?|fict[ií]ci[oa]s?|qualquer|quaisquer|aleat[oó]ri[oa]s?|invente|inventar|"
    r"do seu jeito|como quiser|tanto faz|voc[eê] escolhe|escolha voc[eê])\b"
)
# Data ou hora que a IA escolheu ("28/11/2026", "10:00", "28 de novembro"): a pessoa revisa no
# final e não precisa confirmar uma por uma
_DATE_OR_TIME = re.compile(
    r"^(\d{1,4}([/.:h-]\d{1,4}){0,2}( ?(am|pm|h))?|\d{1,2} de [a-zç]+( de \d{4})?)$"
)
# O pedido fala em guardar dados da tela
_WANTS_CAPTURE = re.compile(r"\b(guard|captur|copi|extra[ií]|anot)\w*")
# Os mesmos alvos que a extensão grava no Excel Online (extension/recorder.js)
_NAME_BOX = {
    "css": "#FormulaBar-NameBox-input",
    "tag": "input",
    "role": "combobox",
    "label": "Caixa de Nome",
}
_FORMULA_BAR = {
    "css": "#formulaBarTextDivId_textElement",
    "tag": "div",
    "role": "textbox",
    "label": "formula bar",
}

YES_CLICK = "Pode clicar"
NO_CLICK = "Não clique"
YES_TYPE = "Pode digitar"
NO_TYPE = "Não, é outro valor"
YES_VALUE = "Está certo"
YES_CELLS = "Pode escrever"
NO_CELLS = "Não escreva"
YES_HOST = "Liberar"
NO_HOST = "Não liberar"
LOGGED_IN = "Já entrei"
NO_LOGIN = "Não precisa de login"
SOLVED = "Já resolvi"
SAVE_PARTIAL = "Salvar assim"
STOP = "Parar"

_DONE = object()


class _Canceled(Exception):
    """A pessoa cancelou no painel."""


class _Failed(Exception):
    """A criação não tem como seguir. A mensagem aparece no painel.

    `blame_ai` diz se o erro foi da própria IA (desistiu, não fez passos): só esses tiram ponto
    do que ela aprendeu. Falta de resposta da IA ou da pessoa não é culpa do aprendizado."""

    def __init__(self, message: str, *, blame_ai: bool = False) -> None:
        super().__init__(message)
        self.blame_ai = blame_ai


class BrowserUnavailableError(Exception):
    """A ligação com o Chrome caiu antes de a IA abrir a aba. Quem chama reconecta e tenta de novo."""


def _same(answer: str, option: str) -> bool:
    return answer.strip().casefold() == option.casefold()


def _normalize(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().casefold()


def _host_of(url: str) -> str:
    return (urlsplit(url).hostname or "").lower()


def _icon_only_button(element: PageElement) -> bool:
    """Botão sem texto nem rótulo: a trava de palavras não tem o que ler, então ninguém sabe se
    ele envia, apaga ou só abre um menu."""
    is_button = element.role == "button" or element.input_type in {"submit", "button"}
    named = element.text or element.label or element.name or element.placeholder
    return is_button and not named.strip() and not element.in_menu


def _name_of(element: PageElement) -> str:
    # O texto de uma lista é a opção que está escolhida agora, e não o nome dela
    if element.role in {"listbox", "combobox"} and element.label:
        return element.label
    return element.text or element.label or element.placeholder or element.name or element.role


class AiExplorer:
    def __init__(
        self,
        session: Session,
        draft: AiDraft,
        browser: Browser,
        llm: LlmExplorer | None = None,
    ) -> None:
        self.session = session
        self.draft = draft
        self.browser = browser
        self.llm = llm or LlmExplorer()
        self.drafts = AiDraftRepository(session)
        # Lista compartilhada com o filtro da aba: liberar um domínio vale na hora
        self.allowed: list[str] = [host for host in draft.allowed_hosts if host]
        self.blocked: list[str] = []
        self._tabs: ItemTabs | None = None
        self.done: list[str] = []
        self.answers: list[dict[str, str]] = []
        self.login_checked: set[str] = set()
        # Onde está cada elemento da última leitura, inclusive dentro de iframes
        self.locators: dict[int, Locator] = {}
        self.last_heartbeat = 0.0
        self.ai_questions = 0
        self.capture_reminded = False
        # O texto da tela da última decisão: um valor tirado dele não veio da pessoa
        self.last_screen_text = ""
        # Como a tela estava quando a IA decidiu: o clique é comparado com ela
        self.last_fingerprint = ""
        # A aba em que a última espera foi feita: um clique pode abrir outra
        self.settled_page: Page | None = None
        # O que deu certo e errado em pedidos anteriores neste site (ai_lesson_service.py)
        self.learning = DraftLearning(session, draft.owner_id, draft.start_url, draft.prompt)
        self.hints: list[str] = []

    # ---------- banco ----------

    def _save(self, **values: Any) -> None:
        values["heartbeat_at"] = datetime.now(UTC)
        updated = self.drafts.update_if_open(self.draft.id, values)
        self.session.commit()
        self.session.refresh(self.draft)
        self.last_heartbeat = time.monotonic()
        if not updated:
            raise _Canceled

    def _check_open(self) -> None:
        self.session.refresh(self.draft)
        # Fecha a transação da leitura: sem isto, cada rascunho esperando resposta segurava uma
        # conexão do banco por até 10 minutos, e as outras contas ficavam sem conexão
        self.session.commit()
        if self.draft.status not in OPEN_STATUSES:
            raise _Canceled
        if time.monotonic() - self.last_heartbeat >= HEARTBEAT_SECONDS:
            self._save()

    def _event_entry(self, kind: str, text: str) -> list[dict[str, Any]]:
        entry = {"at": datetime.now(UTC).isoformat(), "kind": kind, "text": text[:300]}
        return [*(self.draft.events or []), entry][-_MAX_EVENTS:]

    def _add_step(self, step: dict[str, Any], description: str) -> str | None:
        """Devolve um erro para a IA quando o passo não serve como gravação."""
        try:
            RecordedStep.model_validate(step)
        except ValidationError:
            logger.info("Passo descartado no rascunho %s", self.draft.id)
            return "erro: esse passo não pôde ser anotado. Tente outro caminho."
        self.done.append(description)
        self._save(
            steps=[*(self.draft.steps or []), step],
            events=self._event_entry("step", description),
        )
        return None

    def _ask(self, text: str, options: list[str]) -> str:
        self._save(
            status=AiDraftStatus.WAITING_ANSWER,
            question={"text": text[:400], "options": options[:4]},
            answer=None,
            events=self._event_entry("question", text),
        )
        deadline = time.monotonic() + settings.ai_draft_answer_timeout_seconds
        while time.monotonic() < deadline:
            time.sleep(_ANSWER_POLL_SECONDS)
            self._check_open()
            answer = self.draft.answer
            if answer is not None:
                self._save(
                    status=AiDraftStatus.RUNNING,
                    question=None,
                    answer=None,
                    events=self._event_entry("info", f"Você respondeu: {answer}"),
                )
                self.answers.append({"pergunta": text, "resposta": answer})
                return answer
        raise _Failed(
            "Ninguém respondeu à dúvida da IA a tempo. Peça de novo quando puder acompanhar."
        )

    def _stop_by_person(self) -> None:
        self._save(status=AiDraftStatus.CANCELED, question=None)
        raise _Canceled

    # ---------- navegador ----------

    def _settle(self, page: Page) -> None:
        """Espera a página parar de mudar. Uma animação sem fim só custa o tempo máximo.

        Toda ação que mexe na página termina aqui. O começo do passo seguinte não espera de novo:
        a espera dupla custava até o dobro do tempo em cada passo."""
        postcondition.wait_until_quiet(
            page, quiet_seconds=_QUIET_SECONDS, max_seconds=_SETTLE_MAX_SECONDS
        )
        self.settled_page = page

    def _fingerprint(self, page: Page) -> str:
        try:
            return postcondition.capture_state(page).fingerprint
        except PlaywrightError:
            return ""

    def _click(
        self, page: Page, locator: Locator, before: str | None = None
    ) -> tuple[Download | None, bool]:
        """O arquivo baixado, se houver, e se a tela mudou depois do clique. `before` é a tela
        que a IA viu ao decidir: assim o Chrome não é lido de novo antes do clique."""
        downloads: list[Download] = []

        # O Playwright só aceita funções Python como ouvinte, e não métodos embutidos
        def on_download(download: Download) -> None:
            downloads.append(download)

        page.on("download", on_download)
        try:
            if before is None:
                before = self._fingerprint(page)
            locator.click()
            self._settle(page)
            changed = self._fingerprint(page) != before
            # Um clique que baixa um arquivo costuma deixar a página igual
            if not downloads and not changed:
                deadline = time.monotonic() + _DOWNLOAD_WAIT_SECONDS
                while not downloads and time.monotonic() < deadline:
                    page.wait_for_timeout(_POLL_MS)
                changed = self._fingerprint(page) != before
        finally:
            page.remove_listener("download", on_download)
        return (downloads[0] if downloads else None), changed

    # ---------- passos ----------

    def _person_texts(self) -> list[str]:
        return [self.draft.prompt, *(item["resposta"] for item in self.answers)]

    def _mentioned(self, value: str) -> bool:
        wanted = _normalize(value)
        return any(wanted in _normalize(source) for source in self._person_texts())

    def _value_ok(self, value: str) -> bool:
        """Valor que veio da pessoa, ou que ela deixou a IA escolher, não precisa de confirmação."""
        if self._mentioned(value):
            return True
        if self._copied_from_screen(value):
            # Um texto escondido na página pode "sugerir" o que digitar (injeção de prompt). Mesmo
            # com "dados de exemplo", valor tirado da tela passa pela pessoa
            return False
        if _DATE_OR_TIME.match(_normalize(value)):
            return True
        return any(_FREE_CHOICE.search(_normalize(source)) for source in self._person_texts())

    def _copied_from_screen(self, value: str) -> bool:
        wanted = _normalize(value)
        return len(wanted) >= _MIN_COPIED_CHARS and wanted in _normalize(self.last_screen_text)

    def _capture_names(self) -> set[str]:
        return {
            slugify(step["capture_name"])
            for step in self.draft.steps or []
            if step.get("action") == StepAction.CAPTURE.value and step.get("capture_name")
        }

    def _unique_capture_name(self, wanted: str) -> str:
        used = self._capture_names()
        name = wanted.strip()[:100] or "Dado"
        candidate, number = name, 2
        while slugify(candidate) in used:
            candidate = f"{name} {number}"
            number += 1
        return candidate

    def _capture(self, page: Page, decision: ExplorerDecision, data: list[ScreenData]) -> str:
        wants_table = decision.acao == "capturar_tabela"
        item = next((entry for entry in data if entry.index == decision.dado), None)
        if item is None or (item.kind == "table") != wants_table:
            return "erro: esse índice não está em dados_na_tela com esse tipo."

        target = item.to_target()
        if wants_table:
            rows = capture.read_table(page, target)
            if not rows:
                return "erro: não consegui ler essa tabela de novo. Escolha outra."
            name = self._unique_capture_name(decision.nome_do_dado or "Tabela")
            text = f'Guardar a tabela "{name}" ({len(rows)} linhas)'
        else:
            if capture.read_value(page, target) is None:
                return "erro: não consegui ler esse valor de novo. Escolha outro."
            name = self._unique_capture_name(decision.nome_do_dado or item.anchor)
            text = f'Guardar o dado "{name}"'

        step = {
            "action": StepAction.CAPTURE.value,
            "url": page.url,
            "target": target,
            "capture_name": name,
            "capture_kind": "table" if wants_table else "value",
        }
        return self._add_step(step, text) or f"ok: {text[:1].lower()}{text[1:]}"

    def _open_address(self, page: Page, decision: ExplorerDecision) -> str:
        url = (decision.endereco or "").strip()
        host = _host_of(url)
        if urlsplit(url).scheme not in {"http", "https"} or not host:
            return "erro: endereço inválido. Use um endereço completo com https://."
        if not host_matches(host, self.allowed):
            answer = self._ask(
                f"A IA quer abrir {host}, que não estava no seu pedido. Posso liberar esse site?",
                [YES_HOST, NO_HOST],
            )
            if not _same(answer, YES_HOST):
                return f"A pessoa não liberou {host}. Siga sem ele."
            self._allow(host)
        page.goto(url, wait_until="domcontentloaded")
        self._settle(page)
        step = {"action": StepAction.NAVIGATE.value, "url": url}
        return self._add_step(step, f"Abrir {host}") or f"ok: abriu {host}"

    def _allow(self, host: str) -> None:
        if host not in self.allowed:
            self.allowed.append(host)
            if self._tabs is not None:
                self._tabs.allowed_domains_changed()
        self._save(allowed_hosts=list(self.allowed))

    def _act_on_element(
        self, page: Page, decision: ExplorerDecision, elements: list[PageElement]
    ) -> str:
        element = next((entry for entry in elements if entry.index == decision.indice), None)
        if element is None:
            return "erro: esse índice não está em elementos_da_pagina."
        name = _name_of(element)
        locator = self.locators[element.index]
        step: dict[str, Any] = {"url": page.url, "target": element.to_target()}
        value = (decision.valor or "").strip()

        if decision.acao == "clicar":
            # Depois de uma pergunta, a tela que a IA viu pode já ter mudado sozinha
            before: str | None = self.last_fingerprint
            if _icon_only_button(element):
                before = None
                answer = self._ask(
                    "Este botão não tem nome, só um ícone, e eu não sei o que ele faz. Posso clicar?",
                    [YES_CLICK, NO_CLICK],
                )
                if not _same(answer, YES_CLICK):
                    return "A pessoa não quis esse clique. Procure um botão com nome."
            elif looks_irreversible(
                f"{element.text} {element.label} {element.name}"
            ) and not authorized_by_request(name, " ".join(self._person_texts())):
                before = None
                answer = self._ask(
                    f'O botão "{name}" pode não ter volta (pagar, enviar, excluir...). Posso clicar?',
                    [YES_CLICK, NO_CLICK],
                )
                if not _same(answer, YES_CLICK):
                    return "A pessoa não quis esse clique. Se o pedido já foi cumprido, conclua."
            download, changed = self._click(page, locator, before)
            self.learning.click_result(step["url"], name, changed or download is not None)
            step["action"] = StepAction.CLICK.value
            if download is not None:
                extension = download.suggested_filename.rsplit(".", 1)[-1].lower()
                if extension.isalnum() and len(extension) <= 10:
                    step["downloaded_extension"] = extension
                try:
                    download.delete()
                except PlaywrightError:
                    pass
            if download:
                outcome = "ok: um arquivo foi baixado"
            elif changed:
                outcome = "ok: clique feito e a tela mudou. Confira texto_da_tela."
            else:
                # Dizer "ok" aqui fazia a IA seguir como se o clique tivesse funcionado
                outcome = "clique feito, mas nada mudou na tela. Talvez o elemento esteja errado."
            return self._add_step(step, f'Clicar em "{name}"') or outcome

        if decision.acao == "digitar":
            if element.input_type == "password":
                return "erro: senhas não são digitadas pela IA. Peça para a pessoa entrar na conta."
            if not value:
                return "erro: falta o valor a digitar."
            refused = self._confirm_value("digitar", value, name, YES_TYPE)
            if refused:
                return refused
            locator.fill(value)
            step |= {"action": StepAction.FILL.value, "value": value}
            text = f'Digitar "{value}" em "{name}"'
        elif decision.acao == "escolher":
            if not value:
                return "erro: falta a opção a escolher."
            refused = self._confirm_value("escolher", value, name, YES_VALUE)
            if refused:
                return refused
            if element.tag != "select":
                return self._choose_in_custom_list(page, element, locator, value)
            locator.select_option(label=value)
            step |= {"action": StepAction.SELECT.value, "value": value}
            text = f'Escolher "{value}" em "{name}"'
        elif decision.acao == "marcar":
            question = element.group or name
            refused = self._confirm_value("marcar", name, question, YES_VALUE)
            if refused:
                return refused
            locator.check()
            step["action"] = StepAction.CHECK.value
            text = f'Marcar "{name}" em "{element.group}"' if element.group else f'Marcar "{name}"'
        else:
            key = value if value in _ALLOWED_KEYS else "Enter"
            locator.press(key)
            step |= {"action": StepAction.PRESS.value, "value": key}
            text = f'Apertar {key} em "{name}"'

        self._settle(page)
        return self._add_step(step, text) or f"ok: {text[:1].lower()}{text[1:]}"

    def _confirm_value(self, verb: str, value: str, field: str, yes: str) -> str | None:
        """Um aviso para a IA quando a pessoa não confirmou um valor que não veio dela."""
        if self._value_ok(value):
            return None
        answer = self._ask(f'Vou {verb} "{value}" em "{field}". Está certo?', [yes, NO_TYPE])
        if _same(answer, yes):
            return None
        return "A pessoa não confirmou esse valor. Pergunte qual é o valor certo."

    def _choose_in_custom_list(
        self, page: Page, element: PageElement, locator: Locator, value: str
    ) -> str:
        """Listas que não são <select>, como as do Google Forms: abrir e clicar na opção. Ficam
        gravados os dois cliques, que o executor já sabe repetir."""
        name = _name_of(element)
        locator.click()
        self._settle(page)
        option = self._visible_option(page, locator, value)
        if option is None:
            page.keyboard.press("Escape")
            return f'erro: a opção "{value}" não apareceu na lista "{name}". Use uma das opções.'
        opened = {
            "action": StepAction.CLICK.value,
            "url": page.url,
            "target": element.to_target(),
        }
        error = self._add_step(opened, f'Abrir a lista "{name}"')
        if error:
            return error
        tag = option.evaluate("el => el.tagName.toLowerCase()")
        chosen = {
            "action": StepAction.CLICK.value,
            "url": page.url,
            "target": {"role": "option", "tag": tag, "text": value, "neighbors": [name]},
        }
        option.click()
        self._settle(page)
        text = f'Escolher "{value}" em "{name}"'
        return self._add_step(chosen, text) or f"ok: {text[:1].lower()}{text[1:]}"

    def _visible_option(self, page: Page, listbox: Locator, value: str) -> Locator | None:
        # Há sites que desenham as opções fora da lista, no fim da página
        for scope in (listbox, page):
            option = scope.get_by_role("option", name=value, exact=True)
            try:
                if option.count() == 1 and option.is_visible():
                    return option
            except PlaywrightError:
                continue
        return None

    def _spreadsheet_frame(self, page: Page) -> Any:
        for frame in page.frames:
            try:
                if frame.locator(_NAME_BOX["css"]).count() == 1:
                    return frame
            except PlaywrightError:
                continue
        return None

    def _write_cells(self, page: Page, decision: ExplorerDecision) -> str:
        """Cada célula vira os dois passos que a extensão grava: ir até ela pela Caixa de Nome e
        escrever o valor na Barra de fórmulas. É o único jeito que o Excel Online aceita."""
        cells = decision.celulas
        if not cells:
            return "erro: falta a lista de células."
        frame = self._spreadsheet_frame(page)
        if frame is None:
            return "erro: não achei a Caixa de Nome do Excel nesta tela. Espere a planilha abrir."
        room = (200 - len(self.draft.steps or [])) // 2
        if room < len(cells):
            return f"erro: só cabem mais {max(room, 0)} células nesta tarefa."

        if not all(self._value_ok(cell.valor) for cell in cells if cell.valor):
            preview = ", ".join(f'{cell.celula} "{cell.valor}"' for cell in cells[:_PREVIEW_CELLS])
            rest = len(cells) - _PREVIEW_CELLS
            more = f" e mais {rest}" if rest > 0 else ""
            answer = self._ask(
                f"Vou escrever {len(cells)} células na planilha: {preview}{more}. Pode?",
                [YES_CELLS, NO_CELLS],
            )
            if not _same(answer, YES_CELLS):
                return "A pessoa não aprovou essas células. Pergunte o que ela quer na planilha."
            # Aprovado uma vez: escrever de novo os mesmos valores não pergunta outra vez
            approved = "; ".join(cell.valor for cell in cells)
            self.answers.append({"pergunta": "Células aprovadas", "resposta": approved})

        name_box = frame.locator(_NAME_BOX["css"])
        formula_bar = frame.locator(_FORMULA_BAR["css"])
        for cell in cells:
            self._check_open()
            name_box.fill(cell.celula)
            name_box.press("Enter")
            formula_bar.click()
            page.keyboard.press("ControlOrMeta+A")
            page.keyboard.press("Delete")
            text_input.enter_text(page, cell.valor, key_delay_ms=_TYPING_DELAY_MS)
            page.keyboard.press("Enter")
            base = {
                "action": StepAction.FILL.value,
                "url": page.url,
                "spreadsheet_cell": cell.celula,
            }
            # O Enter no fim do valor é o que a repetição aperta depois de escrever
            address = {
                **base,
                "spreadsheet_part": "address",
                "target": _NAME_BOX,
                "value": cell.celula + "\n",
            }
            value = {
                **base,
                "spreadsheet_part": "value",
                "target": _FORMULA_BAR,
                "value": cell.valor + "\n",
            }
            error = self._add_step(address, f"Ir para a célula {cell.celula}") or self._add_step(
                value, f'{cell.celula}: escrever "{cell.valor}"'
            )
            if error:
                return error
        self._settle(page)
        return f"ok: {len(cells)} células escritas."

    def _finish(self, suggested_name: str | None) -> None:
        steps = self.draft.steps or []
        if not any(step.get("action") != StepAction.NAVIGATE.value for step in steps):
            raise _Failed(
                "A IA terminou sem fazer nenhum passo. Descreva o pedido com mais detalhes.",
                blame_ai=True,
            )
        name = (self.draft.name or suggested_name or "Tarefa criada com IA").strip()[:160]
        try:
            recording = RecordingCreate(
                name=name,
                start_url=self.draft.start_url,
                allowed_hosts=self.allowed,
                steps=steps,
            )
        except ValidationError as error:
            logger.warning("Rascunho %s não virou gravação: %s", self.draft.id, error.error_count())
            raise _Failed(
                "Os passos anotados não formaram uma tarefa válida. Tente de novo.",
                blame_ai=True,
            ) from error

        self._check_open()
        flow = FlowService(self.session).create_from_recording(self.draft.owner_id, recording)
        self.learning.succeeded(steps, name, flow.id)
        self._save(
            status=AiDraftStatus.DONE,
            flow_id=flow.id,
            name=name,
            question=None,
            events=self._event_entry("info", "Pronto. A tarefa foi para a revisão."),
        )

    def _ai_question(self, decision: ExplorerDecision) -> str:
        """Só as dúvidas de verdade chegam à pessoa: repetidas ou além do limite voltam para a IA."""
        question = decision.pergunta or "Como devo seguir?"
        for item in self.answers:
            if _normalize(item["pergunta"]) == _normalize(question):
                return f"A pessoa já respondeu isso: {item['resposta']}. Siga com essa resposta."
        known = self.learning.known_answer(question)
        if known is not None:
            # A pessoa deu a mesma resposta em pedidos anteriores neste site: não pergunta de novo
            self.answers.append({"pergunta": question, "resposta": known})
            self._save(
                events=self._event_entry("info", f"Usei a resposta que você já deu antes: {known}")
            )
            return f"A pessoa já respondeu isso em pedidos anteriores: {known}. Siga com ela."
        if self.ai_questions >= _MAX_AI_QUESTIONS:
            return (
                "erro: acabaram as perguntas. Escolha o mais razoável e siga; "
                "a pessoa revisa a tarefa no final."
            )
        self.ai_questions += 1
        answer = self._ask(question, decision.opcoes)
        self.learning.remember_answer(question, answer)
        return f"A pessoa respondeu: {answer}"

    def _missing_capture(self) -> str | None:
        """Um aviso, uma vez só, quando a IA quer concluir sem guardar o dado que o pedido pede."""
        if self.capture_reminded or self._capture_names():
            return None
        if not _WANTS_CAPTURE.search(_normalize(self.draft.prompt)):
            return None
        self.capture_reminded = True
        return (
            "erro: o pedido fala em guardar dados, mas nenhum dado foi guardado. Use "
            "capturar_tabela ou capturar_valor. Se não houver o que guardar, conclua de novo."
        )

    def _apply(
        self,
        page: Page,
        decision: ExplorerDecision,
        elements: list[PageElement],
        data: list[ScreenData],
    ) -> object:
        if decision.acao == "concluir":
            reminder = self._missing_capture()
            if reminder:
                return reminder
            self._finish(decision.nome_da_tarefa)
            return _DONE
        if decision.acao == "desistir":
            raise _Failed(
                f"A IA parou: {decision.motivo or 'não encontrou como seguir.'}", blame_ai=True
            )
        if decision.acao == "perguntar":
            return self._ai_question(decision)
        if decision.acao in {"capturar_tabela", "capturar_valor"}:
            return self._capture(page, decision, data)
        if decision.acao == "abrir_endereco":
            return self._open_address(page, decision)
        if decision.acao == "escrever_celulas":
            try:
                return self._write_cells(page, decision)
            except PlaywrightError as error:
                return f"erro: a planilha não aceitou ({type(error).__name__}). Tente de novo."
        try:
            return self._act_on_element(page, decision, elements)
        except PlaywrightError as error:
            return f"erro: a ação falhou ({type(error).__name__}). Tente outro elemento."

    # ---------- obstáculos ----------

    def _handle_blocked(self, page: Page) -> str | None:
        if not self.blocked:
            return None
        url = self.blocked[-1]
        self.blocked.clear()
        host = _host_of(url)
        if not host or host_matches(host, self.allowed):
            return None
        answer = self._ask(
            f"O site tentou abrir {host}, que não estava no endereço inicial. Posso liberar?",
            [YES_HOST, NO_HOST],
        )
        if not _same(answer, YES_HOST):
            return f"A navegação para {host} foi bloqueada. Siga sem ela."
        self._allow(host)
        goto_after_unblock(page, url)
        self._settle(page)
        return f"ok: {host} liberado e aberto."

    def _handle_obstacles(self, page: Page, reading: PageReading) -> str | None:
        """Devolve o que dizer à IA quando a pessoa precisou agir na aba."""
        if reading.captcha:
            answer = self._ask(
                "Apareceu um desafio de segurança (CAPTCHA). Resolva na aba do Ditto e clique em "
                f"{SOLVED}.",
                [SOLVED, STOP],
            )
            if _same(answer, STOP):
                self._stop_by_person()
            self._settle(page)
            return "A pessoa resolveu o desafio."

        address = page.url.split("?", 1)[0]
        if reading.login_form and address not in self.login_checked:
            self.login_checked.add(address)
            answer = self._ask(
                "Esta página pede login. A IA não digita senhas: entre na sua conta na aba do "
                f"Ditto e clique em {LOGGED_IN}.",
                [LOGGED_IN, NO_LOGIN, STOP],
            )
            if _same(answer, STOP):
                self._stop_by_person()
            self._settle(page)
            return "A pessoa entrou na conta." if _same(answer, LOGGED_IN) else None
        return None

    # ---------- laço ----------

    def _read_screen(self, page: Page) -> PageReading:
        """Uma tela vazia costuma estar carregando. Sem esta espera a IA concluía que não havia
        nada na página e desistia, ou perguntava à pessoa."""
        for attempt in range(_EMPTY_SCREEN_RETRIES + 1):
            reading = read_page(page)
            if reading.elements or reading.data or attempt == _EMPTY_SCREEN_RETRIES:
                break
            self._check_open()
            page.wait_for_timeout(_EMPTY_SCREEN_WAIT_MS)
            self._settle(page)
        self.locators = {
            index: frame_locator_for(frame, local)
            for index, (frame, local) in reading.places.items()
        }
        self.last_fingerprint = reading.fingerprint
        return reading

    def _decide(
        self, page: Page, reading: PageReading, last_result: str, steps_left: int
    ) -> ExplorerDecision | None:
        payload = sanitizer.build_explorer_payload(
            prompt=self.draft.prompt,
            url=page.url,
            title=reading.title,
            done=self.done,
            last_result=last_result,
            answers=self.answers,
            captured=sorted(self._capture_names()),
            steps_left=steps_left,
            elements=reading.elements,
            options=reading.options,
            screen_data=reading.data,
            screen_text=self._remember_screen(reading.text),
            spreadsheet=reading.spreadsheet,
            questions_left=_MAX_AI_QUESTIONS - self.ai_questions,
            lessons=self.hints,
        )
        return self.llm.decide(payload)

    def _remember_screen(self, text: str) -> str:
        self.last_screen_text = text
        return text

    def _loop(self, tabs: ItemTabs) -> None:
        last_result = "A página inicial acabou de abrir."
        failures = 0
        for steps_left in range(settings.ai_draft_max_steps, 0, -1):
            self._check_open()
            page = tabs.current
            if page is not self.settled_page:
                # O clique abriu outra aba, que ainda pode estar carregando
                self._settle(page)
            last_result = self._handle_blocked(page) or last_result
            reading = self._read_screen(page)
            obstacle = self._handle_obstacles(page, reading)
            if obstacle:
                last_result = obstacle
                reading = self._read_screen(page)

            decision = self._decide(page, reading, last_result, steps_left)
            if decision is None:
                failures += 1
                if failures >= _MAX_LLM_FAILURES:
                    raise _Failed(
                        "A IA não respondeu. Confira LLM_API_KEY e LLM_MODEL no .env e tente de novo."
                    )
                last_result = "erro: sua resposta anterior veio fora do formato JSON combinado."
                continue
            failures = 0
            result = self._apply(page, decision, reading.elements, reading.data)
            if result is _DONE:
                return
            last_result = str(result)

        answer = self._ask(
            f"A IA chegou ao limite de {settings.ai_draft_max_steps} passos. Salvo o que foi "
            "feito até aqui para você revisar?",
            [SAVE_PARTIAL, STOP],
        )
        if _same(answer, SAVE_PARTIAL):
            self._finish(None)
        else:
            self._stop_by_person()

    def run(self) -> None:
        try:
            tabs = ItemTabs(self.browser, self.allowed, on_blocked=self.blocked.append)
            self._tabs = tabs
        except PlaywrightError as error:
            # A extensão pode ter reiniciado sem o Playwright perceber: a ligação antiga não serve
            raise BrowserUnavailableError from error
        try:
            self.hints = self.learning.hints()
            opening = "Abri uma aba no seu Chrome."
            if self.hints:
                opening += (
                    f" Usando {len(self.hints)} aprendizados de pedidos anteriores neste site."
                )
            self._save(status=AiDraftStatus.RUNNING, events=self._event_entry("info", opening))
            page = tabs.current
            page.goto(self.draft.start_url, wait_until="domcontentloaded")
            self._settle(page)
            host = _host_of(self.draft.start_url)
            error = self._add_step(
                {"action": StepAction.NAVIGATE.value, "url": self.draft.start_url}, f"Abrir {host}"
            )
            if error:
                raise _Failed("O endereço inicial não pôde ser aberto.")
            self._loop(tabs)
        except _Canceled:
            logger.info("Rascunho %s cancelado.", self.draft.id)
        except _Failed as failure:
            if failure.blame_ai:
                self.learning.failed()
            self._fail(str(failure))
        except PlaywrightError:
            logger.warning("Rascunho %s: o navegador parou.", self.draft.id, exc_info=True)
            self._fail("A aba do Ditto foi fechada ou o Chrome parou de responder.")
        finally:
            tabs.close()

    def _fail(self, message: str) -> None:
        try:
            self._save(
                status=AiDraftStatus.FAILED,
                error=message[:400],
                question=None,
                events=self._event_entry("error", message),
            )
        except _Canceled:
            pass


def claim_next_draft(session: Session, owner_id: uuid.UUID) -> AiDraft | None:
    draft = AiDraftRepository(session).claim_queued(owner_id)
    if draft is None:
        session.rollback()
        return None
    draft.status = AiDraftStatus.RUNNING
    draft.heartbeat_at = datetime.now(UTC)
    session.commit()
    return draft
