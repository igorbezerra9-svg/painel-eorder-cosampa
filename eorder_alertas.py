#!/usr/bin/env python3
"""Avisos de prazo por WhatsApp -- Cosampa Sul.

A cada rodada olha o Painel Gerencial ao vivo (Supabase, tabela `snapshots`,
regiao 'Sul') e monta DOIS tipos de aviso, só pras ordens que o Igor acompanha
(regulada, sem perdas):
  - vai_vencer: ainda aberta e o prazo vence em até JANELA_MIN minutos;
  - vencida:    ainda aberta e o prazo já passou.
A ordem baixada some do Painel Gerencial, então "aberta" = "não baixada".
Ordem SEM equipe (estado 'programáveis') também é avisada, em destaque "SEM EQUIPE" no topo.
As equipes encerram às 18:00 e muita ordem vence 23:59: das 16:00 às 21:00 a mensagem traz também "vencem hoje à noite"
(abertas, prazo hoje depois das 18:00) e há um lembrete de hora em hora (16:12 ... 20:12) com o que segue aberto.
Cada ordem é avisada UMA vez por tipo (estado em alertas_estado.json) e só
dentro do horário 07:00..21:00 (inclusive).

Proteções (pra falha nunca ficar silenciosa nem virar spam):
  - "estou vivo": 1a rodada do dia manda uma mensagem de confirmação. Se ela não
    chegar às 7h, o serviço caiu -- ninguém acha que "sem aviso = sem problema";
  - dados velhos: se o painel não atualiza há mais de IDADE_MAX_DADOS_MIN min, NÃO
    avisa em cima de dado velho; avisa uma vez e avisa quando normalizar;
  - freio: no máximo LIMITE_POR_HORA / LIMITE_POR_DIA mensagens; passou, para e
    avisa uma vez por hora;
  - chave geral: se existir o arquivo alertas_pausado.flag, não envia nada.

Dunning: na mesma rodada manda ao GRUPO DO DUNNING (outro destino, escolhido na janela Conexão do painel) o resumo
da aba Execução (Corte e Recorte Dunning) a cada atualização que trouxe execução nova, com a meta do dia,
e um "Fechamento do dia" na rodada das 19:12. A mensagem traz a produção por região/supervisor (só motos = equipes MM em campo hoje).

Uso:
  python eorder_alertas.py                      # simula agora: só mostra as mensagens
  python eorder_alertas.py --agora "2026-10-07 07:20"   # simula outro horário (dados ao vivo)
  python eorder_alertas.py --enviar             # manda de verdade (precisa WHATSAPP_URL e WHATSAPP_GRUPO)
  python eorder_alertas.py --enviar --loop 10   # repete a cada 10 min
  python eorder_alertas.py --gerar-regras       # relê index.html e atualiza regras_tipos.json
"""
import argparse
import calendar
import json
import os
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta, timezone

AQUI = os.path.dirname(os.path.abspath(__file__))
SB_URL = "https://xnkvpxireoosrnrfwcws.supabase.co"
SB_KEY = ("eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJpc3MiOiJzdXBhYmFzZSIsInJlZiI6Inhua3ZweGlyZW9vc3Juc"
          "mZ3Y3dzIiwicm9sZSI6ImFub24iLCJpYXQiOjE3ODMxMDA3NzIsImV4cCI6MjA5ODY3Njc3Mn0.BaCa1dUZAEHhwcqx9Es-U1oXrICk08J14e4mUkieH9g")

ARQ_REGRAS = os.path.join(AQUI, "regras_tipos.json")
ARQ_ESTADO = os.environ.get("ALERTAS_ESTADO") or os.path.join(AQUI, "alertas_estado.json")
ARQ_PAUSA = os.environ.get("ALERTAS_PAUSA") or os.path.join(AQUI, "alertas_pausado.flag")

# ── configuração ──────────────────────────────────────────────────────
INICIO_MIN, FIM_MIN = 7 * 60, 21 * 60  # avisa de 07:00 até 21:00 (inclusive)
JANELA_MIN = 60                        # "vence em até" N minutos (os dados chegam a cada 30 min)
MAX_CHARS = 3500                       # passou disso, a mensagem é dividida
MAX_POR_EQUIPE = 15                    # equipe com mais ordens que isso mostra as primeiras e "+N"
IDADE_MAX_DADOS_MIN = 45               # painel sem atualizar há mais que isso = dado velho
REAVISO_DADOS_VELHOS_MIN = 60          # painel parado: repete o aviso a cada 1h, em vez de avisar uma vez e calar
LIMITE_POR_HORA = 10
LIMITE_POR_DIA = 40
ESTADO_RETENCAO_DIAS = 3
MAX_BAIXADAS_LISTA = 20                # "baixadas desde o último aviso": mostra as primeiras e "+N"
VERSAO = "2026-12-14 reaviso-painel-parado"              # vai no status do Supabase: dá pra conferir daqui qual versão está rodando na VPS
# A conexão do WhatsApp cai de vez em quando (~a cada 50 min) e volta sozinha em ~5 s: antes de dar por
# desconectado (alarme no painel + envio perdido) o motor espera e confere de novo, até 30 s no total.
RECONFERIR_ESPERAS_S = (10, 10, 10)
FIM_EXPEDIENTE_MIN = 18 * 60          # as equipes encerram; ordem que vence DEPOIS disso (ex.: 23:59) precisa de aviso antes
NOITE_INICIO_MIN = 16 * 60             # daqui até o fim da janela de avisos a mensagem traz "vencem hoje à noite"
CHAMADA_HORAS = range(16, 21)          # lembrete de hora em hora (rodada do :12) com o que segue aberto: 16:12 ... 20:12
QUEDA_SUSPEITA = 0.5                   # painel com menos da metade das ordens da rodada anterior = suspeito, não diz "baixada"
# Linhas do Supabase (tabela snapshots) que o PAINEL lê/escreve: status (motor -> painel) e
# controle (painel -> motor, é o botão de pausa). ALERTAS_SUFIXO='_teste' isola os testes.
SUFIXO_REGIAO = os.environ.get("ALERTAS_SUFIXO", "")
REGIAO_STATUS = "Alertas_status" + SUFIXO_REGIAO
REGIAO_CONTROLE = "Alertas_controle" + SUFIXO_REGIAO
HORARIO_TXT = f"{INICIO_MIN // 60:02d}:00 às {FIM_MIN // 60:02d}:00"
WHATSAPP_URL = os.environ.get("WHATSAPP_URL", "")      # ex.: http://127.0.0.1:3100/send
WHATSAPP_GRUPO = os.environ.get("WHATSAPP_GRUPO", "")  # id do grupo (o serviço de WhatsApp lista)

N = "Numero de Serviço"
PRAZO = "Data Prevista Finalização Trabalhos"


def gerar_regras(index_html=None):
    """Tira do index.html (fonte única das regras do painel) quais códigos são
    regulados e qual a categoria de cada tipo -- evita copiar à mão e desencontrar."""
    index_html = index_html or os.path.join(AQUI, "index.html")
    js = open(index_html, encoding="utf-8").read()
    reg = re.search(r"const TIPO_REGULADA = \{(.*?)\};", js, re.S).group(1)
    cat = re.search(r"const TIPO_SERVICO_CATEGORIA = \{(.*?)\};", js, re.S).group(1)
    def _bloco(nome):
        return re.search(r"const " + nome + r" = \{(.*?)\};", js, re.S).group(1)

    def _listas(blk):
        return {cod: re.findall(r"'([^']*)'", lst) for cod, lst in re.findall(r"'([^']+)'\s*:\s*\[(.*?)\]", blk, re.S)}

    regras = {
        "regulada": sorted(set(re.findall(r"'([A-Z0-9]{6})'\s*:\s*true", reg))),
        "categoria": dict(re.findall(r"'([A-Z0-9]{6})'\s*:\s*'([^']+)'", cat)),
        # classificação do resultado da execução (Dunning): mesma regra da aba Execução
        "resultado": dict(re.findall(r"'([^']+)'\s*:\s*'(PRODUTIVO|IMPRODUTIVO|DEVOLVIDO)'", _bloco("RESULTADO_PRODUTIVIDADE"))),
        "regras_nota": _listas(_bloco("RESULTADO_REGRAS_NOTA")),
        "regras_texto": _listas(_bloco("RESULTADO_REGRAS_TEXTO_RUIM")),
        # equipe -> supervisor (SUPERVISOR_MAP): o Dunning mostra a produção por região/supervisor
        "supervisor": dict(re.findall(r"'([A-Z0-9-]+)'\s*:\s*'([^']+)'", _bloco("SUPERVISOR_MAP"))),
    }
    with open(ARQ_REGRAS, "w", encoding="utf-8") as f:
        json.dump(regras, f, ensure_ascii=False, indent=1)
    return regras


def carregar_regras():
    with open(ARQ_REGRAS, encoding="utf-8") as f:
        r = json.load(f)
    return set(r["regulada"]), r["categoria"]


REGIAO_EQSUP = "Equipes_Supervisor"          # cadastro de supervisor feito pela tela do painel


def buscar_cadastro_supervisor():
    """Equipe que o painel cadastrou DEPOIS da última geração do regras_tipos.json.
    O mapa do index.html só muda quando sai versão nova do painel; o cadastro muda na hora.
    Sem ler isto, a produção por supervisor do Dunning jogaria a equipe nova em "Outras"
    enquanto o painel já a conta no supervisor certo -- os dois contariam diferente."""
    try:
        req = urllib.request.Request(
            SB_URL + f"/rest/v1/snapshots?regiao=eq.{REGIAO_EQSUP}&select=dados", headers=_sb_headers())
        j = json.loads(urllib.request.urlopen(req, timeout=20).read())
        lista = (j[0]["dados"] if j else []) or []
        return {e["codigo"]: e["supervisor"] for e in lista
                if isinstance(e, dict) and e.get("codigo") and e.get("supervisor")}
    except Exception:
        return {}          # sem o cadastro, segue com o mapa do index.html


def carregar_regras_resultado():
    """Mapa de resultado do Dunning, ou None se o regras_tipos.json ainda é o antigo (sem essas chaves)."""
    try:
        with open(ARQ_REGRAS, encoding="utf-8") as f:
            r = json.load(f)
        if not r.get("resultado"):
            return None
        out = {**{k: r[k] for k in ("resultado", "regras_nota", "regras_texto")}, "supervisor": r.get("supervisor") or {}}
        out["supervisor"] = {**out["supervisor"], **buscar_cadastro_supervisor()}
        return out
    except Exception:
        return None


def codigo_tipo(r):
    t = (r.get("Tipo Remessa WIN") or r.get(" Tipo de Serviço") or "").strip().upper()
    return t.split(" - ")[0].strip().split(" ")[0]


def parse_dt(s):
    m = re.search(r"(\d\d)/(\d\d)/(\d{4})\s+(\d\d):(\d\d)", str(s or ""))
    if m:
        return datetime(int(m[3]), int(m[2]), int(m[1]), int(m[4]), int(m[5]))
    m = re.search(r"(\d\d)/(\d\d)/(\d{4})", str(s or ""))
    return datetime(int(m[3]), int(m[2]), int(m[1]), 23, 59) if m else None


def buscar_tdc():
    req = urllib.request.Request(
        SB_URL + "/rest/v1/snapshots?regiao=eq.Sul&select=dados,atualizado_em",
        headers={"apikey": SB_KEY, "Authorization": "Bearer " + SB_KEY})
    j = json.loads(urllib.request.urlopen(req, timeout=60).read())
    return (j[0]["dados"] if j else []), (j[0]["atualizado_em"] if j else None)


def atualizado_local(iso):
    """'2026-10-06T14:23:45+00:00' (UTC) -> datetime local sem fuso."""
    if not iso:
        return None
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone().replace(tzinfo=None)


def classificar(linhas, agora, regulada, categoria):
    """Devolve os avisos que valem AGORA (antes de tirar os já enviados)."""
    itens = []
    limite = agora + timedelta(minutes=JANELA_MIN)
    for r in linhas:
        n = (r.get(N) or "").strip()
        prazo = parse_dt(r.get(PRAZO))
        if not n or not prazo:
            continue
        cod = codigo_tipo(r)
        if cod not in regulada or categoria.get(cod) == "Perdas":   # regulada + sem perdas
            continue
        if prazo < agora:
            alerta = "vencida"
        elif prazo <= limite:
            alerta = "vai_vencer"
        else:
            continue
        itens.append({"os": n, "equipe": (r.get("Código Equipe") or "").strip(), "tipo": cod, "prazo": prazo, "alerta": alerta})
    return itens


def classificar_noite(linhas, agora, regulada, categoria):
    """Regulada sem perdas AINDA ABERTAS com prazo HOJE depois do fim do expediente (normalmente 23:59).
    Nem o aviso de 60 min (só abriria às 22:59) nem o de 'já venceu' pegam isso a tempo de alguém agir."""
    fim = agora.replace(hour=FIM_EXPEDIENTE_MIN // 60, minute=FIM_EXPEDIENTE_MIN % 60, second=0, microsecond=0)
    itens = []
    for r in linhas:
        n = (r.get(N) or "").strip()
        prazo = parse_dt(r.get(PRAZO))
        if not n or not prazo or prazo.date() != agora.date() or prazo <= fim:
            continue
        cod = codigo_tipo(r)
        if cod not in regulada or categoria.get(cod) == "Perdas":
            continue
        itens.append({"os": n, "equipe": (r.get("Código Equipe") or "").strip(), "tipo": cod, "prazo": prazo, "alerta": "noite"})
    return itens


# ── estado (o que já foi avisado, contagem pro freio, "estou vivo", dados velhos) ──
def estado_vazio():
    return {"avisos": {}, "enviadas": [], "heartbeat": "", "dados_velhos": "", "freio_hora": "",
            "ultimo_aviso": "", "ultimo_erro": "", "ultimo_erro_em": "", "pausa_avisada": "", "whatsapp_desde": "",
            "baixadas": {}, "n_linhas": 0, "chamadas": {}, "dunning": {}}


def carregar_estado():
    try:
        with open(ARQ_ESTADO, encoding="utf-8") as f:
            raw = json.load(f)
    except Exception:
        return estado_vazio()
    if "avisos" not in raw:          # formato antigo: só o dicionário de avisos
        raw = {"avisos": raw}
    e = estado_vazio()
    e.update(raw)
    return e


def salvar_estado(estado, agora):
    estado["avisos"] = {k: v for k, v in estado["avisos"].items() if v >= (agora - timedelta(days=ESTADO_RETENCAO_DIAS)).isoformat()}
    estado["enviadas"] = [t for t in estado["enviadas"] if t >= (agora - timedelta(hours=24)).isoformat()]
    estado["baixadas"] = {k: v for k, v in estado["baixadas"].items() if v >= (agora - timedelta(days=ESTADO_RETENCAO_DIAS)).isoformat()}
    estado["chamadas"] = {k: v for k, v in estado["chamadas"].items() if v >= (agora - timedelta(days=ESTADO_RETENCAO_DIAS)).isoformat()}
    tmp = ARQ_ESTADO + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(estado, f, ensure_ascii=False)
    os.replace(tmp, ARQ_ESTADO)


def so_novos(itens, estado):
    return [i for i in itens if f"{i['os']}|{i['alerta']}" not in estado["avisos"]]


def baixadas_novas(linhas, estado, hoje, ignorar_noite=False):
    """Ordens que JÁ foram avisadas hoje e sumiram do painel (= baixadas) e ainda não foram contadas.
    Devolvida não some do painel, então não entra aqui. Painel que encolheu demais é suspeito
    (falha do robô, não baixa em massa): nesse caso não afirma nada."""
    prev = estado.get("n_linhas") or 0
    if prev and len(linhas) < prev * QUEDA_SUSPEITA:
        return []
    abertas = {(r.get(N) or "").strip() for r in linhas}
    avisadas_hoje = {k.split("|")[0] for k, ts in estado["avisos"].items() if ts[:10] == hoje and not (ignorar_noite and k.endswith("|noite"))}
    return sorted(avisadas_hoje - abertas - set(estado["baixadas"]))


# ── Dunning: resumo da aba Execução (Corte e Recorte Dunning) pro grupo do Dunning ──────────────
DUNNING_TIPOS = {"OUTCDN": "Corte Dunning", "OUTRNN": "Recorte Dunning"}      # mesmos tipos do Indicador Comercial
DUNNING_ICONES = {"OUTCDN": "✂️", "OUTRNN": "🔁"}
DUNNING_COBRANCA_HORA = 10                    # a partir daqui a mensagem diz quais motos em campo ainda não produziram (antes disso a lista seria só "todo mundo")
DUNNING_FECHAMENTO_HORA = 19                 # "Fechamento do dia": 1x, na rodada das 19:12 (se perder essa, sai na próxima até o fim da janela)
DUNNING_LIMITE_POR_HORA = 6                    # contador PRÓPRIO: não divide a cota (10/h, 40/dia) dos avisos de prazo
DUNNING_LIMITE_POR_DIA = 60
REGIAO_METAS = "Cortes_Metas"                  # a meta do mês que o Indicador Comercial grava
PENDENTES_EXCLUIDOS = ("programáveis", "a reprogramar")      # igual ao "Planejado" da aba Execução


def _sem_acento(s):
    return "".join(c for c in unicodedata.normalize("NFD", str(s)) if unicodedata.category(c) != "Mn")


def classificar_resultado(r, regras):
    """PRODUTIVO / IMPRODUTIVO / DEVOLVIDO / None -- espelho de _classificarResultado() do index.html."""
    cod = (r.get("Código Resultado") or "").strip().upper()
    if cod in regras["regras_nota"]:
        nota = _sem_acento(re.sub(r"\s+", " ", str(r.get("Nota Codificada") or "").strip().upper()))
        return "PRODUTIVO" if any(_sem_acento(n.upper()) == nota for n in regras["regras_nota"][cod]) else "IMPRODUTIVO"
    if cod in regras["regras_texto"]:
        texto = _sem_acento(str(r.get("Resultado") or "").upper())
        return "IMPRODUTIVO" if any(_sem_acento(t) in texto for t in regras["regras_texto"][cod]) else "PRODUTIVO"
    return regras["resultado"].get(cod)


def _pascoa(ano):
    a, b, c = ano % 19, ano // 100, ano % 100
    d, e = b // 4, b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    return date(ano, (h + l - 7 * m + 114) // 31, (h + l - 7 * m + 114) % 31 + 1)


def _feriados(ano):
    """Mesma lista do Indicador Comercial (comercialFeriados): nacionais + Sexta-feira Santa."""
    s = {date(ano, m, d) for m, d in ((1, 1), (4, 21), (5, 1), (9, 7), (10, 12), (11, 2), (11, 15), (11, 20), (12, 25))}
    s.add(_pascoa(ano) - timedelta(days=2))
    return s


def _dia_util_corte(d):
    """Só segunda a quinta conta meta de Corte, fora feriado E fora a VÉSPERA de feriado (regra do Igor, 05/11/2026:
    20/11 é feriado nacional, então 19/11 não corta). Igual a comercialEhDiaUtilCorte() do index.html."""
    if d.weekday() > 3 or d in _feriados(d.year):
        return False
    amanha = d + timedelta(days=1)
    return amanha not in _feriados(amanha.year)


def meta_do_dia(hoje, metas):
    """Meta do dia (meta do mês / dias úteis) como o Indicador Comercial calcula; None se hoje não conta
    (sexta a domingo, feriado) ou se o mês ainda não tem meta."""
    if not _dia_util_corte(hoje):
        return None
    meta_mes = next((int(m.get("meta") or 0) for m in (metas or []) if m.get("mes") == f"{hoje:%Y-%m}"), 0)
    uteis = sum(1 for d in range(1, calendar.monthrange(hoje.year, hoje.month)[1] + 1) if _dia_util_corte(date(hoje.year, hoje.month, d)))
    return meta_mes / uteis if meta_mes > 0 and uteis else None


def buscar_execucao():
    req = urllib.request.Request(SB_URL + "/rest/v1/snapshots?regiao=eq.Execucao&select=dados,atualizado_em",
                                 headers={"apikey": SB_KEY, "Authorization": "Bearer " + SB_KEY})
    j = json.loads(urllib.request.urlopen(req, timeout=60).read())
    return (j[0]["dados"] if j else []), (j[0]["atualizado_em"] if j else None)


def buscar_metas():
    req = urllib.request.Request(SB_URL + f"/rest/v1/snapshots?regiao=eq.{REGIAO_METAS}&select=dados", headers=_sb_headers())
    j = json.loads(urllib.request.urlopen(req, timeout=60).read())
    return (j[0]["dados"] if j else []) or []


def calcular_dunning(linhas_exec, linhas_tdc, regras):
    """Por tipo: produtivas, improdutivas, devolvidas, pendentes no painel, executadas (prod+improd) e planejado
    (pendentes + executadas) -- a mesma conta da aba Execução filtrada nos tipos do Dunning."""
    out = {c: {"p": 0, "i": 0, "dv": 0, "pend": 0} for c in DUNNING_TIPOS}
    for r in linhas_exec:
        c = codigo_tipo(r)
        if c in out:
            k = classificar_resultado(r, regras)
            if k == "PRODUTIVO":
                out[c]["p"] += 1
            elif k == "IMPRODUTIVO":
                out[c]["i"] += 1
            elif k == "DEVOLVIDO":
                out[c]["dv"] += 1          # devolvida não conta como executada
    for r in linhas_tdc:
        c = codigo_tipo(r)
        if c in out and (r.get("Estado TdC") or "").strip().lower() not in PENDENTES_EXCLUIDOS:
            out[c]["pend"] += 1
    for v in out.values():
        v["e"] = v["p"] + v["i"]
        v["plan"] = v["pend"] + v["e"]
    return out


# Região de cada supervisor de moto (nome de exibição, primeiro nome) -- a ordem é a da mensagem
DUNNING_REGIOES = {"Jorge Luis": ("Juazeiro", "Jorge"), "Helenilton Silva": ("Milagres", "Helenilton"), "Cirllek Nepomuceno": ("Campo Sales", "Cirllek")}


def calcular_regioes(linhas_exec, regras, linhas_tdc=None):
    """Produção de Dunning por supervisor/região, contando SÓ as motos (equipes -MM-) que estão EM CAMPO HOJE: têm ordem
    no painel (fora programáveis / a reprogramar) ou já executaram algum serviço no dia. Equipe de moto cadastrada que
    hoje não tem nada (folga, afastamento) não entra na conta. Por região: produtivas, motos em campo, quantas fizeram
    (>=1 produtiva) e quais ainda não. Equipe de carro (-LB-) fica fora da conta por moto: as produtivas dela só
    aparecem somadas em `carro`. None se o mapa de supervisor não veio."""
    sup = regras.get("supervisor") or {}
    if not sup:
        return None
    prod, carro, campo = {}, 0, set()
    for r in linhas_exec:
        e = (r.get("Recurso/Equipe") or "").strip()
        if "-MM-" in e:
            campo.add(e)                                  # executou qualquer serviço hoje = estava em campo
        if codigo_tipo(r) in DUNNING_TIPOS and classificar_resultado(r, regras) == "PRODUTIVO":
            if "-MM-" in e:
                prod[e] = prod.get(e, 0) + 1
            else:
                carro += 1
    for r in linhas_tdc or []:
        e = (r.get("Código Equipe") or "").strip()
        if "-MM-" in e and (r.get("Estado TdC") or "").strip().lower() not in PENDENTES_EXCLUIDOS:
            campo.add(e)                                  # com ordem no painel = em campo
    em_campo = {}
    for e in campo:
        em_campo.setdefault(sup.get(e), []).append(e)     # chave None = moto fora do cadastro de supervisores
    sups_mm = {sv for e, sv in sup.items() if "-MM-" in e}
    ordem = [sv for sv in DUNNING_REGIOES if sv in sups_mm] + sorted(sv for sv in sups_mm if sv not in DUNNING_REGIOES)
    regioes = []
    for sv in ordem + ([None] if None in em_campo else []):
        eqs = sorted(em_campo.get(sv, []))
        nome, curto = DUNNING_REGIOES.get(sv, (sv, sv.split()[0])) if sv else ("Outras", "sem supervisor")
        regioes.append({"nome": nome, "sup": curto, "prod": sum(prod.get(e, 0) for e in eqs), "tinham": len(eqs),
                        "fizeram": sum(1 for e in eqs if prod.get(e, 0) > 0), "sem": [e for e in eqs if prod.get(e, 0) == 0]})
    return {"regioes": regioes, "carro": carro}


def _virgula(x):
    return f"{x:.1f}".replace(".", ",")


def _equipes_txt(fizeram, tinham):
    """'12 equipes' quando todas as motos em campo produziram; '10 de 12 equipes produziram' quando alguma ainda não."""
    return _pl(tinham, "equipe", "equipes") if fizeram == tinham else f"{fizeram} de {tinham} equipes produziram"


def _bloco_regioes(reg, max_nomes=8, cobrar=True):
    """Bloco 'Por região' da mensagem; vazio se nenhuma moto produziu ainda. `cobrar` = diz quantas motos em campo já
    produziram ("10 de 12") e quais não; antes das 10h fica só "12 equipes", pra não listar a frota inteira de manhã cedo."""
    rs = reg["regioes"]
    if not rs or not any(r["prod"] for r in rs):
        return ""
    linhas = ["📍 *Por região · equipes de moto*"]
    for r in rs:
        if not r["tinham"]:
            linhas.append(f"*{r['nome']} · {r['sup']}*: sem moto em campo hoje")
            continue
        linhas.append(f"*{r['nome']} · {r['sup']}*: {_pl(r['prod'], 'produtiva', 'produtivas')}")
        eq_txt = _equipes_txt(r["fizeram"], r["tinham"]) if cobrar else _pl(r["tinham"], "equipe", "equipes")
        linhas.append(f"  {eq_txt} · média {_virgula(r['prod'] / r['tinham'])} por moto")
    f, t, p = sum(r["fizeram"] for r in rs), sum(r["tinham"] for r in rs), sum(r["prod"] for r in rs)
    if sum(1 for r in rs if r["tinham"]) > 1:
        linhas.append(f"*Total motos*: {_equipes_txt(f, t) if cobrar else _pl(t, 'equipe', 'equipes')} · média {_virgula(p / t if t else 0)} por moto")
    sem = [e for r in rs for e in r["sem"]] if cobrar else []
    if sem:
        linhas.append("⚠️ Sem produzir ainda: " + ", ".join(sem[:max_nomes]) + (f" +{len(sem) - max_nomes}" if len(sem) > max_nomes else ""))
    if reg.get("carro"):
        linhas.append(f"🚗 Equipes de carro: *{_pl(reg['carro'], 'produtiva', 'produtivas')}*")
    return "\n".join(linhas)


def _barra(pct, n=10):
    k = max(0, min(n, int(pct / 100 * n + 0.5)))
    return "▰" * k + "▱" * (n - k)


def _pl(n, sing, plur):
    return f"{n} {sing if n == 1 else plur}"


def montar_dunning(res, agora, hora_exec, anteriores, meta_dia, teste=False, fechamento=False, regioes=None):
    """Mensagem do grupo do Dunning. `anteriores` = executadas por tipo na última mensagem do dia (None = 1ª do dia).
    `fechamento` = resumo final do dia (sem setas de variação; mostra o que ficou pendente)."""
    blocos = []
    for c, nome in DUNNING_TIPOS.items():
        v = res[c]
        if not v["plan"]:                                 # sem ordem desse tipo hoje (ex.: Corte Dunning na sexta): nada a mostrar
            continue
        pct = 100 * v["e"] / v["plan"] if v["plan"] else 0
        delta = v["e"] - (anteriores or {}).get(c, 0) if (anteriores is not None and not fechamento) else 0
        seta = f"  (▲ +{delta})" if delta > 0 else ""
        blocos.append(f"{DUNNING_ICONES[c]} *{nome}*\n{_barra(pct)}  *{pct:.0f}%*\n"
                      f"*{v['e']}* de {v['plan']} {'executada' if v['e'] == 1 else 'executadas'}{seta}\n"
                      f"✔ {_pl(v['p'], 'produtiva', 'produtivas')}  ·  ✖ {_pl(v['i'], 'improdutiva', 'improdutivas')}")
    tot_e = sum(v["e"] for v in res.values())
    tot_plan = sum(v["plan"] for v in res.values())
    tot_p = sum(v["p"] for v in res.values())
    msg = (f"📊 *DUNNING · {'Fechamento do dia' if fechamento else 'Cosampa Sul'}*{' · _teste_' if teste else ''}\n"
           f"_{'Cosampa Sul · ' if fechamento else ''}Execução das {hora_exec} · enviado às {_hm(agora)}_\n\n"
           + "\n\n".join(blocos)
           + f"\n\n━━━━━━━━━━━━━━\n📈 *Total: {tot_e} de {tot_plan} ({100 * tot_e / tot_plan if tot_plan else 0:.0f}%)*"
           + (f"\n📌 Ficaram pendentes: *{tot_plan - tot_e}*" if fechamento else ""))
    if meta_dia:
        meta = int(round(meta_dia))
        pm = 100 * tot_p / meta
        if tot_p >= meta:
            resumo = f"*{tot_p}* produtivas · *meta batida* (+{tot_p - meta})"
        else:
            resumo = f"*{tot_p}* produtivas · {'faltaram' if fechamento else 'faltam'} *{meta - tot_p}*"
        msg += f"\n\n🎯 *Meta do dia: {meta} produtivas*\n{_barra(pm)}  *{pm:.0f}%*\n{resumo}"
    else:
        msg += f"\n\n✅ *Produtivas: {tot_p}* · hoje não tem meta"
    bloco = _bloco_regioes(regioes, cobrar=fechamento or agora.hour >= DUNNING_COBRANCA_HORA) if regioes else ""
    if bloco:
        msg += "\n\n" + bloco
    return msg


def status_dunning(estado, agora, est, **extra):
    d = estado.get("dunning") or {}
    hoje = agora.date().isoformat()
    out = {"estado": est, "enviados_hoje": sum(1 for t in d.get("enviadas", []) if t[:10] == hoje),
           "ultimo": d.get("ultimo", "") if str(d.get("ultimo", ""))[:10] == hoje else "",
           "fechamento_hoje": d.get("fechamento") == hoje}
    out.update(extra)
    return out


def preparar_dunning(agora, linhas_tdc, svc, estado, execucao=None, metas=None):
    """Decide se manda o resumo do Dunning nesta rodada. Devolve (saidas, estado_do_dunning, extras);
    saida = (texto, função que atualiza o estado DEPOIS de enviar com sucesso)."""
    hoje = agora.date().isoformat()
    d = estado.setdefault("dunning", {})
    d["enviadas"] = [t for t in d.get("enviadas", []) if t >= (agora - timedelta(hours=24)).isoformat()]
    dest = (svc or {}).get("destino_dunning")
    if not dest:
        return [], "sem_destino", {}
    extra = {"destino": dest.get("nome")}
    regras = carregar_regras_resultado()
    if not regras:
        print(f"[{agora:%d/%m %H:%M}] Dunning: regras_tipos.json sem o mapa de resultado -- rode --gerar-regras")
        return [], "sem_regras", extra
    try:
        linhas_ex, atualizado = execucao if execucao is not None else buscar_execucao()
        metas = metas if metas is not None else buscar_metas()
    except Exception as e:
        print(f"[{agora:%d/%m %H:%M}] Dunning: não consegui ler a execução/meta ({e})")
        return [], "erro", {**extra, "erro": str(e)[:100]}
    dt_ex = atualizado_local(atualizado)
    idade = (agora - dt_ex).total_seconds() / 60 if dt_ex else None
    extra["execucao_ate"] = _hm(dt_ex) if dt_ex else "?"
    if idade is None or idade > IDADE_MAX_DADOS_MIN:
        return [], "dados_velhos", extra                 # execução parada: não afirma número velho
    res = calcular_dunning(linhas_ex, linhas_tdc, regras)
    total = sum(v["e"] for v in res.values())
    ant = d.get("exec") if d.get("dia") == hoje else None
    fechamento = agora.hour >= DUNNING_FECHAMENTO_HORA and d.get("fechamento") != hoje      # 1x por dia, a partir da rodada das 19:12
    if total == 0:
        return [], "ativo", extra
    if not fechamento and total <= sum((ant or {}).values()):
        return [], "ativo", extra                        # nada novo desde a última mensagem
    ult_hora = sum(1 for t in d["enviadas"] if t > (agora - timedelta(hours=1)).isoformat())
    no_dia = sum(1 for t in d["enviadas"] if t[:10] == hoje)
    if ult_hora >= DUNNING_LIMITE_POR_HORA or no_dia >= DUNNING_LIMITE_POR_DIA:
        print(f"[{agora:%d/%m %H:%M}] Dunning: FREIO ({ult_hora}/hora, {no_dia}/dia)")
        return [], "freio", extra
    teste = bool((svc.get("destino") or {}).get("id")) and svc["destino"]["id"] == dest.get("id")   # mesmo grupo dos avisos = fase de teste
    texto = montar_dunning(res, agora, _hm(dt_ex), ant, meta_do_dia(agora.date(), metas), teste, fechamento, calcular_regioes(linhas_ex, regras, linhas_tdc))
    extra["teste"] = teste

    def _apos(e, res=res, fechamento=fechamento):
        dd = e.setdefault("dunning", {})
        if fechamento:
            dd["fechamento"] = hoje                     # vale pro dia todo; o resumo normal volta se entrar execução nova depois
        dd["dia"] = hoje
        dd["exec"] = {c: v["e"] for c, v in res.items()}
        dd["ultimo"] = agora.isoformat()
        dd.setdefault("enviadas", []).append(agora.isoformat())
    return [(texto, _apos)], "ativo", extra


def dentro_do_horario(agora):
    return INICIO_MIN <= agora.hour * 60 + agora.minute <= FIM_MIN


def _hm(d):
    return f"{d:%H:%M}"


def _quando(prazo, agora, vencida=False):
    """'15:41 · faltam 31 min' / '15:00 · venceu há 10 min' (prazo de outro dia leva a data)."""
    hora = _hm(prazo) if prazo.date() == agora.date() else f"{prazo:%d/%m} {_hm(prazo)}"
    dif = abs((prazo - agora).total_seconds()) / 60
    return f"{hora} · {'venceu há' if vencida else 'faltam'} {_dur_longa(dif)}"


def _dur_longa(minutos):
    m = int(round(minutos))
    if m >= 24 * 60:
        return f"{m // 1440}d{(m % 1440) // 60:02d}h"
    return _dur(m)


def _dur(minutos):
    m = int(round(minutos))
    return f"{m // 60}h{m % 60:02d}" if m >= 60 else f"{m} min"


SEM_EQUIPE = "⚠️ SEM EQUIPE"


def _linhas_equipes(lista, agora, vencida, marcar=None, so_hora=False):
    por_eq = {}
    for i in sorted(lista, key=lambda x: x["prazo"]):
        por_eq.setdefault(i["equipe"] or SEM_EQUIPE, []).append(i)
    linhas = []
    # "sem equipe" vai primeiro: é a que ninguém está olhando
    for eq in sorted(por_eq, key=lambda e: e != SEM_EQUIPE):
        its = por_eq[eq]
        txt = ", ".join(f"{'🆕 ' if marcar and (i['os'], i['alerta']) in marcar else ''}{i['os']} ({_hm(i['prazo']) if so_hora else _quando(i['prazo'], agora, vencida)})"
                        for i in its[:MAX_POR_EQUIPE])
        if len(its) > MAX_POR_EQUIPE:
            txt += f" +{len(its) - MAX_POR_EQUIPE}"
        linhas.append(f"*{eq}*: {txt}")
    return linhas


def montar_mensagens(itens, agora, novos=None, baixadas=(), hora_dados=None, noite=None):
    """A mensagem é a FOTO ATUAL do painel: o que ainda está pendente agora (`itens`), com 🆕 nas que
    acabaram de entrar (só quando mistura com antigas) e a lista do que foi baixado desde o último aviso.
    Assim ninguém fica achando que "ainda são 3" quando já só resta 1.
    Se passar de MAX_CHARS, divide entre equipes e repete o título da seção na continuação."""
    vv = [i for i in itens if i["alerta"] == "vai_vencer"]
    ve = [i for i in itens if i["alerta"] == "vencida"]
    marcar = None
    if novos is not None and 0 < len(novos) < len(itens):
        marcar = {(i["os"], i["alerta"]) for i in novos}
    secoes = []
    if baixadas:
        lista = ", ".join(baixadas[:MAX_BAIXADAS_LISTA]) + (f" +{len(baixadas) - MAX_BAIXADAS_LISTA}" if len(baixadas) > MAX_BAIXADAS_LISTA else "")
        secoes.append((f"✅ *Baixadas* desde o último aviso ({len(baixadas)}): {lista}", []))
    if vv:
        secoes.append((f"⏰ *Vencem em até {JANELA_MIN} min* — ainda não baixadas ({len(vv)})", _linhas_equipes(vv, agora, False, marcar)))
    if ve:
        secoes.append((f"🔴 *Já venceram* — não foram baixadas ({len(ve)})", _linhas_equipes(ve, agora, True, marcar)))
    if noite:    # só vem preenchido de FIM_EXPEDIENTE em diante da janela da tarde/noite; antes disso a lista seria enorme
        fim = agora.replace(hour=FIM_EXPEDIENTE_MIN // 60, minute=FIM_EXPEDIENTE_MIN % 60, second=0, microsecond=0)
        quando = (f"equipe encerra às {_hm(fim)} (faltam {_dur((fim - agora).total_seconds() / 60)})" if agora < fim
                  else f"expediente encerrou às {_hm(fim)}")
        secoes.append((f"🕔 *Vencem hoje à noite* — ainda não baixadas ({len(noite)}) · {quando}", _linhas_equipes(noite, agora, False, None, so_hora=True)))
    if not vv and not ve and not noite:
        if not baixadas:
            return []
        extra = ", já vencida ou vencendo hoje à noite" if noite is not None else " ou já vencida"
        secoes.append((f"Sem pendências: nenhuma ordem vencendo em até {JANELA_MIN} min{extra}.", []))
    cab = f"Cosampa Sul · {_hm(agora)}" + (f" · painel das {hora_dados}" if hora_dados else "")
    msgs, atual = [], cab
    for titulo, eqs in secoes:
        if len(atual) + len(titulo) + 2 > MAX_CHARS:
            msgs.append(atual)
            atual = cab
        atual += "\n\n" + titulo
        for ln in eqs:
            if len(atual) + len(ln) + 1 > MAX_CHARS:
                msgs.append(atual)
                atual = cab + "\n\n" + titulo + " (continuação)"
            atual += "\n" + ln
    msgs.append(atual)
    return msgs


def enviar_whatsapp(texto, finalidade=None):
    """Sem WHATSAPP_GRUPO o serviço manda pro grupo escolhido na janela Conexão do painel
    (finalidade="dunning" -> o grupo do Dunning; senão o dos avisos de prazo)."""
    dados = {"texto": texto}
    if finalidade:
        dados["finalidade"] = finalidade
    elif WHATSAPP_GRUPO:
        dados["grupo"] = WHATSAPP_GRUPO
    corpo = json.dumps(dados).encode("utf-8")
    req = urllib.request.Request(WHATSAPP_URL, data=corpo, headers={"Content-Type": "application/json"}, method="POST")
    for espera in (*RECONFERIR_ESPERAS_S, None):
        try:
            urllib.request.urlopen(req, timeout=30).read()
            return
        except urllib.error.HTTPError as e:
            # 503 = o serviço está sem conexão e NÃO enviou nada: tentar de novo não duplica a mensagem.
            # Qualquer outro erro sobe na hora (pode ter saído; a próxima rodada decide).
            if e.code != 503 or espera is None:
                raise
            time.sleep(espera)


def _texto_vivo(agora, hora_dados, velhos, idade):
    t = (f"🟢 Avisos de prazo ativos · {_hm(agora)}\n"
         f"Regulada, sem perdas · avisos das {INICIO_MIN // 60:02d}:00 às {FIM_MIN // 60:02d}:00\n"
         f"Dados do painel de {hora_dados}")
    if velhos:
        t += f"\n⚠️ Dados desatualizados (há {_dur(idade)}) — avisos pausados até normalizar."
    return t


# ── conversa com o Supabase (status pro painel, pausa vinda do painel) ──
def _sb_headers(extra=None):
    h = {"apikey": SB_KEY, "Authorization": "Bearer " + SB_KEY}
    h.update(extra or {})
    return h


def sb_publicar(regiao, dados_obj):
    """Grava/atualiza uma linha da tabela snapshots (mesmo padrão do robô e do painel)."""
    corpo = json.dumps({"regiao": regiao, "dados": [dados_obj], "atualizado_em": datetime.now(timezone.utc).isoformat()}).encode("utf-8")
    req = urllib.request.Request(SB_URL + "/rest/v1/snapshots", data=corpo, method="POST",
                                 headers=_sb_headers({"Content-Type": "application/json", "Prefer": "resolution=merge-duplicates"}))
    urllib.request.urlopen(req, timeout=30).read()


def buscar_controle():
    """Pedido de pausa gravado pelo painel: {pausado, ate, por, em} -- {} se não existe."""
    try:
        req = urllib.request.Request(SB_URL + f"/rest/v1/snapshots?regiao=eq.{REGIAO_CONTROLE}&select=dados", headers=_sb_headers())
        j = json.loads(urllib.request.urlopen(req, timeout=30).read())
        return (j[0]["dados"] or [{}])[0] if j else {}
    except Exception as e:
        print(f"  (não consegui ler a pausa do painel: {e} -- sigo como se não houvesse pausa)")
        return {}


def pausa_ativa(controle, agora):
    """(ativa?, até quando) -- até=None quer dizer 'até alguém retomar'."""
    if not controle or not controle.get("pausado"):
        return False, None
    ate = controle.get("ate")
    if not ate or ate == "retomar":
        return True, None
    ate_dt = atualizado_local(ate)
    return (ate_dt > agora), ate_dt


def status_servico():
    """Estado do serviço de WhatsApp ({conectado, numero, aguardandoQr}); None se nem responde."""
    try:
        base = WHATSAPP_URL.rsplit("/", 1)[0]
        return json.loads(urllib.request.urlopen(base + "/status", timeout=10).read())
    except Exception:
        return None


def status_servico_confirmado():
    """status_servico() que só devolve "desconectado"/"não responde" depois de reconferir."""
    svc = status_servico()
    esperou = 0
    for espera in RECONFERIR_ESPERAS_S:
        if svc is not None and svc.get("conectado"):
            break
        time.sleep(espera)
        esperou += espera
        svc = status_servico()
    if esperou and svc is not None and svc.get("conectado"):
        print(f"  (WhatsApp tinha caído -- voltou depois de {esperou} s)")
    return svc


def _reavisar_dados_velhos(estado, agora):
    """Primeiro aviso de painel parado -- ou repetição, se já faz tempo demais.

    Antes avisava UMA vez e calava. Em 14/12/2026 o painel parou às 07:08, o
    aviso saiu às 08:11 e depois foram DUAS HORAS de silêncio: quem percebeu
    que estava parado foi o Igor olhando a TV, não a mensagem. Enquanto o
    painel não normalizar, repete a cada REAVISO_DADOS_VELHOS_MIN -- e como o
    texto traz "há {duração}", cada repetição mostra o problema crescendo.
    """
    anterior = estado.get("dados_velhos")
    if not anterior:
        return True
    try:
        ultimo_aviso = datetime.fromisoformat(anterior)
    except (TypeError, ValueError):
        return True
    return (agora - ultimo_aviso).total_seconds() / 60 >= REAVISO_DADOS_VELHOS_MIN


def executar(agora, enviar=False, ignorar_horario=False, usar_estado=True, tdc=None, verificar_idade=True,
             cadencia_min=10, publicar=True, execucao=None, metas=None):
    """Uma rodada. Devolve os textos que (seriam) enviados, na ordem."""
    estado = carregar_estado() if usar_estado else estado_vazio()
    hoje = agora.date().isoformat()
    pub = publicar and enviar        # só publica status em rodada de verdade

    def publicar_status(est, **extra):
        if not pub:
            return
        d = {"estado": est, "cadencia_min": cadencia_min, "horario": HORARIO_TXT, "inicio": f"{INICIO_MIN // 60:02d}:00",
             "enviados_hoje": sum(1 for t in estado["enviadas"] if t[:10] == hoje), "limite_dia": LIMITE_POR_DIA,
             "ultimo_aviso": estado["ultimo_aviso"] if estado["ultimo_aviso"][:10] == hoje else "",
             "ultimo_erro": estado["ultimo_erro"], "ultimo_erro_em": estado["ultimo_erro_em"], "versao": VERSAO}
        d.update(extra)
        try:
            sb_publicar(REGIAO_STATUS, d)
        except Exception as e:
            print(f"  (não consegui publicar o status no painel: {e})")

    if enviar and os.path.exists(ARQ_PAUSA):
        print(f"[{agora:%d/%m %H:%M}] PAUSADO pela chave geral ({os.path.basename(ARQ_PAUSA)}) -- nada enviado")
        publicar_status("pausado", motivo="chave")
        return []
    if not ignorar_horario and not dentro_do_horario(agora):
        print(f"[{agora:%d/%m %H:%M}] fora do horário de avisos ({HORARIO_TXT}) -- nada a fazer")
        publicar_status("fora_horario")
        return []

    whatsapp = {}
    if enviar:
        svc = status_servico_confirmado()
        if svc is None:
            print(f"[{agora:%d/%m %H:%M}] serviço de WhatsApp não responde -- nada enviado")
            publicar_status("servico_off", whatsapp_conectado=False)
            return []
        if not svc.get("conectado"):
            if not estado["whatsapp_desde"]:
                estado["whatsapp_desde"] = agora.isoformat()
                salvar_estado(estado, agora)
            print(f"[{agora:%d/%m %H:%M}] WhatsApp desconectado -- nada enviado")
            publicar_status("whatsapp_off", whatsapp_conectado=False, whatsapp_desde=estado["whatsapp_desde"])
            return []
        if estado["whatsapp_desde"]:
            estado["whatsapp_desde"] = ""
            salvar_estado(estado, agora)
        whatsapp = {"whatsapp_conectado": True}
        if not svc.get("destino") and not WHATSAPP_GRUPO:
            print(f"[{agora:%d/%m %H:%M}] nenhum grupo escolhido ainda (janela Conexão do painel) -- nada enviado")
            publicar_status("sem_destino", **whatsapp)
            return []

    regulada, categoria = carregar_regras()
    linhas, atualizado = tdc if tdc is not None else buscar_tdc()
    dt_dados = atualizado_local(atualizado)
    idade = (agora - dt_dados).total_seconds() / 60 if (verificar_idade and dt_dados) else None
    velhos = idade is not None and idade > IDADE_MAX_DADOS_MIN
    hora_dados = _hm(dt_dados) if dt_dados else "?"
    dados_info = {"dados_ate": hora_dados, "dados_idade_min": round(idade) if idade is not None else None}

    # pausa pedida pelo botão do painel
    pausada, ate = pausa_ativa(buscar_controle() if enviar else {}, agora)

    saidas = []     # (texto, função que atualiza o estado DEPOIS de enviar com sucesso)
    retomada = (not pausada) and bool(estado["pausa_avisada"])
    if pausada:
        if not estado["pausa_avisada"]:
            quando = f"até {_hm(ate)}" if ate else "até serem retomados"
            saidas.append((f"⏸ Avisos de prazo pausados {quando}.", lambda e: e.update(pausa_avisada="1")))
    else:
        if estado["heartbeat"] != hoje:
            def _apos_vivo(e, velhos=velhos):
                e["heartbeat"] = hoje
                if velhos:
                    e["dados_velhos"] = agora.isoformat()
            saidas.append((_texto_vivo(agora, hora_dados, velhos, idade), _apos_vivo))
        elif velhos and _reavisar_dados_velhos(estado, agora):
            saidas.append((f"⚠️ Dados do painel desatualizados desde {hora_dados} (há {_dur(idade)}).\nAvisos pausados até normalizar.",
                           lambda e: e.update(dados_velhos=agora.isoformat())))

    itens, novos, baixadas, noite, chamada_devida = [], [], [], None, False
    if not pausada and not velhos:
        if estado["dados_velhos"]:
            saidas.append((f"✅ Dados do painel normalizados ({hora_dados}). Avisos retomados.", lambda e: e.update(dados_velhos="")))
        itens = classificar(linhas, agora, regulada, categoria)
        novos = so_novos(itens, estado)
        noite = None
        if NOITE_INICIO_MIN <= agora.hour * 60 + agora.minute <= FIM_MIN:
            ja = {i["os"] for i in itens}
            noite = [i for i in classificar_noite(linhas, agora, regulada, categoria) if i["os"] not in ja]
        baixadas = baixadas_novas(linhas, estado, hoje)
        chave_chamada = f"{hoje}|{agora.hour}"
        chamada_devida = bool(noite or baixadas) and agora.hour in CHAMADA_HORAS and agora.minute < 30 and chave_chamada not in estado["chamadas"]
        # baixa de ordem listada só como "vence à noite" não dispara mensagem sozinha: entra no próximo lembrete da hora.
        # Exceção: na ÚLTIMA rodada da janela (20:42) não haverá próximo lembrete, então a baixa avisa na hora
        # (senão o grupo fica a noite toda com "1 aberta" na tela depois de ela já ter sido baixada).
        ultima_rodada = agora.hour * 60 + agora.minute >= FIM_MIN - 30
        gatilho_baixa = (baixadas if ultima_rodada else baixadas_novas(linhas, estado, hoje, ignorar_noite=True)) if baixadas else []
        abertas = {(r.get(N) or "").strip() for r in linhas}
        estado["baixadas"] = {k: v for k, v in estado["baixadas"].items() if k not in abertas}   # voltou pro painel: pode contar de novo
        # só manda quando há novidade (ordem nova na janela OU baixa de uma ordem já avisada); a mensagem traz a foto atual
        msgs = montar_mensagens(itens, agora, novos, baixadas, hora_dados, noite) if (novos or gatilho_baixa or chamada_devida) else []
        for k, m in enumerate(msgs):
            if k == len(msgs) - 1:   # só marca como avisado depois que TODAS as partes saíram
                def _apos_alertas(e, novos=novos, baixadas=baixadas, noite=noite):
                    e["avisos"].update({f"{i['os']}|{i['alerta']}": agora.isoformat() for i in novos})
                    if noite:
                        e["avisos"].update({f"{i['os']}|noite": agora.isoformat() for i in noite})   # pra detectar quando forem baixadas
                    if agora.minute < 30 and agora.hour in CHAMADA_HORAS:
                        e["chamadas"][chave_chamada] = agora.isoformat()
                    e["baixadas"].update({o: agora.isoformat() for o in baixadas})
                    e["ultimo_aviso"] = agora.isoformat()
                saidas.append((m, _apos_alertas))
            else:
                saidas.append((m, lambda e: None))
    saidas_dunning, est_dunning, extra_dunning = [], None, {}
    if enviar and not pausada and not velhos:
        try:
            saidas_dunning, est_dunning, extra_dunning = preparar_dunning(agora, linhas, svc, estado, execucao, metas)
        except Exception as e:                    # o Dunning nunca derruba os avisos de prazo
            print(f"[{agora:%d/%m %H:%M}] Dunning: erro inesperado ({e})")
            est_dunning, extra_dunning = "erro", {"erro": str(e)[:100]}
    if retomada:    # o texto depende do que vem a seguir (senão promete uma lista que não existe)
        if velhos:
            fim = ". Aguardando o painel de ordens normalizar."
        elif novos or baixadas or chamada_devida:
            fim = " — a seguir, o que está aberto agora."
        else:
            fim = ". Nada novo em aberto no momento."
        saidas.insert(0, ("▶ Avisos de prazo retomados" + fim, lambda e: e.update(pausa_avisada="")))
    print(f"[{agora:%d/%m %H:%M}] {len(linhas)} ordens abertas | dados de {hora_dados}"
          + (f" (há {_dur(idade)}{' -- VELHOS' if velhos else ''})" if idade is not None else "")
          + (" | PAUSADO pelo painel" if pausada else "")
          + f" | {len(itens)} no critério | {len(novos)} ainda não avisadas | {len(baixadas)} baixadas | {len(noite or [])} vencem à noite | {len(saidas)} mensagem(ns)")
    if not enviar:
        return [t for t, _ in saidas]

    enviados, freio = [], False
    for texto, apos in saidas:
        ult_hora = sum(1 for t in estado["enviadas"] if t > (agora - timedelta(hours=1)).isoformat())
        no_dia = sum(1 for t in estado["enviadas"] if t[:10] == hoje)
        if ult_hora >= LIMITE_POR_HORA or no_dia >= LIMITE_POR_DIA:
            freio = True
            balde = agora.strftime("%Y-%m-%dT%H")
            if estado["freio_hora"] != balde:        # o próprio aviso de freio sai no máximo 1x por hora
                enviar_whatsapp(f"⚠️ Avisos de prazo pausados: limite de mensagens atingido ({ult_hora}/hora, {no_dia}/dia).\n"
                                "Retomo quando liberar — vale conferir se há algo errado.")
                estado["enviadas"].append(agora.isoformat())
                estado["freio_hora"] = balde
                salvar_estado(estado, agora)
            print(f"[{agora:%d/%m %H:%M}] FREIO: limite atingido ({ult_hora}/hora, {no_dia}/dia) -- o resto fica pra próxima rodada")
            break
        enviar_whatsapp(texto)           # se falhar, levanta -- e esta mensagem NÃO é marcada como enviada
        estado["enviadas"].append(agora.isoformat())
        apos(estado)
        salvar_estado(estado, agora)
        enviados.append(texto)

    for texto, apos in saidas_dunning:            # grupo do Dunning: destino e limites próprios
        try:
            enviar_whatsapp(texto, "dunning")
        except Exception as e:
            print(f"[{agora:%d/%m %H:%M}] Dunning: falha no envio ({e}) -- tenta de novo na próxima rodada")
            est_dunning, extra_dunning = "erro", {**extra_dunning, "erro": str(e)[:100]}
            break
        apos(estado)
        salvar_estado(estado, agora)
        enviados.append(texto)
        print(f"[{agora:%d/%m %H:%M}] Dunning enviado ao grupo do Dunning ({len(texto)} caracteres)")
    if not pausada and not velhos and len(linhas) > 0:
        estado["n_linhas"] = len(linhas)
        salvar_estado(estado, agora)
    dun = {"dunning": status_dunning(estado, agora, est_dunning, **extra_dunning)} if est_dunning else {}
    if pausada:
        publicar_status("pausado", motivo="painel", **whatsapp, **dados_info)
    elif freio:
        publicar_status("freio", **whatsapp, **dados_info, **dun)
    elif velhos:
        publicar_status("dados_velhos", **whatsapp, **dados_info)
    else:
        publicar_status("ativo", **whatsapp, **dados_info, **dun)
    return enviados


def registrar_erro(agora, erro, cadencia_min):
    """Rodada que estourou: guarda o erro no estado e mostra no painel (sem derrubar o laço)."""
    estado = carregar_estado()
    estado["ultimo_erro"] = str(erro)[:140]
    estado["ultimo_erro_em"] = agora.isoformat()
    salvar_estado(estado, agora)
    hoje = agora.date().isoformat()
    try:
        sb_publicar(REGIAO_STATUS, {"estado": "erro", "cadencia_min": cadencia_min, "horario": HORARIO_TXT, "inicio": f"{INICIO_MIN // 60:02d}:00",
                                    "enviados_hoje": sum(1 for t in estado["enviadas"] if t[:10] == hoje), "limite_dia": LIMITE_POR_DIA,
                                    "ultimo_aviso": estado["ultimo_aviso"] if estado["ultimo_aviso"][:10] == hoje else "",
                                    "ultimo_erro": estado["ultimo_erro"], "ultimo_erro_em": estado["ultimo_erro_em"], "versao": VERSAO})
    except Exception as e:
        print(f"  (não consegui publicar o erro no painel: {e})")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("--agora", help='simula esse horário, ex.: "2026-10-07 07:20" (usa os dados ao vivo)')
    ap.add_argument("--enviar", action="store_true", help="manda pro WhatsApp, grava o que já foi avisado e publica o status no painel")
    ap.add_argument("--loop", type=int, metavar="MIN", help="repete a cada MIN minutos")
    ap.add_argument("--cadencia", type=int, metavar="MIN", help="de quantos em quantos minutos o motor roda (o painel usa pra saber se ele parou); padrão: o --loop ou 10")
    ap.add_argument("--gerar-regras", action="store_true", help="atualiza regras_tipos.json a partir do index.html")
    ap.add_argument("--dunning", action="store_true", help="mostra (sem enviar) a mensagem do Dunning com os dados ao vivo")
    a = ap.parse_args()
    if a.gerar_regras:
        r = gerar_regras()
        print(f"regras_tipos.json atualizado: {len(r['regulada'])} códigos regulados, {len(r['categoria'])} categorias")
        sys.exit(0)
    if a.dunning:
        regras_res = carregar_regras_resultado()
        if not regras_res:
            sys.exit("regras_tipos.json sem o mapa de resultado -- rode --gerar-regras")
        tdc_l, _ = buscar_tdc()
        ex_l, ex_at = buscar_execucao()
        agora_d = datetime.now()
        print(montar_dunning(calcular_dunning(ex_l, tdc_l, regras_res), agora_d, _hm(atualizado_local(ex_at)), None, meta_do_dia(agora_d.date(), buscar_metas()),
                             regioes=calcular_regioes(ex_l, regras_res, tdc_l)))
        sys.exit(0)
    if a.enviar and not WHATSAPP_URL:
        sys.exit("Falta WHATSAPP_URL (ex.: http://127.0.0.1:3100/send) -- sem ele só dá pra simular (rode sem --enviar).")
    cadencia = a.cadencia or a.loop or 10
    while True:
        agora = datetime.strptime(a.agora, "%Y-%m-%d %H:%M") if a.agora else datetime.now()
        try:
            msgs = executar(agora, enviar=a.enviar, ignorar_horario=bool(a.agora), usar_estado=a.enviar,
                            verificar_idade=not a.agora, cadencia_min=cadencia, publicar=not a.agora)
            for m in msgs:
                print("\n" + "─" * 40 + "\n" + m)
        except Exception as e:
            print(f"[{agora:%d/%m %H:%M}] ERRO nesta rodada: {e} -- tenta de novo na próxima")
            if a.enviar and not a.agora:
                registrar_erro(agora, e, cadencia)
        if not a.loop:
            break
        time.sleep(a.loop * 60)
