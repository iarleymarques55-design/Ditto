"""Aprendizado do Criar com IA: cada pedido ensina o próximo, e o que atrapalha some sozinho."""

import uuid
from collections.abc import Callable
from typing import Any

import pytest
from playwright.sync_api import Browser
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.models.ai_draft import AiDraft
from app.models.ai_lesson import AiLesson
from app.models.enums import AiDraftStatus, AiLessonKind
from app.models.user import User
from app.schemas.flow import RecordingCreate
from app.services import ai_explorer
from app.services.ai_lesson_service import (
    MAX_HINTS_CHARS,
    DraftLearning,
    record_flow_confirmed,
    record_flow_run,
)
from app.services.engine.safety import authorized_by_request
from app.services.flow_service import FlowService
from tests.fixtures.portal import Portal
from tests.test_criar_com_ia import (  # noqa: F401
    CONCLUIR,
    IaDeRoteiro,
    _respostas_rapidas,
    criar_rascunho,
    dono,
    ler,
    no_elemento,
    responder,
    rodar,
)

SITE = "https://portal.exemplo/busca"
PASSOS = [
    {"action": "navigate", "url": SITE},
    {"action": "fill", "url": SITE, "target": {"label": "CNPJ", "tag": "input"}, "value": "111"},
    {"action": "click", "url": SITE, "target": {"text": "Consultar", "tag": "button"}},
]


@pytest.fixture
def outra_conta(
    criar_conta: Callable[..., dict[str, str]],
    fabrica_sessao: sessionmaker[Session],
    dono: uuid.UUID,  # noqa: F811
) -> uuid.UUID:
    criar_conta()
    with fabrica_sessao() as sessao:
        return sessao.scalar(select(User.id).where(User.id != dono))


def aprender(sessao: Session, conta: uuid.UUID, pedido: str = "Consulte o CNPJ") -> DraftLearning:
    return DraftLearning(sessao, conta, SITE, pedido)


def criar_tarefa(sessao: Session, conta: uuid.UUID) -> uuid.UUID:
    gravacao = RecordingCreate(name="Consulta", start_url=SITE, steps=PASSOS)
    return FlowService(sessao).create_from_recording(conta, gravacao).id


def acertar(sessao: Session, conta: uuid.UUID) -> uuid.UUID:
    tarefa = criar_tarefa(sessao, conta)
    aprender(sessao, conta).succeeded(PASSOS, "Consulta de CNPJ", tarefa)
    sessao.commit()
    return tarefa


# ---------- travas que deixam de perguntar à toa ----------


@pytest.mark.parametrize(
    ("botao", "pedido", "liberado"),
    [
        ("Enviar declaração", "Abra a declaração e envie", True),
        ("Publicar", "publique o post", True),
        ("Confirmar", "confira se está tudo certo", False),
        ("Pagar boleto", "pague o boleto", False),
        ("Excluir evento", "exclua o evento de ontem", False),
        ("Enviar e pagar", "envie e pague", False),
        ("Salvar", "salve", False),
    ],
)
def test_pedido_escrito_so_libera_envio_e_nunca_dinheiro_ou_exclusao(
    botao: str, pedido: str, liberado: bool
) -> None:
    assert authorized_by_request(botao, pedido) is liberado


@pytest.mark.parametrize(
    ("valor", "data_ou_hora"),
    [("28/11/2026", True), ("10:00", True), ("28 de novembro", True), ("Reunião", False)],
)
def test_data_e_hora_escolhidas_pela_ia_nao_pedem_confirmacao(
    valor: str, data_ou_hora: bool
) -> None:
    assert bool(ai_explorer._DATE_OR_TIME.match(valor.casefold())) is data_ou_hora


# ---------- placar: aprender sem piorar ----------


def test_caminho_que_deu_certo_volta_sem_os_valores_digitados(
    fabrica_sessao: sessionmaker[Session],
    dono: uuid.UUID,  # noqa: F811
) -> None:
    with fabrica_sessao() as sessao:
        acertar(sessao, dono)
        dicas = aprender(sessao, dono).hints()

    assert len(dicas) == 1
    assert 'digitar em "CNPJ"' in dicas[0] and 'clicar "Consultar"' in dicas[0]
    # O caminho ensina onde clicar, nunca o que foi digitado
    assert "111" not in dicas[0]


def test_caminho_que_atrapalhou_some_sozinho(
    fabrica_sessao: sessionmaker[Session],
    dono: uuid.UUID,  # noqa: F811
) -> None:
    with fabrica_sessao() as sessao:
        acertar(sessao, dono)
        pedido = aprender(sessao, dono)
        assert pedido.hints()
        # A IA viu o caminho e errou: empate no placar já tira o caminho das dicas
        pedido.failed()
        sessao.commit()

        assert aprender(sessao, dono).hints() == []


def test_cada_conta_so_aprende_com_as_proprias_tarefas(
    fabrica_sessao: sessionmaker[Session],
    dono: uuid.UUID,  # noqa: F811
    outra_conta: uuid.UUID,
) -> None:
    with fabrica_sessao() as sessao:
        acertar(sessao, dono)
        assert aprender(sessao, outra_conta).hints() == []


def test_aprovacao_e_execucoes_contam_no_placar(
    fabrica_sessao: sessionmaker[Session],
    dono: uuid.UUID,  # noqa: F811
) -> None:
    with fabrica_sessao() as sessao:
        tarefa = acertar(sessao, dono)
        record_flow_confirmed(sessao, tarefa)
        record_flow_run(sessao, tarefa, success=True)
        record_flow_run(sessao, tarefa, success=False)
        sessao.commit()
        licao = sessao.scalar(select(AiLesson).where(AiLesson.kind == AiLessonKind.PATH))
        dicas = aprender(sessao, dono).hints()

    assert licao.confirmed and (licao.successes, licao.failures) == (2, 1)
    assert "aprovado pela pessoa" in dicas[0]


def test_botao_que_nao_faz_nada_vira_aviso_e_some_quando_funciona(
    fabrica_sessao: sessionmaker[Session],
    dono: uuid.UUID,  # noqa: F811
) -> None:
    with fabrica_sessao() as sessao:
        pedido = aprender(sessao, dono)
        pedido.click_result(SITE, "Ícone", changed=False)
        sessao.commit()
        # Uma vez só pode ter sido azar: ainda não vira aviso
        assert aprender(sessao, dono).hints() == []

        pedido.click_result(SITE, "Ícone", changed=False)
        sessao.commit()
        assert any('"Ícone" não mudou nada' in dica for dica in aprender(sessao, dono).hints())

        pedido.click_result(SITE, "Ícone", changed=True)
        sessao.commit()
        assert aprender(sessao, dono).hints() == []

        # Botão que sempre funcionou nem é anotado
        pedido.click_result(SITE, "Consultar", changed=True)
        sessao.commit()
        assert sessao.scalar(select(AiLesson).where(AiLesson.text.contains("Consultar"))) is None


def test_resposta_dada_duas_vezes_e_usada_sem_perguntar(
    fabrica_sessao: sessionmaker[Session],
    dono: uuid.UUID,  # noqa: F811
) -> None:
    with fabrica_sessao() as sessao:
        pedido = aprender(sessao, dono)
        pedido.remember_answer("Qual filial devo usar?", "Matriz")
        sessao.commit()
        # Uma resposta só ainda pode ter sido daquele pedido
        assert pedido.known_answer("Qual filial devo usar?") is None

        pedido.remember_answer("Qual filial usar?", "Matriz")
        sessao.commit()
        assert pedido.known_answer("Qual a filial que devo usar?") == "Matriz"

        # A pessoa mudou de ideia: a resposta nova começa do zero
        pedido.remember_answer("Qual filial devo usar?", "Centro")
        sessao.commit()
        assert pedido.known_answer("Qual filial devo usar?") is None


def test_resposta_que_levou_a_erro_deixa_de_ser_usada(
    fabrica_sessao: sessionmaker[Session],
    dono: uuid.UUID,  # noqa: F811
) -> None:
    with fabrica_sessao() as sessao:
        pedido = aprender(sessao, dono)
        pedido.remember_answer("Qual filial?", "Matriz")
        pedido.remember_answer("Qual filial?", "Matriz")
        sessao.commit()

        usando = aprender(sessao, dono)
        assert usando.known_answer("Qual filial?") == "Matriz"
        usando.failed()
        sessao.commit()

        assert aprender(sessao, dono).known_answer("Qual filial?") is None


def test_aprendizados_tem_teto_de_tamanho(
    fabrica_sessao: sessionmaker[Session],
    dono: uuid.UUID,  # noqa: F811
) -> None:
    with fabrica_sessao() as sessao:
        pedido = aprender(sessao, dono)
        for numero in range(12):
            pedido.remember_answer(f"Pergunta {numero} " + "x" * 150, f"resposta {numero}")
            pedido.remember_answer(f"Pergunta {numero} " + "x" * 150, f"resposta {numero}")
            pedido.click_result(SITE, f"Botão {numero}", changed=False)
            pedido.click_result(SITE, f"Botão {numero}", changed=False)
        sessao.commit()
        dicas = aprender(sessao, dono).hints()

    assert sum(len(dica) for dica in dicas) <= MAX_HINTS_CHARS
    assert len(dicas) <= 9


# ---------- ponta a ponta, no Chromium sem janela ----------


def test_segundo_pedido_no_mesmo_site_recebe_o_que_o_primeiro_ensinou(
    fabrica_sessao: sessionmaker[Session],
    navegador: Browser,
    dono: uuid.UUID,  # noqa: F811
    criar_rascunho: Callable[[str, str], uuid.UUID],  # noqa: F811
) -> None:
    primeiro = criar_rascunho("Consulte o CNPJ 111.", "/busca")
    rodar(
        fabrica_sessao,
        navegador,
        dono,
        IaDeRoteiro(
            no_elemento("CNPJ", acao="digitar", valor="111"),
            no_elemento("Consultar", acao="clicar"),
            CONCLUIR,
        ),
    )
    assert ler(fabrica_sessao, primeiro).status == AiDraftStatus.DONE

    criar_rascunho("Consulte o CNPJ 222.", "/busca")
    segunda = IaDeRoteiro(CONCLUIR)
    rodar(fabrica_sessao, navegador, dono, segunda)

    dicas = segunda.pedidos[0]["aprendizados_deste_site"]
    assert any('clicar "Consultar"' in dica for dica in dicas)
    assert not any("111" in dica for dica in dicas)


def test_pergunta_ja_respondida_em_pedidos_anteriores_nao_volta_para_a_pessoa(
    fabrica_sessao: sessionmaker[Session],
    navegador: Browser,
    dono: uuid.UUID,  # noqa: F811
    portal: Portal,
    criar_rascunho: Callable[[str, str], uuid.UUID],  # noqa: F811
    responder: Callable[..., list[str]],  # noqa: F811
) -> None:
    with fabrica_sessao() as sessao:
        anterior = DraftLearning(sessao, dono, f"{portal.url}/busca", "")
        anterior.remember_answer("Qual CNPJ devo consultar?", "111")
        anterior.remember_answer("Qual CNPJ consultar?", "111")
        sessao.commit()

    rascunho_id = criar_rascunho("Consulte o CNPJ da empresa.", "/busca")
    perguntas = responder(rascunho_id)
    ia = IaDeRoteiro(
        {"acao": "perguntar", "pergunta": "Qual CNPJ devo consultar?", "opcoes": ["111"]},
        no_elemento("CNPJ", acao="digitar", valor="111"),
        CONCLUIR,
    )

    rodar(fabrica_sessao, navegador, dono, ia)

    assert perguntas == []
    assert "pedidos anteriores: 111" in ia.pedidos[1]["resultado_do_ultimo_passo"]
    rascunho = ler(fabrica_sessao, rascunho_id)
    assert rascunho.status == AiDraftStatus.DONE, rascunho.error
    assert any("já deu antes" in evento["text"] for evento in rascunho.events)


def test_ia_que_desiste_tira_ponto_do_que_viu(
    fabrica_sessao: sessionmaker[Session],
    navegador: Browser,
    dono: uuid.UUID,  # noqa: F811
    portal: Portal,
    criar_rascunho: Callable[[str, str], uuid.UUID],  # noqa: F811
) -> None:
    with fabrica_sessao() as sessao:
        tarefa = criar_tarefa(sessao, dono)
        DraftLearning(sessao, dono, f"{portal.url}/busca", "").succeeded(PASSOS, "Consulta", tarefa)
        sessao.commit()

    criar_rascunho("Consulte o CNPJ 111.", "/busca")
    desistir: dict[str, Any] = {"acao": "desistir", "motivo": "não achei"}
    rodar(fabrica_sessao, navegador, dono, IaDeRoteiro(desistir))

    with fabrica_sessao() as sessao:
        licao = sessao.scalar(select(AiLesson).where(AiLesson.kind == AiLessonKind.PATH))
        assert (licao.successes, licao.failures) == (1, 1)
        assert sessao.scalar(select(AiDraft.status)) == AiDraftStatus.FAILED
