import json
import logging
import os
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta

from eorder_execucao_bot import CENTRO_PADRAO, CENTROS_EXECUCAO, EOrderExecucaoBot

# Nas primeiras rodadas da manhã, reconsulta o dia anterior além de hoje --
# cobre serviços que a equipe fechou depois da última rodada de ontem (ex:
# 22h30), que senão nunca seriam capturados (cada rodada só pergunta "hoje").
HORA_LIMITE_RECONSULTA_ONTEM = 7

# Vigia: se a rodada travar (aconteceu de verdade em 14/08/2026 -- ficou 3h+
# preso esperando um download que nunca terminou), o processo nunca solta o
# flock e TODAS as rodadas seguintes ficam sem rodar até alguém notar e matar
# na mão. TdC sozinho já pode esperar até 20min pelo export (ver espera_max em
# fazer_tdc), então 25min de teto dá folga sem deixar travar pra sempre.
WATCHDOG_TIMEOUT_S = 25 * 60

# Cada centro extra e uma sessao a mais no fim da rodada. Sem esticar o
# watchdog junto, ligar os dois extras faria a propria trava matar a rodada no
# meio -- e o log diria "passou de 25min" sem dizer que a culpa era disso.
MINUTOS_POR_CENTRO_EXTRA = 8

# Teto do watchdog, e ele existe por causa de uma conta que me passou batido:
# com DOIS centros extras o limite virava 25 + 16 = 41min, mais do que os
# 30min entre uma rodada e outra. Uma rodada travada sobreviveria ao proprio
# horario da seguinte, e o `flock -n` do cron faria a seguinte ser PULADA --
# perde-se o ciclo inteiro, com um Chrome preso de brinde. Morrer antes da
# proxima batida e melhor: a seguinte comeca limpa. Rodada real com os dois
# extras levou 18min30 (medido em 16/12/2026), entao sobra folga de verdade.
TETO_WATCHDOG_S = 28 * 60

# Quem baixa os centros extras, e NAO e o acesso1. Cada conta do eOrder lista
# no Centro Operativo so os centros que ELA pode ver: em 15/12/2026 o acesso1
# (o da Execucao) oferecia Sul, Enel - Perdas e Telemont - Sul, sem o Leste --
# quem enxerga Leste e Centro Sul e o acesso2. Nao ha disputa: os extras so
# comecam depois das duas threads terminarem, entao o acesso2 ja esta livre.
ACESSO_CENTROS_EXTRAS = "acesso2"

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CRED_FILE = os.path.join(BASE_DIR, "credenciais_eorder.json")
LOG_FILE = os.path.join(BASE_DIR, "automatico.log")

logging.basicConfig(
    filename=LOG_FILE,
    level=logging.INFO,
    format="%(asctime)s %(message)s",
    encoding="utf-8",
)


def log(msg):
    try:
        print(msg)
    except Exception:
        pass
    logging.info(msg)


def carregar_credenciais():
    if not os.path.exists(CRED_FILE):
        log(
            f"❌ Arquivo de credenciais não encontrado: {CRED_FILE} — "
            "copie credenciais_eorder.example.json para credenciais_eorder.json e preencha "
            "com usuário/senha reais do eOrder."
        )
        raise SystemExit(1)
    with open(CRED_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def _fechar(bot):
    try:
        if bot.driver:
            bot.driver.quit()
    except Exception:
        pass


def _descendentes(pid):
    """PIDs de todo mundo debaixo de `pid` na árvore de processos (filhos,
    netos etc.) -- é assim que o Chrome se ramifica (chromedriver -> chrome
    -> zygote -> renderer/gpu/utility...), então só matar o filho direto não
    limpa a árvore inteira."""
    vistos = set()
    fila = [pid]
    while fila:
        p = fila.pop()
        try:
            with open(f"/proc/{p}/task/{p}/children") as f:
                filhos = [int(x) for x in f.read().split()]
        except Exception:
            filhos = []
        for filho in filhos:
            if filho not in vistos:
                vistos.add(filho)
                fila.append(filho)
    return vistos


def _watchdog_forcar_saida(limite=WATCHDOG_TIMEOUT_S):
    log(
        f"⏰ Watchdog: rodada passou de {limite // 60}min sem terminar -- "
        "matando a árvore de processos (Chrome/chromedriver inclusos) e encerrando à "
        "força pra soltar o cadeado e não travar as rodadas seguintes."
    )
    for pid in _descendentes(os.getpid()):
        try:
            os.kill(pid, 9)
        except ProcessLookupError:
            pass
        except Exception:
            pass
    os._exit(1)


def centros_extras_de(cred):
    """Quais centros, alem do Sul, baixar nesta rodada.

    Vem da credencial (`centros_extras: ["leste"]`), nao do codigo: ligar o
    Leste passa a ser editar um JSON na VPS, sem publicar versao nova.
    Centro que nao existe sai da lista com aviso em vez de derrubar a rodada
    inteira do Sul por causa de um erro de digitacao.
    """
    pedidos = cred.get("centros_extras") or []
    if isinstance(pedidos, str):
        pedidos = [pedidos]
    bons = []
    for c in pedidos:
        c = str(c).strip().lower()
        if c in ("", CENTRO_PADRAO):
            continue
        if c not in CENTROS_EXECUCAO:
            log(f"⚠️  Centro extra desconhecido, ignorado: {c}")
            continue
        if c not in bons:
            bons.append(c)
    return bons


def acesso_do_painel(cred, centro):
    """Pergunta ao painel do WhatsApp qual o acesso do eOrder deste centro.

    E la que a pessoa do centro digita o proprio login, na tela "acesso do
    eOrder" -- ela nao precisa de ninguem pra editar arquivo na VPS.

    A URL e o token saem da credencial, NAO do codigo: este repositorio e
    publico, entao token em arquivo versionado aqui e token vazado.

    Devolve None quando ninguem configurou (o 404, que e o caso comum) ou
    quando o painel nao responde. Nos dois casos quem chama cai no arquivo
    local: baixar a Execucao nao pode depender de outro sistema estar no ar.
    """
    p = cred.get("painel") or {}
    url, token = p.get("url"), p.get("token")
    if not url or not token:
        return None
    alvo = (url.rstrip("/") + "/acesso-eorder?completo=1"
            + "&token=" + urllib.parse.quote(str(token))
            + "&regiao=" + urllib.parse.quote(centro))
    # O User-Agent nao e enfeite: o painel esta atras da Cloudflare, que
    # barra o "Python-urllib" padrao com 403 e "error code: 1010" -- um 403
    # que NAO vem do Worker e que ia parecer token errado. Nome generico de
    # proposito: nao tem por que levar dado de ninguem no cabecalho.
    pedido = urllib.request.Request(alvo, headers={"User-Agent": "cosampa-eorder-bot"})
    try:
        with urllib.request.urlopen(pedido, timeout=20) as r:
            d = json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code != 404:
            log(f"⚠️  O painel recusou o pedido do acesso de {centro}: HTTP {e.code}")
        return None
    except Exception as e:
        log(f"⚠️  Não consegui perguntar o acesso de {centro} ao painel: {e}")
        return None
    if d.get("usuario") and d.get("senha"):
        return {"usuario": d["usuario"], "senha": d["senha"]}
    return None


def acesso_do_centro(cred, centro):
    """Qual login do eOrder usar pra baixar este centro.

    Aceita duas formas dentro de `acesso_por_centro`:

        "leste": {"usuario": "...", "senha": "..."}   <- o acesso da pessoa
        "leste": "acesso2"                            <- aponta um ja existente

    A primeira resolve o problema de raiz: cada conta do eOrder lista no
    Centro Operativo SO os centros que ela pode ver -- foi por isso que a
    primeira rodada do Leste falhou com o acesso1. Quem e do Leste entra com
    o proprio acesso e o Leste aparece, sem depender de uma conta nossa ter
    por acaso a permissao certa.

    Sem nada configurado, cai no ACESSO_CENTROS_EXTRAS (hoje o acesso2, o
    unico dos dois que enxerga os tres centros) -- entao ligar um centro
    continua sendo uma linha so.

    Devolve None quando nao ha acesso utilizavel, pra quem chama poder pular
    aquele centro com um aviso em vez de estourar no meio da rodada.
    """
    escolha = (cred.get("acesso_por_centro") or {}).get(centro)
    if isinstance(escolha, str):
        # Apelido de um acesso que ja esta no arquivo.
        escolha = cred.get(escolha.strip())
    if not escolha:
        apelido = cred.get("acesso_centros_extras") or ACESSO_CENTROS_EXTRAS
        escolha = cred.get(apelido)
    if not isinstance(escolha, dict):
        return None
    # Acesso pela metade nao serve: ia tentar logar e falhar la na frente,
    # com uma mensagem do Selenium em vez de "falta a senha".
    if not escolha.get("usuario") or not escolha.get("senha"):
        return None
    return escolha


def baixar_centro_extra(centro, acesso, download_dir, data_str):
    """Baixa a Execucao de outro Centro Operativo, em sessao propria.

    Em sequencia, depois do Sul, de proposito: um terceiro Chrome em
    paralelo custaria algumas centenas de MB numa VPS que fica com ~1 GB
    livre no meio da rodada, e exigiria um login a mais no eOrder. Em
    sequencia custa so os minutos.

    Este export NAO vai pro Supabase -- ele existe pro painel do WhatsApp,
    que le o xlsx em disco. Por isso falhar aqui nao e tragedia: o Sul ja
    terminou e ja publicou antes desta funcao comecar.
    """
    bot = EOrderExecucaoBot(lambda m: log(f"[{centro}] {m}"), download_dir,
                            minimizado=False, centro=centro)
    try:
        bot._start_driver()
        bot._login(acesso["usuario"], acesso["senha"])
        bot.fazer_busca_execucao(data_str)
        return True
    except Exception as e:
        log(f"❌ Execução do centro {centro} falhou: {e}")
        return False
    finally:
        _fechar(bot)


PARTES = ("ambas", "execucao", "tdc")


def _parte_pedida():
    """Qual metade da rodada rodar: --parte=execucao | tdc | ambas.

    Sem argumento, "ambas" -- a rodada de sempre. Nome errado NAO vira
    "ambas" em silencio: isso faria o cron do TdC rodar a Execucao junto e
    duas Execucoes se atropelariam sem ninguem notar.
    """
    for a in sys.argv[1:]:
        if a.startswith("--parte="):
            p = a.split("=", 1)[1].strip().lower()
            if p not in PARTES:
                log(f"❌ --parte={p} não existe. Use: {', '.join(PARTES)}")
                sys.exit(2)
            return p
    return "ambas"


def main():
    cred = carregar_credenciais()
    download_dir = cred.get("download_dir") or os.path.join(os.path.expanduser("~"), "Downloads")
    modo = str(cred.get("modo", "1"))
    parte = _parte_pedida()
    agora = datetime.now()
    data_str = agora.strftime("%d/%m/%Y")

    data_str_ontem = None
    data_alvo_ontem = None
    if agora.hour < HORA_LIMITE_RECONSULTA_ONTEM:
        ontem = agora - timedelta(days=1)
        data_str_ontem = ontem.strftime("%d/%m/%Y")
        data_alvo_ontem = ontem.date().isoformat()

    log(
        f"=== Rodada automática iniciada — {agora.strftime('%d/%m/%Y %H:%M:%S')} — data busca: {data_str}"
        + (f" (+ reconsulta de ontem {data_str_ontem})" if data_str_ontem else "")
        + f" — modo {modo} — parte {parte} ==="
    )

    extras = centros_extras_de(cred)
    if parte == "tdc":
        # Centro extra e Execucao de outro centro: nao e assunto do TdC.
        # Zerado ANTES do watchdog, que mede o limite por numero de extras.
        extras = []
    if extras:
        log(f"Centros extras nesta rodada, depois do Sul: {', '.join(extras)}")
    limite_watchdog = min(
        WATCHDOG_TIMEOUT_S + len(extras) * MINUTOS_POR_CENTRO_EXTRA * 60,
        TETO_WATCHDOG_S)
    watchdog = threading.Timer(limite_watchdog, _watchdog_forcar_saida,
                               args=(limite_watchdog,))
    watchdog.daemon = True
    watchdog.start()
    try:
        if modo == "2":
            tarefas = []
            if parte in ("ambas", "execucao"):
                acesso1 = cred["acesso1"]
                bot1 = EOrderExecucaoBot(lambda m: log(f"[Execução] {m}"), download_dir, minimizado=False)
                tarefas.append((bot1, threading.Thread(
                    target=bot1.executar,
                    args=(acesso1["usuario"], acesso1["senha"], data_str, data_str_ontem, data_alvo_ontem),
                )))
            if parte in ("ambas", "tdc"):
                acesso2 = cred["acesso2"]
                bot2 = EOrderExecucaoBot(lambda m: log(f"[TdC] {m}"), download_dir, minimizado=False)
                tarefas.append((bot2, threading.Thread(
                    target=bot2.executar_tdc,
                    args=(acesso2["usuario"], acesso2["senha"]),
                )))
            for _, t in tarefas:
                t.start()
            for _, t in tarefas:
                t.join()
            for b, _ in tarefas:
                _fechar(b)
        else:
            acesso1 = cred["acesso1"]
            bot = EOrderExecucaoBot(lambda m: log(f"[Único] {m}"), download_dir, minimizado=False)
            try:
                bot._start_driver()
                bot._login(acesso1["usuario"], acesso1["senha"])
                bot.fazer_busca_execucao(data_str)
                if data_str_ontem:
                    bot.fazer_busca_execucao(data_str_ontem, publicar_ao_vivo=False, data_alvo=data_alvo_ontem)
                bot.fazer_tdc()
            except Exception as e:
                log(f"❌ Erro: {e}")
            finally:
                _fechar(bot)

        # Depois do Sul ter baixado E publicado. Cada centro em sessao
        # propria, um de cada vez.
        for centro in extras:
            # O painel vem primeiro: e onde a propria pessoa do centro poe o
            # acesso dela. O arquivo da VPS e a rede de seguranca.
            acesso, de_onde = acesso_do_painel(cred, centro), "painel"
            if not acesso:
                acesso, de_onde = acesso_do_centro(cred, centro), "arquivo da VPS"
            if not acesso:
                log(f"⚠️  Centro {centro} pulado: não há acesso do eOrder "
                    f"configurado pra ele (veja 'acesso_por_centro').")
                continue
            quem = str(acesso.get("usuario", ""))
            log(f"[{centro}] entrando no eOrder como {quem[:4]}*** "
                f"(acesso veio do {de_onde})")
            baixar_centro_extra(centro, acesso, download_dir, data_str)
    finally:
        watchdog.cancel()

    log(f"=== Rodada automática concluída — parte {parte} ===")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log(f"❌ ERRO FATAL: {e}")
        sys.exit(1)
