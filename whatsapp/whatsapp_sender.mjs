// Serviço local de envio de WhatsApp (QR code) -- usado pelo eorder_alertas.py.
// Fica logado como um "WhatsApp Web"; só escuta em 127.0.0.1 (nada de rede externa).
//
//   node whatsapp_sender.mjs           -> sobe o serviço (na 1ª vez gera qr.png pra ler no celular do chip)
//   GET  /status                       -> { conectado, numero, aguardandoQr, destino, destino_dunning }
//   POST /send  { texto, grupo?, finalidade? } -> manda a mensagem; sem "grupo" vai pro grupo escolhido no painel:
//                                         finalidade "dunning" -> o grupo do Dunning; senão o dos avisos de prazo
//
// Configuração pelo PAINEL (janela "Conexão dos avisos"): escolher o grupo, ler o QR de outro
// número, mandar mensagem de teste. O painel e este serviço conversam pelo Supabase, e como o
// banco é legível por qualquer um, TUDO é protegido por uma senha longa (segredo_conexao.txt):
//   - o painel assina cada comando com HMAC-SHA256; sem a assinatura certa o comando é ignorado
//     (também ignora comando velho, repetido ou fora de ordem);
//   - as respostas (lista de grupos, QR) vão criptografadas com AES-256-GCM, mesma senha.
// Sem a senha configurada, a configuração pelo painel fica DESLIGADA.
//
// Arquivos de dados (todos fora do git): auth/ (a sessão do WhatsApp -- quem tem essa pasta tem o
// WhatsApp do chip), destino.json (grupo dos avisos de prazo), destino_dunning.json (grupo do Dunning),
// segredo_conexao.txt, ultimo_comando.json.
import makeWASocket, { useMultiFileAuthState, DisconnectReason, fetchLatestBaileysVersion, Browsers } from '@whiskeysockets/baileys';
import pino from 'pino';
import QRCode from 'qrcode';
import http from 'node:http';
import crypto from 'node:crypto';
import fs from 'node:fs/promises';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const AQUI = path.dirname(fileURLToPath(import.meta.url));
const PASTA_DADOS = process.env.PASTA_DADOS || AQUI;
const PORTA = Number(process.env.PORTA || 3100);
const SUFIXO = process.env.SUFIXO || '';                 // '_teste' isola os testes das linhas de produção
const PASTA_AUTH = path.join(PASTA_DADOS, 'auth');
const ARQ_QR = path.join(PASTA_DADOS, PORTA === 3100 ? 'qr.png' : `qr-${PORTA}.png`);
const ARQ_DESTINO = path.join(PASTA_DADOS, 'destino.json');
const ARQ_DESTINO_DUNNING = path.join(PASTA_DADOS, 'destino_dunning.json');
const ARQ_PERMITIDOS = path.join(PASTA_DADOS, 'destinos_permitidos.json');   // extras manuais (testes)
const ARQ_SEGREDO = path.join(PASTA_DADOS, 'segredo_conexao.txt');
const ARQ_ULTIMO_CMD = path.join(PASTA_DADOS, 'ultimo_comando.json');
const ESPERA_ENTRE_MENSAGENS_MS = [2000, 5000];          // sorteia dentro dessa faixa -- rajada igual é o que o WhatsApp mais estranha
const JANELA_QR_MS = 5 * 60 * 1000;                      // por quanto tempo o QR fica sendo publicado depois de pedido
// Quanto o relógio de quem manda o comando (o PC do Igor) pode divergir deste servidor. Relógio de PC
// de empresa costuma estar minutos fora (medido: ~100 s adiantado), então 2 min barrava comando
// legítimo. Replay continua barrado por outra via: cada comando precisa ter ts MAIOR que o do
// último executado (ultimoTs) e id nunca visto -- esta janela só protege comando que ficou parado
// no banco enquanto o serviço estava desligado.
const TOLERANCIA_RELOGIO_MS = 15 * 60 * 1000;
const SEGREDO_MIN = 12;

const SB_URL = 'https://xnkvpxireoosrnrfwcws.supabase.co';
const SB_KEY = 'eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJpc3MiOiJzdXBhYmFzZSIsInJlZiI6Inhua3ZweGlyZW9vc3JucmZ3Y3dzIiwicm9sZSI6ImFub24iLCJpYXQiOjE3ODMxMDA3NzIsImV4cCI6MjA5ODY3Njc3Mn0.BaCa1dUZAEHhwcqx9Es-U1oXrICk08J14e4mUkieH9g';
const REGIAO_COMANDO = 'Alertas_comando' + SUFIXO;       // painel -> serviço (assinado)
const REGIAO_CONEXAO = 'Alertas_conexao' + SUFIXO;       // serviço -> painel (criptografado)

const log = (...a) => console.log(new Date().toLocaleTimeString('pt-BR'), ...a);
const dorme = ms => new Promise(r => setTimeout(r, ms));
const logger = pino({ level: 'warn' });

let sock = null;
const estado = { conectado: false, numero: null, aguardandoQr: false };
let destino = null;                                      // { id, nome, definido_em } -- grupo que recebe os avisos de prazo
let destinoDunning = null;                               // idem -- grupo que recebe o resumo do Dunning (pode ser o mesmo, na fase de teste)
const FINALIDADES = { prazo: 'avisos de prazo', dunning: 'Dunning' };
const destinoDe = fin => (fin === 'dunning' ? destinoDunning : destino);
let ultimoQr = null;                                     // texto do QR atual (pra gerar a imagem)
const janela = { ate: 0, cmdId: null };                  // enquanto aberta, QR novo vai pro painel

// ─────────────── criptografia compartilhada com o painel ───────────────
const SALT_CHAVES = 'eorder-avisos-conexao-v1';
let chaves = null;                                       // { hmac, aes } derivadas do segredo
function derivarChaves(segredo) {
  const b = crypto.pbkdf2Sync(segredo.normalize('NFC').trim(), SALT_CHAVES, 200000, 64, 'sha256');
  return { hmac: b.subarray(0, 32), aes: b.subarray(32, 64) };
}
function cifrar(obj) {
  const iv = crypto.randomBytes(12);
  const c = crypto.createCipheriv('aes-256-gcm', chaves.aes, iv);
  const enc = Buffer.concat([c.update(JSON.stringify(obj), 'utf8'), c.final()]);
  return { iv: iv.toString('base64'), dados: Buffer.concat([enc, c.getAuthTag()]).toString('base64') };   // texto cifrado + tag (formato do WebCrypto)
}
const hmacHex = msg => crypto.createHmac('sha256', chaves.hmac).update(msg, 'utf8').digest('hex');

let ultimoTs = 0;
const idsVistos = new Set();
function verificarComando(cmd) {
  if (!cmd || !cmd.id || !cmd.acao || !cmd.ts || !cmd.assinatura || typeof cmd.params_json !== 'string') return 'incompleto';
  const esperado = Buffer.from(hmacHex([cmd.id, cmd.acao, cmd.params_json, cmd.ts].join('|')));
  const recebido = Buffer.from(String(cmd.assinatura));
  if (esperado.length !== recebido.length || !crypto.timingSafeEqual(esperado, recebido)) return 'assinatura inválida';
  const ts = new Date(cmd.ts).getTime();
  if (!Number.isFinite(ts)) return 'horário do comando inválido';
  const dif = Math.round((Date.now() - ts) / 1000);     // positivo = comando mais velho que este servidor; negativo = relógio do painel adiantado
  if (Math.abs(dif) * 1000 > TOLERANCIA_RELOGIO_MS) return `comando velho ou relógio fora (diferença de ${dif}s entre o painel e este servidor)`;
  if (ts <= ultimoTs) return 'comando repetido ou fora de ordem';     // vale também depois de reiniciar (ultimoTs vem do disco)
  return null;
}

// ─────────────── Supabase (mesmo padrão do painel e do robô) ───────────────
const cabSb = { apikey: SB_KEY, Authorization: 'Bearer ' + SB_KEY };
async function sbLer(regiao) {
  const r = await fetch(`${SB_URL}/rest/v1/snapshots?regiao=eq.${regiao}&select=dados`, { headers: cabSb });
  if (!r.ok) throw new Error('HTTP ' + r.status);
  const j = await r.json();
  return j[0] ? (j[0].dados || [])[0] || null : null;
}
async function sbGravar(regiao, obj) {
  const r = await fetch(`${SB_URL}/rest/v1/snapshots`, {
    method: 'POST',
    headers: { ...cabSb, 'Content-Type': 'application/json', Prefer: 'resolution=merge-duplicates' },
    body: JSON.stringify({ regiao, dados: obj ? [obj] : [], atualizado_em: new Date().toISOString() }),
  });
  if (!r.ok) throw new Error('HTTP ' + r.status);
}
async function responder(paraId, payload) {
  await sbGravar(REGIAO_CONEXAO, { para: paraId, cifrado: cifrar(payload), em: new Date().toISOString() });
}

// ─────────────── conexão com o WhatsApp ───────────────
async function dataUrlDoQr() { return ultimoQr ? QRCode.toDataURL(ultimoQr, { width: 380, margin: 2 }) : null; }
function estadoBase() { return { conectado: estado.conectado, numero: estado.numero, aguardandoQr: estado.aguardandoQr, destino, destino_dunning: destinoDunning }; }

async function conectar() {
  const { state, saveCreds } = await useMultiFileAuthState(PASTA_AUTH);
  const { version } = await fetchLatestBaileysVersion();
  sock = makeWASocket({ version, auth: state, logger, browser: Browsers.macOS('Desktop'), markOnlineOnConnect: false, syncFullHistory: false });
  sock.ev.on('creds.update', saveCreds);
  sock.ev.on('connection.update', async ({ connection, lastDisconnect, qr }) => {
    if (qr) {
      ultimoQr = qr;
      await QRCode.toFile(ARQ_QR, qr, { width: 460, margin: 2 });
      estado.aguardandoQr = true;
      log('QR atualizado em', path.basename(ARQ_QR), '-- WhatsApp do chip > Aparelhos conectados > Conectar um aparelho');
      if (chaves && janela.cmdId && Date.now() < janela.ate) {
        responder(janela.cmdId, { ...estadoBase(), qr: await dataUrlDoQr() }).catch(e => log('não consegui publicar o QR:', e.message));
      }
    }
    if (connection === 'open') {
      estado.conectado = true;
      estado.aguardandoQr = false;
      estado.numero = (sock.user?.id || '').split(':')[0].split('@')[0];
      ultimoQr = null;
      await fs.rm(ARQ_QR, { force: true });
      log('CONECTADO como', estado.numero);
      if (chaves && janela.cmdId && Date.now() < janela.ate) {
        responder(janela.cmdId, estadoBase()).catch(() => {});
        janela.ate = 0;
      }
    }
    if (connection === 'close') {
      estado.conectado = false;
      const codigo = lastDisconnect?.error?.output?.statusCode;
      if (codigo === DisconnectReason.loggedOut) {
        log('Sessão encerrada -- apagando a sessão local, vai pedir QR de novo');
        await fs.rm(PASTA_AUTH, { recursive: true, force: true });
      } else {
        log('Conexão caiu (código', codigo, ') -- reconectando em 3s');
      }
      await dorme(3000);
      conectar().catch(e => log('erro ao reconectar:', e.message));
    }
  });
}

// Uma mensagem por vez, com pausa aleatória entre elas e "digitando..." antes.
let fila = Promise.resolve();
function enviar(jid, texto) {
  const tarefa = fila.then(async () => {
    await sock.presenceSubscribe(jid).catch(() => {});
    await sock.sendPresenceUpdate('composing', jid).catch(() => {});
    await dorme(900 + Math.random() * 900);
    const r = await sock.sendMessage(jid, { text: texto });
    await sock.sendPresenceUpdate('paused', jid).catch(() => {});
    const [a, b] = ESPERA_ENTRE_MENSAGENS_MS;
    await dorme(a + Math.random() * (b - a));
    return r?.key?.id;
  });
  fila = tarefa.catch(() => {});
  return tarefa;
}

function paraJid(destinoTxt) {
  const d = String(destinoTxt || '').trim();
  if (d.endsWith('@g.us') || d.endsWith('@s.whatsapp.net')) return d;
  if (/^\d{10,15}$/.test(d)) return d + '@s.whatsapp.net';
  return null;
}

// Trava de segurança: o chip pode estar em dezenas de grupos reais. Só envia pros grupos escolhidos
// no painel (destino.json / destino_dunning.json) ou pra ids listados à mão em destinos_permitidos.json (testes).
async function destinoPermitido(jid) {
  if (destino && destino.id === jid) return true;
  if (destinoDunning && destinoDunning.id === jid) return true;
  try {
    const lista = JSON.parse(await fs.readFile(ARQ_PERMITIDOS, 'utf8')).map(x => paraJid(x));
    return lista.includes(jid);
  } catch { return false; }
}

// ─────────────── comandos vindos do painel ───────────────
async function listarGrupos() {
  const g = await sock.groupFetchAllParticipating();
  return Object.values(g).map(x => ({ id: x.id, nome: x.subject, participantes: x.participants?.length || 0 }))
    .sort((a, b) => a.nome.localeCompare(b.nome, 'pt-BR'));
}

async function processarComando(cmd) {
  let params = {};
  try { params = JSON.parse(cmd.params_json || '{}'); } catch { /* sem parâmetros */ }
  const erro = msg => responder(cmd.id, { ...estadoBase(), erro: msg });
  switch (cmd.acao) {
    case 'listar_grupos': {
      if (!estado.conectado) {
        janela.ate = Date.now() + JANELA_QR_MS; janela.cmdId = cmd.id;
        return responder(cmd.id, { ...estadoBase(), qr: await dataUrlDoQr() });
      }
      return responder(cmd.id, { ...estadoBase(), grupos: await listarGrupos() });
    }
    case 'definir_grupo': {
      if (!estado.conectado) return erro('WhatsApp não está conectado');
      const fin = params.finalidade === 'dunning' ? 'dunning' : 'prazo';        // sem "finalidade" = o grupo dos avisos de prazo (como sempre foi)
      const grupos = await listarGrupos();
      const g = grupos.find(x => x.id === params.grupo_id);
      if (!g) return erro('Esse grupo não existe nesse número');
      const novo = { id: g.id, nome: g.nome, definido_em: new Date().toISOString() };
      if (fin === 'dunning') { destinoDunning = novo; await fs.writeFile(ARQ_DESTINO_DUNNING, JSON.stringify(novo)); }
      else { destino = novo; await fs.writeFile(ARQ_DESTINO, JSON.stringify(novo)); }
      log(`GRUPO definido pelo painel [${FINALIDADES[fin]}]:`, g.nome, `(${g.participantes} participantes)`);
      return responder(cmd.id, { ...estadoBase(), grupos });
    }
    case 'testar': {
      if (!estado.conectado) return erro('WhatsApp não está conectado');
      const fin = params.finalidade === 'dunning' ? 'dunning' : 'prazo';
      const alvo = destinoDe(fin);
      if (!alvo) return erro('Nenhum grupo escolhido ainda');
      await enviar(alvo.id, `✅ Teste de ligação — ${FINALIDADES[fin]} (Cosampa Sul).\nSe você está lendo isso, o robô conseguiu enviar uma mensagem neste grupo.`);
      log(`mensagem de teste enviada ao grupo [${FINALIDADES[fin]}]`);
      return responder(cmd.id, { ...estadoBase(), testeEnviado: true });
    }
    case 'conectar': {
      janela.ate = Date.now() + JANELA_QR_MS; janela.cmdId = cmd.id;
      if (estado.conectado) {
        if (params.confirmar_troca !== true) return erro('precisa_confirmar');
        log('TROCA DE NÚMERO pedida pelo painel -- desconectando o número atual');
        destino = null;
        destinoDunning = null;
        await fs.rm(ARQ_DESTINO, { force: true });
        await fs.rm(ARQ_DESTINO_DUNNING, { force: true });
        await responder(cmd.id, { ...estadoBase(), desconectando: true });
        await sock.logout();                    // dispara o 'close' (loggedOut) -> apaga a sessão -> novo QR
        return;
      }
      return responder(cmd.id, { ...estadoBase(), qr: await dataUrlDoQr() });
    }
    default:
      return erro('comando desconhecido');
  }
}

async function lacoDeComandos() {
  let proxima = 5000;
  try {
    const cmd = await sbLer(REGIAO_COMANDO);
    if (cmd && cmd.id && !idsVistos.has(cmd.id)) {
      idsVistos.add(cmd.id);
      if (idsVistos.size > 200) idsVistos.delete(idsVistos.values().next().value);
      const problema = verificarComando(cmd);
      if (problema) {
        log('comando IGNORADO (' + problema + '):', cmd.acao || '?');
      } else {
        ultimoTs = new Date(cmd.ts).getTime();
        await fs.writeFile(ARQ_ULTIMO_CMD, JSON.stringify({ ts: ultimoTs }));
        log('comando do painel:', cmd.acao);
        await processarComando(cmd).catch(async e => { log('erro no comando', cmd.acao, ':', e.message); await responder(cmd.id, { ...estadoBase(), erro: 'falhou: ' + e.message }).catch(() => {}); });
      }
    }
    if (Date.now() < janela.ate) proxima = 2000;      // painel aberto esperando QR: responde mais rápido
  } catch (e) { /* sem rede / Supabase engasgado: tenta de novo */ }
  setTimeout(lacoDeComandos, proxima);
}

// ─────────────── HTTP local ───────────────
function corpo(req) {
  return new Promise((ok, erro) => {
    let s = '';
    req.on('data', c => { s += c; if (s.length > 200_000) { erro(new Error('corpo grande demais')); req.destroy(); } });
    req.on('end', () => { try { ok(JSON.parse(s || '{}')); } catch (e) { erro(e); } });
  });
}
const resp = (res, status, obj) => { res.writeHead(status, { 'Content-Type': 'application/json; charset=utf-8' }); res.end(JSON.stringify(obj)); };

// Página local pra ler o QR direto no computador do serviço (o caminho normal é pela janela do painel).
const PAGINA_QR = `<!doctype html><meta charset="utf-8"><title>Conectar WhatsApp</title>
<body style="font-family:system-ui;text-align:center;margin:30px;background:#f4f6f9;color:#0d1b2a">
<h2>Conectar o WhatsApp do chip</h2>
<p id="msg">No celular do chip: <b>WhatsApp &gt; Aparelhos conectados &gt; Conectar um aparelho</b> e aponte pra imagem abaixo.</p>
<img id="qr" width="380" height="380" style="background:#fff;padding:10px;border-radius:12px">
<script>
const img = document.getElementById('qr'), msg = document.getElementById('msg');
async function ciclo() {
  try {
    const s = await (await fetch('/status')).json();
    if (s.conectado) { img.style.display = 'none'; msg.innerHTML = '✅ <b>Conectado como ' + s.numero + '</b> — pode fechar esta página.'; return; }
    img.src = '/qr.png?' + Date.now();
  } catch (e) {}
  setTimeout(ciclo, 2500);
}
ciclo();
</script>`;

http.createServer(async (req, res) => {
  try {
    if (req.method === 'GET' && req.url === '/status') return resp(res, 200, { ...estado, destino: destino ? { nome: destino.nome, id: destino.id } : null, destino_dunning: destinoDunning ? { nome: destinoDunning.nome, id: destinoDunning.id } : null, comandosDoPainel: !!chaves });
    if (req.method === 'GET' && req.url === '/qr') { res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8' }); return res.end(PAGINA_QR); }
    if (req.method === 'GET' && req.url.startsWith('/qr.png')) {
      try { const b = await fs.readFile(ARQ_QR); res.writeHead(200, { 'Content-Type': 'image/png', 'Cache-Control': 'no-store' }); return res.end(b); }
      catch { return resp(res, 404, { erro: 'sem QR no momento' }); }
    }
    if (!estado.conectado) return resp(res, 503, { erro: 'WhatsApp não conectado' + (estado.aguardandoQr ? ' (aguardando leitura do QR)' : '') });
    if (req.method === 'GET' && req.url === '/grupos') return resp(res, 200, await listarGrupos());
    if (req.method === 'POST' && req.url === '/send') {
      const { grupo, texto, finalidade } = await corpo(req);
      if (!texto) return resp(res, 400, { erro: 'precisa de "texto"' });
      let jid;
      if (finalidade === 'dunning') {                                  // grupo do Dunning, escolhido no painel
        jid = destinoDunning?.id;
        if (!jid) return resp(res, 409, { erro: 'nenhum grupo do Dunning escolhido -- abra a janela Conexão no painel' });
      } else {
        const padrao = !grupo || grupo === 'padrao';
        jid = padrao ? destino?.id : paraJid(grupo);
        if (!jid) return resp(res, padrao ? 409 : 400, { erro: padrao ? 'nenhum grupo escolhido -- abra a janela Conexão no painel' : 'destino inválido' });
      }
      if (!(await destinoPermitido(jid))) {
        log('RECUSADO (fora do grupo escolhido / lista permitida):', jid);
        return resp(res, 403, { erro: 'destino não autorizado' });
      }
      const id = await enviar(jid, String(texto));
      log('enviado para', jid, '(' + String(texto).length + ' caracteres)');
      return resp(res, 200, { ok: true, id });
    }
    resp(res, 404, { erro: 'rota desconhecida' });
  } catch (e) {
    log('erro:', e.message);
    resp(res, 500, { erro: e.message });
  }
}).listen(PORTA, '127.0.0.1', () => log('serviço de WhatsApp ouvindo em http://127.0.0.1:' + PORTA));

// ─────────────── partida ───────────────
async function iniciar() {
  try { destino = JSON.parse(await fs.readFile(ARQ_DESTINO, 'utf8')); log('grupo dos avisos de prazo:', destino.nome); } catch { /* ainda não escolhido */ }
  try { destinoDunning = JSON.parse(await fs.readFile(ARQ_DESTINO_DUNNING, 'utf8')); log('grupo do Dunning:', destinoDunning.nome); } catch { /* ainda não escolhido */ }
  try { ultimoTs = JSON.parse(await fs.readFile(ARQ_ULTIMO_CMD, 'utf8')).ts || 0; } catch { /* primeira vez */ }
  const segredo = (process.env.SEGREDO_CONEXAO || await fs.readFile(ARQ_SEGREDO, 'utf8').catch(() => '')).trim();
  if (segredo.length >= SEGREDO_MIN) {
    chaves = derivarChaves(segredo);
    log('configuração pelo painel LIGADA (comandos assinados + respostas criptografadas)');
    lacoDeComandos();
  } else {
    log(segredo ? `segredo_conexao.txt muito curto (mínimo ${SEGREDO_MIN} caracteres)` : 'sem segredo_conexao.txt', '-- configuração pelo painel DESLIGADA');
  }
  await conectar();
}
iniciar().catch(e => { log('falha ao iniciar:', e.message); process.exit(1); });
