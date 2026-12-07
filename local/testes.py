#!/usr/bin/env python3
"""Testes da logica do monitor local, sem rede e sem navegador.

    python3 testes.py

Cobre o que ja quebrou de verdade neste projeto:
  * extracao do link (o .imovel-card e a propria ancora -- o codigo original
    procurava a ancora so como pai ou filha, e gravava link vazio)
  * valor por m2 ('Valor m² R$' e o numero vem em tokens separados)
  * busca vazia sendo confundida com falha de leitura
  * desafio do Cloudflare em portugues ('Um momento…')
  * realerta do mesmo imovel apos troca do formato de ID
"""
import importlib.util
import os
import sys
import tempfile
import types
from pathlib import Path

# O Playwright nao e necessario para a logica pura.
_m = types.ModuleType('playwright')
_s = types.ModuleType('playwright.sync_api')
_s.sync_playwright = lambda: None
sys.modules['playwright'], sys.modules['playwright.sync_api'] = _m, _s

os.environ['DATA_DIR'] = tempfile.mkdtemp(prefix='monitor-testes-')

_spec = importlib.util.spec_from_file_location(
    'ml', Path(__file__).with_name('monitor_local.py'))
ml = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ml)

from bs4 import BeautifulSoup  # noqa: E402  (depois do stub do playwright)

falhas = []


def checar(nome, obtido, esperado):
    if obtido == esperado:
        print(f'OK     | {nome}')
    else:
        falhas.append(nome)
        print(f'FALHOU | {nome}\n         esperado={esperado!r}\n         obtido  ={obtido!r}')


def secao(titulo):
    print(f'\n### {titulo}')


NAV = ('<a href="/aluguel/df">Aluguel</a><a href="/venda/df">Venda</a>'
       '<a href="/lancamento/df">Lancamentos</a>')
ENCHE = '<p>' + 'x' * 300 + '</p>'   # passa do limiar de 'sem_acesso'
URL = ('/imovel/apartamento-3-quartos-aluguel-asa-sul-brasilia-df'
       '-sqs-308-bloco-i-915425')

# --------------------------------------------------------------------- estados
secao('classificar_pagina')
checar('com anuncios', ml.classificar_pagina('', ['card']), 'com_anuncios')
checar('html vazio -> sem_acesso (nao culpa o Cloudflare)',
       ml.classificar_pagina('', []), 'sem_acesso')
checar('html minusculo -> sem_acesso',
       ml.classificar_pagina('<html></html>', []), 'sem_acesso')
checar('desafio em ingles -> bloqueio',
       ml.classificar_pagina(f'<title>Just a moment...</title>{ENCHE}cloudflare', []),
       'bloqueio')
checar('desafio em portugues -> bloqueio',
       ml.classificar_pagina(f'<title>Um momento…</title>{ENCHE}cloudflare', []),
       'bloqueio')
checar('pagina do site sem imovel -> vazio',
       ml.classificar_pagina(f'<html><body>{NAV}{ENCHE}'
                             f'<div>Nenhum imóvel encontrado</div></body></html>', []),
       'vazio')
checar('pagina do site sem mensagem explicita -> vazio',
       ml.classificar_pagina(f'<html><body>{NAV}{ENCHE}</body></html>', []), 'vazio')
checar('pagina estranha -> indeterminado',
       ml.classificar_pagina(f'<html><body>{ENCHE}</body></html>', []), 'indeterminado')
checar('bloqueio vence mesmo com a navegacao presente',
       ml.classificar_pagina(f'<title>Um momento…</title>{NAV}{ENCHE}cloudflare', []),
       'bloqueio')

# ----------------------------------------------------------------- link do card
secao('extrair_href (o layout ja mudou duas vezes)')
for nome, html in [
    ('card E a propria ancora', f'<a class="imovel-card" href="{URL}">x</a>'),
    ('ancora e pai', f'<a href="{URL}"><div class="imovel-card">x</div></a>'),
    ('ancora e filha', f'<div class="imovel-card"><a href="{URL}">x</a></div>'),
    ('ancora e irma', f'<div class="w"><div class="imovel-card">x</div>'
                      f'<a href="{URL}">ver</a></div>'),
    ('url em data-*', f'<div class="imovel-card" data-url="{URL}">x</div>'),
    ('prefere o anuncio ao link de ruido',
     f'<div class="w"><a href="/favoritos">fav</a>'
     f'<div class="imovel-card"><a href="{URL}">x</a></div></div>'),
]:
    card = BeautifulSoup(html, 'html.parser').select_one('.imovel-card')
    checar(f'link: {nome}', ml.extrair_href(card), URL)

card = BeautifulSoup('<div class="imovel-card">sem link</div>',
                     'html.parser').select_one('.imovel-card')
checar('link: sem ancora nenhuma devolve vazio', ml.extrair_href(card), '')

# ------------------------------------------------------------------- parse real
secao('_parse_card (tokens exatamente como o site emite)')
CARD = f'''<a class="imovel-card" href="{URL}">
  <h2>SQS 308 Bloco I, ASA SUL, BRASILIA</h2>
  <span>Aluguel Apartamento 160 m²</span>
  <span>R$</span><span>7.500</span>
  <span>Valor m² R$</span><span>47</span>
  <span>160 m²</span><span>3 Quartos</span><span>1 Suíte</span><span>1 Vaga</span>
</a>'''
reg = ml._parse_card(BeautifulSoup(CARD, 'html.parser').select_one('.imovel-card'),
                     '2026-12-07 10:00')
checar('id e o numero do anuncio, nao hash', reg['id'], '915425')
checar("aluguel mescla 'R$' + numero", reg['aluguel'], 'R$ 7.500')
checar('valor_m2 inclui o numero', reg['valor_m2'], 'Valor m² R$ 47')
checar('area normalizada', reg['area'], '160 m²')
checar('link absoluto', reg['link'], 'https://www.dfimoveis.com.br' + URL)
checar('quartos', reg['quartos'], '3 Quartos')
checar('suites', reg['suites'], '1 Suíte')

sem_link = ml._parse_card(
    BeautifulSoup('<div class="imovel-card"><h2>SQS 308 Bloco X</h2>'
                  '<span>R$</span><span>9.000</span></div>',
                  'html.parser').select_one('.imovel-card'), '2026-12-07 10:00')
checar('sem link, cai no hash de 12 chars', len(sem_link['id']), 12)

# -------------------------------------------------------------------- historico
secao('historico em disco')
ids, hist = ml.ler_historico()
checar('comeca vazio', (len(ids), len(hist)), (0, 0))

ml.gravar_historico([], [reg])
ids, hist = ml.ler_historico()
checar('gravou o registro', (len(ids), hist[0]['id']), (1, '915425'))
checar('id_legado nao vaza para o CSV', 'id_legado' in hist[0], False)

novos = [i for i in [reg] if i['id'] not in ids and i['id_legado'] not in ids]
checar('nao realerta o mesmo imovel', len(novos), 0)

# Linhas antigas usavam hash como ID; nao devem ser realertadas.
ml.gravar_historico([], [{**reg, 'id': reg['id_legado']}])
ids, _ = ml.ler_historico()
novos = [i for i in [reg] if i['id'] not in ids and i['id_legado'] not in ids]
checar('nao realerta linha com ID no formato antigo', len(novos), 0)

# Preco diferente tem hash diferente, mas o ID do anuncio e o mesmo.
caro = dict(reg, aluguel='R$ 8.900')
caro['id_legado'] = 'outro-hash-aa'
ml.gravar_historico([], [reg])
ids, _ = ml.ler_historico()
novos = [i for i in [caro] if i['id'] not in ids and i['id_legado'] not in ids]
checar('mudanca de preco nao gera alerta duplicado', len(novos), 0)

# --------------------------------------------------------------- incidente
secao('marcador de incidente')
checar('comeca sem incidente', ml.incidente_ja_alertado(), False)
ml.marcar_incidente(True)
checar('marca o incidente', ml.incidente_ja_alertado(), True)
ml.marcar_incidente(False)
checar('leitura bem-sucedida encerra o incidente', ml.incidente_ja_alertado(), False)

# ------------------------------------------------------------------ mascara
secao('mascara de email no log')
checar('mascara o usuario', ml.mascarar('jhonathan.sousa1@gmail.com'), 'j***@gmail.com')
checar('vazio nao explode', ml.mascarar(''), '(nao definido)')
checar('texto sem arroba nao explode', ml.mascarar('nao-e-email'), '(nao definido)')

# ---------------------------------------------------------------------- fim
print()
if falhas:
    print(f'{len(falhas)} FALHA(S): {falhas}')
    sys.exit(1)
print('TODOS OS TESTES PASSARAM')
