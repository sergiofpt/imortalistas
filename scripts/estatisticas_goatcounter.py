#!/usr/bin/env python3
"""Atualiza data/estatisticas.json com as estatísticas do GoatCounter (conta imortalistas), para a página escondida de estatísticas.

Corre de 15 em 15 minutos no GitHub Actions (.github/workflows/goatcounter-stats.yml) com o token só de leitura no secret
GOATCOUNTER_TOKEN (variável de ambiente; nunca é escrito em lado nenhum). Só usa a biblioteca padrão do Python.

- API v0: /stats/total, /stats/hits (páginas e eventos), /stats/locations, /stats/browsers, /stats/systems, /stats/sizes, /stats/toprefs.
- Portugal vs outros países: o Worker manda, de cada hit, uma cópia origem/<pt|fora>/<caminho> (país do Cloudflare; sem IP nem UA). Ficam em
  "por_origem": {"pt": {...}, "fora": {...}} com total, dias, paginas, relatorios, aparelhos e paises (PT / os outros), e "origem_desde"
  (03-10-2026 23:00 PT; antes disso as visitas não têm origem e só contam no geral). Os totais gerais não mudam (origem/… é ignorado).
- Sem cortes: todos os caminhos (hits, paginação com exclude_paths até more=false) e listas completas de países / browsers / sistemas /
  tamanhos / origens (offset até more=false); páginas e aparelhos ficam todos no JSON, desde 01-10-2026 (sem janela de 366 dias).
- Sem IPs nem dados pessoais: só contagens agregadas, nomes de páginas, ficheiros de relatórios, países, browsers, sistemas,
  tamanhos de ecrã e nomes de sites de origem (sem caminhos nem parâmetros).
- Tolerante: conta sem dados = JSON com zeros (a API responde 404 a /stats/* enquanto o site não tem dados: conta como "sem dados"); erro na API ou token em falta = aviso e saída 0, sem tocar no JSON anterior;
  uma secção opcional que falhe fica com o valor anterior.
- Respeita o rate limit (4 pedidos/s): pausa entre pedidos e, num 429, espera o X-Rate-Limit-Reset.
- Só grava se os dados mudarem (o campo atualizado_em não conta), para o workflow só fazer commit quando há novidades.
- Contagens = todas as visitas e aberturas: a API só expõe "count" (visitantes), mas o Worker do site envia uma sessão aleatória nova
  (UUID) em cada pedido, por isso cada pedido conta como um novo visitante (= cada visita, abertura de PDF, aparelho e cópia de origem).
  O no_sessions:true sozinho não chegava (o GoatCounter conta cada caminho 1 vez por sessão de 8 h): até 04-10-2026 os aparelhos e as
  origens/* (sem IP nem user-agent = uma só sessão partilhada) ficavam presos a 1 por caminho, e visitas repetidas do mesmo IP+browser não contavam.
- Além dos totais, grava hoje / 7 dias / 30 dias (visitas e aberturas) e as aberturas de PDFs por dia (dias[].aberturas).
- Repartição por dia para o seletor de 7/30/90 dias do painel: cada página, relatório e aparelho leva "por_dia"
  (o dia já vem em hits[].stats[].daily, desde 01-10-2026; um dia em falta é zero, não é um número inventado).
  Países, browsers, sistemas, tamanhos e origens não trazem o dia na lista: pede-se cada dia da janela (e, nas
  execuções seguintes, só os dias em falta mais hoje e ontem) e fica em "por_dia" + "detalhe_dias" (os dias pedidos
  com sucesso). O painel só limita esses cartões quando o período escolhido está todo em detalhe_dias.
- Aparelhos: com cada visita o Worker envia o evento aparelho/<tipo>/<slug> (título = rótulo, ex. "iPhone XR / 11"; sem IP nem user-agent).
  Ficam em "aparelhos" (+ "aparelhos_desde", o 1.º dia com eventos) (contagem por rótulo; iPhone/iPad = estimativa pelo ecrã), não contam como visitas nem aberturas, e os países /
  browsers / sistemas / tamanhos / origens são pedidos só para as páginas e PDFs (include_paths), para os eventos de aparelho não os somarem.
- PDFs abertos vs descarregados: o Worker conta a abertura como o evento reports/<f>.pdf (formato de sempre) e o botão Descarregar
  (?dl=1) como download/<f>.pdf (desde DL_DESDE; antes, os downloads contavam como aberturas). Por relatório: abertos_pt/en,
  descarregados_pt/en, pt, en e total (pt/en/total = abertos + descarregados); totais pdf_abertos, pdf_descarregados, pdf_pt, pdf_en.

- Páginas: desde 10-10-2026 o site está em https://imortalistas.com e as visitas chegam como /inicio.html em vez de /imortalistas/inicio.html.
  O histórico no GoatCounter não é reescrito: "paginas" junta as duas formas (pagina_canonica: sem o prefixo /imortalistas; '', '/', '/index.html',
  '/imortalistas' e '/imortalistas/' = '/'; <pasta>/index.html = <pasta>/), no geral e em por_origem. Um URL absoluto (github.io ou imortalistas.com)
  conta na mesma linha. reports/, download/ e aparelho/ continuam eventos, mesmo com o prefixo /imortalistas. origem/pt/ (caminho vazio) é a página inicial.

- Ao vivo: o Worker sf-site (cf_worker/src/stats.js, GET /s/<chave>) calcula o MESMO JSON na hora (mesma lógica; testes de paridade); o painel lê
  primeiro o Worker e este ficheiro/workflow fica como reserva. Qualquer mudança aqui tem de ir também para o stats.js do Worker.

Uso: GOATCOUNTER_TOKEN=... python3 scripts/estatisticas_goatcounter.py [--saida data/estatisticas.json] [--hoje AAAA-MM-DD]
"""
import argparse, datetime as dt, json, os, re, sys, time, urllib.error, urllib.parse, urllib.request

API = os.environ.get('GOATCOUNTER_API', 'https://imortalistas.goatcounter.com/api/v0')  # GOATCOUNTER_API só para testes locais
RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INICIO = dt.datetime(2026, 10, 1, tzinfo=dt.timezone.utc)  # a contagem começou em outubro de 2026
RE_PDF = re.compile(r'^/?(reports/[A-Za-z0-9._-]+\.pdf)$')      # abertura (formato de sempre)
RE_DL = re.compile(r'^/?download/([A-Za-z0-9._-]+\.pdf)$')      # download (botão Descarregar, ?dl=1 no Worker)
RE_AP = re.compile(r'^/?aparelho/(iphone|ipad|android|android-tablet|computador|outro)/([a-z0-9-]{1,60})$')  # evento do aparelho (Worker)
RE_OR = re.compile(r'^/?origem/(pt|fora)/(.{0,1000})$')  # cópia do Worker com o grupo de origem (Portugal / outros países); vazio = página inicial "/" (imortalistas.com)
RE_PREFIXO = re.compile(r'^/imortalistas(?=/|$)')  # prefixo do GitHub Pages (antes de 10-10-2026); em imortalistas.com as páginas chegam sem ele

def pagina_canonica(path):
    """Junta as duas formas do mesmo caminho: /imortalistas/x.html (GitHub Pages, até 10-10-2026) e /x.html (imortalistas.com, depois).

    As mesmas regras do Worker: tira ?… e #…, o prefixo /imortalistas (também repetido, ou sem a barra inicial),
    e trata '', '/', '/index.html', '/imortalistas' e '/imortalistas/' como '/'. <pasta>/index.html fica <pasta>/.
    Um URL absoluto (https://sergiofpt.github.io/… ou https://imortalistas.com/…) entra na mesma linha.
    """
    p = str(path or '').split('?')[0].split('#')[0].strip()
    p = re.sub(r'^[a-z][a-z0-9+.-]*://[^/]+', '', p, flags=re.I)
    if not p.startswith('/'): p = '/' + p
    while RE_PREFIXO.match(p):
        p = RE_PREFIXO.sub('', p, count=1) or '/'
        if not p.startswith('/'): p = '/' + p
    if p.endswith('/index.html'): p = p[:-len('index.html')] or '/'
    return p or '/'
ORIGEM_DESDE = '2026-10-03T22:00:00Z'  # 03-10-2026 23:00 (PT): a partir daqui as visitas têm origem
DL_DESDE = '2026-10-03'  # a partir deste dia os downloads contam à parte; antes contavam como aberturas
VAZIO = {'versao': 1, 'atualizado_em': None, 'desde': None, 'descarregados_desde': DL_DESDE,
         'total': {'visitas': 0, 'visitas_30d': 0, 'visitas_90d': 0, 'aberturas_pdf': 0,
                   'visitas_hoje': 0, 'visitas_7d': 0, 'aberturas_hoje': 0, 'aberturas_7d': 0, 'aberturas_30d': 0,
                   'pdf_abertos': 0, 'pdf_descarregados': 0, 'pdf_pt': 0, 'pdf_en': 0},
         'dias': [], 'paginas': [], 'relatorios': [], 'aparelhos': [], 'paises': [], 'browsers': [], 'sistemas': [], 'tamanhos': [], 'origens': []}

def aviso(msg):
    print(f'::warning::{msg}' if os.environ.get('GITHUB_ACTIONS') else f'AVISO: {msg}')

class ErroAPI(Exception):
    def __init__(self, msg, codigo=None): super().__init__(msg); self.codigo = codigo
class SemDados(Exception): pass  # 404 em /stats/*: o site ainda não tem dados (não é erro)

_ultimo = [0.0]
def pedido(caminho, token, **q):
    """GET à API com pausas (rate limit) e até 3 novas tentativas em 429/5xx/erros de rede."""
    url = API + caminho + ('?' + urllib.parse.urlencode({k: v for k, v in q.items() if v is not None}) if q else '')
    for tent in range(4):
        espera = 0.3 - (time.monotonic() - _ultimo[0])
        if espera > 0: time.sleep(espera)
        _ultimo[0] = time.monotonic()
        req = urllib.request.Request(url, headers={'Authorization': f'Bearer {token}', 'Content-Type': 'application/json', 'Accept': 'application/json'})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                if r.headers.get('X-Rate-Limit-Remaining') == '0':
                    time.sleep(min(10.0, float(r.headers.get('X-Rate-Limit-Reset') or 1)))
                return json.loads(r.read().decode('utf-8') or '{}')
        except urllib.error.HTTPError as e:
            if e.code == 429 or e.code >= 500:
                try: pausa = float(e.headers.get('X-Rate-Limit-Reset') or 0)
                except ValueError: pausa = 0
                time.sleep(min(10.0, max(pausa, 1.5 * (tent + 1)))); continue
            if e.code == 404: raise SemDados(caminho)
            raise ErroAPI(f'{caminho}: HTTP {e.code}', e.code)
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
            time.sleep(1.5 * (tent + 1)); continue
    raise ErroAPI(f'{caminho}: sem resposta válida depois de 4 tentativas')

def nome_limpo(s, origem=False):
    s = re.sub(r'[\x00-\x1f\x7f]', '', str(s or '')).strip()
    if origem:  # só o nome do site de origem: sem esquema, caminho, parâmetros nem e-mails
        s = re.sub(r'^[a-z][a-z0-9+.-]*://', '', s, flags=re.I).split('/')[0].split('?')[0].split('#')[0]
        if '@' in s: s = '(oculto)'
    return s[:100] or '(desconhecido)'

def inteiro(x):
    try: return max(0, int(x))
    except (TypeError, ValueError): return 0

def lista_stats(token, pagina, ini, fim, origem=False, incluir=None):
    """Lista completa (sem corte): 100 de cada vez, com offset, até a API dizer more=false."""
    todos, off = [], 0
    while True:
        d = pedido(f'/stats/{pagina}', token, start=ini, end=fim, limit=100, offset=off or None, include_paths=','.join(map(str, incluir)) if incluir else None)
        st = d.get('stats') or []
        todos += st; off += len(st)
        if not d.get('more') or not st: break
    return [{'id': nome_limpo(s.get('id'))[:40], 'nome': nome_limpo(s.get('name') or ('' if origem else s.get('id')), origem), 'visitas': inteiro(s.get('count'))}
            for s in todos if inteiro(s.get('count')) > 0]

def periodo(agora=None):
    """(início, fins): início = 01-10-2026 (início da contagem: tudo o que já passou, sem janela); fins = [hora atual arredondada para baixo + 1 h (nunca mais
    de 1 h no futuro), hora atual arredondada para baixo] — o segundo só é usado se a API rejeitar o primeiro."""
    base = (agora or dt.datetime.now(dt.timezone.utc)).replace(minute=0, second=0, microsecond=0)
    ini_dt = INICIO
    f = lambda x: x.strftime('%Y-%m-%dT%H:%M:%SZ')
    return ini_dt, f(ini_dt), [f(base + dt.timedelta(hours=1)), f(base)]

def recolher(token, hoje):
    ini_dt, ini, fins = periodo()
    for n, fim in enumerate(fins):
        try: return _recolher(token, hoje, ini_dt, ini, fim)
        except (ErroAPI, SemDados) as e:
            # fim no futuro rejeitado (400/422) ou 404: repetir uma vez com a hora atual arredondada para baixo
            if n == 0 and (isinstance(e, SemDados) or e.codigo in (400, 422)): continue
            if isinstance(e, SemDados): return _vazio(hoje, ini_dt), ini, fim
            raise

def _vazio(hoje, ini_dt):
    out = json.loads(json.dumps(VAZIO)); out['desde'] = ini_dt.date().isoformat()
    out['dias'] = [{'dia': d, 'visitas': 0, 'aberturas': 0} for d in ((hoje - dt.timedelta(days=i)).isoformat() for i in range(89, -1, -1)) if d >= INICIO.date().isoformat()]
    return out

def _recolher(token, hoje, ini_dt, ini, fim):
    # todos os caminhos (páginas e eventos), 100 de cada vez, até more=false (sem limite de páginas)
    hits, vistos, k = [], [], -1
    while True:
        k += 1
        try: d = pedido('/stats/hits', token, start=ini, end=fim, limit=100, exclude_paths=','.join(map(str, vistos)) or None)
        except SemDados:
            if k == 0: raise  # site sem dados
            break  # página seguinte sem dados: fica o que já veio
        ja = set(vistos); novos = [h for h in (d.get('hits') or []) if h.get('path_id') is None or h.get('path_id') not in ja]
        ids = [h.get('path_id') for h in novos if h.get('path_id') is not None]
        hits += novos; vistos += ids
        if not d.get('more') or not ids: break  # fim, ou sem caminhos novos (evita ciclo infinito)
    try: tot = pedido('/stats/total', token, start=ini, end=fim)
    except SemDados: tot = {}
    # relatórios: ficheiro → id (data/reports.json do próprio repositório)
    fich = {}
    try:
        for r in json.load(open(os.path.join(RAIZ, 'data', 'reports.json'), encoding='utf-8')).get('relatorios', []):
            if r.get('ficheiro'): fich[r['ficheiro']] = (r.get('id'), 'pt')
            if r.get('ficheiro_en'): fich[r['ficheiro_en']] = (r.get('id'), 'en')
    except (OSError, ValueError): pass
    extra = any(RE_AP.match(str(h.get('path') or '')) or RE_OR.match(str(h.get('path') or '')) for h in hits if h.get('event'))
    incluir = [h.get('path_id') for h in hits if h.get('path_id') is not None and not (h.get('event') and (RE_AP.match(str(h.get('path') or '')) or RE_OR.match(str(h.get('path') or ''))))]
    out = json.loads(json.dumps(VAZIO))
    out['desde'] = ini_dt.date().isoformat()
    out.update(agregar([h for h in hits if not (h.get('event') and RE_OR.match(str(h.get('path') or '')))], fich, hoje))
    # Portugal vs outros países: as cópias origem/<pt|fora>/<caminho> do Worker, com o caminho original
    grupos, or_dias = {'pt': [], 'fora': []}, set()
    for h in hits:
        mo = RE_OR.match(str(h.get('path') or '')) if h.get('event') else None
        if not mo: continue
        # página do site, com ou sem /imortalistas; caminho vazio (origem/pt/) = '/'. reports/, download/ e aparelho/ continuam eventos
        base = pagina_canonica(mo.group(2))
        evento = base.lstrip('/').startswith(('reports/', 'download/', 'aparelho/'))
        grupos[mo.group(1)].append(dict(h, path=(base.lstrip('/') if evento else base), event=evento))
        for x in h.get('stats') or []:
            dia = str(x.get('day') or '')[:10]
            if re.match(r'^\d{4}-\d{2}-\d{2}$', dia) and inteiro(x.get('daily')) > 0: or_dias.add(dia)
    if grupos['pt'] or grupos['fora']:
        out['por_origem'] = {g: agregar(grupos[g], fich, hoje) for g in ('pt', 'fora')}
        out['origem_desde'] = ORIGEM_DESDE
    if inteiro(tot.get('total')) and not out['total']['visitas'] and not out['total']['aberturas_pdf']:
        out['total']['visitas'] = max(0, inteiro(tot.get('total')) - inteiro(tot.get('total_events')))
    out['_incluir'] = incluir if extra and incluir else None  # só se houver eventos de aparelho/origem (sem IP nem UA)
    return out, ini, fim

def dia_valido(s):
    dia = str((s or {}).get('day') or '')[:10]
    return dia if re.match(r'^\d{4}-\d{2}-\d{2}$', dia) else ''

def somar_dias(dest, stats, campo=None):
    """Soma stats[].daily em dest[dia]. Sem stats, não inventa dias. campo=None soma o número; senão soma esse contador do relatório."""
    if not isinstance(stats, list): return False
    for s in stats:
        dia, n = dia_valido(s), inteiro(s.get('daily'))
        if not dia or not n: continue
        if campo is None: dest[dia] = dest.get(dia, 0) + n
        else:
            slot = dest.setdefault(dia, {'abertos_pt': 0, 'abertos_en': 0, 'descarregados_pt': 0, 'descarregados_en': 0})
            slot[campo] = slot.get(campo, 0) + n
    return True

def agregar(hits, fich, hoje):
    """Páginas, relatórios (abertos/descarregados, PT/EN), aparelhos, série diária e totais de uma lista de hits."""
    paginas, rel, por_dia, pdf_dia, aps, ap_dias = {}, {}, {}, {}, {}, set()
    for h in hits:
        path, n = str(h.get('path') or ''), inteiro(h.get('count'))
        # o mesmo evento pode vir como /imortalistas/reports/….pdf (github.io) ou reports/….pdf (imortalistas.com)
        alvo = pagina_canonica(path) if h.get('event') and 'imortalistas' in path.lower() else path
        ma = RE_AP.match(alvo) if h.get('event') else None
        if ma:
            k = ma.group(1) + '/' + ma.group(2)
            nome = nome_limpo(h.get('title') or ma.group(2))[:60]
            a = aps.setdefault(k, {'id': k, 'tipo': ma.group(1), 'nome': nome, 'estimativa': ma.group(1) in ('iphone', 'ipad') and nome not in ('iPhone', 'iPad'), 'visitas': 0, 'por_dia': {}})
            a['visitas'] += n
            if isinstance(h.get('stats'), list):
                somar_dias(a.setdefault('por_dia', {}), h.get('stats')); a['_dia'] = True
            for s in h.get('stats') or []:
                dia = dia_valido(s)
                if dia and inteiro(s.get('daily')) > 0: ap_dias.add(dia)
            continue
        if h.get('event'):
            m, tipo = RE_PDF.match(alvo), 'abertos'
            if m: f = m.group(1)
            else:
                m, tipo = RE_DL.match(alvo), 'descarregados'
                if not m: continue
                f = 'reports/' + m.group(1)
            rid, lng = fich.get(f, (None, 'en' if f.endswith('_en.pdf') else 'pt'))
            chave = rid or f
            e = rel.setdefault(chave, {'id': rid, 'ficheiro': None if rid else f, 'pt': 0, 'en': 0, 'total': 0,
                                       'abertos_pt': 0, 'abertos_en': 0, 'descarregados_pt': 0, 'descarregados_en': 0, 'por_dia': {}})
            e[lng] += n; e['total'] += n; e[f'{tipo}_{lng}'] += n
            if isinstance(h.get('stats'), list):
                somar_dias(e.setdefault('por_dia', {}), h.get('stats'), f'{tipo}_{lng}'); e['_dia'] = True
            for s in h.get('stats') or []:
                dia = dia_valido(s)
                if dia: pdf_dia[dia] = pdf_dia.get(dia, 0) + inteiro(s.get('daily'))
        else:
            p = nome_limpo(pagina_canonica(path))  # /imortalistas/x.html e /x.html contam como a mesma página
            slot = paginas.setdefault(p, {'visitas': 0, 'por_dia': {}})
            slot['visitas'] += n
            if isinstance(h.get('stats'), list):
                somar_dias(slot.setdefault('por_dia', {}), h.get('stats')); slot['_dia'] = True
            for s in h.get('stats') or []:
                dia = dia_valido(s)
                if dia: por_dia[dia] = por_dia.get(dia, 0) + inteiro(s.get('daily'))
    dias = [(hoje - dt.timedelta(days=i)).isoformat() for i in range(89, -1, -1)]
    serie = [{'dia': d, 'visitas': por_dia.get(d, 0), 'aberturas': pdf_dia.get(d, 0)} for d in dias if d >= INICIO.date().isoformat()]
    out = {'dias': serie}
    def fechar(obj):
        if obj.pop('_dia', None): return
        obj.pop('por_dia', None)
    for v in paginas.values(): fechar(v)
    for e in rel.values():
        fechar(e)
        if 'por_dia' in e: e['por_dia'] = {d: {k: n for k, n in slot.items() if n} for d, slot in e['por_dia'].items() if any(slot.values())}
    for a in aps.values(): fechar(a)
    out['paginas'] = sorted(({'path': p, 'visitas': v['visitas'], **({'por_dia': v['por_dia']} if 'por_dia' in v else {})} for p, v in paginas.items() if v['visitas'] > 0), key=lambda x: (-x['visitas'], x['path']))  # todas
    out['relatorios'] = sorted((v for v in rel.values() if v['total'] > 0), key=lambda x: (-x['total'], x['id'] or x['ficheiro']))
    out['aparelhos'] = sorted((v for v in aps.values() if v['visitas'] > 0), key=lambda x: (-x['visitas'], x['nome']))  # todos
    if out['aparelhos'] and ap_dias: out['aparelhos_desde'] = min(ap_dias)  # 1.º dia com eventos de aparelho
    out['total'] = {'visitas': sum(v['visitas'] for v in paginas.values()), 'visitas_30d': sum(x['visitas'] for x in serie[-30:]),
                    'visitas_90d': sum(x['visitas'] for x in serie), 'aberturas_pdf': sum(v['total'] for v in rel.values()),
                    'visitas_hoje': sum(x['visitas'] for x in serie[-1:]), 'visitas_7d': sum(x['visitas'] for x in serie[-7:]),
                    'aberturas_hoje': sum(x['aberturas'] for x in serie[-1:]), 'aberturas_7d': sum(x['aberturas'] for x in serie[-7:]),
                    'aberturas_30d': sum(x['aberturas'] for x in serie[-30:]),
                    'pdf_abertos': sum(v['abertos_pt'] + v['abertos_en'] for v in rel.values()), 'pdf_descarregados': sum(v['descarregados_pt'] + v['descarregados_en'] for v in rel.values()),
                    'pdf_pt': sum(v['pt'] for v in rel.values()), 'pdf_en': sum(v['en'] for v in rel.values())}
    return out

def repartir_dimensoes(token, novo, anterior, hoje, incluir, dims):
    """Pede países, browsers, sistemas, tamanhos e origens dia a dia. Guarda só dias que a API devolveu.

    Nas execuções seguintes repete hoje e ontem (ainda mudam) e os dias da janela que ainda não estão em detalhe_dias.
    Um dia que falhe não entra em detalhe_dias e não leva um zero inventado.
    """
    janela = [(hoje - dt.timedelta(days=i)).isoformat() for i in range(89, -1, -1) if (hoje - dt.timedelta(days=i)).isoformat() >= INICIO.date().isoformat()]
    feitos = {d for d in (anterior.get('detalhe_dias') or []) if isinstance(d, str) and d in janela}
    ontem = (hoje - dt.timedelta(days=1)).isoformat()
    precisam = [d for d in reversed(janela) if d not in feitos or d >= ontem]
    mapas = {}
    for chave, _, _ in dims:
        mapas[chave] = {}
        for it in anterior.get(chave) or []:
            if isinstance(it, dict) and it.get('id') is not None and isinstance(it.get('por_dia'), dict):
                mapas[chave][str(it['id'])] = {k: v for k, v in it['por_dia'].items() if k in janela}
    prazo, novos = time.monotonic() + 540, []
    agora = dt.datetime.now(dt.timezone.utc).replace(minute=0, second=0, microsecond=0)
    for d in precisam:
        if time.monotonic() > prazo:
            aviso('repartição por dia dos países, browsers, sistemas, tamanhos e origens continua na próxima execução')
            break
        ini_dt = dt.datetime.fromisoformat(d + 'T00:00:00+00:00')
        fim_dt = ini_dt + dt.timedelta(days=1)
        if fim_dt > agora + dt.timedelta(hours=1): fim_dt = agora + dt.timedelta(hours=1)
        if fim_dt <= ini_dt: fim_dt = ini_dt + dt.timedelta(hours=1)
        ini_d, fim_d = ini_dt.strftime('%Y-%m-%dT%H:%M:%SZ'), fim_dt.strftime('%Y-%m-%dT%H:%M:%SZ')
        parciais, ok = {}, True
        for chave, pagina, origem in dims:
            try: parciais[chave] = lista_stats(token, pagina, ini_d, fim_d, origem, incluir)
            except SemDados: parciais[chave] = []
            except ErroAPI as e:
                if e.codigo in (400, 422):
                    try: parciais[chave] = lista_stats(token, pagina, ini_d, agora.strftime('%Y-%m-%dT%H:%M:%SZ'), origem, incluir)
                    except SemDados: parciais[chave] = []
                    except ErroAPI as e2:
                        aviso(f'{pagina} {d}: {e2}'); ok = False; break
                    continue
                aviso(f'{pagina} {d}: {e}'); ok = False; break
        if not ok: continue
        novos.append(d)
        for chave, _, _ in dims:
            for mp in mapas[chave].values(): mp.pop(d, None)
            for row in parciais[chave]:
                mp = mapas[chave].setdefault(str(row['id']), {})
                if row['visitas']: mp[d] = mp.get(d, 0) + row['visitas']
    novo['detalhe_dias'] = sorted(feitos | set(novos))
    dentro = set(novo['detalhe_dias'])
    for chave, _, _ in dims:
        for item in novo.get(chave) or []:
            item['por_dia'] = {k: v for k, v in mapas[chave].get(str(item.get('id')), {}).items() if k in dentro and v}

def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--saida', default=os.path.join(RAIZ, 'data', 'estatisticas.json'))
    ap.add_argument('--hoje', default=None, help='data de hoje (UTC) para a série diária; por omissão, hoje')
    a = ap.parse_args()
    hoje = dt.date.fromisoformat(a.hoje) if a.hoje else dt.datetime.now(dt.timezone.utc).date()
    token = os.environ.get('GOATCOUNTER_TOKEN', '').strip()
    if not token:
        aviso('GOATCOUNTER_TOKEN em falta: data/estatisticas.json fica como estava.'); return 0
    try:
        anterior = json.load(open(a.saida, encoding='utf-8'))
        if not isinstance(anterior, dict): raise ValueError
    except (OSError, ValueError):
        anterior = json.loads(json.dumps(VAZIO))
    try:
        novo, ini, fim = recolher(token, hoje)
    except ErroAPI as e:
        aviso(f'API do GoatCounter: {e}. data/estatisticas.json fica como estava.'); return 0
    incluir = novo.pop('_incluir', None)
    dims = (('paises', 'locations', False), ('browsers', 'browsers', False), ('sistemas', 'systems', False), ('tamanhos', 'sizes', False), ('origens', 'toprefs', True))
    for chave, pagina, origem in dims:
        try: novo[chave] = lista_stats(token, pagina, ini, fim, origem, incluir)
        except SemDados: novo[chave] = []
        except ErroAPI as e:
            aviso(f'{pagina}: {e}; fica o valor anterior.'); novo[chave] = anterior.get(chave) if isinstance(anterior.get(chave), list) else []
    repartir_dimensoes(token, novo, anterior, hoje, incluir, dims)
    if isinstance(novo.get('por_origem'), dict):  # países: Portugal / todos os outros (da lista de países do GoatCounter)
        def copia_pais(p):
            q = dict(p)
            if isinstance(p.get('por_dia'), dict): q['por_dia'] = dict(p['por_dia'])
            return q
        novo['por_origem']['pt']['paises'] = [copia_pais(p) for p in novo.get('paises', []) if str(p.get('id', '')).upper() == 'PT']
        novo['por_origem']['fora']['paises'] = [copia_pais(p) for p in novo.get('paises', []) if str(p.get('id', '')).upper() != 'PT']
    sem = lambda d: {k: v for k, v in d.items() if k != 'atualizado_em'}
    if sem(novo) == sem(anterior) and anterior.get('atualizado_em'):
        print('Sem mudanças nas estatísticas.'); return 0
    novo['atualizado_em'] = dt.datetime.now(dt.timezone.utc).replace(microsecond=0).strftime('%Y-%m-%dT%H:%M:%SZ')
    tmp = a.saida + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f: json.dump(novo, f, ensure_ascii=False, indent=1); f.write('\n')
    os.replace(tmp, a.saida)
    print(f"Estatísticas atualizadas: {novo['total']['visitas']} visitas, {novo['total']['aberturas_pdf']} aberturas de PDFs, {len(novo['relatorios'])} relatórios, {len(novo.get('detalhe_dias') or [])} dias com países/browsers/sistemas/ecrã/origens.")
    return 0

if __name__ == '__main__':
    try: sys.exit(main())
    except Exception as e:  # nunca falhar de forma ruidosa nem apagar o JSON anterior
        aviso(f'erro inesperado ({type(e).__name__}); data/estatisticas.json fica como estava.'); sys.exit(0)
