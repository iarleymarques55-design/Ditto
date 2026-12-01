"""Bateria da skill backend-python para o aprendizado da IA (/ai-lessons)."""

import uuid
from collections.abc import Callable

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.models.user import User
from app.services.ai_lesson_service import DraftLearning

Cabecalho = dict[str, str]
CAMINHO = "/api/v1/ai-lessons"


@pytest.fixture
def licao_da_conta(
    api: TestClient,
    autenticado: Cabecalho,
    fabrica_sessao: sessionmaker[Session],
) -> str:
    """Uma resposta guardada para a conta `autenticado` (a única conta criada até aqui)."""
    with fabrica_sessao() as sessao:
        dona = sessao.scalar(select(User.id))
        DraftLearning(sessao, dona, "https://portal.exemplo/", "").remember_answer(
            "Qual filial?", "Matriz"
        )
        sessao.commit()
    return api.get(CAMINHO, headers=autenticado).json()[0]["id"]


def test_sem_login_nao_ve_nem_apaga(api: TestClient) -> None:
    assert api.get(CAMINHO).status_code == 401
    assert api.delete(f"{CAMINHO}/{uuid.uuid4()}").status_code == 401
    assert api.get(CAMINHO, headers={"Authorization": "Bearer invalido"}).status_code == 401


def test_outra_conta_nao_ve_nem_apaga_o_aprendizado(
    api: TestClient,
    autenticado: Cabecalho,
    criar_conta: Callable[..., Cabecalho],
    licao_da_conta: str,
) -> None:
    intrusa = criar_conta()

    assert api.get(CAMINHO, headers=intrusa).json() == []
    assert api.delete(f"{CAMINHO}/{licao_da_conta}", headers=intrusa).status_code == 404
    assert len(api.get(CAMINHO, headers=autenticado).json()) == 1


def test_dona_apaga_e_a_ia_esquece(
    api: TestClient, autenticado: Cabecalho, licao_da_conta: str
) -> None:
    assert api.delete(f"{CAMINHO}/{licao_da_conta}", headers=autenticado).status_code == 204
    assert api.get(CAMINHO, headers=autenticado).json() == []
    assert api.delete(f"{CAMINHO}/{licao_da_conta}", headers=autenticado).status_code == 404


@pytest.mark.parametrize(
    "parametros",
    ["limit=1000", "limit=0", "offset=-1", "limit=abc", "limit=1%27%20OR%201=1%20--"],
)
def test_paginacao_e_injecao_sao_recusadas_sem_erro_500(
    api: TestClient, autenticado: Cabecalho, parametros: str
) -> None:
    assert api.get(f"{CAMINHO}?{parametros}", headers=autenticado).status_code == 422


def test_id_invalido_e_injecao_no_caminho(api: TestClient, autenticado: Cabecalho) -> None:
    for valor in ["nao-e-uuid", "1' OR '1'='1", "'; DROP TABLE ai_lessons; --"]:
        assert api.delete(f"{CAMINHO}/{valor}", headers=autenticado).status_code == 422


def test_resposta_nao_mostra_a_conta_nem_campos_internos(
    api: TestClient, autenticado: Cabecalho, licao_da_conta: str
) -> None:
    item = api.get(CAMINHO, headers=autenticado).json()[0]

    assert set(item) == {
        "id", "host", "kind", "text", "successes", "failures", "confirmed", "updated_at",
    }  # fmt: skip
