"""Quizzify - transforma PDFs, Word, PowerPoint e fotos em quizzes/flashcards com IA.

Toda a lógica fica aqui; o HTML vive em templates/ e o JS/CSS da página em static/.
"""
import hashlib
import hmac
import io
import json
import logging
import os
import re
import threading
import unicodedata
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from functools import wraps

import requests
from flask import (send_from_directory, Flask, Response, abort, flash, g, has_request_context, jsonify, redirect,
                   render_template, request, session, url_for)
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from werkzeug.exceptions import RequestEntityTooLarge
from werkzeug.security import check_password_hash, generate_password_hash

log = logging.getLogger("quizify")
logging.basicConfig(level=logging.INFO)

MAX_ARQUIVOS = 5
MAX_IMAGENS = int(os.environ.get("MAX_IMAGENS", 10))   # quando todos os arquivos são fotos
MAX_TOTAL_MB = 50
MIN_ITENS, MAX_ITENS = 5, 50
MAX_CARACTERES_TEXTO = 60_000
LIMITE_DIARIO = int(os.environ.get("LIMITE_DIARIO", 50))           # gerações por utilizador por dia
LIMITE_TESTE = int(os.environ.get("LIMITE_TESTE", 10))             # gerações por dia em contas de teste
TESTE_GRATIS_HORAS = int(os.environ.get("TESTE_GRATIS_HORAS", 168))   # teste grátis pelo site (sem cartão)
TESTE_GRATIS_QUIZZES = int(os.environ.get("TESTE_GRATIS_QUIZZES", 5))
DURACOES_TESTE = {"24h": 24, "3d": 72, "7d": 168}                  # opções do painel, em horas
INTERVALO_SEGUNDOS = int(os.environ.get("INTERVALO_SEGUNDOS", 30))  # espera entre gerações
FUSO_BRASIL = timezone(timedelta(hours=-3))
DIA = 24 * 3600

# Assinaturas pagas pela InfinitePay (Checkout Integrado). Preços em centavos.
PLANOS = {
    "mensal": {"nome": "Mensal", "centavos": int(os.environ.get("PRECO_MENSAL_CENTAVOS", 2990)), "dias": 30},
    "anual": {"nome": "Anual", "centavos": int(os.environ.get("PRECO_ANUAL_CENTAVOS", 19700)), "dias": 365},
}
# Oferta de fim de teste: 1º mês mais barato, só para quem usou o teste e nunca pagou.
# Depois, a renovação volta ao preço normal do mensal (ou a pessoa escolhe o anual).
PLANO_PRIMEIRO_MES = {"nome": "Mensal (1º mês)", "centavos": int(os.environ.get("PRECO_PRIMEIRO_MES_CENTAVOS", 1990)), "dias": 30}


def tem_oferta_primeiro_mes(conta):
    c = conta or {}
    usou = (c.get("teste_usados") or 0) > 0 or bool(c.get("primeiro_quiz_em"))
    return bool(c.get("teste_site") and usou and not c.get("admin") and not c.get("pago_ate")
                and not c.get("ultimo_pagamento_em") and not c.get("assinado_em"))


def plano_por_id(plano_id, conta=None):
    """Plano normal, ou o 1º mês promocional para quem tem direito (None se não puder)."""
    if plano_id in PLANOS:
        return PLANOS[plano_id]
    if plano_id == "primeiro_mes" and tem_oferta_primeiro_mes(conta):
        return PLANO_PRIMEIRO_MES
    return None
INFINITEPAY_HANDLE = os.environ.get("INFINITEPAY_HANDLE", "").strip().lstrip("$@")
INFINITEPAY_API = "https://api.checkout.infinitepay.io"
AVISO_VENCIMENTO_DIAS = 5
EXTENSOES_DOC = {".pdf", ".docx", ".pptx"}
EXTENSOES_IMG = {".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif"}
MIME_IMG = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
            ".webp": "image/webp", ".heic": "image/heic", ".heif": "image/heif"}

app = Flask(__name__)
# Render atende em HTTPS e repassa como HTTP: confia no X-Forwarded-Proto para os links absolutos saírem com https
from werkzeug.middleware.proxy_fix import ProxyFix
app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1)
app.config["MAX_CONTENT_LENGTH"] = MAX_TOTAL_MB * 1024 * 1024
app.json.ensure_ascii = False
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=bool(os.environ.get("RENDER")),  # Render serve sempre por HTTPS
    PERMANENT_SESSION_LIFETIME=60 * 60 * 24 * 7,
    # Compressão das respostas (brotli quando o navegador aceita, senão gzip)
    COMPRESS_ALGORITHM=["br", "gzip"],
    COMPRESS_MIMETYPES=["text/html", "text/css", "text/javascript", "application/javascript", "application/json",
                        "image/svg+xml", "application/manifest+json", "text/csv"],
    COMPRESS_MIN_SIZE=500,
    SEND_FILE_MAX_AGE_DEFAULT=3600,
)
try:
    from flask_compress import Compress
    Compress(app)
except ImportError:                                   # sem a biblioteca, o app funciona sem compressão
    pass

# Arquivos estáticos com a versão no caminho (/a/<versão>/css/app.css): o navegador guarda por 1 ano
# e, quando o arquivo muda, a versão (hash do conteúdo) muda junto e o link novo é baixado.
_versoes_estaticos = {}


def versao_estatico(caminho):
    if caminho not in _versoes_estaticos:
        try:
            with open(os.path.join(app.static_folder, caminho), "rb") as f:
                _versoes_estaticos[caminho] = hashlib.md5(f.read()).hexdigest()[:10]
        except OSError:
            return "0"
    return _versoes_estaticos[caminho]


def asset(caminho):
    return url_for("estatico_versionado", versao=versao_estatico(caminho), arquivo=caminho)


app.jinja_env.globals["asset"] = asset
_css_embutido = None


def css_embutido():
    """CSS do app dentro do próprio HTML (páginas de entrada dos anúncios): nada bloqueia a renderização."""
    global _css_embutido
    if _css_embutido is None:
        try:
            with open(os.path.join(app.static_folder, "css/app.css"), encoding="utf-8") as f:
                _css_embutido = f.read()
        except OSError:
            _css_embutido = ""
    return _css_embutido


app.jinja_env.globals["css_embutido"] = css_embutido


@app.get("/a/<versao>/<path:arquivo>")
def estatico_versionado(versao, arquivo):
    resposta = send_from_directory(app.static_folder, arquivo, max_age=31536000)
    resposta.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    return resposta


def _chave_secreta():
    if os.environ.get("SECRET_KEY"):
        return os.environ["SECRET_KEY"]
    # Sem SECRET_KEY, deriva uma chave estável de um segredo existente para que
    # todos os workers do gunicorn aceitem a mesma sessão.
    base = os.environ.get("FIREBASE_KEY") or os.environ.get("GEMINI_API_KEY")
    if base:
        log.warning("SECRET_KEY não definida; usando chave derivada. Defina SECRET_KEY no Render.")
        return hashlib.sha256(("quizify-sessao:" + base).encode()).hexdigest()
    log.warning("SECRET_KEY não definida; sessões serão perdidas ao reiniciar.")
    return os.urandom(32).hex()


app.secret_key = _chave_secreta()


# --------------------------------------------------------------------------- #
# Serviços externos (inicializados sob demanda para o app subir mesmo sem
# credenciais e o /health continuar a responder ao cron-job).
# --------------------------------------------------------------------------- #
_cliente_gemini = None
_bucket = None
# O gunicorn roda com threads (gunicorn.conf.py): várias requisições ao mesmo
# tempo no mesmo processo, por isso a inicialização e os contadores usam travas.
_trava_init = threading.Lock()
_trava_contadores = threading.Lock()


def obter_segredo(chave):
    valor = os.environ.get(chave)
    if not valor:
        raise RuntimeError(f"Variável de ambiente ausente: {chave}")
    return valor


def gemini():
    global _cliente_gemini
    if _cliente_gemini is None:
        with _trava_init:
            if _cliente_gemini is None:
                from google import genai
                _cliente_gemini = genai.Client(api_key=obter_segredo("GEMINI_API_KEY"))
    return _cliente_gemini


def bucket_firebase():
    global _bucket
    if _bucket is None:
        with _trava_init:
            if _bucket is None:
                import firebase_admin
                from firebase_admin import credentials, storage
                if not firebase_admin._apps:
                    cred = credentials.Certificate(json.loads(obter_segredo("FIREBASE_KEY")))
                    firebase_admin.initialize_app(cred, {"storageBucket": obter_segredo("FIREBASE_BUCKET")})
                _bucket = storage.bucket()
    return _bucket


# Gerações simultâneas por processo: cada uma lê arquivos e imagens na memória,
# então limitamos para não estourar a RAM do Render. Quem passar do limite
# espera a vez (até ESPERA_VAGA_SEGUNDOS) em vez de derrubar o servidor.
GERACOES_SIMULTANEAS = int(os.environ.get("GERACOES_SIMULTANEAS", 4))
ESPERA_VAGA_SEGUNDOS = int(os.environ.get("ESPERA_VAGA_SEGUNDOS", 90))
_vagas_geracao = threading.BoundedSemaphore(GERACOES_SIMULTANEAS)


@contextmanager
def vaga_geracao():
    conseguiu = _vagas_geracao.acquire(timeout=ESPERA_VAGA_SEGUNDOS)
    try:
        yield conseguiu
    finally:
        if conseguiu:
            _vagas_geracao.release()


# --------------------------------------------------------------------------- #
# Utilizadores e autenticação
# Guardados em usuarios.json no Firebase, com senhas em hash:
#   {"nome": {"senha": "<hash>", "admin": bool, "trocar_senha": bool}}
# --------------------------------------------------------------------------- #
ARQUIVO_USUARIOS = "usuarios.json"
MAX_TENTATIVAS, JANELA_TENTATIVAS = 5, 10 * 60
_tentativas = {}


class FalhaUsuarios(Exception):
    """Não foi possível ler a lista de utilizadores do Firebase."""


def carregar_usuarios(estrito=False):
    """Com estrito=True, uma falha de leitura levanta FalhaUsuarios em vez de
    devolver uma lista vazia — obrigatório antes de gravar, senão a gravação
    apagaria todos os utilizadores existentes."""
    try:
        dados, geracao = ler_json_versionado(ARQUIVO_USUARIOS)
        dados = dados or {}
    except Exception as erro:
        log.exception("Falha ao ler utilizadores do Firebase")
        if estrito:
            raise FalhaUsuarios from erro
        dados, geracao = {}, None
    if has_request_context():
        g.geracao_usuarios = geracao

    usuarios = {}
    for nome, valor in dados.items():
        if isinstance(valor, str):  # formato antigo (Streamlit): senha em texto puro
            valor = {"senha": generate_password_hash(valor), "admin": nome == "admin", "trocar_senha": True}
        usuarios[nome] = valor

    # Primeiro acesso: cria o admin a partir das variáveis de ambiente.
    if not usuarios and os.environ.get("ADMIN_PASSWORD"):
        nome = os.environ.get("ADMIN_USER", "admin").strip().lower()
        usuarios[nome] = {"senha": generate_password_hash(os.environ["ADMIN_PASSWORD"]),
                          "admin": True, "trocar_senha": False}
    return usuarios


def salvar_usuarios(usuarios):
    """Grava só se ninguém alterou o arquivo desde a leitura (senão levanta
    PreconditionFailed), para um pagamento e o admin não se sobrescreverem."""
    geracao = g.get("geracao_usuarios") if has_request_context() else None
    g.geracao_usuarios = gravar_json_versionado(ARQUIVO_USUARIOS, usuarios, geracao)


def alterar_usuarios(alteracao, tentativas=5):
    """Lê, aplica `alteracao(usuarios)` e grava, repetindo se outra gravação
    acontecer no meio. A alteração devolve False para cancelar sem gravar."""
    from google.api_core.exceptions import PreconditionFailed
    for _ in range(tentativas):
        usuarios = carregar_usuarios(estrito=True)
        resultado = alteracao(usuarios)
        if resultado is False:
            return False
        try:
            salvar_usuarios(usuarios)
            return resultado
        except PreconditionFailed:
            continue
    raise FalhaUsuarios("Muitas gravações simultâneas")


def ler_json_versionado(caminho):
    """Devolve (dados, geração); geração 0 significa que o arquivo não existe."""
    blob = bucket_firebase().get_blob(caminho)
    if blob is None:
        return None, 0
    return json.loads(blob.download_as_bytes(if_generation_match=blob.generation)), blob.generation


def gravar_json_versionado(caminho, dados, geracao=None):
    blob = bucket_firebase().blob(caminho)
    blob.upload_from_string(json.dumps(dados, ensure_ascii=False), content_type="application/json",
                            if_generation_match=geracao)
    return blob.generation


def ip_cliente():
    return (request.headers.get("X-Forwarded-For") or request.remote_addr or "").split(",")[0].strip()


def bloqueado(ip):
    agora = time.time()
    with _trava_contadores:
        _tentativas[ip] = [t for t in _tentativas.get(ip, []) if agora - t < JANELA_TENTATIVAS]
        return len(_tentativas[ip]) >= MAX_TENTATIVAS


def registrar_tentativa(contadores, ip, quando=None):
    with _trava_contadores:
        contadores.setdefault(ip, []).append(quando or time.time())


def senha_valida(senha):
    return len(senha) >= 8


def expirou(conta):
    """Contas de teste guardam "expira_em" (timestamp); contas normais não expiram."""
    return bool(conta.get("expira_em")) and time.time() >= conta["expira_em"]


def email_da_conta(nome, conta):
    """E-mail para avisos: o campo "email" ou o próprio nome, se for um e-mail."""
    return conta.get("email") or (nome if "@" in nome else None)


def converter_teste_expirado(nome):
    """Teste acabou: a conta vira assinante sem pagamento (mantém os quizzes),
    e a pessoa cai na página dos planos em vez de ficar bloqueada."""
    def converter(usuarios):
        conta = usuarios.get(nome)
        if not conta:
            return False
        if conta.get("expira_em") and time.time() >= conta["expira_em"]:
            conta.pop("expira_em")
            conta.update(assinante=True, pago_ate=conta.get("pago_ate") or 0, teste_acabou_em=time.time())
            conta.setdefault("origem", "teste")
        return conta
    return alterar_usuarios(converter)


def entrar_na_sessao(nome, conta):
    session.clear()
    session.permanent = True
    session.update(usuario=nome, admin=bool(conta.get("admin")), trocar_senha=bool(conta.get("trocar_senha")),
                   expira_em=conta.get("expira_em"), tem_email=bool(email_da_conta(nome, conta)),
                   teste_cota=conta.get("teste_cota"), teste_usados=conta.get("teste_usados", 0))
    atualizar_sessao_assinatura(conta)


def assinatura_ativa(conta):
    """Contas de assinante só funcionam com pagamento em dia; as outras sempre.
    Professores do Seminário Canaã (cortesia) usam sem pagar."""
    return bool(conta.get("cortesia")) or not conta.get("assinante") or conta.get("pago_ate", 0) > time.time()


def atualizar_sessao_assinatura(conta):
    session.update(assinante=bool(conta.get("assinante")), pago_ate=conta.get("pago_ate", 0))


def conta_ainda_existe(usuarios):
    """Encerra a sessão se o utilizador foi removido ou o teste expirou depois do login."""
    conta = usuarios.get(session.get("usuario"))
    if conta and not expirou(conta):
        return True
    session.clear()
    return False


@app.template_filter("duracao")
def duracao(horas):
    """48 -> "48 horas"; 168 -> "7 dias" (prazos de teste em texto)."""
    horas = int(horas or 0)
    if horas >= 72 and horas % 24 == 0:
        return f"{horas // 24} dias"
    return f"{horas} horas"


@app.template_filter("data_hora")
def data_hora(timestamp):
    return datetime.fromtimestamp(timestamp, FUSO_BRASIL).strftime("%d/%m às %H:%M")


def _blob_uso(usuario):
    return bucket_firebase().blob(f"uso/{usuario}.json")


def verificar_limite(usuario, limite):
    """Devolve uma mensagem de erro se o utilizador passou do limite, senão None.
    Guardado no Firebase para valer entre workers e reinícios do Render.
    Administradores não têm limite."""
    hoje = datetime.now(FUSO_BRASIL).date().isoformat()
    try:
        blob = _blob_uso(usuario)
        uso = json.loads(blob.download_as_bytes()) if blob.exists() else {}
    except Exception:
        log.exception("Falha ao ler uso de %s", usuario)
        return None  # não bloqueia o professor por uma falha de leitura
    if uso.get("dia") != hoje:
        uso = {"dia": hoje, "total": 0, "ultimo": 0}

    espera = INTERVALO_SEGUNDOS - (time.time() - uso.get("ultimo", 0))
    if espera > 0:
        return f"⏳ Aguarde {int(espera) + 1}s para criar outro conteúdo."
    if uso["total"] >= limite:
        return f"⚠️ Limite de {limite} conteúdos por dia atingido. Tente novamente amanhã."

    uso["ultimo"] = time.time()  # marca já, para impedir pedidos simultâneos
    _gravar_uso(usuario, uso)
    return None


def registrar_geracao(usuario):
    hoje = datetime.now(FUSO_BRASIL).date().isoformat()
    try:
        blob = _blob_uso(usuario)
        uso = json.loads(blob.download_as_bytes()) if blob.exists() else {}
    except Exception:
        log.exception("Falha ao ler uso de %s", usuario)
        return
    if uso.get("dia") != hoje:
        uso = {"dia": hoje, "total": 0, "ultimo": time.time()}
    uso["total"] = uso.get("total", 0) + 1
    _gravar_uso(usuario, uso)


def _gravar_uso(usuario, uso):
    try:
        _blob_uso(usuario).upload_from_string(json.dumps(uso), content_type="application/json")
    except Exception:
        log.exception("Falha ao gravar uso de %s", usuario)


def assinatura_paga_agora():
    """A sessão diz que venceu: confirma no Firebase antes de bloquear, porque o
    pagamento pode ter sido confirmado (aviso da InfinitePay) depois do login."""
    conta = carregar_usuarios().get(session.get("usuario"))
    if conta:
        atualizar_sessao_assinatura(conta)
    return bool(conta) and assinatura_ativa(conta)


# Com a assinatura vencida a pessoa só pode pagar, trocar a senha e sair. "Meus quizzes"
# fica bloqueado até renovar (o histórico não é apagado e volta com o pagamento).
ROTAS_SEM_ASSINATURA = {"assinatura", "assinatura_pagar", "assinatura_retorno", "trocar_senha", "logout", "meu_email"}


def login_obrigatorio(view):
    @wraps(view)
    def envolvida(*args, **kwargs):
        if not session.get("usuario"):
            if request.path.startswith("/api/"):
                return jsonify(erro="Sessão expirada. Entre novamente."), 401
            # full_path mantém os parâmetros (ex.: retorno do pagamento da InfinitePay)
            return redirect(url_for("login", proximo=request.full_path.rstrip("?")))
        if session.get("expira_em") and time.time() >= session["expira_em"]:
            if request.path.startswith("/api/"):
                return jsonify(erro="O seu teste acabou. Escolha um plano para continuar."), 402
            try:
                conta = converter_teste_expirado(session["usuario"])
            except Exception:
                log.exception("Falha ao converter teste de %s", session["usuario"])
                session.clear()
                return redirect(url_for("login"))
            if not conta:
                session.clear()
                return redirect(url_for("login"))
            entrar_na_sessao(session["usuario"], conta)
            if conta.get("expira_em") or not conta.get("assinante") or (conta.get("pago_ate") or 0) > time.time():
                return view(*args, **kwargs)      # teste prolongado, ou já assinou
            flash("O seu teste acabou. Escolha um plano para continuar — os seus quizzes estão guardados. 💾", "erro")
            return redirect(url_for("assinatura", plano="anual"))
        if session.get("trocar_senha") and request.endpoint not in ("trocar_senha", "logout"):
            return redirect(url_for("trocar_senha"))
        if (session.get("assinante") and session.get("pago_ate", 0) <= time.time()
                and request.endpoint not in ROTAS_SEM_ASSINATURA
                and not assinatura_paga_agora()):
            if request.path.startswith("/api/"):
                return jsonify(erro="A sua assinatura não está ativa. Renove para continuar."), 402
            return redirect(url_for("assinatura"))
        return view(*args, **kwargs)
    return envolvida


def admin_obrigatorio(view):
    @wraps(view)
    @login_obrigatorio
    def envolvida(*args, **kwargs):
        if not session.get("admin"):
            abort(403)
        return view(*args, **kwargs)
    return envolvida


# --------------------------------------------------------------------------- #
# Extração de conteúdo
# --------------------------------------------------------------------------- #
def extensao(nome):
    return os.path.splitext(nome or "")[1].lower()


def limite_arquivos(arquivos):
    """Até MAX_IMAGENS quando todos são fotos; senão, MAX_ARQUIVOS."""
    so_fotos = bool(arquivos) and all(extensao(a.filename) in EXTENSOES_IMG or (a.mimetype or "").startswith("image/")
                                      for a in arquivos)
    return MAX_IMAGENS if so_fotos else MAX_ARQUIVOS


MSG_LIMITE_ARQUIVOS = f"Envie no máximo {MAX_ARQUIVOS} arquivos, ou até {MAX_IMAGENS} fotos, de cada vez."


def extrair_pdf(dados):
    from pypdf import PdfReader
    leitor = PdfReader(io.BytesIO(dados))
    return "\n".join(t for p in leitor.pages if (t := p.extract_text()))


def extrair_docx(dados):
    import docx
    documento = docx.Document(io.BytesIO(dados))
    linhas = [p.text for p in documento.paragraphs if p.text.strip()]
    for tabela in documento.tables:
        for linha in tabela.rows:
            linhas.append(" | ".join(c.text.strip() for c in linha.cells if c.text.strip()))
    return "\n".join(linhas)


def extrair_pptx(dados):
    import pptx
    linhas = []
    for slide in pptx.Presentation(io.BytesIO(dados)).slides:
        for forma in slide.shapes:
            if forma.has_text_frame:
                linhas.extend(p.text.strip() for p in forma.text_frame.paragraphs if p.text.strip())
    return "\n".join(linhas)


def reduzir_imagem(dados, mime):
    """Rede de segurança: o navegador já comprime, mas imagens grandes que
    escaparem (ex.: HEIC que o navegador não lê) são reduzidas aqui."""
    if len(dados) <= 1_500_000:
        return dados, mime
    try:
        from PIL import Image
        img = Image.open(io.BytesIO(dados))
        img.thumbnail((1600, 1600))
        saida = io.BytesIO()
        img.convert("RGB").save(saida, "JPEG", quality=80)
        return saida.getvalue(), "image/jpeg"
    except Exception:
        return dados, mime


def preparar_conteudo(arquivos):
    """Devolve (texto_extraido, partes_binarias) para enviar ao Gemini numa só chamada."""
    from google.genai import types

    textos, partes = [], []
    for arq in arquivos:
        ext = extensao(arq.filename)
        dados = arq.read()
        if not dados:
            continue
        if ext == ".pdf":
            texto = extrair_pdf(dados)
            if texto.strip():
                textos.append(texto)
            else:  # PDF digitalizado (só imagens): o Gemini lê o PDF diretamente
                partes.append(types.Part.from_bytes(data=dados, mime_type="application/pdf"))
        elif ext == ".docx":
            textos.append(extrair_docx(dados))
        elif ext == ".pptx":
            textos.append(extrair_pptx(dados))
        elif ext in EXTENSOES_IMG or (arq.mimetype or "").startswith("image/"):
            # Chrome/Windows envia HEIC como "application/octet-stream", que a IA recusa:
            # nesse caso o tipo vem da extensão.
            mime = arq.mimetype if (arq.mimetype or "").startswith("image/") else MIME_IMG.get(ext, "image/jpeg")
            dados, mime = reduzir_imagem(dados, mime)
            partes.append(types.Part.from_bytes(data=dados, mime_type=mime))
    return "\n\n".join(t for t in textos if t.strip())[:MAX_CARACTERES_TEXTO], partes


# --------------------------------------------------------------------------- #
# Geração com IA
# --------------------------------------------------------------------------- #
PROMPT_QUIZ = """Você é um professor experiente. Com base EXCLUSIVAMENTE no material fornecido
(texto e/ou imagens), crie {n} perguntas de múltipla escolha em português do Brasil.
Regras:
- Cada pergunta tem exatamente 4 opções, apenas UMA correta.
- Varie a posição da resposta correta.
- "correta" é o ÍNDICE (0 a 3) da opção correta.
- "explicacao" justifica a resposta em 1 ou 2 frases.
Responda apenas com um array JSON no formato:
[{{"pergunta": "...", "opcoes": ["...", "...", "...", "..."], "correta": 0, "explicacao": "..."}}]"""

PROMPT_FLASH = """Você é um professor experiente. Com base EXCLUSIVAMENTE no material fornecido
(texto e/ou imagens), crie {n} flashcards em português do Brasil com os conceitos mais importantes.
Responda apenas com um array JSON no formato:
[{{"frente": "conceito ou pergunta curta", "verso": "explicação ou resposta"}}]"""


PROMPT_TEMA = """Você é um professor experiente. Não há arquivo: a pessoa informou apenas um TEMA.
Use conhecimento consolidado e confiável sobre o tema, no nível adequado (escola, concurso público ou estudo bíblico, conforme o tema).
Se for um texto bíblico, cite as referências corretas (livro capítulo.versículo). Se for lei, cite o artigo e o inciso corretos.
Nunca invente fatos, datas ou referências. Se o tema for amplo, foque nos pontos mais importantes e mais cobrados.
"""
MIN_TEXTO_COLADO = 300   # abaixo disso, o texto colado é tratado como tema


def material_sem_arquivo(form):
    """Tema digitado ou texto colado, para gerar sem arquivo. Devolve (material, prefixo_do_prompt, tema) ou (None, None, None)."""
    texto = (form.get("texto") or "").strip()[:30000]
    tema = re.sub(r"\s+", " ", (form.get("tema") or "").strip())[:200]
    if len(texto) >= MIN_TEXTO_COLADO:
        return texto, "", tema
    if texto and not tema:
        tema = re.sub(r"\s+", " ", texto)[:200]
    if len(tema) >= 3:
        return f"TEMA: {tema}", PROMPT_TEMA, tema
    return None, None, None


def prompt_para(base, prefixo):
    """Sem arquivo (tema), troca "com base no material" por "com base no tema"."""
    if not prefixo:
        return base
    return prefixo + base.replace("Com base EXCLUSIVAMENTE no material fornecido\n(texto e/ou imagens), crie", "Com base no TEMA informado, crie")


def chamar_gemini(prompt, texto, partes):
    from google.genai import types

    conteudo = [prompt]
    if texto:
        conteudo.append(f"MATERIAL:\n{texto}")
    conteudo.extend(partes)
    resposta = gemini().models.generate_content(
        model=os.environ.get("GEMINI_MODEL", "gemini-3.8-flash"),
        contents=conteudo,
        config=types.GenerateContentConfig(response_mime_type="application/json", temperature=0.4),
    )
    bruto = re.sub(r"^```(?:json)?\s*|\s*```$", "", (resposta.text or "").strip())
    dados = json.loads(bruto)
    if isinstance(dados, dict):  # às vezes vem embrulhado: {"perguntas": [...]}
        dados = next((v for v in dados.values() if isinstance(v, list)), [])
    return dados


def normalizar_quiz(itens, n):
    quiz = []
    for item in itens:
        if not isinstance(item, dict) or not isinstance(item.get("opcoes"), list):
            continue  # um item mal formado não derruba o quiz inteiro
        try:
            correta = int(item.get("correta", item.get("resposta_correta", -1)))
        except (TypeError, ValueError):
            continue
        # Remove opções vazias recalculando o índice da correta (antes ele deslocava
        # e o quiz marcava como certa a opção errada).
        validas = [(i, str(o).strip()) for i, o in enumerate(item["opcoes"]) if str(o).strip()]
        novos = [i for i, _ in validas]
        opcoes = [texto for _, texto in validas]
        if not item.get("pergunta") or len(opcoes) < 2 or correta not in novos:
            continue
        quiz.append({"id": len(quiz), "pergunta": str(item["pergunta"]).strip(), "opcoes": opcoes,
                     "correta": novos.index(correta), "explicacao": str(item.get("explicacao", "")).strip()})
    return quiz[:n]


def normalizar_flash(itens, n):
    return [{"frente": str(i["frente"]).strip(), "verso": str(i["verso"]).strip()}
            for i in itens if isinstance(i, dict) and i.get("frente") and i.get("verso")][:n]


# --------------------------------------------------------------------------- #
# Publicação
# --------------------------------------------------------------------------- #
def nome_seguro(texto):
    texto = unicodedata.normalize("NFKD", texto).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-zA-Z0-9]+", "-", texto).strip("-").lower()[:40] or "quizzify"


def publicar_firebase(conteudo_html, prefixo):
    """Devolve (link público, caminho no bucket), ou (None, None) se falhar."""
    try:
        caminho = f"quizzes/{prefixo}_{uuid.uuid4().hex[:10]}.html"
        blob = bucket_firebase().blob(caminho)
        blob.cache_control = "public, max-age=3600"
        # charset explícito: sem ele acentos/emojis aparecem corrompidos no Android/iOS
        blob.upload_from_string(conteudo_html.encode("utf-8"), content_type="text/html; charset=utf-8")
        blob.make_public()
        return blob.public_url, caminho
    except Exception:
        log.exception("Falha ao publicar no Firebase")
        return None, None


# --------------------------------------------------------------------------- #
# Histórico "Meus quizzes": uma lista por utilizador em historico/<hash>.json,
# do mais recente para o mais antigo. Remover da lista não apaga o quiz, para
# os links já enviados aos alunos continuarem a funcionar.
# --------------------------------------------------------------------------- #
HISTORICO_MAX = 300


def _caminho_historico(usuario):
    return f"historico/{hashlib.sha256(usuario.encode()).hexdigest()[:32]}.json"


def listar_historico(usuario):
    try:
        itens, _ = ler_json_versionado(_caminho_historico(usuario))
        return itens or []
    except Exception:
        log.exception("Falha ao ler histórico de %s", usuario)
        return []


def alterar_historico(usuario, alteracao, tentativas=5):
    from google.api_core.exceptions import PreconditionFailed
    caminho = _caminho_historico(usuario)
    for _ in range(tentativas):
        itens, geracao = ler_json_versionado(caminho)
        itens = itens or []
        if alteracao(itens) is False:
            return False
        try:
            gravar_json_versionado(caminho, itens, geracao)
            return True
        except PreconditionFailed:
            continue
    raise RuntimeError("Muitas gravações simultâneas no histórico")


def registrar_no_historico(usuario, item):
    def acrescentar(itens):
        itens.insert(0, item)
        del itens[HISTORICO_MAX:]
    try:
        alterar_historico(usuario, acrescentar)
    except Exception:
        log.exception("Falha ao gravar histórico de %s", usuario)  # o quiz já foi entregue; só não entra na lista


# --------------------------------------------------------------------------- #
# Pagamentos (InfinitePay — Checkout Integrado)
# Cada compra gera um pedido em pedidos/<order_nsu>.json. O aviso da
# InfinitePay não é assinado, por isso o pagamento é SEMPRE confirmado na
# própria InfinitePay (payment_check) antes de liberar o acesso.
# --------------------------------------------------------------------------- #
class FalhaPagamento(Exception):
    """A InfinitePay não respondeu como esperado."""


def url_publica(endpoint, **valores):
    base = os.environ.get("URL_PUBLICA", "").rstrip("/") or request.host_url.rstrip("/").replace("http://", "https://")
    return base + url_for(endpoint, **valores)


def url_webhook(endpoint, **valores):
    """Endereço para avisos de pagamento. Usa o endereço fixo do Render
    (RENDER_EXTERNAL_URL, ex.: https://quizify.onrender.com), que não depende do
    DNS do domínio próprio: se o DNS falhar, os pagamentos continuam a ser creditados."""
    base = (os.environ.get("URL_WEBHOOK") or os.environ.get("RENDER_EXTERNAL_URL") or "").rstrip("/")
    return base + url_for(endpoint, **valores) if base else url_publica(endpoint, **valores)


def token_webhook():
    """Segredo incluído no endereço do aviso, para descartar chamadas de terceiros."""
    return os.environ.get("INFINITEPAY_WEBHOOK_TOKEN") or hmac.new(
        app.secret_key.encode(), b"infinitepay-webhook", hashlib.sha256).hexdigest()[:32]


def _chamar_infinitepay(caminho, corpo):
    cabecalhos = {"Content-Type": "application/json", "Accept": "application/json"}
    if os.environ.get("INFINITEPAY_API_KEY"):
        cabecalhos["X-Api-Key"] = os.environ["INFINITEPAY_API_KEY"]
    try:
        resposta = requests.post(INFINITEPAY_API + caminho, json=corpo, headers=cabecalhos, timeout=15)
        dados = resposta.json()
    except (requests.RequestException, ValueError) as erro:
        raise FalhaPagamento(f"Sem resposta válida da InfinitePay em {caminho}") from erro
    if not resposta.ok:
        raise FalhaPagamento(f"InfinitePay {caminho} devolveu {resposta.status_code}: {dados}")
    return dados


def criar_checkout(pedido_id, plano, email):
    dados = _chamar_infinitepay("/links", {
        "handle": INFINITEPAY_HANDLE,
        "order_nsu": pedido_id,
        "redirect_url": url_publica("assinatura_retorno"),
        "webhook_url": url_webhook("webhook_infinitepay", token=token_webhook()),
        "items": [{"quantity": 1, "price": plano["centavos"], "description": f"Quizzify - Plano {plano['nome']}"}],
        "customer": {"email": email} if "@" in email else {},
    })
    link = next((dados.get(c) for c in ("url", "link", "checkout_url", "payment_url") if dados.get(c)), None)
    if not link:
        raise FalhaPagamento(f"InfinitePay não devolveu o link: {dados}")
    return link


def confirmar_pagamento(pedido_id, transacao, slug):
    """Confirma na InfinitePay e soma os dias à conta. Seguro para chamar várias
    vezes (aviso + retorno do cliente): o pedido só é creditado uma vez.
    Devolve "pago", "ja_pago", "nao_pago" ou "desconhecido"."""
    from google.api_core.exceptions import PreconditionFailed

    if not re.fullmatch(r"[0-9a-f]{32}", pedido_id):
        return "desconhecido"
    caminho = f"pedidos/{pedido_id}.json"
    pedido, geracao = ler_json_versionado(caminho)
    if not pedido:
        return "desconhecido"
    if pedido.get("status") == "pago":
        return "ja_pago"

    check = _chamar_infinitepay("/payment_check", {
        "handle": INFINITEPAY_HANDLE, "order_nsu": pedido_id, "transaction_nsu": transacao, "slug": slug})
    pago = check.get("paid") is True or str(check.get("paid")).lower() == "true"
    valor = int(float(check.get("paid_amount") or check.get("amount") or 0))
    if not pago:
        return "nao_pago"
    if valor < pedido["centavos"]:  # juros do parcelamento só aumentam o valor
        log.error("Pedido %s pago com valor menor (%s < %s)", pedido_id, valor, pedido["centavos"])
        return "nao_pago"

    # Marca o pedido como pago antes de creditar: se o aviso e o retorno do
    # cliente chegarem juntos, só um deles consegue esta gravação.
    pedido.update(status="pago", transacao=transacao, slug=slug, pago_em=time.time(), valor_pago=valor)
    try:
        gravar_json_versionado(caminho, pedido, geracao)
    except PreconditionFailed:
        return "ja_pago"

    def creditar(usuarios):
        conta = usuarios.get(pedido["usuario"])
        if conta is None:
            log.error("Pedido %s pago para conta inexistente %s", pedido_id, pedido["usuario"])
            return False
        conta["pago_ate"] = max(time.time(), conta.get("pago_ate", 0)) + pedido["dias"] * DIA
        conta["plano"] = "mensal" if pedido["plano"] == "primeiro_mes" else pedido["plano"]   # renova pelo preço normal
        if pedido["plano"] == "primeiro_mes":
            conta["oferta_primeiro_mes_em"] = time.time()
        conta.setdefault("assinado_em", time.time())
        conta["ultimo_pagamento_em"] = time.time()
        conta.pop("cancelado_em", None)
        if conta.get("expira_em") or conta.get("teste_acabou_em"):   # assinou durante/depois do teste
            conta.pop("expira_em", None)
            conta["assinante"] = True
        return conta

    try:
        conta = alterar_usuarios(creditar)
    except Exception:
        log.exception("PAGAMENTO SEM CRÉDITO: pedido %s de %s — liberar à mão no /admin", pedido_id, pedido["usuario"])
        raise
    if conta:
        somar_metricas(conta.get("origem"), pagamentos=1, receita_centavos=pedido["centavos"])
        enviar_boas_vindas(email_da_conta(pedido["usuario"], conta) or "", dict(conta), pedido["usuario"])
    if conta and has_request_context() and session.get("usuario") == pedido["usuario"]:
        atualizar_sessao_assinatura(conta)
        session["expira_em"] = None
    return "pago"


# --------------------------------------------------------------------------- #
# Origem dos visitantes (links com ?origem=professores, ?origem=pais...): quantos
# visitaram, testaram o mini-quiz, criaram conta e pagaram, por origem. Fica em
# metricas/origens.json no Firebase e aparece no /admin.
# --------------------------------------------------------------------------- #
ARQUIVO_METRICAS = "metricas/origens.json"
COOKIE_ORIGEM = "qz_origem"
ORIGEM_VALIDA = re.compile(r"[a-z0-9_-]{1,40}")
MAX_ORIGENS = 200                                  # evita que links inventados encham o arquivo
# Pré-visualizações de link (Facebook, WhatsApp...) e robôs não contam como visita
ROBOS = re.compile(r"bot|crawl|spider|facebookexternalhit|facebot|preview|whatsapp|telegram|slack|discord", re.I)


def origem_valida(valor):
    valor = (valor or "").strip().lower()
    return valor if ORIGEM_VALIDA.fullmatch(valor) else None


def eh_robo():
    return bool(ROBOS.search(request.headers.get("User-Agent", "")))


def origem_atual():
    """O ?origem= desta visita, ou o de uma visita anterior (cookie); sem nenhum,
    'site' quando veio da landing principal e 'direto' nos outros casos."""
    origem = origem_valida(request.args.get("origem")) or origem_valida(request.cookies.get(COOKIE_ORIGEM))
    if origem:
        return origem
    referer = request.headers.get("Referer", "")
    return "site" if re.match(r"https?://(www\.)?quizzify\.com\.br", referer) else "direto"


def _somar_metricas(origem, valores):
    from google.api_core.exceptions import PreconditionFailed
    for _ in range(6):
        try:
            dados, geracao = ler_json_versionado(ARQUIVO_METRICAS)
            dados = dados or {}
            if origem not in dados and len(dados) >= MAX_ORIGENS:
                origem = "outros"
            linha = dados.setdefault(origem, {})
            for campo, n in valores.items():
                linha[campo] = linha.get(campo, 0) + n
            gravar_json_versionado(ARQUIVO_METRICAS, dados, geracao)
            return
        except PreconditionFailed:
            time.sleep(0.2)                        # outra gravação ao mesmo tempo: tenta de novo
        except Exception:
            log.exception("Falha ao somar métricas de %s", origem)
            return


def somar_metricas(origem, **valores):
    """Soma em segundo plano, para não atrasar a página."""
    threading.Thread(target=_somar_metricas, args=(origem or "direto", valores), daemon=True).start()


def ler_metricas():
    try:
        dados, _ = ler_json_versionado(ARQUIVO_METRICAS)
    except Exception:
        log.exception("Falha ao ler métricas")
        return None
    linhas = [{"origem": o, **{c: v.get(c, 0) for c in ("visitantes", "testes", "contas", "pagamentos", "receita_centavos")}}
              for o, v in (dados or {}).items()]
    return sorted(linhas, key=lambda l: (-l["pagamentos"], -l["contas"], -l["visitantes"]))


def _em_segundo_plano(funcao, *args, **kwargs):
    """Executa sem segurar a resposta (gravações de métricas no Firebase)."""
    def tarefa():
        try:
            funcao(*args, **kwargs)
        except Exception:
            log.exception("Falha em tarefa de segundo plano %s", getattr(funcao, "__name__", funcao))
    threading.Thread(target=tarefa, daemon=True).start()


@app.before_request
def registrar_origem():
    if request.method != "GET" or request.endpoint in (None, "static", "health", "service_worker", "manifesto",
                                                       "demo", "demo_video", "tarefa_lembretes", "tarefa_ativacao", "divulgacao_js",
                                                       "estatico_versionado") or eh_robo():
        return
    pedida = origem_valida(request.args.get("origem"))
    guardada = origem_valida(request.cookies.get(COOKIE_ORIGEM))
    if pedida and pedida != guardada:
        g.nova_origem = pedida
    elif not pedida and not guardada and request.endpoint in ("assine", "concursos", "cadastro"):
        g.nova_origem = origem_atual()           # chegou sem link marcado (ex.: botões do quizzify.com.br → "site")
    if g.get("nova_origem"):
        _em_segundo_plano(somar_metricas, g.nova_origem, visitantes=1)


@app.after_request
def gravar_cookie_origem(resposta):
    if g.get("nova_origem"):
        resposta.set_cookie(COOKIE_ORIGEM, g.nova_origem, max_age=30 * DIA, samesite="Lax", httponly=True,
                            secure=bool(os.environ.get("RENDER")))
        resposta.headers["Cache-Control"] = "private, max-age=600"
    return resposta


@app.post("/m/teste")
def metrica_teste():
    """A /assine avisa quando a pessoa abre o mini-quiz."""
    if not eh_robo():
        somar_metricas(origem_atual(), testes=1)
    return "", 204


# --------------------------------------------------------------------------- #
# Rotas
# --------------------------------------------------------------------------- #
@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "GET":
        return render_template("login.html")

    ip = ip_cliente()
    if bloqueado(ip):
        flash("Muitas tentativas. Aguarde alguns minutos e tente novamente.", "erro")
        return render_template("login.html"), 429

    nome = request.form.get("usuario", "").strip().lower()
    senha = request.form.get("senha", "")
    usuarios = carregar_usuarios()
    conta = usuarios.get(nome)
    if not conta or not check_password_hash(conta["senha"], senha):
        registrar_tentativa(_tentativas, ip)
        flash("Utilizador ou senha incorretos.", "erro")
        return render_template("login.html", usuario=nome), 401
    with _trava_contadores:
        _tentativas.pop(ip, None)
    if expirou(conta):
        try:
            conta = converter_teste_expirado(nome) or conta
        except Exception:
            log.exception("Falha ao converter teste de %s", nome)
            flash("Não foi possível entrar agora. Tente novamente.", "erro")
            return render_template("login.html", usuario=nome), 503
        entrar_na_sessao(nome, conta)
        flash("O seu teste acabou. Escolha um plano para continuar — os seus quizzes estão guardados. 💾", "erro")
        return redirect(url_for("assinatura", plano="anual"))
    entrar_na_sessao(nome, conta)
    proximo = request.args.get("proximo", "")
    return redirect(proximo if proximo.startswith("/") and not proximo.startswith("//") else url_for("index"))


@app.post("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/trocar-senha", methods=["GET", "POST"])
@login_obrigatorio
def trocar_senha():
    if request.method == "POST":
        try:
            usuarios = carregar_usuarios(estrito=True)
        except FalhaUsuarios:
            flash("Serviço temporariamente indisponível. Tente novamente.", "erro")
            return render_template("trocar_senha.html", obrigatorio=session.get("trocar_senha")), 503
        if not conta_ainda_existe(usuarios):
            return redirect(url_for("login"))
        conta = usuarios[session["usuario"]]
        atual, nova = request.form.get("atual", ""), request.form.get("nova", "")
        if not conta or not check_password_hash(conta["senha"], atual):
            flash("Senha atual incorreta.", "erro")
        elif not senha_valida(nova):
            flash("A nova senha deve ter pelo menos 8 caracteres.", "erro")
        elif nova != request.form.get("confirmar", ""):
            flash("A confirmação não coincide com a nova senha.", "erro")
        elif nova == atual:
            flash("A nova senha deve ser diferente da atual.", "erro")
        else:
            conta.update(senha=generate_password_hash(nova), trocar_senha=False)
            try:
                salvar_usuarios(usuarios)
            except Exception:
                log.exception("Falha ao guardar utilizadores")
                flash("Não foi possível guardar a senha. Tente novamente.", "erro")
            else:
                session["trocar_senha"] = False
                flash("Senha alterada com sucesso.", "ok")
                return redirect(url_for("index"))
    return render_template("trocar_senha.html", obrigatorio=session.get("trocar_senha"))


def resumo_testes(usuarios):
    """Testes grátis feitos pelo site: quantos usaram, quantos não usaram e quantos assinaram."""
    agora, r = time.time(), {"total": 0, "usaram": 0, "nao_usaram": 0, "em_andamento": 0, "assinaram": 0, "nao_usou_lista": []}
    for nome, c in usuarios.items():
        if not c.get("teste_site"):
            continue
        r["total"] += 1
        if (c.get("pago_ate") or 0) > 0:
            r["assinaram"] += 1
        elif c.get("expira_em") and c["expira_em"] > agora:
            r["em_andamento"] += 1
        if c.get("teste_usados"):
            r["usaram"] += 1
        else:
            r["nao_usaram"] += 1
            r["nao_usou_lista"].append(nome)
    return r


@app.route("/admin", methods=["GET", "POST"])
@admin_obrigatorio
def admin():
    try:
        usuarios = carregar_usuarios(estrito=True)
    except FalhaUsuarios:
        flash("Não foi possível ler os utilizadores do Firebase. Tente novamente.", "erro")
        return render_template("admin.html", usuarios=[]), 503
    if not conta_ainda_existe(usuarios) or not usuarios[session["usuario"]].get("admin"):
        session.clear()
        return redirect(url_for("login"))
    if request.method == "POST":
        acao = request.form.get("acao")
        nome = request.form.get("usuario", "").strip().lower()
        senha = request.form.get("senha", "")
        if acao == "criar":
            if not (re.fullmatch(r"[a-z0-9._-]{3,30}", nome) or (EMAIL_VALIDO.fullmatch(nome) and len(nome) <= 120)):
                flash("Use o e-mail da pessoa (recomendado) ou um nome de 3 a 30 letras minúsculas, números, ponto, hífen ou _.", "erro")
            elif nome in usuarios:
                flash(f"O utilizador '{nome}' já existe.", "erro")
            elif not senha_valida(senha):
                flash("A senha deve ter pelo menos 8 caracteres.", "erro")
            elif (horas := DURACOES_TESTE.get(request.form.get("duracao"))):
                # Conta de teste: sem troca de senha obrigatória, nunca admin, expira sozinha
                expira = time.time() + horas * 3600
                usuarios[nome] = {"senha": generate_password_hash(senha), "admin": False,
                                  "trocar_senha": False, "expira_em": expira, "teste_horas": horas}
                flash(f"Acesso de teste '{nome}' criado. Expira em {data_hora(expira)}.", "ok")
            else:
                usuarios[nome] = {"senha": generate_password_hash(senha),
                                  "admin": request.form.get("admin") == "1", "trocar_senha": True}
                flash(f"Utilizador '{nome}' criado. Ele terá de trocar a senha no primeiro acesso.", "ok")
        elif acao == "redefinir" and nome in usuarios:
            if not senha_valida(senha):
                flash("A senha deve ter pelo menos 8 caracteres.", "erro")
            else:
                usuarios[nome].update(senha=generate_password_hash(senha),
                                      trocar_senha=not usuarios[nome].get("expira_em"))
                flash(f"Senha de '{nome}' redefinida.", "ok")
        elif acao == "renovar" and (usuarios.get(nome, {}).get("expira_em") or (
                usuarios.get(nome, {}).get("teste_acabou_em") and not usuarios[nome].get("pago_ate"))):
            conta = usuarios[nome]
            if not conta.get("expira_em"):        # teste já tinha acabado: volta a ser teste
                conta.pop("assinante", None)
                conta.pop("teste_acabou_em", None)
                conta["teste_horas"] = 24
            expira = max(time.time(), conta.get("expira_em") or 0) + 24 * 3600
            conta["expira_em"] = expira
            flash(f"Acesso de '{nome}' prolongado até {data_hora(expira)}.", "ok")
        elif acao == "novo_prazo":
            try:
                dias = min(14, max(1, int(request.form.get("dias", 5))))
            except ValueError:
                dias = 5
            pedidos = {e.strip().lower() for e in re.split(r"[\s,;]+", request.form.get("emails", "")) if e.strip()}
            agora, renovados, ignorados, enviar = time.time(), [], [], []
            for nome_conta in sorted(pedidos):
                conta = usuarios.get(nome_conta)
                if (not conta or conta.get("admin") or conta.get("pago_ate", 0) > agora
                        or not (conta.get("expira_em") or conta.get("teste_acabou_em"))):
                    ignorados.append(nome_conta)
                    continue
                conta.pop("assinante", None); conta.pop("teste_acabou_em", None)
                conta.update(expira_em=agora + dias * DIA, teste_horas=dias * 24, novo_prazo_em=agora)
                conta.setdefault("teste_cota", TESTE_GRATIS_QUIZZES)
                renovados.append(nome_conta)
                destino = email_da_conta(nome_conta, conta)
                if destino:
                    enviar.append((destino, dict(conta)))
            try:
                salvar_usuarios(usuarios)
            except Exception:
                log.exception("Falha ao guardar novos prazos")
                flash("Não foi possível guardar as alterações no Firebase. Nada foi enviado.", "erro")
                return redirect(url_for("admin"))
            enviar_novo_prazo(enviar)
            flash(f"{len(renovados)} teste(s) renovado(s) por {dias} dias e e-mail enviado."
                  + (f" Ignorados (não encontrados, já pagantes ou sem teste): {', '.join(ignorados)}." if ignorados else ""),
                  "ok" if renovados else "erro")
            return redirect(url_for("admin"))
        elif acao == "cancelar" and usuarios.get(nome, {}).get("pago_ate"):
            conta = usuarios[nome]
            conta["cancelado_em"] = time.time()
            if request.form.get("encerrar") == "1":       # reembolso: o acesso termina agora
                conta["pago_ate"] = min(conta["pago_ate"], time.time())
            flash(f"Cancelamento de '{nome}' registrado.", "ok")
        elif acao == "descancelar" and nome in usuarios:
            usuarios[nome].pop("cancelado_em", None)
            flash(f"Cancelamento de '{nome}' desfeito.", "ok")
        elif acao == "liberar30" and usuarios.get(nome, {}).get("assinante"):
            conta = usuarios[nome]
            conta["pago_ate"] = max(time.time(), conta.get("pago_ate", 0)) + 30 * DIA
            flash(f"Assinatura de '{nome}' liberada até {data_hora(conta['pago_ate'])}.", "ok")
        elif acao == "divulgacao":
            novo = {"ligada": request.form.get("ligada") == "1",
                    "texto": request.form.get("texto", "").strip()[:160] or DIVULGACAO_PADRAO["texto"],
                    "destaque": request.form.get("destaque", "").strip()[:160],
                    "botao": request.form.get("botao", "").strip()[:60] or DIVULGACAO_PADRAO["botao"]}
            try:
                gravar_json_versionado(ARQUIVO_DIVULGACAO, novo)
                _divulgacao_cache.update(dados=novo, quando=time.time())
                flash(f"Faixa de divulgação {'ligada' if novo['ligada'] else 'desligada'}. Vale para todos os quizzes em até 5 minutos.", "ok")
            except Exception:
                log.exception("Falha ao salvar divulgação")
                flash("Não foi possível salvar a faixa agora. Tente novamente.", "erro")
            return redirect(url_for("admin"))
        elif acao == "email" and nome in usuarios:
            email = request.form.get("email", "").strip().lower()
            if email and not EMAIL_VALIDO.fullmatch(email):
                flash("E-mail inválido.", "erro")
            else:
                if email:
                    usuarios[nome]["email"] = email
                else:
                    usuarios[nome].pop("email", None)
                flash(f"E-mail de '{nome}' {'salvo' if email else 'removido'}.", "ok")
        elif acao == "remover" and nome in usuarios:
            if nome == session["usuario"]:
                flash("Não pode remover a sua própria conta.", "erro")
            else:
                del usuarios[nome]
                flash(f"Utilizador '{nome}' removido.", "ok")
        else:
            abort(400)

        try:
            salvar_usuarios(usuarios)
        except Exception:
            log.exception("Falha ao guardar utilizadores")
            flash("Não foi possível guardar as alterações no Firebase.", "erro")
        return redirect(url_for("admin"))

    preencher_primeiro_quiz(usuarios)
    return render_template("admin.html", usuarios=sorted(usuarios.items()), agora=time.time(),
                           resumo_ativacao=resumo_ativacao(usuarios),
                           config_limite_teste=LIMITE_TESTE, metricas=ler_metricas(),
                           divulgacao=ler_divulgacao(fresco=True), resumo_teste=resumo_testes(usuarios))


EMAIL_VALIDO = re.compile(r"[^@\s]+@[^@\s]+\.[a-z]{2,}")
_cadastros = {}


def plano_escolhido():
    """Plano vindo da landing page (?plano=mensal|anual), ou None."""
    plano = (request.values.get("plano") or "").strip().lower()
    return plano if plano in PLANOS else None


# Textos da página de cadastro por público (?p=concursos|pais nos links dos anúncios)
PUBLICOS = {
    "concursos": {
        "titulo": "Seu PDF do cursinho vira questões em 1 minuto",
        "sub": "Pare de só ler e reler. Treine com questões no estilo da prova, com gabarito comentado.",
        "itens": ["📄 Envie o PDF, a apostila ou a foto do resumo",
                  "✅ Questões de múltipla escolha com explicação",
                  "🧠 Flashcards para revisar em qualquer lugar",
                  "🔁 Refaça só as que você errou"],
    },
    "pais": {
        "titulo": "O caderno do seu filho vira quiz em 1 minuto",
        "sub": "Reler não fixa a matéria. Praticar fixa. Ele responde no celular e aprende com cada erro.",
        "itens": ["📸 Tire uma foto do caderno ou do livro",
                  "✅ Quiz com correção e explicação na hora",
                  "🧠 Flashcards para memorizar antes da prova",
                  "📱 Funciona no celular, sem instalar nada"],
    },
}


def normalizar_whatsapp(texto):
    """(21) 99999-8888 -> 5521999998888. None se não parecer um celular brasileiro."""
    d = re.sub(r"\D", "", texto or "")
    if len(d) in (10, 11):
        d = "55" + d
    return d if d.startswith("55") and len(d) in (12, 13) else None


_cache_cadastro = {}
CACHE_CADASTRO_SEGUNDOS = 600


def pagina_cadastro_em_cache(ctx, chave):
    """Visitante anônimo sem avisos pendentes recebe o HTML já pronto. O cookie de origem continua sendo
    gravado no after_request, então ?origem= segue chegando ao cadastro e ao /admin."""
    ctx = dict(ctx, css_inline=True)
    if session.get("usuario") or session.get("_flashes") or session.get("pixel"):
        return render_template("cadastro.html", **ctx)
    guardado = _cache_cadastro.get(chave)
    if guardado and time.time() - guardado[0] < CACHE_CADASTRO_SEGUNDOS:
        resposta = app.response_class(guardado[1], mimetype="text/html")
        resposta.headers["X-Cache"] = "HIT"
        return resposta
    html = render_template("cadastro.html", **ctx)
    if not session.get("_flashes"):
        _cache_cadastro[chave] = (time.time(), html)
    return html


@app.route("/cadastro", methods=["GET", "POST"])
def cadastro():
    plano_id = plano_escolhido()
    gratis = request.values.get("teste") == "1" and not plano_id
    if session.get("usuario"):
        return redirect(url_for("assinatura", plano=plano_id) if plano_id else url_for("index"))
    publico_id = request.values.get("p", "") if request.values.get("p", "") in PUBLICOS else ""
    ctx = dict(plano_id=plano_id, planos=PLANOS, gratis=gratis, horas=TESTE_GRATIS_HORAS, cota=TESTE_GRATIS_QUIZZES,
               publico_id=publico_id, publico=PUBLICOS.get(publico_id))
    if request.method == "GET":
        return pagina_cadastro_em_cache(ctx, (publico_id, gratis, plano_id))

    email = request.form.get("email", "").strip().lower()
    senha = request.form.get("senha", "")
    ip, agora = ip_cliente(), time.time()
    with _trava_contadores:
        _cadastros[ip] = [t for t in _cadastros.get(ip, []) if agora - t < 3600]
        excedeu = len(_cadastros[ip]) >= 5
    if excedeu:
        flash("Muitos cadastros a partir desta ligação. Tente mais tarde.", "erro")
    elif not EMAIL_VALIDO.fullmatch(email) or len(email) > 120:
        flash("Informe um e-mail válido.", "erro")
    elif not senha_valida(senha):
        flash("A senha deve ter pelo menos 8 caracteres.", "erro")
    else:
        nova = {"senha": generate_password_hash(senha), "admin": False, "trocar_senha": False,
                "assinante": True, "pago_ate": 0, "criado_em": agora, "origem": origem_atual()}
        extras = {}
        if publico_id:
            extras["publico"] = publico_id
        zap = normalizar_whatsapp(request.form.get("whatsapp"))
        avisos_ok = request.form.get("whatsapp_ok") == "1"
        ofertas_ok = request.form.get("ofertas_ok") == "1"
        if zap and (avisos_ok or ofertas_ok):                  # só guarda com alguma autorização marcada
            extras["whatsapp"] = zap
            if avisos_ok:
                extras["whatsapp_consentimento_em"] = agora
            if ofertas_ok:
                extras["ofertas_consentimento_em"] = agora
        if gratis:   # teste grátis pelo site: 3 quizzes em 48 horas, sem cartão
            nova = {"senha": nova["senha"], "admin": False, "trocar_senha": False, "criado_em": agora,
                    "origem": nova["origem"], "expira_em": agora + TESTE_GRATIS_HORAS * 3600,
                    "teste_horas": TESTE_GRATIS_HORAS, "teste_cota": TESTE_GRATIS_QUIZZES, "teste_usados": 0,
                    "teste_site": True}
        nova.update(extras)

        def criar(usuarios):
            if email in usuarios:
                return False
            usuarios[email] = nova
            return nova

        try:
            criada = alterar_usuarios(criar)
        except Exception:
            log.exception("Falha ao criar conta")
            flash("Não foi possível criar a conta agora. Tente novamente.", "erro")
            return render_template("cadastro.html", email=email, **ctx), 503
        if criada is not False:
            somar_metricas(nova["origem"], contas=1)
        if criada is False:
            flash("Já existe uma conta com este e-mail. Entre com a sua senha.", "erro")
            return redirect(url_for("login", proximo=url_for("assinatura", plano=plano_id) if plano_id else None))
        registrar_tentativa(_cadastros, ip, agora)
        exp_id = session.get("experimento") if gratis else None
        entrar_na_sessao(email, nova)
        pixel("CompleteRegistration", content_name="teste_gratis" if gratis else (plano_id or "conta"))
        if gratis:
            pixel("StartTrial", value=0, currency="BRL")
            pixel("Lead", content_name="teste_gratis")     # objetivo "Cadastros/Leads" da Meta otimiza por este evento
            agendar_ativacao_15m(email)       # 1º e-mail de ativação em 15 min (só se ainda não criou quiz)
            if exp_id:                        # veio do /experimentar: salva o quiz que já fez
                try:
                    item = salvar_experimento(email, exp_id)
                    if item:
                        return redirect(url_for("quiz_salvo", i=item["id"]))
                except Exception:
                    log.exception("Falha ao salvar o quiz feito sem conta para %s", email)
            return redirect(url_for("comecar", p=publico_id or None))
        # Veio da landing com um plano escolhido: vai direto para o pagamento dele.
        if plano_id and INFINITEPAY_HANDLE:
            try:
                return redirect(iniciar_checkout(plano_id))
            except Exception:
                log.exception("Falha ao criar checkout após cadastro")
                flash("Conta criada! Não foi possível abrir o pagamento agora; tente novamente abaixo.", "erro")
        return redirect(url_for("assinatura", plano=plano_id))
    return render_template("cadastro.html", email=email, **ctx), 400


@app.get("/assinatura")
@login_obrigatorio
def assinatura():
    conta = carregar_usuarios().get(session["usuario"])
    if conta:
        atualizar_sessao_assinatura(conta)
    return render_template("assinatura.html", conta=conta or {}, planos=PLANOS, agora=time.time(),
                           oferta_1o_mes=PLANO_PRIMEIRO_MES if tem_oferta_primeiro_mes(conta) else None,
                           pagamentos_ativos=bool(INFINITEPAY_HANDLE),
                           total_quizzes=len(listar_historico(session["usuario"])),
                           destaque=("primeiro_mes" if request.args.get("plano") == "primeiro_mes" and tem_oferta_primeiro_mes(conta)
                                     else plano_escolhido() or "anual"))


def iniciar_checkout(plano_id, conta=None):
    """Cria o pedido e devolve o link de pagamento da InfinitePay."""
    plano = plano_por_id(plano_id, conta)
    if not plano:
        raise ValueError(f"Plano indisponível: {plano_id}")
    pedido_id = uuid.uuid4().hex
    pedido = {"usuario": session["usuario"], "plano": plano_id, "centavos": plano["centavos"],
              "dias": plano["dias"], "status": "pendente", "criado_em": time.time()}
    gravar_json_versionado(f"pedidos/{pedido_id}.json", pedido, 0)
    return criar_checkout(pedido_id, plano, session["usuario"])


@app.post("/assinatura/pagar")
@login_obrigatorio
def assinatura_pagar():
    plano_id = request.form.get("plano")
    conta = carregar_usuarios().get(session["usuario"]) if plano_id == "primeiro_mes" else None
    if (not plano_por_id(plano_id, conta) or not INFINITEPAY_HANDLE
            or not (session.get("assinante") or session.get("expira_em") or conta)):
        abort(400)
    try:
        link = iniciar_checkout(plano_id, conta)
    except Exception:
        log.exception("Falha ao criar checkout")
        flash("Não foi possível abrir o pagamento agora. Tente novamente em instantes.", "erro")
        return redirect(url_for("assinatura"))
    return redirect(link)


@app.get("/assinatura/retorno")
@login_obrigatorio
def assinatura_retorno():
    """A InfinitePay devolve o cliente aqui depois de pagar. Confirmamos já,
    sem esperar pelo aviso, para o acesso abrir na hora."""
    pedido_id = request.args.get("order_nsu", "")
    transacao = request.args.get("transaction_nsu", "")
    slug = request.args.get("slug") or request.args.get("invoice_slug", "")
    if pedido_id and transacao and slug:
        try:
            resultado = confirmar_pagamento(pedido_id, transacao, slug)
        except Exception:
            log.exception("Falha ao confirmar retorno do pedido %s", pedido_id)
            resultado = "erro"
        if resultado in ("pago", "ja_pago"):
            ja = session.get("pixel_pedidos") or []
            if pedido_id not in ja:
                try:
                    pedido, _ = ler_json_versionado(f"pedidos/{pedido_id}.json")
                    if pedido:
                        pixel("Purchase", value=round(pedido["centavos"] / 100, 2), currency="BRL",
                              content_name=pedido.get("plano"))
                        session["pixel_pedidos"] = (ja + [pedido_id])[-5:]
                except Exception:
                    log.exception("Pixel: falha ao ler pedido %s", pedido_id)
            flash("Pagamento confirmado! O seu acesso está liberado. 🎉", "ok")
            return redirect(url_for("assinatura"))
    flash("Ainda não recebemos a confirmação do pagamento. Se já pagou, atualize esta página "
          "em alguns minutos.", "erro")
    return redirect(url_for("assinatura"))


@app.post("/webhooks/infinitepay")
def webhook_infinitepay():
    if not hmac.compare_digest(request.args.get("token", ""), token_webhook()):
        abort(403)
    dados = request.get_json(silent=True) or {}
    pedido_id = str(dados.get("order_nsu") or "")
    transacao = str(dados.get("transaction_nsu") or "")
    slug = str(dados.get("invoice_slug") or dados.get("slug") or "")
    if not (pedido_id and transacao and slug):
        return jsonify(ok=False, erro="dados incompletos"), 200  # nada a repetir
    try:
        resultado = confirmar_pagamento(pedido_id, transacao, slug)
    except Exception:
        log.exception("Falha ao processar aviso do pedido %s", pedido_id)
        return jsonify(ok=False), 400  # 400 faz a InfinitePay reenviar
    log.info("Aviso InfinitePay pedido=%s resultado=%s", pedido_id, resultado)
    return jsonify(ok=True, resultado=resultado), 200


# --------------------------------------------------------------------------- #
# Lembretes de renovação por e-mail (Brevo)
# Um cron-job chama /tarefas/lembretes?token=... uma vez por dia. Cada assinante
# recebe no máximo um e-mail "vence em breve" (últimos 5 dias) e um "venceu"
# (até 3 dias depois) por período pago; renovar zera o controle.
# --------------------------------------------------------------------------- #
BREVO_API = "https://api.brevo.com/v3/smtp/email"
EMAIL_REMETENTE = os.environ.get("EMAIL_REMETENTE", "").strip()
EMAIL_REMETENTE_NOME = os.environ.get("EMAIL_REMETENTE_NOME", "Quizzify").strip()
JANELA_VENCIDA_DIAS = 3


EMAIL_SUPORTE = os.environ.get("EMAIL_SUPORTE", "contato@quizzify.com.br").strip()
# Links dos e-mails: sempre o domínio próprio (o aviso de pagamento chega pelo endereço do Render)
URL_APP = (os.environ.get("URL_PUBLICA", "").strip() or "https://app.quizzify.com.br").rstrip("/")


def enviar_email(para, assunto, html_corpo, texto_corpo, tag="lembrete-renovacao"):
    # HTML + versão em texto simples: os filtros de spam penalizam e-mails só em HTML.
    resposta = requests.post(BREVO_API, timeout=15, headers={
        "api-key": obter_segredo("BREVO_API_KEY"), "accept": "application/json",
        "content-type": "application/json"}, json={
        "sender": {"name": EMAIL_REMETENTE_NOME, "email": EMAIL_REMETENTE},
        "replyTo": {"email": EMAIL_SUPORTE, "name": "Suporte Quizzify"},
        "to": [{"email": para}], "subject": assunto, "htmlContent": html_corpo,
        "textContent": texto_corpo, "tags": [tag]})
    if resposta.status_code not in (200, 201, 202):
        raise RuntimeError(f"Brevo devolveu {resposta.status_code}: {resposta.text[:300]}")


def email_lembrete(etapa, conta, total_quizzes):
    """Devolve (assunto, html, texto simples) do lembrete."""
    plano = PLANOS.get(conta.get("plano"), {}).get("nome", "")
    quando = data_hora(conta["pago_ate"])
    link = url_publica("assinatura")
    if etapa == "antes":
        dias = max(1, round((conta["pago_ate"] - time.time()) / DIA))
        assunto = f"Sua assinatura do Quizzify vence em {dias} dia{'s' if dias > 1 else ''}"
        titulo = "⏳ Sua assinatura está perto de vencer"
        texto = (f"Sua assinatura{' do plano ' + plano if plano else ''} vence em <b>{quando}</b>. "
                 "Renove agora para continuar criando quizzes sem interrupção — "
                 "os dias que ainda faltam são somados ao novo período.")
    else:
        assunto = "Sua assinatura do Quizzify venceu"
        titulo = "⛔ Sua assinatura venceu"
        salvos = (f" Seus <b>{total_quizzes} quiz{'zes' if total_quizzes > 1 else ''}</b> continuam guardados"
                  " e voltam a ficar disponíveis assim que renovar.") if total_quizzes else ""
        texto = f"Sua assinatura venceu em <b>{quando}</b> e o acesso foi pausado.{salvos}"
    corpo = f"""<!DOCTYPE html>
<html lang="pt-BR"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{assunto}</title></head>
<body style="margin:0;padding:0;background:#ffffff">
<div style="font-family:Arial,sans-serif;max-width:480px;margin:auto;padding:24px;color:#1e293b">
<p style="font-family:Arial,sans-serif;font-size:30px;font-weight:800;letter-spacing:-1px;color:#24133E;margin:0 0 16px">quizzify<span style="color:#5920AB">.</span></p>
<h2 style="font-size:18px;margin:0 0 12px">{titulo}</h2>
<p style="font-size:15px;line-height:1.5">{texto}</p>
<p style="text-align:center;margin:28px 0"><a href="{link}" style="background:#5920AB;color:#fff;text-decoration:none;
font-weight:bold;padding:14px 28px;border-radius:12px;display:inline-block">Renovar assinatura</a></p>
<p style="font-size:13px;color:#64748b">Pagamento por Pix ou cartão, com liberação imediata.<br>
Se já renovou, pode ignorar este e-mail.<br>
Dúvidas? Responda este e-mail ou escreva para <a href="mailto:{EMAIL_SUPORTE}" style="color:#64748b">{EMAIL_SUPORTE}</a>.</p></div>
</body></html>"""
    texto_simples = (f"Quizzify\n\n{titulo}\n\n{re.sub(r'<[^>]+>', '', texto)}\n\n"
                     f"Renovar assinatura: {link}\n\n"
                     "Pagamento por Pix ou cartão, com liberação imediata.\n"
                     "Se já renovou, pode ignorar este e-mail.\n"
                     f"Dúvidas? Escreva para {EMAIL_SUPORTE}\n")
    return assunto, corpo, texto_simples


META_PIXEL_ID = re.sub(r"\D", "", os.environ.get("META_PIXEL_ID", "4240290632768647"))


def pixel(evento, **params):
    """Guarda um evento do Pixel da Meta para disparar na próxima página que abrir."""
    if META_PIXEL_ID:
        session["pixel"] = (session.get("pixel") or [])[-4:] + [[evento, params]]


@app.context_processor
def dados_pixel():
    if not META_PIXEL_ID or request.endpoint in ("admin", "demo", "demo_video"):
        return {}
    return {"pixel_id": META_PIXEL_ID, "pixel_eventos": session.pop("pixel", None) or []}


VIDEO_TUTORIAL = os.environ.get("VIDEO_TUTORIAL", "https://youtu.be/4tOd9uzOfA8").strip()


def bloco_video():
    """Miniatura clicável do tutorial (imagem servida pelo app: abre em qualquer leitor de e-mail)."""
    if not VIDEO_TUTORIAL:
        return "", ""
    html = (f'<p style="text-align:center;margin:24px 0 8px"><a href="{VIDEO_TUTORIAL}">'
            f'<img src="{URL_APP}/static/img/video-tutorial.jpg" width="432" alt="Assista ao tutorial do Quizzify" '
            'style="max-width:100%;border-radius:12px;display:block;margin:auto;border:0"></a></p>'
            f'<p style="text-align:center;font-size:14px;margin:0 0 16px"><a href="{VIDEO_TUTORIAL}" style="color:#5920AB;font-weight:bold">'
            '▶ Assista: como usar o Quizzify em 6 minutos</a></p>')
    return html, f"Assista ao tutorial (6 min): {VIDEO_TUTORIAL}"


def montar_email(assunto, titulo, miolo_html, botao, link, miolo_texto, depois_html=""):
    """Layout comum dos e-mails (HTML simples, funciona em todos os leitores)."""
    corpo = f"""<!DOCTYPE html>
<html lang="pt-BR"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{assunto}</title></head>
<body style="margin:0;padding:0;background:#ffffff">
<div style="font-family:Arial,sans-serif;max-width:480px;margin:auto;padding:24px;color:#1e293b">
<p style="font-family:Arial,sans-serif;font-size:30px;font-weight:800;letter-spacing:-1px;color:#24133E;margin:0 0 16px">quizzify<span style="color:#5920AB">.</span></p>
<h2 style="font-size:18px;margin:0 0 12px">{titulo}</h2>
{miolo_html}
<p style="text-align:center;margin:28px 0"><a href="{link}" style="background:#5920AB;color:#fff;text-decoration:none;
font-weight:bold;padding:14px 28px;border-radius:12px;display:inline-block">{botao}</a></p>
{depois_html}
<p style="font-size:13px;color:#64748b">Dúvidas ou dificuldade para acessar? Responda este e-mail ou escreva para
<a href="mailto:{EMAIL_SUPORTE}" style="color:#64748b">{EMAIL_SUPORTE}</a>.</p></div>
</body></html>"""
    texto = f"Quizzify\n\n{titulo}\n\n{miolo_texto}\n\n{botao}: {link}\n\nDúvidas? Escreva para {EMAIL_SUPORTE}\n"
    return assunto, corpo, texto


def email_boas_vindas(email, conta):
    plano = PLANOS.get(conta.get("plano"), {}).get("nome", "")
    validade = datetime.fromtimestamp(conta["pago_ate"], FUSO_BRASIL).strftime("%d/%m/%Y")
    p = 'style="font-size:15px;line-height:1.5"'
    miolo = f"""<p {p}>Pagamento confirmado! Seu acesso{' ao plano <b>' + plano + '</b>' if plano else ''}
está liberado até <b>{validade}</b>.</p>
<p {p}><b>Para entrar:</b> acesse <a href="{URL_APP}">app.quizzify.com.br</a> com
<b>{email}</b> e a sua senha.</p>"""
    depois = bloco_video()[0] + f"""<p {p}><b>📲 Quer o Quizzify na tela do celular?</b> (opcional — funciona igual no navegador)<br>
<b>Android:</b> abra o link no <b>Chrome</b>, toque em <b>⋮</b> e em <b>Instalar app</b>.<br>
<b>iPhone:</b> abra no <b>Safari</b>, toque em <b>Compartilhar</b> (□↑) e em <b>Adicionar à Tela de Início</b>.</p>
<p style="font-size:13px;color:#64748b">Esqueceu a senha? Na tela de entrar, toque em
<a href="{URL_APP}/esqueci-senha" style="color:#64748b">Esqueci minha senha</a>.</p>"""
    texto = (f"Pagamento confirmado! Seu acesso{' ao plano ' + plano if plano else ''} está liberado até {validade}.\n\n"
             f"Para entrar: acesse {URL_APP} com {email} e a sua senha.\n\n"
             "Quer o Quizzify na tela do celular? (opcional)\n"
             "Android: abra o link no Chrome, toque em ⋮ e em Instalar app.\n"
             "iPhone: abra no Safari, toque em Compartilhar e em Adicionar à Tela de Início.\n\n"
             f"Esqueceu a senha? {URL_APP}/esqueci-senha\n\n" + bloco_video()[1])
    return montar_email("Seu acesso ao Quizzify está liberado 🎉", "🎉 Bem-vindo(a) ao Quizzify!",
                        miolo, "Acessar o Quizzify", URL_APP + "/", texto, depois)


def email_inicio_teste(email, conta):
    """Logo após o cadastro no teste grátis: acesso, prazo e como criar o primeiro quiz."""
    p = 'style="font-size:15px;line-height:1.5"'
    fim = data_hora(conta["expira_em"]); cota = conta.get("teste_cota") or TESTE_GRATIS_QUIZZES
    miolo = (f"<p {p}>Seu teste grátis está ativo: você pode criar <b>{cota} quizzes</b> até <b>{fim}</b>, sem cartão.</p>"
             f"<p {p}><b>Para entrar:</b> acesse <a href=\"{URL_APP}\">app.quizzify.com.br</a> com <b>{email}</b> e a senha que você criou.</p>")
    video, video_txt = bloco_video()
    depois = (video + f"<p {p}><b>Seu primeiro quiz em 1 minuto:</b></p><ol {p}>"
              "<li>Tire uma foto do caderno ou do livro (ou use um PDF, Word ou PowerPoint).</li>"
              "<li>Toque em <b>Escolher arquivos ou fotos</b> e depois em <b>Gerar com IA</b>.</li>"
              "<li>Copie o link e mande para os alunos, ou responda você mesmo.</li></ol>"
              f"<p style=\"font-size:13px;color:#64748b\">Esqueceu a senha? Na tela de entrar, toque em "
              f"<a href=\"{URL_APP}/esqueci-senha\" style=\"color:#64748b\">Esqueci minha senha</a>.</p>")
    texto = (f"Seu teste grátis está ativo: {cota} quizzes até {fim}, sem cartão.\n\n"
             f"Para entrar: {URL_APP} com {email} e a senha que você criou.\n\n"
             "Seu primeiro quiz em 1 minuto:\n1. Tire uma foto do caderno ou do livro (ou use um PDF).\n"
             "2. Toque em Escolher arquivos ou fotos e em Gerar com IA.\n3. Copie o link e mande para os alunos.\n\n"
             f"Esqueceu a senha? {URL_APP}/esqueci-senha\n\n" + bloco_video()[1])
    return montar_email("Seu teste grátis do Quizzify começou 🎁", "🎁 Seu teste grátis começou!",
                        miolo, "Criar meu primeiro quiz", URL_APP + "/", texto, depois)


def enviar_inicio_teste(email, conta):
    if "@" not in email or not os.environ.get("BREVO_API_KEY") or not EMAIL_REMETENTE:
        return
    def tarefa():
        try:
            enviar_email(email, *email_inicio_teste(email, conta), tag="inicio-do-teste")
        except Exception:
            log.exception("Falha ao enviar início do teste para %s", email)
    threading.Thread(target=tarefa, daemon=True).start()


def email_novo_prazo(email, conta):
    """Teste renovado pelo admin para quem não chegou a usar: mensagem pessoal do fundador."""
    p = 'style="font-size:15px;line-height:1.5"'
    fim = data_hora(conta["expira_em"])
    restam = max(0, (conta.get("teste_cota") or TESTE_GRATIS_QUIZZES) - (conta.get("teste_usados") or 0))
    miolo = (f"<p {p}>Oi! Aqui é o Aurélio, criador do Quizzify. Sou professor e vi que você criou sua conta, "
             "mas não chegou a gerar o seu primeiro quiz. Imagino que a correria não deixou. 🙂</p>"
             f"<p {p}>Por isso <b>renovei o seu teste grátis</b>: você tem <b>{restam} quizzes</b> até <b>{fim}</b>, sem cartão.</p>"
             f"<p {p}><b>Leva 1 minuto:</b> tire uma foto de uma página do livro ou do caderno (ou envie um PDF), "
             "toque em <b>Gerar com IA</b> e veja o quiz pronto, com correção e explicação.</p>")
    video, video_txt = bloco_video()
    depois = (video + f"<p {p}>Para entrar, use <b>{email}</b> e a sua senha. Se tiver qualquer dificuldade, "
              "é só responder este e-mail que eu mesmo te ajudo.</p>"
              f"<p {p}>Abraço,<br><b>Aurélio</b><br>Quizzify</p>"
              f"<p style=\"font-size:13px;color:#64748b\">Esqueceu a senha? Na tela de entrar, toque em "
              f"<a href=\"{URL_APP}/esqueci-senha\" style=\"color:#64748b\">Esqueci minha senha</a>.</p>")
    texto = ("Oi! Aqui é o Aurélio, criador do Quizzify. Sou professor e vi que você criou sua conta, mas não chegou "
             "a gerar o seu primeiro quiz. Imagino que a correria não deixou.\n\n"
             f"Por isso renovei o seu teste grátis: você tem {restam} quizzes até {fim}, sem cartão.\n\n"
             "Leva 1 minuto: tire uma foto de uma página do livro ou do caderno (ou envie um PDF), toque em Gerar com IA "
             "e veja o quiz pronto, com correção e explicação.\n\n"
             f"Para entrar, use {email} e a sua senha. Qualquer dificuldade, responda este e-mail.\n\n"
             f"Esqueceu a senha? {URL_APP}/esqueci-senha\n\n{video_txt}\n\nAbraço,\nAurélio - Quizzify")
    return montar_email("Renovei o seu teste grátis do Quizzify 🎁", "🎁 Seu teste grátis foi renovado!",
                        miolo, "Criar meu primeiro quiz", URL_APP + "/", texto, depois)


def enviar_novo_prazo(lista):
    """lista de (email, conta) — envia em segundo plano, um por um."""
    if not lista or not os.environ.get("BREVO_API_KEY") or not EMAIL_REMETENTE:
        return
    def tarefa():
        for email, conta in lista:
            try:
                enviar_email(email, *email_novo_prazo(email, conta), tag="novo-prazo-teste")
            except Exception:
                log.exception("Falha ao enviar novo prazo para %s", email)
    threading.Thread(target=tarefa, daemon=True).start()


def enviar_boas_vindas(email, conta, nome=None):
    """Roda em segundo plano depois do pagamento; uma falha aqui não afeta o crédito."""
    if "@" not in email or not os.environ.get("BREVO_API_KEY") or not EMAIL_REMETENTE:
        return
    def tarefa():
        try:
            enviar_email(email, *email_boas_vindas(nome or email, conta), tag="boas-vindas")
        except Exception:
            log.exception("Falha ao enviar boas-vindas para %s", email)
    threading.Thread(target=tarefa, daemon=True).start()


# ---------- Esqueci minha senha ----------
VALIDADE_LINK_SENHA = 3600
_pedidos_senha = {}


def _assinador_senha():
    return URLSafeTimedSerializer(app.secret_key, salt="nova-senha")


def email_nova_senha(link):
    miolo = ('<p style="font-size:15px;line-height:1.5">Recebemos um pedido para criar uma nova senha. '
             'Toque no botão abaixo — o link vale por <b>1 hora</b> e só funciona uma vez.</p>'
             '<p style="font-size:13px;color:#64748b">Não pediu? Pode ignorar este e-mail: sua senha continua a mesma.</p>')
    texto = ("Recebemos um pedido para criar uma nova senha. O link vale por 1 hora e só funciona uma vez.\n"
             "Não pediu? Pode ignorar este e-mail.")
    return montar_email("Criar nova senha do Quizzify", "🔑 Criar nova senha", miolo, "Criar nova senha", link, texto)


@app.route("/esqueci-senha", methods=["GET", "POST"])
def esqueci_senha():
    if request.method == "GET":
        return render_template("esqueci_senha.html")
    email = request.form.get("email", "").strip().lower()
    ip, agora = ip_cliente(), time.time()
    with _trava_contadores:
        _pedidos_senha[ip] = [t for t in _pedidos_senha.get(ip, []) if agora - t < 3600]
        excedeu = len(_pedidos_senha[ip]) >= 5
    if excedeu:
        flash("Muitos pedidos. Aguarde um pouco e tente novamente.", "erro")
        return render_template("esqueci_senha.html", email=email), 429
    registrar_tentativa(_pedidos_senha, ip, agora)
    nome, conta = None, None
    if EMAIL_VALIDO.fullmatch(email):
        usuarios = carregar_usuarios()
        nome = email if email in usuarios else next(
            (n for n, c in usuarios.items() if (c.get("email") or "").lower() == email), None)
        conta = usuarios.get(nome) if nome else None
    if conta and os.environ.get("BREVO_API_KEY") and EMAIL_REMETENTE:
        token = _assinador_senha().dumps({"u": nome, "h": conta["senha"][-16:]})
        link = f"{URL_APP}/nova-senha/{token}"
        def tarefa():
            try:
                enviar_email(email, *email_nova_senha(link), tag="nova-senha")
            except Exception:
                log.exception("Falha ao enviar link de nova senha para %s", email)
        threading.Thread(target=tarefa, daemon=True).start()
    # Mesma resposta sempre: não revela quais e-mails têm conta.
    return render_template("esqueci_senha.html", enviado=email)


@app.route("/nova-senha/<token>", methods=["GET", "POST"])
def nova_senha(token):
    try:
        dados = _assinador_senha().loads(token, max_age=VALIDADE_LINK_SENHA)
    except BadSignature:
        dados = {}
    nome = dados.get("u", "")
    conta = carregar_usuarios().get(nome) if nome else None
    if not conta or conta["senha"][-16:] != dados.get("h"):
        flash("Este link expirou ou já foi usado. Peça um novo abaixo.", "erro")
        return redirect(url_for("esqueci_senha"))
    if request.method == "GET":
        return render_template("nova_senha.html", email=nome)


    nova = request.form.get("nova", "")
    if not senha_valida(nova):
        flash("A nova senha deve ter pelo menos 8 caracteres.", "erro")
    elif nova != request.form.get("confirmar", ""):
        flash("A confirmação não coincide com a nova senha.", "erro")
    else:
        def trocar(usuarios):
            c = usuarios.get(nome)
            if not c or c["senha"][-16:] != dados.get("h"):
                return False
            c.update(senha=generate_password_hash(nova), trocar_senha=False)
            return c
        try:
            atualizada = alterar_usuarios(trocar)
        except Exception:
            log.exception("Falha ao gravar nova senha")
            flash("Não foi possível salvar agora. Tente novamente.", "erro")
            return render_template("nova_senha.html", email=nome), 503
        if atualizada is False:
            flash("Este link já foi usado. Peça um novo abaixo.", "erro")
            return redirect(url_for("esqueci_senha"))
        entrar_na_sessao(nome, atualizada)
        flash("Senha alterada! Você já está dentro. 🎉", "ok")
        return redirect(url_for("index"))
    return render_template("nova_senha.html", email=nome), 400


AVISO_TESTE_DIAS = 2


def etapa_teste(conta, agora):
    """Aviso de fim do teste: "teste_antes" (até 2 dias antes) ou "teste_fim" (até 3 dias depois)."""
    expira = conta.get("expira_em") or 0
    if not expira or conta.get("admin"):
        return None
    restante = expira - agora
    horas = conta.get("teste_horas") or 999
    janela = DIA if horas <= 48 else AVISO_TESTE_DIAS * DIA      # teste de 48h: aviso no último dia
    if 0 < restante <= janela:
        if horas <= 24:
            return None                     # teste de 24h: só o aviso no app e o e-mail do fim
        if conta.get("cota_avisada"):
            return None                     # já recebeu o e-mail de cota esgotada
        if conta.get("teste_site") and ainda_sem_quiz(conta):
            return None                     # recebe o e-mail de ativação "acaba hoje" (6 h antes)
        etapa = "teste_antes"
    elif -JANELA_VENCIDA_DIAS * DIA < restante <= 0:
        etapa = "teste_fim"
    else:
        return None
    registro = conta.get("lembretes_teste") or {}
    if registro.get("ref") == expira and etapa in registro.get("enviados", []):
        return None
    return etapa


def _assinador_mais24():
    return URLSafeTimedSerializer(app.secret_key, salt="teste-mais-24h")


def email_teste(etapa, nome, conta, total_quizzes):
    """Aviso de teste em 4 versões: está acabando / acabou × usou / não usou."""
    mensal, anual = PLANOS["mensal"]["centavos"], PLANOS["anual"]["centavos"]
    reais = lambda c: f"R$ {c / 100:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    precos = (f"<b>Mensal:</b> {reais(mensal)}/mês &nbsp;·&nbsp; <b>Anual:</b> {reais(anual)}/ano "
              f"(sai por {reais(anual / 12)}/mês)")
    precos_txt = re.sub(r"<[^>]+>|&nbsp;", "", precos)
    p = 'style="font-size:15px;line-height:1.5"'
    entrar = (f'<p style="font-size:13px;color:#64748b">Para entrar, use <b>{nome}</b> e a sua senha.</p>')
    usados = conta.get("teste_usados") or total_quizzes
    cota = conta.get("teste_cota")
    planos = f"{URL_APP}/assinatura?plano=anual"
    passos = (f'<ol {p}><li>Tire uma foto do caderno ou do livro (ou use um PDF).</li>'
              '<li>Toque em <b>Escolher arquivos ou fotos</b> e depois em <b>Gerar com IA</b>.</li>'
              '<li>Em menos de 1 minuto o quiz fica pronto, com correção e link para mandar aos alunos.</li></ol>')
    passos_txt = ("1. Tire uma foto do caderno ou do livro (ou use um PDF).\n2. Toque em Escolher arquivos ou fotos e em Gerar com IA.\n"
                  "3. Em menos de 1 minuto o quiz fica pronto.")
    if etapa == "teste_antes" and not usados:
        restam = f" Você ainda tem <b>{cota} quizzes grátis</b>." if cota else ""
        assunto = "Você ainda não criou seu primeiro quiz no Quizzify"
        titulo = "📸 Seu primeiro quiz leva 1 minuto"
        texto = f"Seu teste termina em <b>{data_hora(conta['expira_em'])}</b>.{restam} Veja como é rápido:"
        miolo = f"<p {p}>{texto}</p>{passos}{bloco_video()[0]}"
        miolo_txt = f"{re.sub(r'<[^>]+>', '', texto)}\n\n{passos_txt}\n\n{bloco_video()[1]}"
        return montar_email(assunto, titulo, miolo, "Criar meu primeiro quiz", URL_APP + "/", miolo_txt, entrar)
    if etapa != "teste_antes" and not usados and conta.get("teste_site") and not conta.get("teste_estendido"):
        token = _assinador_mais24().dumps({"u": nome})
        assunto = "Seu teste acabou antes de você experimentar. Quer mais 24 horas?"
        titulo = "⏰ Ganhe mais 24 horas grátis"
        texto = ("Vimos que você não chegou a criar nenhum quiz. Sem problema: toque no botão e liberamos "
                 "<b>mais 24 horas</b> para você testar com calma.")
        miolo = f"<p {p}>{texto}</p>{passos}{bloco_video()[0]}"
        miolo_txt = f"{re.sub(r'<[^>]+>', '', texto)}\n\n{passos_txt}\n\n{bloco_video()[1]}"
        return montar_email(assunto, titulo, miolo, "Quero mais 24 horas", f"{URL_APP}/teste/mais-24h/{token}", miolo_txt, entrar)

    guardados = (f" Seus <b>{total_quizzes} quiz{'zes' if total_quizzes != 1 else ''}</b> continuam guardados."
                 if total_quizzes else " Tudo o que você criou continua guardado.")
    if etapa == "teste_antes":
        dias = int(max(0, conta["expira_em"] - time.time()) // DIA) + 1
        assunto = f"Seu teste do Quizzify acaba em {dias} dia{'s' if dias > 1 else ''}"
        titulo = "⏳ Seu teste está acabando"
        sobra = (f" Você já criou {usados} e ainda tem <b>{max(0, cota - usados)}</b> grátis." if cota and usados else "")
        texto = (f"Seu acesso de teste termina em <b>{data_hora(conta['expira_em'])}</b>.{sobra} "
                 f"Para continuar criando quizzes e flashcards depois disso, escolha um plano.{guardados}")
        botao = "Escolher meu plano"
    else:
        assunto = "Seu teste do Quizzify acabou — seus quizzes estão guardados"
        titulo = "Seu teste acabou 💾"
        texto = f"Esperamos que tenha gostado!{guardados} Assine para voltar a criar quizzes na hora."
        botao = "Assinar e continuar"
    if tem_oferta_primeiro_mes(conta):
        oferta_html, oferta_txt = oferta_primeiro_mes_textos()
        miolo = f"<p {p}>{texto}</p>{oferta_html}"
        miolo_txt = f"{re.sub(r'<[^>]+>', '', texto)}\n\n{oferta_txt}\n\nPara entrar, use {nome} e a sua senha."
        return montar_email(assunto, titulo, miolo, "Quero o 1º mês por " + reais(PLANO_PRIMEIRO_MES["centavos"]),
                            f"{URL_APP}/assinatura?plano=primeiro_mes", miolo_txt, entrar)
    miolo = f"<p {p}>{texto}</p><p {p}>{precos}<br>Pix ou cartão, liberação imediata.</p>"
    miolo_txt = f"{re.sub(r'<[^>]+>', '', texto)}\n\n{precos_txt}\nPix ou cartão, liberação imediata.\n\nPara entrar, use {nome} e a sua senha."
    return montar_email(assunto, titulo, miolo, botao, planos, miolo_txt, entrar)


def oferta_primeiro_mes_textos():
    """Oferta clara: 1º mês por R$ 19,90; depois R$ 29,90/mês, ou o anual a R$ 16,42/mês."""
    o = oferta_anual()
    promo, mensal = reais(PLANO_PRIMEIRO_MES["centavos"]), reais(PLANOS["mensal"]["centavos"])
    html = ('<div style="border:2px solid #5920AB;border-radius:12px;padding:14px;margin:8px 0 16px">'
            '<p style="margin:0;font-size:14px;color:#5920AB;font-weight:bold">🎁 Oferta para quem testou</p>'
            f'<p style="margin:4px 0 0;font-size:18px;font-weight:800">1º mês por {promo}</p>'
            f'<p style="margin:6px 0 0;font-size:14px;color:#334155">A partir do 2º mês, {mensal}/mês. '
            f'Ou, se preferir, o plano anual: {o["anual"]}/ano, que sai por {o["por_mes"]}/mês.</p>'
            '<p style="margin:6px 0 0;font-size:13px;color:#64748b">Pix ou cartão · liberação imediata · 7 dias de garantia</p></div>')
    texto = (f"Oferta para quem testou: 1º mês por {promo}. A partir do 2º mês, {mensal}/mês. "
             f"Ou o plano anual: {o['anual']}/ano, que sai por {o['por_mes']}/mês. Pix ou cartão, 7 dias de garantia.")
    return html, texto


def cota_esgotada(conta):
    """Teste grátis com cota usada até o fim, ainda sem assinatura paga."""
    cota = conta.get("teste_cota")
    return (cota is not None and conta.get("expira_em") and not conta.get("admin")
            and (conta.get("teste_usados") or 0) >= cota and (conta.get("pago_ate") or 0) <= time.time())


def email_cota_esgotada(nome, conta):
    """Logo que a pessoa usa o último quiz grátis: mensagem pessoal, do fundador, com os planos."""
    cota = conta.get("teste_cota") or TESTE_GRATIS_QUIZZES
    anual = PLANOS["anual"]["centavos"]
    por_dia = f"R$ {anual / 365 / 100:.2f}".replace(".", ",")
    p = 'style="font-size:15px;line-height:1.5"'
    miolo = (f"<p {p}>Oi! Tudo bem?</p>"
             f"<p {p}>Sou o Aurélio, do Quizzify. Vi que você usou os <b>{cota} quizzes do teste grátis</b> rapidinho "
             "e fiquei feliz que tenha gostado!</p>"
             f"<p {p}>Queria saber: <b>o que achou dos quizzes?</b> Ficou alguma dúvida ou tem algo que eu possa melhorar? "
             "É só responder este e-mail, eu leio todos.</p>"
             f"<p {p}>Se quiser continuar criando, no plano anual sai por menos de <b>{por_dia} por dia</b>, "
             "com <b>7 dias de garantia</b>. Tudo o que você já criou continua guardado.</p>")
    depois = (f'<p {p}>Abraço,<br><b>Aurélio</b><br>Quizzify</p>'
              f'<p style="font-size:13px;color:#64748b">Para entrar, use <b>{nome}</b> e a sua senha.</p>')
    texto = (f"Oi! Tudo bem?\n\nSou o Aurélio, do Quizzify. Vi que você usou os {cota} quizzes do teste grátis rapidinho "
             "e fiquei feliz que tenha gostado!\n\nQueria saber: o que achou dos quizzes? Ficou alguma dúvida ou tem algo "
             "que eu possa melhorar? É só responder este e-mail, eu leio todos.\n\n"
             f"Se quiser continuar criando, no plano anual sai por menos de {por_dia} por dia, com 7 dias de garantia. "
             "Tudo o que você já criou continua guardado.\n\nAbraço,\nAurélio - Quizzify")
    link = f"{URL_APP}/assinatura?plano=anual"
    if tem_oferta_primeiro_mes(conta):
        oferta_html, oferta_txt = oferta_primeiro_mes_textos()
        miolo = miolo.replace(f"<p {p}>Se quiser continuar criando, no plano anual", f"{oferta_html}<p {p}>No plano anual")
        texto = texto.replace("Se quiser continuar criando, no plano anual", oferta_txt + "\n\nNo plano anual")
        link = f"{URL_APP}/assinatura?plano=primeiro_mes"
    return montar_email(f"Vi que você já criou seus {cota} quizzes 👏", "Você usou seus quizzes grátis! 🎉",
                        miolo, "Continuar criando", link, texto, depois)


def enviar_cota_esgotada(nome):
    """Envia (uma vez por conta) o e-mail de cota esgotada e marca a conta. Devolve True se enviou."""
    usuarios = carregar_usuarios()
    conta = usuarios.get(nome) or {}
    destino = email_da_conta(nome, conta)
    if not destino or conta.get("cota_avisada") or not cota_esgotada(conta):
        return False
    enviar_email(destino, *email_cota_esgotada(nome, conta), tag="cota-esgotada")

    def marcar(usuarios):
        c = usuarios.get(nome)
        if c: c["cota_avisada"] = True
        return c
    alterar_usuarios(marcar)
    return True


def _enviar_cota_em_segundo_plano(nome):
    def tarefa():
        try:
            enviar_cota_esgotada(nome)
        except Exception:
            log.exception("Falha ao enviar e-mail de cota esgotada para %s", nome)
    threading.Thread(target=tarefa, daemon=True).start()


@app.get("/teste/mais-24h/<token>")
def teste_mais_24h(token):
    """Link do e-mail para quem não usou o teste: mais 24 horas, uma única vez."""
    try:
        nome = _assinador_mais24().loads(token, max_age=14 * DIA).get("u", "")
    except BadSignature:
        flash("Este link expirou. Escolha um plano para continuar.", "erro")
        return redirect(url_for("login"))

    def estender(usuarios):
        c = usuarios.get(nome)
        if not c or not c.get("teste_site") or c.get("teste_estendido") or c.get("teste_usados") or (c.get("pago_ate") or 0) > time.time():
            return False
        c.pop("assinante", None); c.pop("teste_acabou_em", None)
        c["expira_em"] = max(time.time(), c.get("expira_em") or 0) + DIA
        c["teste_estendido"] = True
        c.pop("lembretes_teste", None)
        return c
    try:
        conta = alterar_usuarios(estender)
    except Exception:
        log.exception("Falha ao estender teste de %s", nome)
        flash("Não foi possível liberar agora. Tente de novo em instantes.", "erro")
        return redirect(url_for("login"))
    if not conta:
        flash("Este bônus já foi usado ou não vale para esta conta. Escolha um plano para continuar.", "erro")
        return redirect(url_for("login"))
    entrar_na_sessao(nome, conta)
    flash("Pronto! Você ganhou mais 24 horas de teste grátis. Crie seu primeiro quiz agora. 🎉", "ok")
    return redirect(url_for("index"))


def etapa_lembrete(conta, agora):
    """Qual lembrete esta conta deve receber agora (ou None)."""
    pago_ate = conta.get("pago_ate") or 0
    if not conta.get("assinante") or not pago_ate:
        return None
    restante = pago_ate - agora
    if 0 < restante <= AVISO_VENCIMENTO_DIAS * DIA:
        etapa = "antes"
    elif -JANELA_VENCIDA_DIAS * DIA < restante <= 0:
        etapa = "vencida"
    else:
        return None
    registro = conta.get("lembretes") or {}
    if registro.get("ref") == pago_ate and etapa in registro.get("enviados", []):
        return None
    return etapa


@app.route("/tarefas/lembretes", methods=["GET", "POST"])
def tarefa_lembretes():
    token = os.environ.get("LEMBRETES_TOKEN", "")
    if not token:
        return jsonify(erro="LEMBRETES_TOKEN não configurado"), 503
    if not hmac.compare_digest(request.args.get("token", ""), token):
        abort(403)
    if not os.environ.get("BREVO_API_KEY") or not EMAIL_REMETENTE:
        return jsonify(erro="BREVO_API_KEY ou EMAIL_REMETENTE não configurados"), 503

    # ?teste=email@exemplo.com envia um lembrete de exemplo, sem mexer em contas
    if (teste := request.args.get("teste", "").strip()):
        exemplo = {"pago_ate": time.time() + 3 * DIA, "plano": "mensal"}
        try:
            tipo = request.args.get("tipo", "")
            if tipo == "cota":
                exemplo = {"expira_em": time.time() + DIA, "teste_cota": TESTE_GRATIS_QUIZZES, "teste_usados": TESTE_GRATIS_QUIZZES}
                enviar_email(teste, *email_cota_esgotada(teste, exemplo), tag="cota-esgotada")
            elif tipo == "teste_inicio":
                exemplo = {"expira_em": time.time() + TESTE_GRATIS_HORAS * 3600, "teste_cota": TESTE_GRATIS_QUIZZES}
                enviar_email(teste, *email_inicio_teste(teste, exemplo), tag="inicio-do-teste")
            elif tipo.startswith(("teste_antes", "teste_fim")):     # &tipo=teste_antes | teste_fim (+ _sem_uso)
                sem_uso = tipo.endswith("_sem_uso"); etapa = tipo.replace("_sem_uso", "")
                exemplo = {"expira_em": time.time() + (20 * 3600 if etapa == "teste_antes" else -3600), "teste_site": True,
                           "teste_cota": 3, "teste_usados": 0 if sem_uso else 2, "teste_horas": 48}
                enviar_email(teste, *email_teste(etapa, teste, exemplo, 0 if sem_uso else 2), tag="fim-do-teste")
            elif request.args.get("tipo") == "boas-vindas":   # &tipo=boas-vindas: e-mail pós-pagamento
                exemplo = {"pago_ate": time.time() + 365 * DIA, "plano": "anual"}
                enviar_email(teste, *email_boas_vindas(teste, exemplo), tag="boas-vindas")
            else:
                enviar_email(teste, *email_lembrete("antes", exemplo, 0))
        except Exception as erro:
            log.exception("Falha no e-mail de teste")
            return jsonify(ok=False, erro=str(erro)), 502
        return jsonify(ok=True, enviado_para=teste)

    try:
        usuarios = carregar_usuarios(estrito=True)
    except FalhaUsuarios:
        return jsonify(erro="Falha ao ler utilizadores"), 503

    agora, enviados, enviados_teste, falhas, enviados_cota = time.time(), [], [], 0, 0
    for nome, conta in usuarios.items():
        destino = email_da_conta(nome, conta)
        if not destino:
            continue
        if cota_esgotada(conta) and not conta.get("cota_avisada") and agora - (conta.get("expira_em") or 0) < JANELA_VENCIDA_DIAS * DIA:
            try:
                if enviar_cota_esgotada(nome):
                    enviados_cota += 1
            except Exception:
                log.exception("Falha ao enviar e-mail de cota esgotada para %s", nome)
                falhas += 1
            continue
        if (etapa := etapa_teste(conta, agora)):
            try:
                enviar_email(destino, *email_teste(etapa, nome, conta, len(listar_historico(nome))), tag="fim-do-teste")
                enviados_teste.append((nome, etapa, conta["expira_em"]))
            except Exception:
                log.exception("Falha ao enviar aviso de teste '%s' para %s", etapa, nome)
                falhas += 1
            continue
        etapa = etapa_lembrete(conta, agora)
        if not etapa:
            continue
        total = len(listar_historico(nome)) if etapa == "vencida" else 0
        try:
            enviar_email(destino, *email_lembrete(etapa, conta, total))
            enviados.append((nome, etapa, conta["pago_ate"]))
        except Exception:
            log.exception("Falha ao enviar lembrete '%s' para %s", etapa, nome)
            falhas += 1

    def marcar(usuarios):
        for nome, etapa, ref in enviados:
            conta = usuarios.get(nome)
            if not conta or conta.get("pago_ate") != ref:
                continue  # renovou entretanto: o controle recomeça
            registro = conta.get("lembretes") or {}
            if registro.get("ref") != ref:
                registro = {"ref": ref, "enviados": []}
            if etapa not in registro["enviados"]:
                registro["enviados"].append(etapa)
            conta["lembretes"] = registro
        for nome, etapa, ref in enviados_teste:
            conta = usuarios.get(nome)
            if not conta:
                continue
            registro = conta.get("lembretes_teste") or {}
            if registro.get("ref") != ref:
                registro = {"ref": ref, "enviados": []}
            if etapa not in registro["enviados"]:
                registro["enviados"].append(etapa)
            conta["lembretes_teste"] = registro

    if enviados or enviados_teste:
        try:
            alterar_usuarios(marcar)
        except Exception:
            log.exception("Lembretes enviados mas não marcados; podem repetir amanhã")
    log.info("Lembretes: %s enviados, %s avisos de teste, %s falhas", len(enviados), len(enviados_teste), falhas)
    return jsonify(enviados=len(enviados), avisos_teste=len(enviados_teste), cota_esgotada=enviados_cota, falhas=falhas)


@app.context_processor
def dados_assinatura():
    """Aviso de vencimento próximo, mostrado no topo das páginas."""
    if not session.get("assinante") or not session.get("pago_ate"):
        return {}
    restante = session["pago_ate"] - time.time()
    if 0 < restante <= AVISO_VENCIMENTO_DIAS * DIA:
        return {"dias_para_vencer": max(1, round(restante / DIA))}
    return {}


# ---------- Faixa de divulgação nos quizzes compartilhados ----------
# O quiz só traz <script src=".../divulgacao.js">: quem decide se a faixa aparece
# (e com que texto) é o servidor, na hora em que o aluno abre. Desligar no /admin
# vale para todos os quizzes, inclusive os já compartilhados.
ARQUIVO_DIVULGACAO = "config/divulgacao.json"
DIVULGACAO_PADRAO = {"ligada": True, "texto": "✨ Gere você mesmo seus quizzes a partir de textos ou fotos.",
                     "destaque": "Custa menos de R$ 1,00 por dia!", "botao": "Quero criar os meus ➜"}
_divulgacao_cache = {"dados": None, "quando": 0}


def ler_divulgacao(fresco=False):
    if not fresco and _divulgacao_cache["dados"] and time.time() - _divulgacao_cache["quando"] < 60:
        return _divulgacao_cache["dados"]
    try:
        dados, _ = ler_json_versionado(ARQUIVO_DIVULGACAO)
    except Exception:
        log.exception("Falha ao ler a configuração da divulgação")
        dados = None
    dados = {**DIVULGACAO_PADRAO, **(dados or {})}
    _divulgacao_cache.update(dados=dados, quando=time.time())
    return dados


FAIXA_JS = """(function () {
  var c = %s;
  function montar() {
    var st = document.createElement('style');
    st.textContent = '.qz-faixa{position:fixed;top:0;left:0;right:0;z-index:30;padding:10px 44px 10px 14px;background:#5920AB;color:#fff;'
      + 'font:600 13.5px/1.35 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;box-shadow:0 4px 14px rgba(0,0,0,.35);text-align:left}'
      + '.qz-faixa b{color:#C1FC38}.qz-faixa a{display:inline-block;margin-top:6px;background:#C1FC38;color:#24133E;font-weight:800;'
      + 'text-decoration:none;padding:6px 12px;border-radius:999px}.qz-faixa button{position:absolute;top:6px;right:8px;background:none;'
      + 'border:0;color:#E2D7F5;font-size:18px;padding:4px 8px;cursor:pointer}';
    document.head.appendChild(st);
    var f = document.createElement('div'); f.className = 'qz-faixa';
    var t = document.createElement('span'); t.textContent = c.texto + ' ';
    var d = document.createElement('b'); d.textContent = c.destaque;
    var a = document.createElement('a'); a.href = c.link; a.target = '_blank'; a.rel = 'noopener'; a.textContent = c.botao;
    var x = document.createElement('button'); x.type = 'button'; x.setAttribute('aria-label', 'Fechar'); x.textContent = '\\u2715';
    f.appendChild(t); f.appendChild(d); f.appendChild(document.createElement('br')); f.appendChild(a); f.appendChild(x);
    document.body.appendChild(f);
    var antes = parseFloat(getComputedStyle(document.body).paddingTop) || 0;
    function ajustar() { document.body.style.paddingTop = (f.style.display === 'none' ? antes : antes + f.offsetHeight + 8) + 'px'; }
    function mostrar() { f.style.display = ''; ajustar(); }
    ajustar(); window.addEventListener('resize', ajustar);
    // fechar esconde só até o aluno refazer o quiz (ou recomeçar os flashcards)
    x.onclick = function () { f.style.display = 'none'; ajustar(); };
    document.addEventListener('click', function (e) {
      if (e.target.closest && e.target.closest('#btn-tudo, #btn-erradas, #btn-recomecar')) mostrar();
    });
    // Cartão no fim (resultado do quiz / último flashcard): quem acabou de responder é o público mais quente.
    var alvo = document.getElementById('tela-resultado') || document.getElementById('btn-recomecar');
    if (alvo && c.fim_link) {
      st.textContent += '.qz-fim{margin-top:16px;padding:14px;border-radius:14px;background:rgba(193,252,56,.1);'
        + 'border:1px solid rgba(193,252,56,.45);color:#fff;text-align:center;font:500 14px/1.4 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}'
        + '.qz-fim b{display:block;font-size:15px;margin-bottom:4px}.qz-fim a{display:inline-block;margin-top:10px;background:#C1FC38;'
        + 'color:#24133E;font-weight:800;text-decoration:none;padding:9px 16px;border-radius:999px}.qz-fim small{display:block;margin-top:8px;color:#C9B8E8}';
      var card = document.createElement('div'); card.className = 'qz-fim';
      var tt = document.createElement('b'); tt.textContent = c.fim_titulo;
      var tx = document.createElement('span'); tx.textContent = c.fim_texto;
      var bt = document.createElement('a'); bt.href = c.fim_link; bt.target = '_blank'; bt.rel = 'noopener'; bt.textContent = c.fim_botao;
      var rp = document.createElement('small'); rp.textContent = 'Feito com Quizzify';
      card.appendChild(tt); card.appendChild(tx); card.appendChild(document.createElement('br')); card.appendChild(bt); card.appendChild(rp);
      if (alvo.id === 'tela-resultado') alvo.appendChild(card); else alvo.parentNode.insertBefore(card, alvo.nextSibling);
      // nos flashcards o cartão acompanha o botão "Recomeçar", que só aparece no último cartão
      if (alvo.id === 'btn-recomecar') {
        var sinc = function () { card.style.display = alvo.classList.contains('oculto') ? 'none' : ''; };
        sinc(); new MutationObserver(sinc).observe(alvo, { attributes: true, attributeFilter: ['class'] });
      }
    }
  }
  if (document.body) montar(); else document.addEventListener('DOMContentLoaded', montar);
})();"""


@app.get("/divulgacao.js")
def divulgacao_js():
    cfg = ler_divulgacao()
    tipo = request.args.get("tipo") if request.args.get("tipo") in ("quiz", "flashcards") else "quiz"
    if cfg.get("ligada"):
        dados = {k: str(cfg.get(k) or "")[:160] for k in ("texto", "destaque", "botao")}
        dados["link"] = f"{URL_APP}/assine?origem={tipo}"
        dados.update(fim_titulo="Gostou deste " + ("quiz?" if tipo == "quiz" else "baralho?"),
                     fim_texto="Crie um assim com o seu material: foto do caderno, PDF ou só o tema.",
                     fim_botao=f"Testar grátis por {duracao(TESTE_GRATIS_HORAS)} ➜",
                     fim_link=f"{URL_APP}/assine?origem={tipo}-fim")
        corpo = FAIXA_JS % json.dumps(dados, ensure_ascii=False).replace("</", "<\\/")
    else:
        corpo = "/* faixa desligada */"
    resposta = Response(corpo, mimetype="application/javascript")
    resposta.headers["Cache-Control"] = "public, max-age=300"   # desligar vale em até 5 minutos
    return resposta


# ---------- Teste grátis: aviso no topo e e-mail para os avisos ----------
@app.context_processor
def dados_video():
    return {"video_tutorial": VIDEO_TUTORIAL}


@app.context_processor
def dados_teste():
    expira, usuario = session.get("expira_em"), session.get("usuario")
    if not expira or not usuario or session.get("assinante") or request.endpoint in ("login", "cadastro"):
        return {}
    restante = expira - time.time()
    if restante <= 0:
        return {}
    if restante < DIA:
        texto = "hoje" if datetime.fromtimestamp(expira, FUSO_BRASIL).date() == datetime.now(FUSO_BRASIL).date() else "amanhã"
    else:
        dias = int(restante // DIA) + 1
        texto = f"em {dias} dias"
    cota = session.get("teste_cota")
    restam = max(0, cota - (session.get("teste_usados") or 0)) if cota is not None else None
    return {"teste_aviso": texto, "teste_restam": restam, "teste_cota": cota,
            "teste_pedir_email": not session.get("tem_email") and "@" not in usuario}


@app.post("/meu-email")
@login_obrigatorio
def meu_email():
    email = request.form.get("email", "").strip().lower()
    if not EMAIL_VALIDO.fullmatch(email) or len(email) > 120:
        flash("Informe um e-mail válido.", "erro")
        return redirect(request.referrer or url_for("index"))
    nome = session["usuario"]

    def salvar(usuarios):
        conta = usuarios.get(nome)
        if not conta:
            return False
        conta["email"] = email
        return conta
    try:
        alterar_usuarios(salvar)
    except Exception:
        log.exception("Falha ao salvar e-mail de %s", nome)
        flash("Não foi possível salvar agora. Tente novamente.", "erro")
        return redirect(request.referrer or url_for("index"))
    session["tem_email"] = True
    flash("E-mail salvo! Vamos avisar antes do teste acabar. 📬", "ok")
    destino = request.referrer or ""
    return redirect(destino if destino.startswith(request.host_url) else url_for("index"))


# ---------- Instalar o app: abrir no navegador do celular já logado ----------
# Dentro do Instagram/Facebook não dá para instalar. O aviso mostra um botão que
# abre o Chrome/Safari num link de uso rápido (10 min) que já entra na conta.
VALIDADE_LINK_NAVEGADOR = 600
SEM_AVISO_INSTALAR = {"login", "cadastro", "trocar_senha", "assinatura_pagar", "assinatura_retorno",
                      "esqueci_senha", "nova_senha"}


def _assinador_navegador():
    return URLSafeTimedSerializer(app.secret_key, salt="abrir-no-navegador")


@app.context_processor
def dados_instalar():
    """Liga o aviso de instalar só para quem já está usando o app (e, na página
    de assinatura, só depois de pago)."""
    usuario = session.get("usuario")
    if not usuario or request.endpoint in SEM_AVISO_INSTALAR or session.get("trocar_senha"):
        return {}
    if request.endpoint == "assinatura" and session.get("assinante") and (session.get("pago_ate") or 0) < time.time():
        return {}
    token = _assinador_navegador().dumps({"u": usuario})
    return {"instalar_link": url_publica("entrar_navegador", token=token)}


@app.get("/entrar/<token>")
def entrar_navegador(token):
    try:
        dados = _assinador_navegador().loads(token, max_age=VALIDADE_LINK_NAVEGADOR)
    except BadSignature:
        flash("Este link expirou. Entre com o seu e-mail e senha.", "erro")
        return redirect(url_for("login"))
    nome = dados.get("u", "")
    conta = carregar_usuarios().get(nome)
    if not conta or expirou(conta):
        return redirect(url_for("login"))
    entrar_na_sessao(nome, conta)
    return redirect(url_for("index", instalar=1))


@app.get("/")
@login_obrigatorio
def index():
    seminario = None
    if request.args.get("material"):
        seminario = material_seminario(request.args["material"], session["usuario"])
        if seminario:
            seminario = {"id": request.args["material"], "titulo": seminario["titulo"], "professor": seminario.get("professor", ""),
                         "caracteres": len(seminario["texto"]), "fontes": seminario.get("fontes", [])}
    return render_template("index.html", max_arquivos=MAX_ARQUIVOS, max_imagens=MAX_IMAGENS, max_mb=MAX_TOTAL_MB,
                           min_itens=MIN_ITENS, max_itens=MAX_ITENS, seminario=seminario,
                           recentes=listar_historico(session["usuario"])[:5])


def assinatura_vencida_agora():
    """Confere no Firebase (não só na sessão) se um assinante está em dia."""
    conta = carregar_usuarios().get(session["usuario"])
    if conta:
        atualizar_sessao_assinatura(conta)
    return bool(conta) and not assinatura_ativa(conta)


@app.get("/meus-quizzes")
@login_obrigatorio
def meus_quizzes():
    if session.get("assinante") and assinatura_vencida_agora():
        return redirect(url_for("assinatura"))
    return render_template("meus_quizzes.html", itens=listar_historico(session["usuario"]))


def _item_do_usuario(item_id):
    if session.get("assinante") and assinatura_vencida_agora():
        abort(402)
    item = next((i for i in listar_historico(session["usuario"]) if i.get("id") == item_id), None)
    if item is None:
        abort(404)
    return item


@app.get("/meus-quizzes/<item_id>/baixar")
@login_obrigatorio
def baixar_quiz(item_id):
    item = _item_do_usuario(item_id)
    try:
        conteudo = bucket_firebase().blob(item["arquivo"]).download_as_bytes()
    except Exception:
        log.exception("Falha ao baixar %s", item.get("arquivo"))
        flash("Não foi possível baixar este quiz agora. Tente novamente.", "erro")
        return redirect(url_for("meus_quizzes"))
    return Response(conteudo, mimetype="text/html; charset=utf-8", headers={
        "Content-Disposition": f'attachment; filename="{nome_seguro(item["titulo"])}.html"'})


@app.post("/meus-quizzes/<item_id>/remover")
@login_obrigatorio
def remover_quiz(item_id):
    if session.get("assinante") and assinatura_vencida_agora():
        return redirect(url_for("assinatura"))

    def remover(itens):
        restantes = [i for i in itens if i.get("id") != item_id]
        if len(restantes) == len(itens):
            return False  # já não estava na lista
        itens[:] = restantes
    try:
        removido = alterar_historico(session["usuario"], remover)
    except Exception:
        log.exception("Falha ao remover do histórico")
        removido = None
    if removido:
        flash("Quiz removido da lista. O link continua funcionando para quem já o recebeu.", "ok")
    elif removido is None:
        flash("Não foi possível remover agora. Tente novamente.", "erro")
    return redirect(url_for("meus_quizzes"))


# --------------------------------------------------------------------------- #
# Demonstração para a landing page (quizzify.com.br/#demo): o mesmo quiz.html
# que os professores recebem, com 5 perguntas fixas, aberto sem login.
# --------------------------------------------------------------------------- #
LANDING_URL = os.environ.get("LANDING_URL", "https://quizzify.com.br").rstrip("/")
QUIZ_DEMO = [
    {"pergunta": "Qual organela da célula é responsável pela respiração celular, que produz a maior parte da energia (ATP)?",
     "opcoes": ["Ribossomo", "Mitocôndria", "Complexo golgiense", "Lisossomo"], "correta": 1,
     "explicacao": "A mitocôndria realiza a respiração celular aeróbica, produzindo a maior parte do ATP usado pela célula."},
    {"pergunta": "Em que ano foi promulgada a Constituição Federal brasileira atual, conhecida como \"Constituição Cidadã\"?",
     "opcoes": ["1946", "1967", "1988", "1991"], "correta": 2,
     "explicacao": "A Constituição atual foi promulgada em 5 de outubro de 1988, após o fim da ditadura militar."},
    {"pergunta": "Qual gás é o principal responsável pela intensificação do efeito estufa causada pela atividade humana?",
     "opcoes": ["Oxigênio (O₂)", "Nitrogênio (N₂)", "Dióxido de carbono (CO₂)", "Hélio (He)"], "correta": 2,
     "explicacao": "A queima de combustíveis fósseis e o desmatamento aumentam a concentração de CO₂, que retém calor na atmosfera."},
    {"pergunta": "Um produto custa R$ 80,00 e está com 15% de desconto. Qual é o preço final?",
     "opcoes": ["R$ 65,00", "R$ 68,00", "R$ 70,00", "R$ 72,00"], "correta": 1,
     "explicacao": "15% de 80 é 12 (0,15 × 80). Então 80 − 12 = R$ 68,00."},
    {"pergunta": "Quem é o autor do romance \"Dom Casmurro\", marco do Realismo brasileiro?",
     "opcoes": ["José de Alencar", "Machado de Assis", "Aluísio Azevedo", "Graciliano Ramos"], "correta": 1,
     "explicacao": "\"Dom Casmurro\" (1899), de Machado de Assis, é narrado por Bentinho e famoso pela dúvida sobre Capitu."},
]


# Versão "lei seca" do mini-quiz e do vídeo, para a landing /concursos (anúncios para concurseiros).
QUIZ_DEMO_CONCURSOS = [
    {"pergunta": "Pelo art. 1º da CF/88, qual destes é um FUNDAMENTO da República Federativa do Brasil?",
     "opcoes": ["Erradicar a pobreza", "Dignidade da pessoa humana", "Independência nacional",
                "Garantir o desenvolvimento nacional"], "correta": 1,
     "explicacao": "Art. 1º, III. Erradicar a pobreza e garantir o desenvolvimento nacional são objetivos (art. 3º); "
                   "independência nacional é princípio das relações internacionais (art. 4º, I)."},
    {"pergunta": "Qual princípio NÃO está expresso no caput do art. 37 da CF/88?",
     "opcoes": ["Legalidade", "Eficiência", "Razoabilidade", "Publicidade"], "correta": 2,
     "explicacao": "O caput do art. 37 traz legalidade, impessoalidade, moralidade, publicidade e eficiência (LIMPE). "
                   "A razoabilidade não está no caput."},
    {"pergunta": "Pelo art. 14, § 1º, da CF/88, o voto é FACULTATIVO para:",
     "opcoes": ["Maiores de 65 anos", "Maiores de 70 anos", "Servidores públicos", "Maiores de 18 e menores de 21 anos"],
     "correta": 1,
     "explicacao": "Art. 14, § 1º, II: o voto é facultativo para os analfabetos, os maiores de 70 anos e os maiores "
                   "de 16 e menores de 18 anos."},
    {"pergunta": "Pelo art. 5º, XI, da CF/88, sem o consentimento do morador, a entrada na casa por determinação "
                 "judicial pode ocorrer:",
     "opcoes": ["A qualquer hora", "Somente durante o dia", "Somente à noite", "Nunca"], "correta": 1,
     "explicacao": "Art. 5º, XI: a casa é asilo inviolável; sem consentimento, só se entra em flagrante delito, "
                   "desastre, para prestar socorro ou, durante o dia, por determinação judicial."},
    {"pergunta": "Pelo art. 5º, LXXIII, da CF/88, quem é parte legítima para propor ação popular?",
     "opcoes": ["Qualquer cidadão", "Apenas o Ministério Público", "Apenas partidos políticos",
                "Qualquer pessoa jurídica"], "correta": 0,
     "explicacao": "Art. 5º, LXXIII: qualquer cidadão é parte legítima para propor ação popular."},
]


@app.get("/demo")
def demo():
    concursos = request.args.get("publico") == "concursos"
    itens = [{"id": i, **q} for i, q in enumerate(QUIZ_DEMO_CONCURSOS if concursos else QUIZ_DEMO)]
    # Na landing /assine (ou /concursos) o botão final fecha o teste e destaca os planos da própria tela;
    # na landing principal leva à seção de preços.
    na_assine = request.args.get("destino") == "assine"
    resposta = Response(render_template("quiz.html", titulo="Mini-quiz: lei seca (CF/88)" if concursos else "Mini-quiz ENEM",
                                        professor="", itens=itens,
                                        cta_link=url_for("assine") if na_assine else LANDING_URL + "/#precos",
                                        cta_avisar=na_assine))
    resposta.headers["Cache-Control"] = "public, max-age=600"
    return resposta


QUIZ_VIDEO = [
    {"pergunta": "Qual organela produz a maior parte da energia da célula?",
     "opcoes": ["Ribossomo", "Mitocôndria", "Lisossomo", "Complexo golgiense"], "correta": 1,
     "explicacao": "A mitocôndria faz a respiração celular e produz o ATP."},
    {"pergunta": "Um produto de R$ 80,00 tem 15% de desconto. Qual é o preço final?",
     "opcoes": ["R$ 65,00", "R$ 68,00", "R$ 70,00", "R$ 72,00"], "correta": 1,
     "explicacao": "15% de 80 é 12. Então 80 − 12 = R$ 68,00."},
]

QUIZ_VIDEO_CONCURSOS = [
    {"pergunta": "Qual princípio NÃO está no caput do art. 37 da CF/88?",
     "opcoes": ["Legalidade", "Eficiência", "Razoabilidade", "Publicidade"], "correta": 2,
     "explicacao": "O caput traz LIMPE: legalidade, impessoalidade, moralidade, publicidade e eficiência."},
    {"pergunta": "Art. 5º, XI: por ordem judicial, sem consentimento, entra-se na casa:",
     "opcoes": ["A qualquer hora", "Somente durante o dia", "Somente à noite", "Nunca"], "correta": 1,
     "explicacao": "Por determinação judicial, só durante o dia (art. 5º, XI)."},
]


# Muda sempre que o quiz ou o "vídeo" mudam: o navegador não reaproveita uma versão antiga.
VERSAO_VIDEO = hashlib.sha256(b"".join(
    open(os.path.join(app.root_path, "templates", nome), "rb").read()
    for nome in ("quiz.html", "_quiz_autoplay.html"))).hexdigest()[:8]


@app.get("/demo/video")
def demo_video():
    """O quiz real jogando sozinho, em loop, dentro do celular da landing /assine."""
    concursos = request.args.get("publico") == "concursos"
    itens = [{"id": i, **q} for i, q in enumerate(QUIZ_VIDEO_CONCURSOS if concursos else QUIZ_VIDEO)]
    resposta = Response(render_template("quiz.html", titulo="Revisão: lei seca" if concursos else "Revisão para a prova",
                                        professor="" if concursos else "Ana",
                                        itens=itens, autoplay=not request.args.get("parado")))
    resposta.headers["Cache-Control"] = "public, max-age=600"
    return resposta


SITE_MARCA = "https://quizzify.com.br/"
# Perfis oficiais (Instagram, Facebook, YouTube...), separados por vírgula, no Render.
REDES_SOCIAIS = list(dict.fromkeys(
    [u.strip() for u in os.environ.get("REDES_SOCIAIS", "").split(",") if u.strip()]
    + ["https://www.instagram.com/quizzifybrasil", "https://www.facebook.com/quizzifybrasil",
       "https://www.youtube.com/@quizzifybrasil"]))


def dados_estruturados():
    """schema.org para o Google ligar a marca Quizzify (e a grafia Quizify) a este site."""
    logo = url_for("static", filename="icons/icon-512.png", _external=True).replace("http://", "https://")
    org = {"@type": "Organization", "@id": SITE_MARCA + "#marca", "name": "Quizzify",
           "alternateName": ["Quizify", "Quizzify App", "Quizzify IA"], "url": SITE_MARCA, "logo": logo,
           "email": EMAIL_SUPORTE, "areaServed": "BR"}
    if REDES_SOCIAIS:
        org["sameAs"] = REDES_SOCIAIS
    app_ = {"@type": "SoftwareApplication", "name": "Quizzify", "alternateName": "Quizify",
            "applicationCategory": "EducationalApplication", "operatingSystem": "Web, Android, iOS",
            "url": url_publica("assine"), "inLanguage": "pt-BR", "publisher": {"@id": SITE_MARCA + "#marca"},
            "description": "Transforma PDF, Word, PowerPoint e fotos do caderno em quizzes e flashcards com IA, "
                           "com correção e explicação, para professores, pais e estudantes.",
            "offers": [{"@type": "Offer", "name": f"Plano {p['nome']}", "price": f"{p['centavos'] / 100:.2f}",
                        "priceCurrency": "BRL"} for p in PLANOS.values()]}
    return {"@context": "https://schema.org", "@graph": [org, app_]}


@app.get("/assine")
def assine():
    """Landing de uma tela só (anúncios): planos anual e mensal."""
    economia = PLANOS["mensal"]["centavos"] * 12 - PLANOS["anual"]["centavos"]
    resposta = Response(render_template("assine.html", planos=PLANOS, economia=economia,
                                        versao_video=VERSAO_VIDEO, url_canonica=url_publica("assine"),
                                        dados_estruturados=dados_estruturados(),
                                        cota=TESTE_GRATIS_QUIZZES, horas=TESTE_GRATIS_HORAS))
    resposta.headers["Cache-Control"] = "public, max-age=600"
    return resposta


@app.get("/concursos")
def concursos():
    """Landing /assine com texto e exemplo para concurseiros (lei seca). Mesmos planos e mesmo teste grátis."""
    economia = PLANOS["mensal"]["centavos"] * 12 - PLANOS["anual"]["centavos"]
    resposta = Response(render_template("assine.html", planos=PLANOS, economia=economia,
                                        versao_video=VERSAO_VIDEO, url_canonica=url_publica("concursos"),
                                        dados_estruturados=dados_estruturados(),
                                        cota=TESTE_GRATIS_QUIZZES, horas=TESTE_GRATIS_HORAS, publico="concursos"))
    resposta.headers["Cache-Control"] = "public, max-age=600"
    return resposta


@app.get("/assinar/<plano_id>")
def assinar_plano(plano_id):
    """Botões "Assinar agora": logado vai direto ao checkout do plano;
    sem conta, cria a conta com o plano escolhido e depois segue para o checkout."""
    if plano_id not in PLANOS:
        abort(404)
    if not session.get("usuario"):
        return redirect(url_for("cadastro", plano=plano_id))
    if not session.get("assinante") or not INFINITEPAY_HANDLE:
        return redirect(url_for("assinatura", plano=plano_id))
    try:
        return redirect(iniciar_checkout(plano_id))
    except Exception:
        log.exception("Falha ao criar checkout pela landing")
        flash("Não foi possível abrir o pagamento agora. Tente novamente em instantes.", "erro")
        return redirect(url_for("assinatura", plano=plano_id))


# --------------------------------------------------------------------------- #
# App instalável (PWA): ícone na tela inicial do celular, abre em tela cheia.
# O manifesto e o service worker ficam na raiz para valerem para o site todo.
# --------------------------------------------------------------------------- #
COR_APP = "#160B29"   # fundo do app (roxo-escuro da marca)


@app.get("/manifest.webmanifest")
def manifesto():
    icone = lambda nome, tam, uso="any": {"src": url_for("static", filename=f"icons/{nome}"),
                                         "sizes": f"{tam}x{tam}", "type": "image/png", "purpose": uso}
    dados = {
        "id": "/", "name": "Quizzify", "short_name": "Quizzify", "lang": "pt-BR",
        "description": "Transforme documentos e fotos em quizzes e flashcards com IA.",
        "start_url": "/?origem=app", "scope": "/", "display": "standalone", "orientation": "portrait",
        "background_color": COR_APP, "theme_color": COR_APP,
        "icons": [icone("icon-192.png", 192), icone("icon-512.png", 512), icone("icon-512.png", 512, "maskable")],
    }
    resposta = Response(json.dumps(dados, ensure_ascii=False), mimetype="application/manifest+json")
    resposta.headers["Cache-Control"] = "public, max-age=3600"
    return resposta


@app.get("/sw.js")
def service_worker():
    resposta = Response(render_template("sw.js"), mimetype="application/javascript")
    resposta.headers.update({"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"})
    return resposta


@app.after_request
def cache_arquivos_fixos(resposta):
    """Fontes e ícones quase nunca mudam: o navegador (e a Cloudflare do Render)
    guardam-nos, e as páginas abrem mais rápido na visita seguinte."""
    if request.path.startswith("/static/fonts/"):
        resposta.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    elif request.path.startswith("/static/icons/"):
        resposta.headers["Cache-Control"] = "public, max-age=604800"
    return resposta


# --------------------------------------------------------------------------- #
# Google: só a página de vendas (/assine) aparece nas buscas. Login, cadastro,
# admin, quizzes e o resto do app ficam fora (noindex), para o resultado do
# Google mostrar a página certa.
# --------------------------------------------------------------------------- #
PAGINAS_PUBLICAS = {"assine", "robots", "sitemap", "pagina_privacidade", "pagina_termos", "pagina_cancelamento",
                    "quizzes_prontos", "quiz_pronto", "quiz_pronto_jogar"}


# ---------- Biblioteca "Quizzes prontos" (páginas para o Google) ----------
# A lista fica em quizzes_prontos.json (no repositório); as perguntas vêm do próprio
# quiz publicado no Firebase (QUESTOES dentro do HTML), lidas uma vez e guardadas em memória.
PUBLICOS_PRONTOS = {"ebd": ("Escola Bíblica Dominical", "📖"), "concursos": ("Concursos", "🎯"),
                    "escola": ("Escola: Ensino Fundamental e Médio", "🏫")}
_itens_prontos = {}


@app.context_processor
def dados_landing():
    return {"landing_url": LANDING_URL}


def quizzes_prontos_lista():
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "quizzes_prontos.json"), encoding="utf-8") as f:
            return [q for q in json.load(f) if q.get("publico") in PUBLICOS_PRONTOS]
    except Exception:
        log.exception("Falha ao ler quizzes_prontos.json")
        return []


def itens_quiz_pronto(q):
    if q["arquivo"] not in _itens_prontos:
        html = bucket_firebase().blob(q["arquivo"]).download_as_text()
        m = re.search(r"const QUESTOES = (\[.*?\]);\s*\n", html, re.S)
        _itens_prontos[q["arquivo"]] = json.loads(m.group(1)) if m else []
    return _itens_prontos[q["arquivo"]]


def _quiz_pronto_ou_404(slug):
    q = next((q for q in quizzes_prontos_lista() if q["slug"] == slug), None)
    if not q:
        abort(404)
    try:
        itens = itens_quiz_pronto(q)
    except Exception:
        log.exception("Falha ao ler o quiz pronto %s", slug)
        abort(503)
    if not itens:
        abort(404)
    return q, itens


@app.get("/pixel-site.js")
def pixel_site_js():
    """Pixel da Meta para o quizzify.com.br (Hostinger): lá basta uma linha <script src=...>."""
    if not META_PIXEL_ID:
        corpo = "/* sem pixel */"
    else:
        corpo = ("!function(f,b,e,v,n,t,s){if(f.fbq)return;n=f.fbq=function(){n.callMethod?n.callMethod.apply(n,arguments)"
                 ":n.queue.push(arguments)};if(!f._fbq)f._fbq=n;n.push=n;n.loaded=!0;n.version='2.0';n.queue=[];"
                 "t=b.createElement(e);t.async=!0;t.src=v;s=b.getElementsByTagName(e)[0];s.parentNode.insertBefore(t,s)}"
                 "(window,document,'script','https://connect.facebook.net/en_US/fbevents.js');"
                 f"fbq('init',{json.dumps(META_PIXEL_ID)});fbq('track','PageView');")
    resposta = Response(corpo, mimetype="application/javascript")
    resposta.headers["Cache-Control"] = "public, max-age=3600"
    return resposta


@app.get("/quizzes")
def quizzes_prontos():
    lista = quizzes_prontos_lista()
    grupos = [(chave, nome, emoji, [q for q in lista if q["publico"] == chave])
              for chave, (nome, emoji) in PUBLICOS_PRONTOS.items()]
    resposta = Response(render_template("quizzes_prontos.html", grupos=[g for g in grupos if g[3]],
                                        url_canonica=url_publica("quizzes_prontos"), cota=TESTE_GRATIS_QUIZZES,
                                        horas=TESTE_GRATIS_HORAS))
    resposta.headers["Cache-Control"] = "public, max-age=600"
    return resposta


@app.get("/quizzes/<slug>")
def quiz_pronto(slug):
    q, itens = _quiz_pronto_ou_404(slug)
    outros = sorted((o for o in quizzes_prontos_lista() if o["slug"] != slug),
                    key=lambda o: o.get("publicado", ""), reverse=True)
    outros.sort(key=lambda o: o["publico"] != q["publico"])      # mesmo público primeiro, mais novos antes
    resposta = Response(render_template("quiz_pronto.html", q=q, itens=itens, outros=outros[:4],
                                        publico=PUBLICOS_PRONTOS[q["publico"]],
                                        url_canonica=url_publica("quiz_pronto", slug=slug),
                                        cota=TESTE_GRATIS_QUIZZES, horas=TESTE_GRATIS_HORAS))
    resposta.headers["Cache-Control"] = "public, max-age=600"
    return resposta


@app.get("/quizzes/<slug>/jogar")
def quiz_pronto_jogar(slug):
    q, itens = _quiz_pronto_ou_404(slug)
    resposta = Response(render_template("quiz.html", titulo=q["titulo"], professor="", itens=itens,
                                        divulgacao_js=url_for("divulgacao_js", tipo="quiz")))
    resposta.headers["Cache-Control"] = "public, max-age=600"
    resposta.headers["X-Robots-Tag"] = "noindex"     # quem deve aparecer no Google é a página do quiz
    return resposta


@app.get("/robots.txt")
def robots():
    texto = ("User-agent: *\n"
             "Allow: /assine\nAllow: /quizzes\n"
             "Disallow: /admin\nDisallow: /api/\nDisallow: /meus-quizzes\nDisallow: /tarefas/\n"
             "Disallow: /webhooks/\nDisallow: /m/\nDisallow: /assinar/\n"
             f"\nSitemap: {url_publica('sitemap')}\n")
    return Response(texto, mimetype="text/plain")


@app.get("/sitemap.xml")
def sitemap():
    xml = ('<?xml version="1.0" encoding="UTF-8"?>\n'
           '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
           f'  <url><loc>{url_publica("assine")}</loc><changefreq>weekly</changefreq><priority>1.0</priority></url>\n'
           + "".join(f'  <url><loc>{url_publica(e)}</loc><changefreq>yearly</changefreq><priority>0.3</priority></url>\n'
                     for e in ("pagina_termos", "pagina_privacidade", "pagina_cancelamento")) +
           f'  <url><loc>{url_publica("quizzes_prontos")}</loc><changefreq>weekly</changefreq><priority>0.9</priority></url>\n'
           + "".join(f'  <url><loc>{url_publica("quiz_pronto", slug=q["slug"])}</loc>'
                     + (f'<lastmod>{q["publicado"]}</lastmod>' if q.get("publicado") else "")
                     + '<changefreq>monthly</changefreq><priority>0.8</priority></url>\n'
                     for q in quizzes_prontos_lista()) +
           '</urlset>\n')
    return Response(xml, mimetype="application/xml")


# ---------- Páginas legais ----------
# Quem opera o serviço (nome/razão social, CPF/CNPJ e endereço): exigido para venda online (Decreto 7.962/2013).
OPERADOR_LEGAL = os.environ.get("OPERADOR_LEGAL", "").strip()


def _ctx_legal():
    reais = lambda c: f"{c / 100:.2f}".replace(".", ",")
    return dict(atualizado="31 de outubro de 2026", email=EMAIL_SUPORTE,
                dono=OPERADOR_LEGAL or "serviço brasileiro, contato " + EMAIL_SUPORTE,
                cota=TESTE_GRATIS_QUIZZES, horas=TESTE_GRATIS_HORAS, limite=LIMITE_DIARIO,
                mensal=reais(PLANOS["mensal"]["centavos"]), anual=reais(PLANOS["anual"]["centavos"]))


@app.get("/privacidade")
def pagina_privacidade():
    return render_template("privacidade.html", **_ctx_legal())


@app.get("/termos")
def pagina_termos():
    return render_template("termos.html", **_ctx_legal())


@app.get("/cancelamento")
def pagina_cancelamento():
    return render_template("cancelamento.html", **_ctx_legal())


@app.after_request
def fora_do_google(resposta):
    if request.endpoint not in PAGINAS_PUBLICAS and not request.path.startswith("/static/"):
        resposta.headers["X-Robots-Tag"] = "noindex"
    return resposta


@app.get("/health")
def health():
    """Rota leve para o cron-job manter o serviço acordado no Render."""
    return "ok", 200


@app.post("/api/gerar")
@login_obrigatorio
def gerar():
    try:
        usuarios = carregar_usuarios(estrito=True)
    except FalhaUsuarios:
        return jsonify(erro="Serviço temporariamente indisponível. Tente novamente."), 503
    if not conta_ainda_existe(usuarios):
        return jsonify(erro="A sua conta já não está ativa. Entre novamente."), 401
    usuario = session["usuario"]
    conta = usuarios[usuario]
    if not assinatura_ativa(conta):
        atualizar_sessao_assinatura(conta)
        return jsonify(erro="A sua assinatura não está ativa. Renove para continuar."), 402
    sem_limite = bool(conta.get("admin"))
    limite = LIMITE_TESTE if conta.get("expira_em") else LIMITE_DIARIO
    if conta.get("cortesia") and not (conta.get("assinante") and conta.get("pago_ate", 0) > time.time()):
        limite = LIMITE_CORTESIA
    if conta.get("teste_cota") is not None and conta.get("expira_em") and conta.get("teste_usados", 0) >= conta["teste_cota"]:
        if tem_oferta_primeiro_mes(conta):
            return jsonify(erro=f"Seus {conta['teste_cota']} quizzes grátis acabaram. Continue com o 1º mês por "
                                f"{reais(PLANO_PRIMEIRO_MES['centavos'])} (depois {reais(PLANOS['mensal']['centavos'])}/mês) "
                                "— tudo o que você criou fica guardado.", assinar=url_for("assinatura", plano="primeiro_mes")), 402
        return jsonify(erro=f"Seus {conta['teste_cota']} quizzes grátis acabaram. Assine para continuar criando "
                            "— tudo o que você criou fica guardado.", assinar=url_for("assinatura", plano="anual")), 402

    arquivos = [a for a in request.files.getlist("arquivos") if a and a.filename]
    tipo = request.form.get("tipo", "quiz")
    titulo = (request.form.get("titulo") or "Desafio de Conhecimento").strip()[:120]
    professor = (request.form.get("professor") or "").strip()[:80]
    divulgar = request.form.get("divulgar") == "1"
    try:
        n = min(max(int(request.form.get("quantidade", 10)), MIN_ITENS), MAX_ITENS)
    except ValueError:
        n = 10

    if tipo not in ("quiz", "flashcards"):
        return jsonify(erro="Tipo inválido."), 400
    material, prefixo, tema = (None, "", None) if arquivos else material_sem_arquivo(request.form)
    if not arquivos and request.form.get("material_seminario"):
        do_seminario = material_seminario(request.form["material_seminario"], usuario)
        if not do_seminario:
            return jsonify(erro="O material do Seminário Canaã expirou. Abra o Quizzify de novo pela plataforma."), 400
        material, prefixo, tema = do_seminario["texto"], "", None
        # Sent by the platform's administrator: no daily limit for this material.
        if do_seminario.get("ilimitado"):
            sem_limite = True
    if not arquivos and not material:
        return jsonify(erro="Envie um arquivo ou foto, ou digite um tema (ex.: Atos 2, Art. 5º da Constituição)."), 400
    if tema and titulo == "Desafio de Conhecimento":
        titulo = tema[:120]
    if len(arquivos) > limite_arquivos(arquivos):
        return jsonify(erro=MSG_LIMITE_ARQUIVOS), 400
    invalidos = [a.filename for a in arquivos
                 if extensao(a.filename) not in EXTENSOES_DOC | EXTENSOES_IMG
                 and not (a.mimetype or "").startswith("image/")]
    if invalidos:
        return jsonify(erro=f"Formato não suportado: {', '.join(invalidos)}"), 400
    with vaga_geracao() as tem_vaga:
        if not tem_vaga:
            return jsonify(erro="Muitas pessoas gerando quizzes agora. Tente de novo em 1 minuto."), 503
        if not sem_limite and (aviso := verificar_limite(usuario, limite)):
            return jsonify(erro=aviso), 429

        if arquivos:
            try:
                texto, partes = preparar_conteudo(arquivos)
            except Exception:
                log.exception("Falha na extração")
                return jsonify(erro="Não foi possível ler um dos arquivos. Verifique se não está corrompido."), 422
            if not texto and not partes:
                return jsonify(erro="Não encontrei texto nos arquivos enviados."), 422
        else:
            texto, partes = material, []

        try:
            if tipo == "quiz":
                itens = normalizar_quiz(chamar_gemini(prompt_para(PROMPT_QUIZ.format(n=n), prefixo), texto, partes), n)
            else:
                itens = normalizar_flash(chamar_gemini(prompt_para(PROMPT_FLASH.format(n=n), prefixo), texto, partes), n)
        except Exception:
            log.exception("Falha na geração com IA")
            return jsonify(erro="A IA não conseguiu gerar o conteúdo. Tente novamente."), 502
        if not itens:
            return jsonify(erro="A IA devolveu um resultado vazio. Tente novamente."), 502

        template = "quiz.html" if tipo == "quiz" else "flashcards.html"
        conteudo_html = render_template(template, titulo=titulo, professor=professor, itens=itens,
                                        divulgacao_js=f"{URL_APP}/divulgacao.js?tipo={tipo}" if divulgar else None)
        link, caminho = publicar_firebase(conteudo_html, tipo)
        if not sem_limite:
            registrar_geracao(usuario)
        conta_teste = conta.get("teste_cota") is not None and conta.get("expira_em")
        if not conta_teste and not conta.get("primeiro_quiz_em"):
            def primeiro(usuarios):
                c = usuarios.get(usuario)
                if not c or c.get("primeiro_quiz_em"): return False
                c["primeiro_quiz_em"] = time.time()
                return c
            try:
                alterar_usuarios(primeiro)
            except Exception:
                log.exception("Falha ao registrar o primeiro quiz de %s", usuario)
        if conta_teste:
            def gastar(usuarios):
                c = usuarios.get(usuario)
                if not c: return False
                c["teste_usados"] = c.get("teste_usados", 0) + 1
                c.setdefault("primeiro_quiz_em", time.time())
                return c
            try:
                c = alterar_usuarios(gastar)
                if c: session["teste_usados"] = c["teste_usados"]
                if c and cota_esgotada(c) and not c.get("cota_avisada"):
                    _enviar_cota_em_segundo_plano(usuario)
            except Exception:
                log.exception("Falha ao contar quiz do teste de %s", usuario)
        item = None
        if link:
            item = {"id": uuid.uuid4().hex[:12], "titulo": titulo, "tipo": tipo, "total": len(itens),
                    "link": link, "arquivo": caminho, "criado_em": time.time()}
            registrar_no_historico(usuario, item)

        return jsonify(html=conteudo_html, link=link, total=len(itens),
                       nome_arquivo=f"{nome_seguro(titulo)}.html",
                       item=item and {**item, "data": data_hora(item["criado_em"])})


# --------------------------------------------------------------------------- #
# Integração com a plataforma do Seminário Canaã: o servidor da plataforma envia
# o material da disciplina e o e-mail do professor (com uma chave secreta
# compartilhada); o Quizzify guarda o material, cria ou reaproveita a conta do
# professor com cortesia e devolve um link de entrada que vale uma vez, por 10 min.
# --------------------------------------------------------------------------- #
LIMITE_CORTESIA = int(os.environ.get("LIMITE_CORTESIA", 15))        # conteúdos por dia, professores do seminário
VALIDADE_LINK_SEMINARIO = 600
VALIDADE_MATERIAL_SEMINARIO = 7 * DIA
MAX_TEXTO_SEMINARIO = 30000
ID_MATERIAL = re.compile(r"[a-f0-9]{24}")


def _assinador_seminario():
    return URLSafeTimedSerializer(app.secret_key, salt="seminario-entrar")


def material_seminario(material_id, usuario):
    """O material enviado pela plataforma, se é deste usuário e não expirou."""
    if not ID_MATERIAL.fullmatch(material_id or ""):
        return None
    try:
        blob = bucket_firebase().get_blob(f"seminario/{material_id}.json")
        dados = json.loads(blob.download_as_bytes()) if blob else None
    except Exception:
        log.exception("Falha ao ler material do seminário %s", material_id)
        return None
    if not dados or dados.get("usuario") != usuario or time.time() - dados.get("criado_em", 0) > VALIDADE_MATERIAL_SEMINARIO:
        return None
    return dados


@app.post("/integracao/seminario")
def integracao_seminario():
    esperado = os.environ.get("SEMINARIO_TOKEN", "")
    recebido = request.headers.get("X-Seminario-Token", "")
    if len(esperado) < 24 or not hmac.compare_digest(esperado.encode(), recebido.encode()):
        return jsonify(erro="Não autorizado."), 401
    dados = request.get_json(silent=True) or {}
    email = (dados.get("email") or "").strip().lower()
    nome = re.sub(r"\s+", " ", str(dados.get("nome") or "")).strip()[:80]
    titulo = re.sub(r"\s+", " ", str(dados.get("titulo") or "")).strip()[:120] or "Desafio de Conhecimento"
    texto = str(dados.get("texto") or "").strip()[:MAX_TEXTO_SEMINARIO]
    fontes = [str(f)[:200] for f in (dados.get("fontes") or [])][:20]
    if not EMAIL_VALIDO.fullmatch(email) or len(email) > 120:
        return jsonify(erro="E-mail inválido."), 400
    if len(texto) < MIN_TEXTO_COLADO:
        return jsonify(erro="Material curto demais."), 400

    def garantir(usuarios):
        conta = usuarios.get(email)
        if conta is None:
            usuarios[email] = {"senha": generate_password_hash(os.urandom(24).hex()), "admin": False, "trocar_senha": False,
                               "criado_em": time.time(), "origem": "seminario-canaa", "email": email,
                               "cortesia": "seminario-canaa", "nome": nome}
            return usuarios[email]
        if conta.get("cortesia") == "seminario-canaa" and not conta.get("expira_em"):
            return False                    # já é cortesia: nada a gravar
        conta["cortesia"] = "seminario-canaa"
        conta.pop("expira_em", None)        # teste grátis em andamento vira cortesia sem prazo
        return conta

    try:
        alterar_usuarios(garantir)
    except Exception:
        log.exception("Falha ao preparar a conta do seminário para %s", email)
        return jsonify(erro="Serviço temporariamente indisponível."), 503

    material_id = uuid.uuid4().hex[:24]
    try:
        bucket_firebase().blob(f"seminario/{material_id}.json").upload_from_string(
            json.dumps({"usuario": email, "titulo": titulo, "professor": nome, "texto": texto, "fontes": fontes,
                        "criado_em": time.time(), "ilimitado": bool(dados.get("ilimitado"))}, ensure_ascii=False), content_type="application/json")
    except Exception:
        log.exception("Falha ao guardar material do seminário")
        return jsonify(erro="Serviço temporariamente indisponível."), 503
    token = _assinador_seminario().dumps({"u": email, "m": material_id})
    return jsonify(url=f"{URL_APP}/seminario/entrar/{token}")


@app.get("/seminario/entrar/<token>")
def entrar_seminario(token):
    try:
        dados = _assinador_seminario().loads(token, max_age=VALIDADE_LINK_SEMINARIO)
    except (BadSignature, SignatureExpired):
        flash("Este link expirou. Volte à plataforma do Seminário Canaã e abra o Quizzify de novo.", "erro")
        return redirect(url_for("login"))
    nome = dados.get("u", "")
    conta = carregar_usuarios().get(nome)
    if not conta:
        return redirect(url_for("login"))
    entrar_na_sessao(nome, conta)
    return redirect(url_for("index", material=dados.get("m")))


# --------------------------------------------------------------------------- #
# Ativação do teste grátis: tela pós-cadastro (/comecar), material de exemplo que
# não gasta a cota, e-mails de ativação com link mágico e oferta do plano anual.
# --------------------------------------------------------------------------- #
def publico_da_conta(conta):
    """pais | concursos (sem p no link de cadastro, a versão de concursos)."""
    p = (conta or {}).get("publico")
    return p if p in ("pais", "concursos") else "concursos"


def reais(centavos):
    return f"R$ {centavos / 100:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def oferta_anual():
    """Textos do plano anual em destaque: "R$ 197/ano = R$ 16,42/mês (45% mais barato)"."""
    anual, mensal = PLANOS["anual"]["centavos"], PLANOS["mensal"]["centavos"]
    pct = round((1 - anual / (mensal * 12)) * 100) if mensal else 0
    preco_anual = reais(anual).replace(",00", "")
    return {"anual": preco_anual, "por_mes": reais(anual / 12), "pct": pct, "mensal": reais(mensal),
            "frase": f"{preco_anual}/ano = {reais(anual / 12)}/mês ({pct}% mais barato)"}


@app.context_processor
def dados_oferta():
    return {"oferta_anual": oferta_anual()}


COMECAR = {
    "pais": {
        "titulo": "Vamos criar o primeiro quiz do seu filho",
        "sub": "Tire uma foto do caderno ou do livro. Em 1 minuto, o quiz fica pronto com correção e explicação.",
        "botao": "📸 Tirar foto do caderno", "botao_camera": True,
        "link": "ou escolher um arquivo", "exemplo": "Testar com uma lição de exemplo",
        "titulo_quiz": "Quiz do caderno", "processando": "Lendo o caderno e montando as perguntas…",
        "palavra": "quiz", "itens": "perguntas",
    },
    "concursos": {
        "titulo": "Vamos criar o seu primeiro simulado",
        "sub": "Envie o PDF da apostila, um resumo ou a foto do caderno. Em 1 minuto, as questões ficam prontas, com gabarito comentado.",
        "botao": "📄 Enviar meu PDF", "botao_camera": False,
        "link": "ou tirar uma foto do material", "exemplo": "Testar com uma apostila de exemplo",
        "titulo_quiz": "Meu simulado", "processando": "Lendo o material e montando as questões no estilo da prova…",
        "palavra": "simulado", "itens": "questões",
    },
}

# Material de exemplo (1 página) para quem não tem o caderno ou o PDF à mão.
MATERIAL_EXEMPLO = {
    "pais": ("Ciências (7º ano) - O ciclo da água", """O ciclo da água
A água do planeta está sempre em movimento e passa por diferentes estados físicos: sólido (gelo), líquido e gasoso (vapor).
Esse caminho contínuo é chamado de ciclo da água ou ciclo hidrológico, e a principal fonte de energia que o movimenta é o Sol.

1. Evaporação: o calor do Sol aquece a água de rios, lagos e oceanos, que passa do estado líquido para o gasoso e sobe para a atmosfera na forma de vapor.
2. Transpiração: as plantas também liberam vapor de água pelas folhas. A soma da evaporação com a transpiração das plantas é chamada de evapotranspiração.
3. Condensação: ao subir, o vapor encontra camadas de ar mais frias, esfria e volta ao estado líquido em gotículas muito pequenas. O conjunto dessas gotículas forma as nuvens.
4. Precipitação: quando as gotículas se juntam e ficam pesadas, caem na forma de chuva, granizo ou neve.
5. Infiltração e escoamento: parte da água da chuva penetra no solo (infiltração) e abastece os lençóis freáticos e os aquíferos; outra parte escorre pela superfície (escoamento superficial) e chega aos rios, lagos e oceanos, onde o ciclo recomeça.

Mudanças de estado físico: fusão (sólido para líquido), solidificação (líquido para sólido), vaporização (líquido para gasoso) e condensação ou liquefação (gasoso para líquido).

Curiosidades: cerca de 97% da água do planeta é salgada, e a maior parte da água doce está congelada nas geleiras e nas calotas polares. Por isso, economizar água é tão importante."""),
    "concursos": ("Direito Constitucional - Direitos e garantias fundamentais", """Direitos e garantias fundamentais (Constituição Federal de 1988)
O Título II da Constituição trata dos direitos e garantias fundamentais. O artigo 5º garante aos brasileiros e aos estrangeiros residentes no País a inviolabilidade do direito à vida, à liberdade, à igualdade, à segurança e à propriedade.

Principais incisos do art. 5º:
- Inciso I: homens e mulheres são iguais em direitos e obrigações.
- Inciso II (legalidade): ninguém será obrigado a fazer ou deixar de fazer alguma coisa senão em virtude de lei.
- Inciso III: ninguém será submetido a tortura nem a tratamento desumano ou degradante.
- Inciso IV: é livre a manifestação do pensamento, sendo vedado o anonimato.
- Inciso XI: a casa é asilo inviolável do indivíduo; ninguém nela pode penetrar sem consentimento do morador, salvo em caso de flagrante delito ou desastre, para prestar socorro, ou, durante o dia, por determinação judicial.
- Inciso XXXV: a lei não excluirá da apreciação do Poder Judiciário lesão ou ameaça a direito.
- Inciso XXXVI: a lei não prejudicará o direito adquirido, o ato jurídico perfeito e a coisa julgada.
- Inciso XXXVII: não haverá juízo ou tribunal de exceção.
- Inciso XXXIX: não há crime sem lei anterior que o defina, nem pena sem prévia cominação legal.
- Inciso XL: a lei penal não retroagirá, salvo para beneficiar o réu.
- Inciso XLII: a prática do racismo constitui crime inafiançável e imprescritível, sujeito à pena de reclusão.

Remédios constitucionais:
- Habeas corpus (inciso LXVIII): protege a liberdade de locomoção contra ilegalidade ou abuso de poder.
- Mandado de segurança (inciso LXIX): protege direito líquido e certo não amparado por habeas corpus ou habeas data.
- Mandado de injunção (inciso LXXI): cabe quando a falta de norma regulamentadora torna inviável o exercício de direitos e liberdades constitucionais.
- Habeas data (inciso LXXII): assegura o conhecimento ou a retificação de informações relativas à pessoa do impetrante em registros de entidades governamentais ou de caráter público.
- Ação popular (inciso LXXIII): qualquer cidadão pode propô-la para anular ato lesivo ao patrimônio público, à moralidade administrativa, ao meio ambiente e ao patrimônio histórico e cultural.

As normas definidoras dos direitos e garantias fundamentais têm aplicação imediata (art. 5º, § 1º)."""),
}
_exemplos_cache = {}
_trava_exemplos = threading.Lock()


def quiz_de_exemplo(publico):
    """Quiz do material de exemplo: gerado uma vez com a IA e reaproveitado (sem custo para os próximos)."""
    if publico in _exemplos_cache:
        return _exemplos_cache[publico]
    with _trava_exemplos:
        if publico in _exemplos_cache:
            return _exemplos_cache[publico]
        caminho = f"exemplos/{publico}.json"
        dados, _ = ler_json_versionado(caminho)
        if not dados or not dados.get("link") or not dados.get("itens"):
            titulo, texto = MATERIAL_EXEMPLO[publico]
            itens = normalizar_quiz(chamar_gemini(PROMPT_QUIZ.format(n=10), texto, []), 10)
            if not itens:
                raise RuntimeError("IA devolveu o exemplo vazio")
            html = render_template("quiz.html", titulo=f"Exemplo: {titulo}", professor="", itens=itens,
                                   divulgacao_js=f"{URL_APP}/divulgacao.js?tipo=quiz")
            link, arquivo = publicar_firebase(html, "quiz")
            dados = {"titulo": f"Exemplo: {titulo}", "link": link, "arquivo": arquivo, "total": len(itens), "itens": itens}
            gravar_json_versionado(caminho, dados)
        _exemplos_cache[publico] = dados
        return dados


@app.get("/comecar")
@login_obrigatorio
def comecar():
    """Tela logo depois do cadastro: uma única ação, criar o primeiro quiz."""
    conta = carregar_usuarios().get(session["usuario"]) or {}
    publico = request.args.get("p") if request.args.get("p") in COMECAR else publico_da_conta(conta)
    cota = conta.get("teste_cota")
    teste = bool(conta.get("expira_em") and cota is not None)
    restam = max(0, cota - (conta.get("teste_usados") or 0)) if teste else None
    return render_template("comecar.html", t=COMECAR[publico], publico=publico, teste=teste, restam=restam,
                           cota=cota, horas=conta.get("teste_horas") or TESTE_GRATIS_HORAS,
                           max_arquivos=MAX_ARQUIVOS, max_imagens=MAX_IMAGENS, max_mb=MAX_TOTAL_MB)


@app.post("/api/exemplo")
@login_obrigatorio
def gerar_exemplo():
    """Quiz do material de exemplo: não conta como um dos quizzes do teste."""
    publico = request.form.get("p") if request.form.get("p") in MATERIAL_EXEMPLO else "concursos"
    try:
        dados = quiz_de_exemplo(publico)
    except Exception:
        log.exception("Falha ao gerar o quiz de exemplo (%s)", publico)
        return jsonify(erro="Não foi possível abrir o exemplo agora. Tente de novo em instantes."), 502
    usuario = session["usuario"]
    if not any(i.get("link") == dados["link"] for i in listar_historico(usuario)):
        registrar_no_historico(usuario, {"id": uuid.uuid4().hex[:12], "titulo": dados["titulo"], "tipo": "quiz",
                                         "total": dados["total"], "link": dados["link"], "arquivo": dados["arquivo"],
                                         "criado_em": time.time(), "exemplo": True})

    def marcar(usuarios):
        c = usuarios.get(usuario)
        if not c:
            return False
        c.setdefault("exemplo_em", time.time())
        return c
    try:
        alterar_usuarios(marcar)
    except Exception:
        log.exception("Falha ao marcar exemplo de %s", usuario)
    return jsonify(link=dados["link"], total=dados["total"], exemplo=True)


# --------------------------------------------------------------------------- #
# Fase 2 - quiz antes do cadastro (/experimentar): a pessoa envia o material sem
# conta, responde 3 questões e cria a conta para salvar o quiz e ver o resto.
# O evento Lead do pixel continua no cadastro.
# --------------------------------------------------------------------------- #
EXPERIMENTAR = {
    "pais": {"titulo": "Tire uma foto do caderno e veja o quiz em 1 minuto", "botao": "📸 Tirar foto do caderno",
             "secundario": "Usar uma lição de exemplo", "salvar": "Salvar meu quiz", "palavra": "quiz", "itens": "perguntas"},
    "concursos": {"titulo": "Envie seu PDF e veja as questões em 1 minuto", "botao": "📄 Enviar meu PDF",
                  "secundario": "Usar uma apostila de exemplo", "salvar": "Salvar meu simulado", "palavra": "simulado", "itens": "questões"},
}
LIMITE_EXPERIMENTOS_IP_DIA = 3
_experimentos_ip = {}


@app.get("/experimentar")
def experimentar():
    publico = request.args.get("p") if request.args.get("p") in EXPERIMENTAR else "concursos"
    if session.get("usuario"):
        return redirect(url_for("comecar", p=publico))
    return render_template("experimentar.html", css_inline=True, publico=publico, t=COMECAR[publico], e=EXPERIMENTAR[publico],
                           cota=TESTE_GRATIS_QUIZZES, horas=TESTE_GRATIS_HORAS,
                           max_arquivos=MAX_ARQUIVOS, max_imagens=MAX_IMAGENS, max_mb=MAX_TOTAL_MB)


@app.post("/api/experimentar")
def api_experimentar():
    """Gera o quiz sem conta (1 por aparelho por dia; o exemplo é livre) e devolve as 3 primeiras questões."""
    publico = request.form.get("p") if request.form.get("p") in EXPERIMENTAR else "concursos"
    exemplo = request.form.get("exemplo") == "1"
    agora, ip = time.time(), ip_cliente()
    if exemplo:
        try:
            dados = quiz_de_exemplo(publico)
        except Exception:
            log.exception("Falha no exemplo sem conta (%s)", publico)
            return jsonify(erro="Não foi possível abrir o exemplo agora. Tente de novo em instantes."), 502
        itens, titulo = dados["itens"], dados["titulo"]
    else:
        if agora - (session.get("exp_em") or 0) < DIA:
            return jsonify(erro="Você já gerou um quiz grátis hoje neste aparelho. Crie a sua conta grátis para continuar.",
                           cadastrar=True), 429
        with _trava_contadores:
            recentes = [t for t in _experimentos_ip.get(ip, []) if agora - t < DIA]
            _experimentos_ip[ip] = recentes
            if len(recentes) >= LIMITE_EXPERIMENTOS_IP_DIA:
                return jsonify(erro="Limite de testes sem conta atingido nesta rede. Crie a sua conta grátis para continuar.",
                               cadastrar=True), 429
        arquivos = [a for a in request.files.getlist("arquivos") if a and a.filename]
        material, prefixo, tema = (None, "", None) if arquivos else material_sem_arquivo(request.form)
    if not arquivos and request.form.get("material_seminario"):
        do_seminario = material_seminario(request.form["material_seminario"], usuario)
        if not do_seminario:
            return jsonify(erro="O material do Seminário Canaã expirou. Abra o Quizzify de novo pela plataforma."), 400
        material, prefixo, tema = do_seminario["texto"], "", None
        if not arquivos and not material:
            return jsonify(erro="Envie um arquivo ou foto, ou digite um tema."), 400
        if len(arquivos) > limite_arquivos(arquivos):
            return jsonify(erro=MSG_LIMITE_ARQUIVOS), 400
        if any(extensao(a.filename) not in EXTENSOES_DOC | EXTENSOES_IMG and not (a.mimetype or "").startswith("image/")
               for a in arquivos):
            return jsonify(erro="Formato não suportado. Use foto, PDF, Word ou PowerPoint."), 400
        with vaga_geracao() as tem_vaga:
            if not tem_vaga:
                return jsonify(erro="Muitas pessoas gerando quizzes agora. Tente de novo em 1 minuto."), 503
            if arquivos:
                try:
                    texto, partes = preparar_conteudo(arquivos)
                except Exception:
                    log.exception("Falha na extração (sem conta)")
                    return jsonify(erro="Não foi possível ler um dos arquivos. Verifique se não está corrompido."), 422
                if not texto and not partes:
                    return jsonify(erro="Não encontrei texto nos arquivos enviados."), 422
            else:
                texto, partes = material, []
            try:
                itens = normalizar_quiz(chamar_gemini(prompt_para(PROMPT_QUIZ.format(n=10), prefixo), texto, partes), 10)
            except Exception:
                log.exception("Falha na geração com IA (sem conta)")
                return jsonify(erro="A IA não conseguiu gerar o conteúdo. Tente novamente."), 502
        if not itens:
            return jsonify(erro="A IA devolveu um resultado vazio. Tente novamente."), 502
        titulo = tema[:120] if tema else COMECAR[publico]["titulo_quiz"]
        session["exp_em"] = agora
        with _trava_contadores:
            _experimentos_ip.setdefault(ip, []).append(agora)
    exp_id = uuid.uuid4().hex
    try:
        gravar_json_versionado(f"experimentos/{exp_id}.json", {"itens": itens, "titulo": titulo, "publico": publico,
                                                               "exemplo": exemplo, "criado_em": agora}, 0)
    except Exception:
        log.exception("Falha ao guardar experimento")
        return jsonify(erro="Não foi possível guardar o quiz agora. Tente novamente."), 503
    session["experimento"] = exp_id
    try:
        somar_metricas(origem_atual(), testes=1)
    except Exception:
        pass
    return jsonify(id=exp_id, titulo=titulo, total=len(itens), exemplo=exemplo, previa=itens[:3])


def salvar_experimento(nome, exp_id):
    """Depois do cadastro: publica o quiz feito sem conta, põe no histórico e conta como o 1º do teste
    (o exemplo não conta). Devolve o item do histórico ou None."""
    if not exp_id or not re.fullmatch(r"[0-9a-f]{32}", exp_id):
        return None
    caminho = f"experimentos/{exp_id}.json"
    dados, geracao = ler_json_versionado(caminho)
    if not dados or dados.get("usado_por"):
        return None
    dados["usado_por"] = nome
    try:
        gravar_json_versionado(caminho, dados, geracao)
    except Exception:
        return None                                   # já salvo por outra requisição
    html = render_template("quiz.html", titulo=dados["titulo"], professor="", itens=dados["itens"],
                           divulgacao_js=f"{URL_APP}/divulgacao.js?tipo=quiz")
    link, arquivo = publicar_firebase(html, "quiz")
    item = {"id": uuid.uuid4().hex[:12], "titulo": dados["titulo"], "tipo": "quiz", "total": len(dados["itens"]),
            "link": link, "arquivo": arquivo, "criado_em": time.time(), "exemplo": bool(dados.get("exemplo")),
            "sem_conta": True}
    registrar_no_historico(nome, item)

    def contar(usuarios):
        c = usuarios.get(nome)
        if not c:
            return False
        c["experimentou_sem_conta"] = True
        if dados.get("exemplo"):
            c.setdefault("exemplo_em", time.time())
        else:
            c["teste_usados"] = c.get("teste_usados", 0) + 1
            c.setdefault("primeiro_quiz_em", time.time())
        return c
    c = alterar_usuarios(contar)
    if c:
        session["teste_usados"] = c.get("teste_usados", 0)
    return item


@app.get("/salvo")
@login_obrigatorio
def quiz_salvo():
    item = _item_do_usuario(request.args.get("i", "")) if request.args.get("i") else None
    if not item:
        return redirect(url_for("comecar"))
    conta = carregar_usuarios().get(session["usuario"]) or {}
    cota = conta.get("teste_cota")
    restam = max(0, cota - (conta.get("teste_usados") or 0)) if cota is not None and conta.get("expira_em") else None
    publico = publico_da_conta(conta)
    return render_template("salvo.html", item=item, restam=restam, publico=publico, t=COMECAR[publico],
                           horas=conta.get("teste_horas") or TESTE_GRATIS_HORAS)


# ---- link mágico (entra sem senha, a partir dos e-mails) ----
def _assinador_acesso():
    return URLSafeTimedSerializer(app.secret_key, salt="acesso-email")


def link_magico(nome, destino="comecar"):
    return f"{URL_APP}/acesso/{_assinador_acesso().dumps({'u': nome, 'd': destino})}"


@app.get("/acesso/<token>")
def acesso_email(token):
    try:
        dados = _assinador_acesso().loads(token, max_age=7 * DIA)
    except (BadSignature, SignatureExpired):
        flash("Este link expirou. Entre com o seu e-mail e senha.", "erro")
        return redirect(url_for("login"))
    nome = dados.get("u")
    conta = carregar_usuarios().get(nome)
    if not conta:
        return redirect(url_for("login"))
    entrar_na_sessao(nome, conta)
    destino = dados.get("d") if dados.get("d") in ("comecar", "assinatura", "index") else "comecar"
    return redirect(url_for(destino))


# ---- e-mails de ativação: 15 min, 24 h e 6 h antes do fim, só para quem não criou quiz ----
ATIVACAO_PASSOS = ("15m", "24h", "final")


def ainda_sem_quiz(conta):
    return not conta.get("primeiro_quiz_em") and not (conta.get("teste_usados") or 0)


def etapa_ativacao(conta, agora):
    """Qual e-mail de ativação mandar agora (ou None)."""
    expira, criado = conta.get("expira_em") or 0, conta.get("criado_em") or 0
    if (conta.get("admin") or conta.get("teste_cota") is None or not expira or expira <= agora
            or not ainda_sem_quiz(conta) or (conta.get("pago_ate") or 0) > agora):
        return None
    enviados = conta.get("ativacao_enviados") or []
    final = f"final:{int(expira)}"
    if expira - agora <= 6 * 3600:
        return final if final not in enviados else None
    if criado and criado + DIA <= agora < criado + 36 * 3600 and "24h" not in enviados:
        return "24h"
    if criado and criado + 15 * 60 <= agora < criado + 12 * 3600 and "15m" not in enviados and "24h" not in enviados:
        return "15m"
    return None


def email_ativacao(etapa, nome, conta):
    publico = publico_da_conta(conta)
    pais = publico == "pais"
    agora = time.time()
    restam = max(0, (conta.get("teste_cota") or TESTE_GRATIS_QUIZZES) - (conta.get("teste_usados") or 0))
    horas = conta.get("teste_horas") or TESTE_GRATIS_HORAS
    faltam_h = max(1, round(((conta.get("expira_em") or agora) - agora) / 3600))
    p = 'style="font-size:15px;line-height:1.55;margin:0 0 12px"'
    link = link_magico(nome)
    entrar = (f'<p style="font-size:13px;color:#64748b">O botão já entra na sua conta. Se pedir senha, use <b>{nome}</b> '
              f'e a senha que você criou (ou <a href="{URL_APP}/esqueci-senha" style="color:#64748b">crie uma nova</a>).</p>')
    if etapa == "15m":
        if pais:
            assunto, titulo, botao = "Seu primeiro quiz leva 1 minuto", "Sua conta no Quizzify está pronta", "Criar o primeiro quiz"
            corpo = ["Agora falta só o mais legal: ver o caderno do seu filho virar quiz.", "É assim:",
                     "<ol style='font-size:15px;line-height:1.6'><li>Abra o caderno na matéria da próxima prova.</li>"
                     "<li>Tire uma foto da página.</li><li>Em 1 minuto, o quiz fica pronto, com correção e explicação de cada resposta.</li></ol>"]
        else:
            assunto, titulo, botao = "Seu primeiro simulado leva 1 minuto", "Sua conta no Quizzify está pronta", "Criar meu primeiro simulado"
            corpo = ["O próximo passo é transformar o seu material em questões.",
                     "<ol style='font-size:15px;line-height:1.6'><li>Escolha o PDF da apostila, um resumo ou a foto do caderno.</li>"
                     "<li>Envie no Quizzify.</li><li>Em 1 minuto, as questões ficam prontas, com gabarito comentado.</li></ol>"]
        rodape = f"Você tem {restam} quizzes grátis por {duracao(horas)}. Sem cartão."
    elif etapa == "24h":
        if pais:
            assunto, titulo, botao = "Seu filho tem prova esta semana?", "Uma foto do caderno vira treino para hoje à noite", "Tirar a foto e criar o quiz"
            corpo = ["Reler o caderno dá a sensação de que a matéria entrou. Mas é respondendo perguntas que ela fica.",
                     "Se o seu filho tem prova nos próximos dias, uma foto da matéria já basta. O Quizzify monta as perguntas e explica cada erro.",
                     "Sem o caderno por perto? Dá para testar com uma lição de exemplo no mesmo botão."]
        else:
            assunto, titulo, botao = "Quantas questões você resolveu hoje?", "Seu material pode virar treino em 1 minuto", "Criar meu simulado agora"
            corpo = ["Ler o resumo de novo parece revisão, mas o que fixa é responder questões e entender cada erro.",
                     "Pegue o assunto que você estudou ontem e envie no Quizzify. Em 1 minuto você tem questões no estilo da prova, com gabarito comentado.",
                     "Sem material à mão? Dá para testar com uma apostila de exemplo no mesmo botão."]
        rodape = f"Seu teste ainda tem {restam} quizzes e termina em {faltam_h} horas."
    else:
        palavra = "quizzes" if pais else "simulados"
        assunto = f"Seus {restam} {palavra} grátis acabam hoje"
        titulo = "Seu teste do Quizzify termina hoje"
        botao = f"Usar meus {palavra} grátis"
        corpo = [f"Seu teste termina hoje e os {restam} quizzes grátis ainda não foram usados.",
                 "Leva 1 minuto: uma foto do caderno e o quiz fica pronto, com correção." if pais else
                 "Envie um PDF ou uma foto do material e veja as questões prontas em 1 minuto."]
        rodape = "Depois do teste, você só assina se gostar."
    miolo = "".join(c if c.startswith("<") else f"<p {p}>{c}</p>" for c in ["Olá!"] + corpo)
    depois = f"<p {p}>{rodape}</p>"
    texto_extra = ""
    if etapa.startswith("final"):
        o = oferta_anual()
        depois += (f'<div style="border:2px solid #5920AB;border-radius:12px;padding:14px;margin:8px 0 16px">'
                   f'<p style="margin:0;font-size:14px;color:#5920AB;font-weight:bold">⭐ Plano anual</p>'
                   f'<p style="margin:4px 0 0;font-size:18px;font-weight:800">{o["frase"]}</p>'
                   f'<p style="margin:6px 0 0;font-size:13px;color:#64748b">ou mensal: {o["mensal"]}/mês · 7 dias de garantia</p></div>')
        texto_extra = f"\n\nPlano anual: {o['frase']}. Ou mensal: {o['mensal']}/mês. 7 dias de garantia."
    depois += entrar + f"<p {p}>Equipe Quizzify</p>"
    texto = "Olá!\n\n" + "\n\n".join(re.sub(r"<[^>]+>", " ", c).strip() for c in corpo) + f"\n\n{rodape}{texto_extra}\n\nEquipe Quizzify"
    return montar_email(assunto, titulo, miolo, botao, link, texto, depois)


def enviar_ativacao(nome, etapa=None):
    """Envia o e-mail de ativação devido para a conta (uma vez por etapa). Devolve a etapa enviada."""
    usuarios = carregar_usuarios()
    conta = usuarios.get(nome) or {}
    etapa = etapa or etapa_ativacao(conta, time.time())
    destino = email_da_conta(nome, conta)
    if not etapa or not destino:
        return None
    enviar_email(destino, *email_ativacao(etapa, nome, conta), tag=f"ativacao-{etapa.split(':')[0]}")

    def marcar(usuarios):
        c = usuarios.get(nome)
        if not c:
            return False
        c["ativacao_enviados"] = ((c.get("ativacao_enviados") or []) + [etapa])[-10:]
        return c
    alterar_usuarios(marcar)
    return etapa


def agendar_ativacao_15m(nome):
    """Dispara o 1º e-mail 15 minutos depois do cadastro (a tarefa a cada 10 min cobre reinícios do servidor)."""
    if not os.environ.get("BREVO_API_KEY") or not EMAIL_REMETENTE:
        return
    def tarefa():
        try:
            conta = carregar_usuarios().get(nome) or {}
            if etapa_ativacao(conta, time.time()) == "15m":
                enviar_ativacao(nome, "15m")
        except Exception:
            log.exception("Falha no e-mail de ativação de 15 min para %s", nome)
    t = threading.Timer(15 * 60 + 5, tarefa)
    t.daemon = True
    t.start()


@app.route("/tarefas/ativacao", methods=["GET", "POST"])
def tarefa_ativacao():
    """Chamar a cada 10 minutos (cron-job.org): e-mails de ativação de quem ainda não criou quiz."""
    token = os.environ.get("LEMBRETES_TOKEN", "")
    if not token:
        return jsonify(erro="LEMBRETES_TOKEN não configurado"), 503
    if not hmac.compare_digest(request.args.get("token", ""), token):
        abort(403)
    if not os.environ.get("BREVO_API_KEY") or not EMAIL_REMETENTE:
        return jsonify(erro="BREVO_API_KEY ou EMAIL_REMETENTE não configurados"), 503
    if (teste := request.args.get("teste", "").strip()):          # ?teste=email&tipo=15m|24h|final&p=pais|concursos
        tipo = request.args.get("tipo", "15m")
        exemplo = {"publico": request.args.get("p", "concursos"), "teste_cota": TESTE_GRATIS_QUIZZES, "teste_usados": 0,
                   "teste_horas": TESTE_GRATIS_HORAS, "expira_em": time.time() + (5 if tipo == "final" else 24) * 3600}
        ok = enviar_email(teste, *email_ativacao("final:0" if tipo == "final" else tipo, teste, exemplo), tag="ativacao-teste")
        return jsonify(enviado_para=teste, ok=ok)
    agora, enviados, falhas = time.time(), {}, 0
    for nome, conta in carregar_usuarios().items():
        etapa = etapa_ativacao(conta, agora)
        if not etapa or not email_da_conta(nome, conta):
            continue
        try:
            enviar_ativacao(nome, etapa)
            chave = etapa.split(":")[0]
            enviados[chave] = enviados.get(chave, 0) + 1
        except Exception:
            log.exception("Falha no e-mail de ativação (%s) para %s", etapa, nome)
            falhas += 1
    return jsonify(enviados=enviados, falhas=falhas)


# ---- /admin: lista de contatos em planilha (CSV) ----
def _status_conta(c, agora):
    if c.get("admin"):
        return "admin"
    if (c.get("pago_ate") or 0) > agora:
        return "assinante ativo"
    if c.get("cancelado_em"):
        return "cancelou"
    if c.get("pago_ate"):
        return "assinatura vencida"
    if c.get("expira_em"):
        return "em teste" if c["expira_em"] > agora else "teste expirado"
    if c.get("teste_acabou_em"):
        return "teste acabou sem assinar"
    return "sem assinatura"


@app.get("/admin/contatos.csv")
@admin_obrigatorio
def exportar_contatos():
    """Planilha de contatos. ?formato=meta gera o arquivo para público personalizado da Meta
    (e-mail de todos; telefone só de quem autorizou ofertas)."""
    import csv
    agora, usuarios = time.time(), carregar_usuarios()
    buf = io.StringIO()
    meta = request.args.get("formato") == "meta"
    escritor = csv.writer(buf, delimiter="," if meta else ";")      # ";" abre em colunas no Excel em português
    data = lambda ts: datetime.fromtimestamp(ts, FUSO_BRASIL).strftime("%d/%m/%Y %H:%M") if ts else ""
    if meta:
        escritor.writerow(["email", "phone", "country"])
    else:
        escritor.writerow(["email", "cadastro", "origem", "publico", "status", "plano", "assinou_em", "cancelou_em",
                           "primeiro_quiz_em", "quizzes_do_teste", "whatsapp", "autorizou_avisos_teste", "autorizou_ofertas"])
    for nome, c in sorted(usuarios.items(), key=lambda x: x[1].get("criado_em") or 0, reverse=True):
        if c.get("admin"):
            continue
        email = email_da_conta(nome, c) or ""
        zap = c.get("whatsapp") or ""
        if meta:
            if email or (zap and c.get("ofertas_consentimento_em")):
                escritor.writerow([email, ("+" + zap) if zap and c.get("ofertas_consentimento_em") else "", "BR"])
            continue
        escritor.writerow([email, data(c.get("criado_em")), c.get("origem") or "", c.get("publico") or "",
                           _status_conta(c, agora), c.get("plano") or "", data(c.get("assinado_em")),
                           data(c.get("cancelado_em")), data(c.get("primeiro_quiz_em")),
                           c.get("teste_usados") if c.get("teste_cota") is not None else "",
                           ("+" + zap) if zap else "", "sim" if c.get("whatsapp_consentimento_em") else "",
                           "sim" if c.get("ofertas_consentimento_em") else ""])
    nome_arquivo = f"quizzify-{'publico-meta' if meta else 'contatos'}-{datetime.now(FUSO_BRASIL):%Y-%m-%d}.csv"
    return Response("\ufeff" + buf.getvalue(), mimetype="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{nome_arquivo}"'})


# ---- /admin: ativação em 24 h por origem ----
ORIGENS_ATIVACAO = ("anuncio-pais", "anuncio-concursos", "instagram", "direto")


def preencher_primeiro_quiz(usuarios):
    """Contas antigas (antes desta versão) sem a data do 1º quiz: busca no histórico, uma vez."""
    achados = {}
    for nome, c in usuarios.items():
        if c.get("primeiro_quiz_em") or c.get("primeiro_quiz_verificado") or not c.get("teste_usados"):
            continue
        try:
            datas = [i.get("criado_em") for i in listar_historico(nome) if i.get("criado_em") and not i.get("exemplo")]
        except Exception:
            continue
        achados[nome] = min(datas) if datas else None
    if not achados:
        return

    def gravar(usuarios_):
        for nome, quando in achados.items():
            c = usuarios_.get(nome)
            if c:
                c["primeiro_quiz_verificado"] = True
                if quando and not c.get("primeiro_quiz_em"):
                    c["primeiro_quiz_em"] = quando
        return True
    try:
        alterar_usuarios(gravar)
        for nome, quando in achados.items():
            usuarios[nome]["primeiro_quiz_verificado"] = True
            if quando:
                usuarios[nome].setdefault("primeiro_quiz_em", quando)
    except Exception:
        log.exception("Falha ao preencher datas do primeiro quiz")


def resumo_ativacao(usuarios):
    """Cadastros do teste grátis por origem: quantos criaram o 1º quiz em até 24 h."""
    linhas = {o: {"cadastros": 0, "ativ24": 0, "ativou": 0, "exemplo": 0, "sem_conta": 0} for o in ORIGENS_ATIVACAO + ("outras",)}
    for c in usuarios.values():
        if not c.get("teste_site") or c.get("admin"):
            continue
        o = c.get("origem") if c.get("origem") in ORIGENS_ATIVACAO else "outras"
        l = linhas[o]
        l["cadastros"] += 1
        primeiro, criado = c.get("primeiro_quiz_em"), c.get("criado_em")
        if primeiro or c.get("teste_usados"):
            l["ativou"] += 1
        if primeiro and criado and primeiro - criado <= DIA:
            l["ativ24"] += 1
        if c.get("exemplo_em"):
            l["exemplo"] += 1
        if c.get("experimentou_sem_conta"):
            l["sem_conta"] += 1
    total = {k: sum(l[k] for l in linhas.values()) for k in ("cadastros", "ativ24", "ativou", "exemplo", "sem_conta")}
    return {"linhas": linhas, "total": total}


@app.errorhandler(RequestEntityTooLarge)
def arquivo_grande(_):
    return jsonify(erro=f"O tamanho total dos arquivos excede {MAX_TOTAL_MB} MB."), 413


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=True)
