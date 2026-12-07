#!/usr/bin/env python3
"""Monitor de imoveis SQS 308 para rodar na sua propria maquina.

Diferencas em relacao a versao do GitHub Actions:

  * Historico em disco (CSV local), sem depender da API do GitHub.
  * Nenhum dado pessoal no codigo: tudo vem de variaveis de ambiente / .env.
  * Perfil de navegador persistente: cookies sobrevivem entre execucoes, entao
    um cf_clearance conquistado uma vez continua valendo nas proximas.
  * Usa o Chrome instalado na maquina quando existe (impressao digital melhor
    que a do Chromium empacotado).

A razao de existir: o Cloudflare do DFImoveis bloqueia as faixas de IP de
datacenter (GitHub Actions, EC2). De um IP residencial a chance e muito maior.

Uso:
    python3 monitor_local.py --diagnostico   # testa se seu IP passa (comece aqui)
    python3 monitor_local.py                 # execucao normal
"""

import argparse
import csv
import hashlib
import os
import re
import smtplib
import sys
import time
from datetime import datetime
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright

# --------------------------------------------------------------- configuracao

BASE_URL = 'https://www.dfimoveis.com.br'
URL_PADRAO = (f'{BASE_URL}/aluguel/df/todos/imoveis'
              '?palavrachave=sqs-308&vagasdegaragem=1')

URL_ALVO = os.environ.get('URL_ALVO') or URL_PADRAO
SELETOR_CARD = os.environ.get('SELETOR_CARD') or '.imovel-card'

GMAIL_USER = os.environ.get('GMAIL_USER', '')
GMAIL_APP_PASSWORD = os.environ.get('GMAIL_APP_PASSWORD', '')
NOTIFY_EMAIL = os.environ.get('NOTIFY_EMAIL', '') or GMAIL_USER
CC_EMAIL = os.environ.get('CC_EMAIL', '')
# Servidor de envio. Configuravel para quem nao usa Gmail e para testar o
# caminho de email contra um servidor local, sem mandar nada de verdade.
SMTP_HOST = os.environ.get('SMTP_HOST') or 'smtp.gmail.com'
SMTP_PORT = int(os.environ.get('SMTP_PORT') or '587')
SMTP_TLS = (os.environ.get('SMTP_TLS') or '1') not in ('0', 'false', 'no')

DATA_DIR = Path(os.environ.get('DATA_DIR')
                or Path.home() / '.local/share/imoveis-monitor')
CSV_PATH = DATA_DIR / 'imoveis_historico.csv'
PERFIL_DIR = DATA_DIR / 'perfil-navegador'

HEADLESS = (os.environ.get('HEADLESS') or '1') not in ('0', 'false', 'no')
# Caminho explicito do navegador. Serve para quem tem Chrome/Chromium em local
# nao padrao (snap, flatpak) ou quer evitar o download de ~150 MB do Playwright.
CHROME_PATH = os.environ.get('CHROME_PATH', '')
TENTATIVAS = int(os.environ.get('TENTATIVAS') or '3')
ESPERA_DESAFIO_S = int(os.environ.get('ESPERA_DESAFIO_S') or '40')

CSV_COLS = ['id', 'bloco', 'aluguel', 'valor_m2', 'area', 'quartos',
            'suites', 'vagas', 'link', 'data_descoberta']

TZ = ZoneInfo('America/Sao_Paulo')

# Estrita: decide se a execucao e considerada falha.
MARCADORES_BLOQUEIO = ['captcha', 'cloudflare', 'just a moment', 'access denied',
                       'attention required', 'are you a robot',
                       'verificando seu navegador']
# Frouxa: decide apenas se vale esperar o desafio. Errar para mais custa segundos.
MARCADORES_DESAFIO = ('just a moment', 'um momento', 'checking your browser',
                      'verificando seu navegador', 'attention required',
                      'enable javascript and cookies',
                      'needs to review the security')
MARCADORES_SEM_RESULTADO = ['nenhum imóvel', 'nenhum imovel', 'não encontramos',
                            'nao encontramos', 'nenhum resultado', 'sem resultados',
                            'não foram encontrados', 'nao foram encontrados',
                            'nenhum anúncio', 'nenhum anuncio']


def agora():
    return datetime.now(TZ).strftime('%Y-%m-%d %H:%M')


def mascarar(email):
    """Nunca imprime o endereco inteiro: log pode acabar em lugar publico."""
    if not email or '@' not in email:
        return '(nao definido)'
    usuario, dominio = email.split('@', 1)
    return f'{usuario[:1]}***@{dominio}'


# ------------------------------------------------------------------ navegador

def _titulo_seguro(page):
    try:
        return page.title() or ''
    except Exception:
        return ''


def _conteudo_seguro(page):
    """page.content() estoura se a pagina esta navegando ou nunca carregou."""
    try:
        return page.content() or ''
    except Exception:
        return ''


def _em_desafio(page):
    titulo = _titulo_seguro(page).lower()
    if any(m in titulo for m in MARCADORES_DESAFIO):
        return True
    corpo = _conteudo_seguro(page).lower()
    if not corpo:
        return False
    return any(m in corpo for m in MARCADORES_BLOQUEIO)


def _aguardar_desafio(page, limite_s):
    """O desafio gerenciado do Cloudflare costuma se resolver sozinho."""
    fim = time.monotonic() + limite_s
    while time.monotonic() < fim:
        page.wait_for_timeout(2000)
        if not _em_desafio(page):
            gastos = int(limite_s - (fim - time.monotonic()))
            print(f'[INFO] Desafio resolvido apos ~{gastos}s.')
            return True
    print(f'[AVISO] Desafio anti-bot persistiu por {limite_s}s.')
    return False


def _abrir_contexto(p, headless):
    """Contexto persistente, de preferencia no Chrome real da maquina.

    Persistente importa: o cookie cf_clearance que o Cloudflare entrega depois
    de um desafio resolvido fica guardado e poupa os desafios seguintes.
    De proposito nao sobrescrevemos o user-agent -- ele tem que combinar com os
    client hints que o proprio navegador envia.
    """
    PERFIL_DIR.mkdir(parents=True, exist_ok=True)
    comum = dict(
        user_data_dir=str(PERFIL_DIR),
        headless=headless,
        locale='pt-BR',
        timezone_id='America/Sao_Paulo',
        viewport={'width': 1366, 'height': 768},
        args=['--disable-blink-features=AutomationControlled'],
    )
    if CHROME_PATH:
        contexto = p.chromium.launch_persistent_context(
            executable_path=CHROME_PATH, **comum)
        print(f'[INFO] Usando o navegador indicado em CHROME_PATH.')
        contexto.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
        )
        return contexto
    try:
        contexto = p.chromium.launch_persistent_context(channel='chrome', **comum)
        print('[INFO] Usando o Google Chrome instalado na maquina.')
    except Exception:
        contexto = p.chromium.launch_persistent_context(**comum)
        print('[INFO] Chrome nao encontrado; usando o Chromium do Playwright.')
    contexto.add_init_script(
        "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
    )
    return contexto


# ------------------------------------------------------------ classificacao

def classificar_pagina(html, cards):
    """com_anuncios | vazio | bloqueio | indeterminado | sem_acesso.

    'vazio' exige evidencia positiva de que a pagina do site carregou: a SQS 308
    pode legitimamente nao ter aluguel com vaga, e isso nao e falha.
    'sem_acesso' e diferente de 'bloqueio': significa que nao chegamos a receber
    pagina alguma (rede, DNS, navegador ausente) -- nao ha como culpar o
    Cloudflare, e o conselho ao usuario e outro.
    """
    if cards:
        return 'com_anuncios'
    if len(html.strip()) < 200:
        return 'sem_acesso'
    baixo = html.lower()
    if any(m in baixo for m in MARCADORES_BLOQUEIO):
        return 'bloqueio'
    soup = BeautifulSoup(html, 'html.parser')
    nav = soup.select('a[href*="/aluguel"], a[href*="/venda"], a[href*="/lancamento"]')
    if len(nav) >= 3:
        return 'vazio'
    return 'indeterminado'


def diagnosticar(html):
    soup = BeautifulSoup(html, 'html.parser')
    titulo = soup.title.get_text(strip=True) if soup.title else '(sem <title>)'
    print(f'[DIAG] title={titulo!r} | html={len(html)} bytes')
    achados = [m for m in MARCADORES_BLOQUEIO if m in html.lower()]
    if achados:
        print(f'[DIAG] marcadores de bloqueio: {achados}')
    anuncios = soup.select('a[href*="/imovel/"]')
    print(f'[DIAG] ancoras para /imovel/: {len(anuncios)}')
    if anuncios:
        a = anuncios[0]
        print(f'[DIAG] => listagem renderizou; 1a ancora class={a.get("class")}')


# ---------------------------------------------------------------- extracao

def _urlize(href):
    href = (href or '').strip()
    if not href:
        return ''
    if href.startswith('http'):
        return href
    return BASE_URL + ('' if href.startswith('/') else '/') + href


def extrair_href(card):
    """O .imovel-card costuma SER a propria ancora, mas ja mudou duas vezes."""
    candidatos = []
    if card.name == 'a' and card.get('href'):
        candidatos.append(card['href'])
    pai = card.find_parent('a', href=True)
    if pai:
        candidatos.append(pai['href'])
    candidatos.extend(a['href'] for a in card.find_all('a', href=True))
    no = card
    for _ in range(5):
        no = getattr(no, 'parent', None)
        if no is None or not getattr(no, 'name', None) or no.name == '[document]':
            break
        if no.name == 'a' and no.get('href'):
            candidatos.append(no['href'])
        candidatos.extend(a['href'] for a in no.find_all('a', href=True, limit=10))
    for el in [card] + card.find_parents(limit=3):
        for chave, valor in (getattr(el, 'attrs', {}) or {}).items():
            if chave.startswith('data-') and isinstance(valor, str) and '/imovel/' in valor:
                candidatos.append(valor)
    preferidos = [h for h in candidatos if '/imovel/' in h]
    return (preferidos or candidatos or [''])[0]


def _parse_card(card, carimbo):
    href = extrair_href(card)
    bruto = [t.strip() for t in card.get_text('\n').split('\n') if t.strip()]

    # O site emite 'R$' e o numero como tokens separados.
    texts, i = [], 0
    while i < len(bruto):
        if bruto[i] == 'R$' and i + 1 < len(bruto) and re.match(r'^[\d.,]+$', bruto[i + 1]):
            texts.append(f'R$ {bruto[i + 1]}')
            i += 2
        else:
            texts.append(bruto[i])
            i += 1

    bloco = card.find('h2').get_text(strip=True) if card.find('h2') else ''
    aluguel = next((t for t in texts if t.startswith('R$') and 'Valor' not in t), '')

    # 'Valor m² R$' vem com o R$ colado no rotulo e o numero solto depois.
    valor_m2 = ''
    for j, t in enumerate(texts):
        if 'Valor m' in t:
            prox = texts[j + 1] if j + 1 < len(texts) else ''
            if re.search(r'R\$\s*[\d.,]+', t):
                valor_m2 = t
            elif re.match(r'^[\d.,]+$', prox) or prox.startswith('R$'):
                valor_m2 = f'{t} {prox}'
            else:
                valor_m2 = t
            break

    area = ''
    for t in texts:
        if 'm²' in t and 'Valor' not in t:
            m = re.search(r'(\d+)\s*m²', t)
            area = f'{m.group(1)} m²' if m else t
            break

    id_legado = hashlib.md5(
        f"{bloco}|{area}|{next((t for t in texts if 'Quarto' in t), '')}|{aluguel}".encode()
    ).hexdigest()[:12]
    achou_id = re.search(r'-(\d+)(?:[/?]|$)', href)

    return {
        'id': achou_id.group(1) if achou_id else id_legado,
        'bloco': bloco,
        'aluguel': aluguel,
        'valor_m2': valor_m2,
        'area': area,
        'quartos': next((t for t in texts if 'Quarto' in t), ''),
        'suites': next((t for t in texts if 'Suíte' in t or 'Suite' in t), ''),
        'vagas': next((t for t in texts if 'Vaga' in t), ''),
        'link': _urlize(href),
        'data_descoberta': carimbo,
        'id_legado': id_legado,
    }


def coletar(headless=None, verboso=True):
    """Retorna (imoveis, estado, ultimo_erro). Nao levanta excecao por bloqueio."""
    if headless is None:
        headless = HEADLESS
    carimbo = agora()
    ultimo_erro = ''
    with sync_playwright() as p:
        contexto = _abrir_contexto(p, headless)
        page = contexto.new_page()
        html, cards = '', []
        for tentativa in range(1, TENTATIVAS + 1):
            try:
                page.goto(URL_ALVO, timeout=45000, wait_until='domcontentloaded')
                if _em_desafio(page):
                    if verboso:
                        print(f'[AVISO] tentativa {tentativa}: desafio anti-bot; aguardando.')
                    _aguardar_desafio(page, ESPERA_DESAFIO_S)
                page.wait_for_selector(SELETOR_CARD, timeout=20000)
            except Exception as e:
                primeira = (str(e).splitlines() or ['(sem mensagem)'])[0]
                ultimo_erro = f'{type(e).__name__}: {primeira}'
                if verboso:
                    print(f'[AVISO] tentativa {tentativa}: {ultimo_erro}')
            html = _conteudo_seguro(page)
            cards = BeautifulSoup(html, 'html.parser').select(SELETOR_CARD)
            if cards:
                break
            if classificar_pagina(html, cards) == 'vazio':
                break
            if tentativa < TENTATIVAS:
                page.wait_for_timeout(5000 * tentativa)

        estado = classificar_pagina(html, cards)
        if estado in ('bloqueio', 'indeterminado') and verboso:
            diagnosticar(html)
        contexto.close()

    imoveis = [_parse_card(c, carimbo) for c in cards]
    return imoveis, estado, ultimo_erro


# ------------------------------------------------------------------ historico

def ler_historico():
    if not CSV_PATH.exists():
        return set(), []
    with CSV_PATH.open(encoding='utf-8', newline='') as fh:
        linhas = list(csv.DictReader(fh))
    return {l['id'] for l in linhas}, linhas


def gravar_historico(historico, novos):
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = CSV_PATH.with_suffix('.csv.tmp')
    with tmp.open('w', encoding='utf-8', newline='') as fh:
        w = csv.DictWriter(fh, fieldnames=CSV_COLS, extrasaction='ignore')
        w.writeheader()
        w.writerows(historico + novos)
    tmp.replace(CSV_PATH)  # troca atomica: nunca deixa o CSV pela metade
    print(f'[OK] Historico atualizado: {len(novos)} novo(s) em {CSV_PATH}')


# --------------------------------------------------------------------- email

def _enviar(assunto, html_corpo, com_copia=True):
    if not (GMAIL_USER and NOTIFY_EMAIL) or (SMTP_TLS and not GMAIL_APP_PASSWORD):
        print('[ERRO] GMAIL_USER / GMAIL_APP_PASSWORD / NOTIFY_EMAIL nao definidos; '
              'email nao enviado. Veja o .env.exemplo.')
        return False
    msg = MIMEMultipart('alternative')
    msg['Subject'] = assunto
    msg['From'] = GMAIL_USER
    msg['To'] = NOTIFY_EMAIL
    if com_copia and CC_EMAIL:
        msg['Cc'] = CC_EMAIL
    msg.attach(MIMEText(html_corpo, 'html', 'utf-8'))
    with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=30) as s:
        s.ehlo()
        if SMTP_TLS:
            s.starttls()
            s.login(GMAIL_USER, GMAIL_APP_PASSWORD)
        s.send_message(msg)
    print(f'[OK] Email enviado para {mascarar(NOTIFY_EMAIL)}'
          + (f' (copia {mascarar(CC_EMAIL)})' if com_copia and CC_EMAIL else ''))
    return True


def email_novos(novos):
    cartoes = ''
    for im in novos:
        cartoes += (
            f'<div style="background:#fff;border:1px solid #e0e6ed;border-radius:10px;'
            f'padding:20px;margin-bottom:16px;">'
            f'<div style="font-size:17px;font-weight:700;color:#1a3a5c;margin-bottom:8px;">'
            f'{im["bloco"]}</div>'
            f'<div style="font-size:26px;font-weight:800;color:#1a8a4a;margin-bottom:10px;">'
            f'{im["aluguel"]}</div>'
            f'<div style="color:#555;font-size:14px;margin-bottom:12px;">'
            f'{im["area"]} &middot; {im["quartos"]} &middot; {im["suites"]} &middot; '
            f'{im["vagas"]} &middot; <span style="color:#888;">{im["valor_m2"]}</span></div>'
            f'<a href="{im["link"]}" style="display:inline-block;background:#1a3a5c;'
            f'color:#fff;text-decoration:none;padding:10px 22px;border-radius:6px;'
            f'font-size:14px;font-weight:600;">Ver anuncio</a></div>'
        )
    corpo = (
        f'<div style="font-family:Arial,sans-serif;max-width:620px;margin:0 auto;'
        f'background:#f4f6f9;padding:20px;">'
        f'<div style="background:#1a3a5c;border-radius:10px 10px 0 0;padding:24px;'
        f'text-align:center;color:#fff;">'
        f'<div style="font-size:22px;font-weight:800;">Novos imoveis</div>'
        f'<div style="font-size:14px;margin-top:6px;color:#a8c4e0;">'
        f'SQS 308 &middot; Asa Sul &middot; Brasilia/DF</div></div>'
        f'<div style="background:#fff;padding:24px;border:1px solid #e0e6ed;'
        f'border-top:0;border-radius:0 0 10px 10px;">'
        f'<div style="color:#555;font-size:13px;margin-bottom:18px;">'
        f'Verificado em {agora()} &middot; {len(novos)} novo(s)</div>{cartoes}</div></div>'
    )
    return _enviar(f'[Imoveis] {len(novos)} novo(s) na SQS 308', corpo)


def email_falha_leitura(estado):
    causas = {
        'bloqueio': 'O site respondeu com desafio anti-bot (Cloudflare) em vez da listagem.',
        'sem_acesso': ('Nao chegou pagina alguma: provavel problema de rede, '
                       'ou o navegador do monitor nao esta instalado.'),
    }
    causa = causas.get(estado,
                       'Nao foi possivel confirmar que a pagina de busca carregou.')
    corpo = (
        f'<div style="font-family:Arial,sans-serif;max-width:620px;margin:0 auto;padding:20px;">'
        f'<div style="background:#8a1a1a;color:#fff;padding:20px;border-radius:10px 10px 0 0;">'
        f'<div style="font-size:20px;font-weight:800;">Falha de leitura do site</div></div>'
        f'<div style="background:#fff;border:1px solid #e0e6ed;padding:20px;'
        f'border-radius:0 0 10px 10px;">'
        f'<p style="font-size:14px;color:#333;line-height:1.6;">Em <b>{agora()}</b> o monitor '
        f'nao conseguiu ler a listagem. {causa}</p>'
        f'<p style="font-size:14px;color:#333;line-height:1.6;">Isto <b>nao</b> significa que a '
        f'SQS 308 esta sem imoveis: significa que o monitor esta cego.</p></div></div>'
    )
    return _enviar('[Imoveis] Nao consegui ler o site - verificar', corpo,
                   com_copia=False)


# ------------------------------------------------------- marcador de incidente

def _marcador_incidente():
    return DATA_DIR / 'incidente_ativo'


def incidente_ja_alertado():
    return _marcador_incidente().exists()


def marcar_incidente(ativo):
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    marcador = _marcador_incidente()
    if ativo:
        marcador.write_text(agora(), encoding='utf-8')
    elif marcador.exists():
        marcador.unlink()


# ---------------------------------------------------------------- diagnostico

def modo_diagnostico():
    """Responde a pergunta que decide tudo: este IP passa pelo Cloudflare?"""
    print('=' * 64)
    print(' Teste de acesso ao DFImoveis a partir desta maquina')
    print('=' * 64)
    print(f'URL: {URL_ALVO}\n')

    erros = []
    for rotulo, headless in (('headless (sem janela)', True),
                             ('com janela visivel', False)):
        print(f'--- Tentando {rotulo} ---')
        try:
            imoveis, estado, erro = coletar(headless=headless, verboso=True)
        except Exception as e:
            estado, erro, imoveis = 'sem_acesso', f'{type(e).__name__}: {e}', []
        print(f'--> estado={estado} | anuncios={len(imoveis)}')
        erros.append((rotulo, estado, erro))

        if estado in ('com_anuncios', 'vazio'):
            print('\n' + '=' * 64)
            print(f' FUNCIONOU no modo "{rotulo}".')
            if estado == 'vazio':
                print(' A pagina carregou; no momento nao ha imovel que case com a busca.')
            else:
                print(f' {len(imoveis)} anuncio(s) lido(s). Exemplo:')
                im = imoveis[0]
                print(f'   {im["bloco"]} | {im["aluguel"]} | {im["area"]}')
                print(f'   {im["link"]}')
            if not headless:
                print('\n Ponha HEADLESS=0 na configuracao (o modo sem janela nao passou).')
            print('=' * 64)
            return 0
        print()

    # Nenhum modo funcionou. O conselho depende de POR QUE falhou.
    estados = {e for _, e, _ in erros}
    print('=' * 64)
    if estados == {'sem_acesso'}:
        print(' NAO CONSEGUI NEM ACESSAR O SITE.')
        print(' Isto NAO e bloqueio do Cloudflare: nenhuma pagina chegou.')
        print(' Causas tipicas, em ordem:')
        print('   1. o navegador nao foi instalado  ->  rode o instalar.sh de novo')
        print('   2. sem internet, ou proxy/VPN/firewall barrando a saida')
        print('   3. o endereco em URL_ALVO esta errado')
        print('\n Ultimo erro observado:')
        for rotulo, _, erro in erros:
            print(f'   [{rotulo}] {erro or "(sem detalhe)"}')
    elif 'bloqueio' in estados:
        print(' BLOQUEADO pelo Cloudflare nos dois modos.')
        print(' O site respondeu, mas com desafio anti-bot em vez da listagem.')
        print(' Ou seja: este IP tambem esta barrado, e rodar aqui nao resolve.')
        print(' Restam: o alerta de busca salva do proprio DFImoveis,')
        print(' ou uma API de scraping que trate Cloudflare.')
    else:
        print(' A pagina chegou, mas nao reconheci a listagem.')
        print(' Pode ser mudanca de layout: ajuste SELETOR_CARD na configuracao.')
        print(' As linhas [DIAG] acima mostram as classes encontradas.')
    print('=' * 64)
    return 1


# --------------------------------------------------------------------- main

def executar():
    imoveis, estado, erro = coletar()
    print(f'[INFO] {len(imoveis)} anuncio(s) lido(s) | estado={estado}')

    if estado in ('bloqueio', 'indeterminado', 'sem_acesso'):
        print(f'[ERRO] Nao foi possivel ler a listagem (estado={estado}).'
              + (f' Ultimo erro: {erro}' if erro else ''))
        if incidente_ja_alertado():
            print('[INFO] Incidente ja alertado antes; nao reenviando email.')
        else:
            email_falha_leitura(estado)
            marcar_incidente(True)
        return 1

    marcar_incidente(False)  # leu o site: incidente anterior encerrado
    ids, historico = ler_historico()
    novos = [im for im in imoveis
             if im['id'] not in ids and im['id_legado'] not in ids]
    print(f'[INFO] Historico: {len(ids)} | novos: {len(novos)}')

    if novos:
        gravar_historico(historico, novos)
        email_novos(novos)
    elif estado == 'vazio':
        print(f'[MONITOR] {agora()} - a busca nao retornou nenhum imovel '
              f'(a pagina carregou). Historico: {len(ids)}.')
    else:
        print(f'[MONITOR] {agora()} - sem novidades. Historico: {len(ids)}.')
    return 0


def main():
    ap = argparse.ArgumentParser(description='Monitor de imoveis SQS 308 (local)')
    ap.add_argument('--diagnostico', action='store_true',
                    help='testa se esta maquina consegue ler o site e sai')
    args = ap.parse_args()
    if args.diagnostico:
        return modo_diagnostico()
    try:
        return executar()
    except Exception as e:
        print(f'[ERRO CRITICO] {agora()} - {type(e).__name__}: {e}')
        return 2


if __name__ == '__main__':
    sys.exit(main())
