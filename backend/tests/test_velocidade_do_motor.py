"""Onde o motor perdia tempo: esperas fixas, digitação letra por letra, idas demais ao banco."""

import re
import socket
import time
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from playwright.sync_api import Browser, Page
from sqlalchemy import Engine, event
from sqlalchemy.orm import Session, sessionmaker

from app import worker
from app.core.config import settings
from app.models.enums import StepAction
from app.services.engine import egress_proxy, text_input
from app.services.engine.executor import StepPlan, StepRunner
from app.services.worker_tasks import process_next_run
from tests.test_execucao import disparar

Cabecalho = dict[str, str]


@pytest.fixture
def pagina(navegador: Browser) -> Iterator[Page]:
    contexto = navegador.new_context()
    page = contexto.new_page()
    yield page
    contexto.close()


def _plano(action: StepAction, value: str | None, target: dict[str, Any]) -> StepPlan:
    return StepPlan(
        position=1,
        action=action,
        intent="passo de teste",
        postcondition={"type": "none"},
        value=value,
        url=None,
        irreversible=False,
        targets=[target],
        allowed_domains=["localhost"],
    )


# ─── Digitação ────────────────────────────────────────────────────────────────


def test_texto_longo_entra_de_uma_vez_num_campo(pagina: Page) -> None:
    pagina.set_content("<input id='campo'>")
    pagina.focus("#campo")
    chamadas: list[str] = []
    original = pagina.keyboard.type
    pagina.keyboard.type = lambda texto, **kw: (chamadas.append(texto), original(texto, **kw))[1]

    text_input.enter_text(pagina, "Texto de quarenta caracteres para medir.", key_delay_ms=10)

    assert pagina.input_value("#campo") == "Texto de quarenta caracteres para medir."
    assert chamadas == []  # sem digitar letra por letra


def test_editor_que_so_entende_teclas_recebe_o_texto_digitado(pagina: Page) -> None:
    # Só aceita o que chega como tecla: a inserção de uma vez não é vista, e o texto é digitado
    pagina.set_content(
        "<div id='ed' contenteditable tabindex='0'></div><script>"
        "ed.addEventListener('beforeinput', e => { if (e.inputType === 'insertText' && "
        "e.data.length > 1) e.preventDefault() });"
        "ed.focus()</script>"
    )

    text_input.enter_text(pagina, "valor digitado aos poucos", key_delay_ms=1)

    assert pagina.inner_text("#ed") == "valor digitado aos poucos"  # uma vez só, sem repetir


def test_texto_curto_continua_digitado(pagina: Page) -> None:
    pagina.set_content("<input id='campo'>")
    pagina.focus("#campo")

    text_input.enter_text(pagina, "B12", key_delay_ms=1)

    assert pagina.input_value("#campo") == "B12"


# ─── Caixa de seleção ─────────────────────────────────────────────────────────


def test_escolher_pelo_codigo_nao_gasta_a_espera_do_rotulo(pagina: Page) -> None:
    pagina.set_content(
        "<select id='pais'><option value=''>Escolha</option>"
        "<option value='br'>Brasil</option><option value='pt'>Portugal</option></select>"
    )
    runner = StepRunner(pagina)

    inicio = time.monotonic()
    runner._select(pagina.locator("#pais"), "pt")
    gasto = time.monotonic() - inicio

    assert pagina.input_value("#pais") == "pt"
    assert gasto < 1.5  # antes: 3 s esperando um rótulo "pt" que não existe


def test_escolher_pelo_rotulo_continua_funcionando(pagina: Page) -> None:
    pagina.set_content(
        "<select id='pais'><option value='br'>Brasil</option><option value='pt'>Portugal</option></select>"
    )
    runner = StepRunner(pagina)

    runner._select(pagina.locator("#pais"), "Portugal")

    assert pagina.input_value("#pais") == "pt"


# ─── Procurar o elemento ──────────────────────────────────────────────────────


def test_elemento_que_nao_existe_numa_pagina_parada_nao_espera_os_10_segundos(
    pagina: Page, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "element_wait_ms", 10000)
    pagina.set_content("<button>Outro botão</button>")
    runner = StepRunner(pagina)
    plano = _plano(StepAction.CLICK, None, {"role": "button", "text": "Salvar", "tag": "button"})

    inicio = time.monotonic()
    resultado = runner._layer_one(plano)
    gasto = time.monotonic() - inicio

    assert resultado is None
    assert gasto < 6.5


def test_elemento_que_aparece_depois_ainda_e_esperado(
    pagina: Page, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "element_wait_ms", 10000)
    pagina.set_content(
        "<div id='lugar'></div><script>setTimeout(() => lugar.innerHTML = "
        "'<button onclick=\"this.textContent=&quot;Feito&quot;\">Salvar</button>', 1500)</script>"
    )
    runner = StepRunner(pagina)
    plano = _plano(StepAction.CLICK, None, {"role": "button", "text": "Salvar", "tag": "button"})

    resultado = runner._layer_one(plano)

    assert resultado is not None and resultado.status == "ok"


# ─── Fila do worker e DNS do proxy ────────────────────────────────────────────


class _Sessao:
    def __enter__(self) -> "_Sessao":
        return self

    def __exit__(self, *_args: object) -> None:
        return None


class _Piscina:
    def __init__(self) -> None:
        self.voltas = 0

    def refresh(self) -> None:
        self.voltas += 1

    def join(self, timeout: float) -> None:
        return None


def test_agendas_nao_consultam_o_banco_a_cada_volta(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    consultas = {"agendas": 0}
    monkeypatch.setattr(
        worker,
        "fire_due_schedules",
        lambda _s: consultas.__setitem__("agendas", consultas["agendas"] + 1),
    )
    for nome in ("recover_stale_runs", "expire_help_requests", "fail_stale_drafts"):
        monkeypatch.setattr(worker, nome, lambda _s: 0)
    piscina = _Piscina()
    volta = worker.MainLoop(_Sessao, piscina, alive_file=tmp_path / "vida")

    for agora in (0.0, 2.0, 4.0, 6.0, 8.0):
        volta.tick(agora)
    assert consultas["agendas"] == 1
    assert piscina.voltas == 5  # quem liga as contas conectadas continua olhando a cada volta

    volta.tick(11.0)
    assert consultas["agendas"] == 2


def test_dns_do_proxy_e_lembrado_por_um_tempo(monkeypatch: pytest.MonkeyPatch) -> None:
    consultas = {"n": 0}

    def getaddrinfo(host: str, port: int, **_kw: Any) -> list[Any]:
        consultas["n"] += 1
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

    monkeypatch.setattr(egress_proxy.socket, "getaddrinfo", getaddrinfo)
    manipulador = type(
        "Manipulador",
        (egress_proxy._Handler,),
        {"policy": staticmethod(lambda _h, _a: True), "dns_cache": {}},
    )
    instancia = object.__new__(manipulador)

    assert manipulador._allowed_addresses(instancia, "exemplo.com", 443) == ["93.184.216.34"]
    assert manipulador._allowed_addresses(instancia, "exemplo.com", 443) == ["93.184.216.34"]
    assert consultas["n"] == 1


def test_dns_do_proxy_nao_guarda_nome_proibido(monkeypatch: pytest.MonkeyPatch) -> None:
    consultas = {"n": 0}

    def getaddrinfo(host: str, port: int, **_kw: Any) -> list[Any]:
        consultas["n"] += 1
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]

    monkeypatch.setattr(egress_proxy.socket, "getaddrinfo", getaddrinfo)
    manipulador = type(
        "Manipulador",
        (egress_proxy._Handler,),
        {"policy": staticmethod(lambda _h, a: egress_proxy.is_public_address(a)), "dns_cache": {}},
    )
    instancia = object.__new__(manipulador)

    assert manipulador._allowed_addresses(instancia, "golpe.exemplo", 80) == []
    assert manipulador._allowed_addresses(instancia, "golpe.exemplo", 80) == []
    assert consultas["n"] == 2  # recusa não vira atalho: confere de novo


# ─── Banco ────────────────────────────────────────────────────────────────────


def test_execucao_nao_busca_versoes_passo_a_passo_nem_escreve_sinal_por_passo(
    api: TestClient,
    autenticado: Cabecalho,
    tarefa_ativa: dict[str, Any],
    fabrica_sessao: sessionmaker[Session],
    engine_de_teste: Engine,
    navegador: Browser,
) -> None:
    run_id = disparar(api, tarefa_ativa, autenticado)
    comandos: list[str] = []

    def anotar(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        comandos.append(" ".join(statement.split()))

    event.listen(engine_de_teste, "before_cursor_execute", anotar)
    try:
        assert process_next_run(fabrica_sessao, navegador) is True
    finally:
        event.remove(engine_de_teste, "before_cursor_execute", anotar)

    assert api.get(f"/api/v1/runs/{run_id}", headers=autenticado).json()["status"] == "succeeded"
    por_passo = [
        c for c in comandos if "FROM step_versions" in c and "step_versions.step_id = " in c
    ]
    assert por_passo == []  # as versões vêm todas de uma vez
    sinais = [c for c in comandos if re.match(r"UPDATE runs SET heartbeat_at", c)]
    assert sinais == []  # o sinal de vida é da linha de aviso, não de cada passo
