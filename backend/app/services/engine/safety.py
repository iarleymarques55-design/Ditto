import re

# Palavras de botões que não têm volta. Na dúvida, o Ditto para e pergunta. Vale para a gravação
# (o passo fica marcado como "sem volta"), para a repetição e para o Criar com IA. "Aceitar",
# "Concordo" e "Pix" ficam de fora de propósito: aparecem em avisos de cookies e em menus, e
# fariam toda tarefa agendada parar pedindo confirmação.
_IRREVERSIBLE = re.compile(
    r"\b("
    # pagar e mexer em dinheiro
    r"pagar|pague|pagamentos?|transferir|transfira|transfer[eê]ncias?|comprar|compre|"
    r"contratar|contrate|quitar|liquidar|efetivar|efetive|"
    # enviar e confirmar
    r"enviar|envie|transmitir|transmita|confirmar|confirme|finalizar|finalize|concluir|conclua|"
    r"emitir|emita|protocolar|publicar|publique|"
    # aprovar e autorizar
    r"aprovar|aprove|autorizar|autorize|assinar|assine|"
    # apagar e encerrar
    r"excluir|exclua|apagar|apague|remover|remova|deletar|cancelar|cancele|desativar|"
    r"encerrar|encerre|revogar|revogue|"
    # inglês
    r"pay|send|submit|confirm|delete|remove|purchase|buy|sign|approve|authori[sz]e|"
    r"transfer|publish|checkout|place order"
    r")\b",
    re.IGNORECASE,
)


def looks_irreversible(text: str | None) -> bool:
    return bool(text and _IRREVERSIBLE.search(text))


# Ações sem volta que um pedido escrito pode autorizar: "envie a mensagem" já é o "pode enviar".
# Dinheiro e exclusão ficam de fora de propósito: esses sempre passam pela pessoa
_REQUESTABLE_STEMS = (
    "envi", "transmit", "confirm", "finaliz", "conclu", "emit", "protocol", "publi", "aprov",
    "autoriz", "assin", "send", "submit", "approv", "sign",
)  # fmt: skip
_WORD = re.compile(r"\w+")


def authorized_by_request(button_text: str | None, request: str) -> bool:
    """O botão sem volta é exatamente o que a pessoa pediu por escrito: toda palavra sem volta
    dele tem um verbo da mesma família no pedido, e nenhuma é de pagar ou excluir."""
    words = [match.group(0).casefold() for match in _IRREVERSIBLE.finditer(button_text or "")]
    if not words:
        return False
    asked = _WORD.findall(request.casefold())
    for word in words:
        stem = next((stem for stem in _REQUESTABLE_STEMS if word.startswith(stem)), None)
        if stem is None or not any(item.startswith(stem) for item in asked):
            return False
    return True
