import { useCallback, useEffect, useRef, useState } from 'react'

const CARREGANDO = { dados: null, erro: null, carregando: true }

// Depois de tanto tempo consultando, o painel espaça as consultas: o que está acontecendo continua
// aparecendo, sem martelar o servidor (e o banco) a cada segundo
const DEPOIS_DE_MS = 60000
const INTERVALO_LONGO_MS = 3000

// Busca dados e, se `intervalo(dados)` devolver milissegundos, consulta de novo depois desse tempo.
// Com a aba escondida a consulta pausa, e volta (na hora) quando a aba reaparece.
export function useConsulta(buscar, dependencias = [], { intervalo } = {}) {
  const chave = JSON.stringify(dependencias)
  const [resultado, setResultado] = useState({ chave, ...CARREGANDO })
  const [versao, setVersao] = useState(0)
  const refBuscar = useRef(buscar)
  const refIntervalo = useRef(intervalo)

  useEffect(() => {
    refBuscar.current = buscar
    refIntervalo.current = intervalo
  })

  useEffect(() => {
    let ativo = true
    let temporizador
    let pausada = false
    const inicio = Date.now()

    function agendar(espera) {
      if (!espera) return
      const demorada = Date.now() - inicio > DEPOIS_DE_MS
      temporizador = setTimeout(aoVencer, demorada ? Math.max(espera, INTERVALO_LONGO_MS) : espera)
    }

    function aoVencer() {
      if (document.hidden) {
        pausada = true
        return
      }
      consultar()
    }

    function aoMudarVisibilidade() {
      if (ativo && pausada && !document.hidden) {
        pausada = false
        consultar()
      }
    }

    async function consultar() {
      try {
        const dados = await refBuscar.current()
        if (!ativo) return
        setResultado({ chave, dados, erro: null, carregando: false })
        agendar(refIntervalo.current?.(dados))
      } catch (erro) {
        if (!ativo) return
        // Uma falha passageira não apaga o que já está na tela: tenta de novo na próxima volta
        setResultado((atual) => {
          if (atual.chave === chave && atual.dados) return atual
          return { chave, dados: null, erro, carregando: false }
        })
        agendar(refIntervalo.current?.(null))
      }
    }

    document.addEventListener('visibilitychange', aoMudarVisibilidade)
    consultar()
    return () => {
      ativo = false
      clearTimeout(temporizador)
      document.removeEventListener('visibilitychange', aoMudarVisibilidade)
    }
  }, [chave, versao])

  const recarregar = useCallback(() => setVersao((atual) => atual + 1), [])

  // Resultado de outro recurso (id diferente) nunca aparece enquanto o novo carrega
  const { chave: chaveDoResultado, ...estado } = resultado
  return { ...(chaveDoResultado === chave ? estado : CARREGANDO), recarregar }
}
