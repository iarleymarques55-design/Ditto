"""Escrever texto onde o cursor está, sem pagar uma ida ao Chrome por letra.

`keyboard.type` aperta cada tecla separadamente: com o Chrome da pessoa do outro lado do relé
(cerca de 80 ms por ida e volta), 40 letras levavam segundos. `insert_text` entrega tudo de uma
vez. Alguns editores só reagem a teclas de verdade, então o texto é conferido depois, e se não
chegou, é digitado como antes (nada tinha entrado, então nada se repete).
"""

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Page

# Até aqui digitar é mais barato do que inserir e conferir
SHORT_TEXT = 6
_RECHECK_MS = 150

# O texto do elemento que tem o cursor, somando shadow DOM. Só o que está escrito nele
_ACTIVE_TEXT = """() => {
  let el = document.activeElement
  while (el && el.shadowRoot && el.shadowRoot.activeElement) el = el.shadowRoot.activeElement
  if (!el || el === document.body || el === document.documentElement) return null
  if (el.tagName === 'IFRAME') return null
  return el.isContentEditable ? el.innerText : (el.value ?? el.textContent ?? '')
}"""


def _landed(page: Page, text: str) -> bool:
    for frame in page.frames:
        try:
            current = frame.evaluate(_ACTIVE_TEXT)
        except PlaywrightError:
            continue
        if isinstance(current, str) and text in current:
            return True
    return False


def enter_text(page: Page, text: str, *, key_delay_ms: int) -> None:
    """Escreve `text` onde está o cursor."""
    if not text:
        return
    if len(text) > SHORT_TEXT:
        try:
            page.keyboard.insert_text(text)
        except PlaywrightError:
            pass
        else:
            if _landed(page, text):
                return
            # Um editor pode desenhar o texto um instante depois: digitar de novo o repetiria
            page.wait_for_timeout(_RECHECK_MS)
            if _landed(page, text):
                return
    page.keyboard.type(text, delay=key_delay_ms)
