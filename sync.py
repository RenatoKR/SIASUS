#!/usr/bin/env python3
"""Espelho dos arquivos do DATASUS em um Release do GitHub. Só biblioteca padrão.

  python3 sync.py simular    mostra o que seria baixado (não grava nada)
  python3 sync.py baixar     baixa para a pasta _downloads/ (o git ignora)
  python3 sync.py publicar   envia ao Release e gera o README (usado no Actions)

O código é igual nos repositórios SIASUS e SIHD: só o bloco CONFIGURAÇÃO muda.
"""
import datetime
import ftplib
import html
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from collections import Counter, namedtuple
from pathlib import Path
from urllib.parse import quote, urlencode

# grupo: chave em GRUPOS | pasta: subpasta no FTP | padrao: nome do arquivo (regex)
# divisor/manter: o 1º número do padrão é a versão; versão // divisor agrupa as
#   correções (2360, 2361... com divisor 10) e "manter" é quantos grupos ficam.
# doc: documento (leia-me, notas), atualizado sempre que o DATASUS o altera.
Regra = namedtuple("Regra", "grupo pasta padrao divisor manter doc", defaults=(1, 1, False))


def Doc(grupo, pasta, padrao):
    return Regra(grupo, pasta, padrao, doc=True)


# ================================== CONFIGURAÇÃO (SIASUS) ==================================
HOST, PORTA = "ftp.datasus.gov.br", 21
BASE_FTP = "/siasus"
WORKFLOW = "sync-datasus.yml"
TAG = "arquivos"  # nome do Release que guarda os arquivos
TITULO = "📊 DATASUS - SIASUS"

RESUMO = [
    "Espelho **não oficial** dos arquivos do **Sistema de Informações Ambulatoriais do SUS (SIA)**, "
    "atualizado automaticamente todos os dias.",
    "",
    "Evolução do [RenatoKR/SIASUS](https://github.com/RenatoKR/SIASUS), de onde vêm a ideia e a base "
    "do projeto, com duas diferenças:",
    "",
    "- **Mais completo:** além do BPA e do BDSIA, traz também **FPO**, **APAC** e **RAAS**.",
    "- **Mais leve:** os arquivos ficam nas [Releases]({base}/releases/tag/{tag}), fora do histórico "
    "do Git, então clonar o repositório é rápido.",
    "",
    "Fonte oficial: `ftp://ftp.datasus.gov.br/siasus/`",
]
CREDITOS = [
    "- Ideia e base do projeto: [RenatoKR/SIASUS](https://github.com/RenatoKR/SIASUS).",
    "- Tabela Unificada de Procedimentos: [RenatoKR/SIGTAP](https://github.com/RenatoKR/SIGTAP), "
    "outro espelho não oficial.",
    "- Arquivos: Ministério da Saúde / DATASUS.",
]

GRUPOS = {
    "bpa": {"titulo": "📦 BPA - Boletim de Produção Ambulatorial"},
    "bdsia": {"titulo": "🗃️ BDSIA - Tabelas Nacionais",
              "nota": "Nome do arquivo: `BDSIA` + AAAAMM + revisão (a, b, c...)."},
    "fpo": {"titulo": "💰 FPO - Programação Físico-Orçamentária",
            "nota": "Primeira instalação: rode o `Instalador` e depois o `Atualiza` mais recente."},
    "apac": {"titulo": "📋 APAC - Autorização de Procedimentos de Alta Complexidade"},
    "raas": {"titulo": "🏥 RAAS - Registro das Ações Ambulatoriais de Saúde",
             "nota": "Primeira instalação: rode o `SETUP` e depois o `ATUALIZA` mais recente."},
}

REGRAS = [
    Regra("bpa", "BPA", r"^BPAMAG(\d+)\.exe$", manter=6),
    Doc("bpa", "BPA", r"^BPA_LEIAME\.txt$"),
    Regra("bdsia", "SIA", r"^BDSIA(\d{6})[a-z]\.exe$", manter=6),
    Doc("bdsia", "SIA", r"^(?:BDNOTAS|LERNOTAS)\.txt$"),
    Regra("fpo", "FPO", r"^FPOMAG_Instalador_(\d+)\.exe$"),
    Regra("fpo", "FPO", r"^FPOMAG_Atualiza_(\d+)\.exe$", manter=2),
    Doc("fpo", "FPO", r"^FPO_Leiame\.txt$"),
    Regra("apac", "APAC", r"^APACMAG_(\d+)\.exe$", manter=2),
    Doc("apac", "APAC", r"^(?:LERNOTAS\.txt|layout_Exportacao_APAC\.pdf)$"),
    Regra("raas", "RAAS", r"^RAAS3_SETUP_(\d+)\.exe$"),
    Regra("raas", "RAAS", r"^RAAS3_ATUALIZA_(\d+)\.exe$", manter=2),
    Doc("raas", "RAAS", r"^(?:raas_leiame\.txt|lerNotas\.txt|Layout_Exportacao_RAAS\.pdf)$"),
]


# ======================= DAQUI PARA BAIXO O CÓDIGO É IGUAL NOS DOIS REPOSITÓRIOS =======================
RAIZ = Path(__file__).resolve().parent
PASTA_LOCAL = RAIZ / "_downloads"
ESPERA = 5  # segundos (vezes o nº da tentativa) entre tentativas
UTC = datetime.timezone.utc
BRASILIA = datetime.timezone(datetime.timedelta(hours=-3))
MIN = datetime.datetime.min.replace(tzinfo=UTC)


def conectar():
    for tentativa in range(1, 4):
        try:
            ftp = ftplib.FTP(encoding="latin-1")
            ftp.connect(HOST, PORTA, timeout=60)
            ftp.login()
            ftp.voidcmd("TYPE I")
            return ftp
        except ftplib.all_errors:
            if tentativa == 3:
                raise
            time.sleep(ESPERA * tentativa)


def consultar(ftp, caminho):
    """Tamanho e data (UTC) de um arquivo no FTP. None quando o servidor não informa."""
    ftp.voidcmd("TYPE I")  # a listagem muda para modo texto, que recusa SIZE
    try:
        tamanho = ftp.size(caminho)
    except ftplib.error_perm:
        tamanho = None
    try:
        bruto = ftp.voidcmd("MDTM " + caminho).split()[1][:14]
        data = datetime.datetime.strptime(bruto, "%Y%m%d%H%M%S").replace(tzinfo=UTC)
    except (ftplib.error_perm, ValueError, IndexError):
        data = None
    return tamanho, data


def montar_plano(ftp, falhas):
    """Lista o que deve existir no Release, aplicando as REGRAS."""
    listas, plano = {}, []
    for r in REGRAS:
        caminho = f"{BASE_FTP}/{r.pasta}".rstrip("/")
        if caminho not in listas:
            try:
                ftp.cwd(caminho)
                listas[caminho] = [n.rsplit("/", 1)[-1] for n in ftp.nlst()]
            except ftplib.all_errors as erro:
                listas[caminho] = None
                falhas.append(f"{caminho}: não consegui listar ({erro})")
        nomes = listas[caminho]
        if nomes is None:
            continue
        achados = {}
        for nome in nomes:
            m = re.match(r.padrao, nome, re.I)
            if m:
                achados[nome] = int(m[1]) // r.divisor if m.lastindex and m[1].isdigit() else 0
        if not achados:
            falhas.append(f"{r.grupo}: nada casa com {r.padrao}. Últimos nomes em {caminho}: "
                          + ", ".join(sorted(nomes)[-8:]))
            continue
        manter = sorted(set(achados.values()))[-r.manter:]
        for nome in sorted(n for n, v in achados.items() if v in manter):
            tamanho, data = consultar(ftp, f"{caminho}/{nome}")
            plano.append({"grupo": r.grupo, "nome": nome, "publicado": nome,
                          "ftp": f"{caminho}/{nome}", "tamanho": tamanho,
                          "data": data, "doc": r.doc})
    return unificar(plano)


def unificar(plano):
    # Mesmo arquivo com maiúsculas diferentes no FTP: fica o mais recente
    melhores = {}
    for a in plano:
        k = a["ftp"].lower()
        if k not in melhores or (a["data"] or MIN) > (melhores[k]["data"] or MIN):
            melhores[k] = a
    plano = [a for a in plano if melhores[a["ftp"].lower()] is a]
    # Mesmo nome em sistemas diferentes: o Release exige nomes únicos, então prefixa
    contagem = Counter(a["nome"].lower() for a in plano)
    for a in plano:
        if contagem[a["nome"].lower()] > 1:
            a["publicado"] = f"{a['grupo']}_{a['nome']}"
    return plano


def baixar(a, pasta):
    """Baixa para pasta/<nome publicado>. Só devolve o arquivo se veio inteiro."""
    pasta.mkdir(parents=True, exist_ok=True)
    destino = pasta / a["publicado"]
    parcial = destino.with_name(destino.name + ".part")
    erro = None
    for tentativa in range(1, 4):
        try:
            with conectar() as ftp, open(parcial, "wb") as saida:
                ftp.retrbinary("RETR " + a["ftp"], saida.write)
            recebido = parcial.stat().st_size
            if a["tamanho"] is not None and recebido != a["tamanho"]:
                raise OSError(f"recebidos {recebido} bytes, esperados {a['tamanho']}")
            parcial.replace(destino)
            return destino
        except ftplib.all_errors as e:
            erro = e
            time.sleep(ESPERA * tentativa)
        finally:
            parcial.unlink(missing_ok=True)
    raise RuntimeError(f"{a['ftp']}: {erro}")


def desatualizado(a, ativo):
    """O arquivo do Release precisa ser (re)enviado?"""
    if ativo is None:
        return True
    if a["tamanho"] is not None and a["tamanho"] != ativo["size"]:
        return True
    enviado = ativo.get("updatedAt") or ativo.get("createdAt")
    if a["data"] and enviado:
        return a["data"] > datetime.datetime.fromisoformat(enviado.replace("Z", "+00:00"))
    return a["doc"] or not enviado  # sem data para comparar: só documentos


def local(plano, falhas, simular):
    for a in plano:
        destino = PASTA_LOCAL / a["grupo"] / a["publicado"]
        if not a["doc"] and destino.exists() and destino.stat().st_size == a["tamanho"]:
            continue
        print("baixar ", f"{a['grupo']}/{a['publicado']} ({tamanho_legivel(a['tamanho'])})")
        if not simular:
            try:
                baixar(a, PASTA_LOCAL / a["grupo"])
            except RuntimeError as erro:
                falhas.append(str(erro))


def gh(*args):
    return subprocess.run(["gh", "release", *args], check=True,
                          stdout=subprocess.PIPE, text=True).stdout


def publicar(plano, falhas):
    """Sincroniza o Release com o plano. Devolve {nome: asset} do que existe ao final."""
    try:
        ativos = json.loads(gh("view", TAG, "--json", "assets"))["assets"]
    except subprocess.CalledProcessError:
        gh("create", TAG, "--title", "Arquivos DATASUS",
           "--notes", "Versões atuais, atualizadas automaticamente.")
        ativos = []
    atuais = {a["name"]: a for a in ativos}

    with tempfile.TemporaryDirectory() as tmp:
        for a in plano:
            if not desatualizado(a, atuais.get(a["publicado"])):
                continue
            print("enviar ", a["publicado"], flush=True)
            try:
                caminho = baixar(a, Path(tmp))
                gh("upload", TAG, str(caminho), "--clobber")
            except (RuntimeError, subprocess.CalledProcessError) as erro:
                falhas.append(f"{a['publicado']}: {erro}")
                continue
            atuais[a["publicado"]] = {"name": a["publicado"], "size": caminho.stat().st_size}
            caminho.unlink()

    # Só apaga o que saiu do plano se tudo correu bem: com erro, mantém o último que funcionava
    if falhas:
        print("Houve erros: nenhum arquivo antigo foi apagado do Release.")
    else:
        validos = {a["publicado"] for a in plano}
        for nome in [n for n in atuais if n not in validos]:
            print("apagar ", nome)
            gh("delete-asset", TAG, nome, "--yes")
            del atuais[nome]
    return atuais


def tamanho_legivel(b):
    if b is None:
        return "?"
    return f"{b / 1024:.0f} KB" if b < 1024 * 1024 else f"{b / 1024 / 1024:.1f} MB"


def ordenar(itens, cfg):
    if cfg.get("ordem"):
        return sorted(itens, key=cfg["ordem"])
    itens = sorted(itens, key=lambda a: a["publicado"].lower(), reverse=True)
    return sorted(itens, key=lambda a: a["doc"])  # documentos por último


def render(plano, atuais, quando):
    repo = os.environ["GITHUB_REPOSITORY"]
    base = f"https://github.com/{repo}"
    download = f"{base}/releases/download/{TAG}"
    api = f"https://api.github.com/repos/{repo}/releases/tags/{TAG}"
    esc = html.escape
    status = (f"https://img.shields.io/github/actions/workflow/status/{repo}/{WORKFLOW}?"
              + urlencode({"label": "GitHub Actions", "logo": "githubactions",
                           "logoColor": "white"}, quote_via=quote))
    data = ("https://img.shields.io/static/v1?"
            + urlencode({"label": "Última atualização", "message": quando,
                         "color": "blue"}, quote_via=quote))
    fmt = {"base": base, "repo": repo, "tag": TAG}

    L = [f"<!-- atualizado: {quando} -->", "",
         f'<h1 align="center">{TITULO}</h1>', "",
         '<p align="center">',
         f'  <a href="{base}/actions/workflows/{WORKFLOW}"><img alt="GitHub Actions" src="{esc(status)}"></a>',
         f'  <img alt="Última atualização" src="{esc(data)}">',
         "</p>", ""]
    L += [l.format(**fmt) for l in RESUMO]
    L += ["", "## Como baixar", "",
          f"**Um arquivo:** clique no nome nas tabelas abaixo ou abra o [Release]({base}/releases/tag/{TAG}).", "",
          "> Os itens *Source code* do Release **não** contêm os arquivos do DATASUS. Pode desconsiderar.", "",
          "**Tudo de uma vez, no Windows (PowerShell):**", "",
          "```powershell",
          "mkdir DATASUS; cd DATASUS",
          "$ProgressPreference = 'SilentlyContinue'",
          f"$r = irm {api}",
          'irm "$($r.assets_url)?per_page=100" | ForEach-Object { iwr $_.browser_download_url -OutFile $_.name -UseBasicParsing }',
          "```", "",
          "**Linux ou Mac:**", "",
          "```bash",
          "mkdir DATASUS && cd DATASUS",
          f"url=$(curl -s {api} | grep -o '\"assets_url\": *\"[^\"]*\"' | cut -d'\"' -f4)",
          "curl -s \"$url?per_page=100\" | grep -o '\"browser_download_url\": *\"[^\"]*\"' | cut -d'\"' -f4 | xargs -n1 curl -LO",
          "```", "",
          "**Com o [GitHub CLI](https://cli.github.com) (após `gh auth login`):**", "",
          "```bash",
          f"gh release download {TAG} --repo {repo} --dir DATASUS",
          "```"]

    finais = []
    por_nome = {a["publicado"]: a for a in plano}
    for nome, ativo in atuais.items():
        a = dict(por_nome.get(nome) or {"grupo": "outros", "doc": False, "data": None, "nome": nome})
        a["publicado"], a["tamanho"] = nome, ativo["size"]
        finais.append(a)
    grupos = list(GRUPOS.items()) + [("outros", {"titulo": "Outros arquivos no Release"})]
    for chave, cfg in grupos:
        itens = [a for a in finais if a["grupo"] == chave]
        if not itens:
            continue
        extras = cfg.get("colunas", [])
        L += ["", f"## {cfg['titulo']}", ""]
        if cfg.get("nota"):
            L += [cfg["nota"], ""]
        L += ["| " + " | ".join([c for c, _ in extras] + ["Arquivo", "Tamanho", "Data no DATASUS"]) + " |",
              "|" + "---|" * (len(extras) + 3)]
        for a in ordenar(itens, cfg):
            celulas = [f(a["nome"]) for _, f in extras]
            celulas += [f"[{a['publicado']}]({download}/{a['publicado']})",
                        tamanho_legivel(a["tamanho"]),
                        a["data"].strftime("%d/%m/%Y") if a["data"] else ""]
            L.append("| " + " | ".join(celulas) + " |")

    if any(a["publicado"] != a["nome"] for a in finais):
        L += ["", "> Arquivos com o nome do sistema na frente (ex.: `APAC_LERNOTAS.TXT`) foram renomeados "
                  "porque o DATASUS usa o mesmo nome em mais de um sistema."]
    L += ["", "## Créditos", ""] + [l.format(**fmt) for l in CREDITOS]
    L += ["", "## Dados públicos", "",
          "Os arquivos são públicos e mantidos pelo Ministério da Saúde. "
          "Este repositório apenas facilita o acesso para download.", "",
          "---", "", f"Última atualização dos arquivos: **{quando}** (Brasília)"]
    return "\n".join(L) + "\n"


def gerar_readme(plano, atuais):
    readme = RAIZ / "README.md"
    antigo = readme.read_text(encoding="utf-8") if readme.exists() else ""
    m = re.match(r"<!-- atualizado: (.+?) -->", antigo)
    # Só muda a data quando o conteúdo muda, para não gerar um commit por dia
    if m and render(plano, atuais, m[1]) == antigo:
        return
    quando = datetime.datetime.now(BRASILIA).strftime("%d/%m/%Y - %H:%M:%S")
    readme.write_text(render(plano, atuais, quando), encoding="utf-8", newline="\n")


def main():
    modo = sys.argv[1] if len(sys.argv) > 1 else ""
    if modo not in ("simular", "baixar", "publicar"):
        print(__doc__)
        return 2
    falhas = []
    with conectar() as ftp:
        plano = montar_plano(ftp, falhas)
    if modo == "publicar":
        atuais = publicar(plano, falhas)
        gerar_readme(plano, atuais)
    else:
        local(plano, falhas, simular=modo == "simular")
    total = sum(a["tamanho"] or 0 for a in plano)
    print(f"Total dos arquivos atuais: {tamanho_legivel(total)}")
    marca = "::error::" if os.environ.get("GITHUB_ACTIONS") else "ERRO: "
    for falha in falhas:
        print(marca + falha)
    return 1 if falhas else 0


if __name__ == "__main__":
    sys.exit(main())
