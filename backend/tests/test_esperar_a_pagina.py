"""A espera entre os passos: segura até a página parar, sem fotografá-la várias vezes."""

import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from playwright.sync_api import Browser, Page

from app.services.engine.executor import StepRunner
from app.services.engine.postcondition import wait_until_quiet

QUIETO = 0.5
MAXIMO = 3.0


@pytest.fixture
def pagina(navegador: Browser) -> Iterator[Page]:
    page = navegador.new_page()
    yield page
    page.close()


def _esperar(page: Page, **extra) -> float:
    inicio = time.monotonic()
    wait_until_quiet(page, quiet_seconds=QUIETO, max_seconds=MAXIMO, **extra)
    return time.monotonic() - inicio


def test_pagina_parada_libera_logo(pagina: Page) -> None:
    pagina.set_content("<button>Salvar</button>")

    gasto = _esperar(pagina)

    # Mesmo parada, espera o mínimo depois da ação: o site pode responder um instante depois
    assert QUIETO <= gasto < QUIETO + 1


def test_espera_a_resposta_que_chega_depois(pagina: Page) -> None:
    pagina.set_content(
        "<p id='situacao'>Salvando</p>"
        "<script>setTimeout(() => situacao.textContent = 'Salvo', 400)</script>"
    )

    _esperar(pagina)

    # Sem perceber a mudança, a espera liberaria antes do "Salvo" aparecer
    assert pagina.text_content("#situacao") == "Salvo"


def test_pagina_que_nunca_para_custa_so_o_maximo(pagina: Page) -> None:
    # Conteúdo novo chegando sem parar (um feed que só cresce) é resposta acontecendo
    pagina.set_content(
        "<div id='feed'></div><script>setInterval(() => feed.append(document.createElement('p')), 50)</script>"
    )

    gasto = _esperar(pagina)

    assert MAXIMO - 0.2 <= gasto < MAXIMO + 1


def test_relogio_que_troca_o_proprio_texto_nao_segura(pagina: Page) -> None:
    # Relógio, contagem regressiva e carrossel mudam sozinhos: se contassem, todo passo nesses
    # sites esperaria o máximo
    pagina.set_content(
        "<p id='relogio'></p><script>setInterval(() => relogio.textContent = Date.now(), 50)</script>"
    )
    pagina.wait_for_timeout(300)

    gasto = _esperar(pagina)

    assert gasto < QUIETO + 1


def test_resposta_da_acao_ainda_conta_ao_lado_de_um_relogio(pagina: Page) -> None:
    pagina.set_content(
        "<p id='relogio'></p><p id='situacao'>Salvando</p><script>"
        "setInterval(() => relogio.textContent = Date.now(), 50);"
        "setTimeout(() => situacao.textContent = 'Salvo', 700)</script>"
    )
    pagina.wait_for_timeout(300)

    _esperar(pagina)

    assert pagina.text_content("#situacao") == "Salvo"


def test_animacao_de_estilo_nao_segura(pagina: Page) -> None:
    # Um carrossel mexendo só no estilo não pode fazer todo passo esperar o máximo
    pagina.set_content(
        "<div id='faixa'></div>"
        "<script>setInterval(() => faixa.style.left = Math.random() * 100 + 'px', 30)</script>"
    )

    gasto = _esperar(pagina)

    assert gasto < QUIETO + 1


def test_mudanca_dentro_de_iframe_tambem_segura(pagina: Page) -> None:
    pagina.set_content(
        "<iframe srcdoc=\"<div id='r'></div><script>setInterval(() => r.append(document.createElement('p')), 50)</script>\"></iframe>"
    )
    pagina.wait_for_timeout(200)

    gasto = _esperar(pagina)

    assert gasto >= MAXIMO - 0.2


def test_rede_ocupada_segura(pagina: Page) -> None:
    pagina.set_content("<p>pronto</p>")
    pedidos = {"abertos": True}

    def ocupado() -> bool:
        return pedidos["abertos"]

    inicio = time.monotonic()
    wait_until_quiet(pagina, busy=ocupado, quiet_seconds=QUIETO, max_seconds=1.0)

    assert time.monotonic() - inicio >= 0.9


def test_nao_le_o_texto_da_pagina(pagina: Page) -> None:
    pagina.set_content("<p>CPF 123.456.789-09</p>")
    pagina.evaluate("window.__lido = false")
    # A espera não pode tocar no texto: troca innerText por uma armadilha
    pagina.evaluate(
        """() => Object.defineProperty(HTMLElement.prototype, 'innerText', {
             get() { window.__lido = true; return '' }
           })"""
    )

    _esperar(pagina)

    assert pagina.evaluate("window.__lido") is False


# ─── Conexões de fundo do site ────────────────────────────────────────────────
# Google Agenda, Gmail e chats deixam uma leitura sempre aberta, "escutando" novidades. Antes,
# cada passo esperava o máximo por ela: a mesma tarefa de 12 passos ia de 7,5 s para 39 s.


_PAGINAS = {
    "/escuta": (
        "<p id='p'>antes</p><script>"
        "const escutar = () => fetch('/escutar').catch(() => {});"
        "escutar(); setInterval(escutar, 300)</script>"
    ),
    "/salva": "<p id='p'>Salvando</p>",
}


class _SiteQueEscuta(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        pagina = _PAGINAS.get(self.path)
        if pagina is None:
            # A leitura que o site deixa aberta, esperando novidade
            time.sleep(30)
            return
        corpo = pagina.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(corpo)))
        self.end_headers()
        self.wfile.write(corpo)

    def do_POST(self) -> None:
        time.sleep(1.5)
        self.send_response(204)
        self.end_headers()

    def log_message(self, *_args: object) -> None:
        pass


@pytest.fixture
def site_que_escuta() -> Iterator[str]:
    servidor = ThreadingHTTPServer(("127.0.0.1", 0), _SiteQueEscuta)
    servidor.daemon_threads = True
    threading.Thread(target=servidor.serve_forever, daemon=True).start()
    yield f"http://localhost:{servidor.server_address[1]}"
    servidor.shutdown()


def _esperar_depois_da_acao(runner: StepRunner, acao: str) -> float:
    inicio = time.monotonic()
    runner._mark_action()
    runner.page.evaluate(acao)
    runner._settle()
    return time.monotonic() - inicio


def test_leitura_sempre_aberta_nao_segura_o_passo(pagina: Page, site_que_escuta: str) -> None:
    runner = StepRunner(pagina)
    pagina.goto(f"{site_que_escuta}/escuta")

    gasto = _esperar_depois_da_acao(runner, "p.textContent = 'depois'")

    # Sem a regra, ficava no máximo (4 s) em todo passo
    assert gasto < 2.5


def test_envio_disparado_pela_acao_ainda_e_esperado(pagina: Page, site_que_escuta: str) -> None:
    runner = StepRunner(pagina)
    pagina.goto(f"{site_que_escuta}/salva")

    _esperar_depois_da_acao(
        runner,
        "fetch('/salvar', {method: 'POST'}).then(() => p.textContent = 'Salvo').catch(() => {})",
    )

    # O salvamento demora 1,5 s e é a resposta à ação: a espera não pode largar antes
    assert pagina.text_content("#p") == "Salvo"
