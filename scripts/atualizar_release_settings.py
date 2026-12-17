#!/usr/bin/env python3
"""Atualiza public.app_release_settings a partir da faixa de producao da Play Store.

Segredos (variaveis de ambiente, vindas dos secrets do GitHub Actions):
  GOOGLE_PLAY_SERVICE_ACCOUNT_JSON  JSON da conta de servico do Google Cloud
  SUPABASE_URL                      ex.: https://<projeto>.supabase.co
  SUPABASE_SERVICE_ROLE_KEY         chave service_role (nunca expor no site/app)

Sem dependencias externas: usa apenas a biblioteca padrao do Python.
Nao imprime segredos. Atualiza somente se o build da loja for maior
que o registrado; nunca reduz a versao.
"""
import base64
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

PACKAGE = "br.com.rcayret.controlefrota"
TRACK = "production"
SCOPE = "https://www.googleapis.com/auth/androidpublisher"


def fail(msg):
    print(f"ERRO: {msg}", file=sys.stderr)
    sys.exit(1)


def http_json(url, method="GET", headers=None, body=None, form=False):
    data = None
    headers = dict(headers or {})
    if body is not None:
        if form:
            data = urllib.parse.urlencode(body).encode()
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        else:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode()
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")[:500]
        fail(f"HTTP {e.code} em {url.split('?')[0]}: {detail}")
    except urllib.error.URLError as e:
        fail(f"Falha de rede em {url.split('?')[0]}: {e.reason}")


def b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def google_access_token(sa):
    """Troca o JWT da conta de servico por um access token OAuth2."""
    now = int(time.time())
    header = {"alg": "RS256", "typ": "JWT"}
    claims = {
        "iss": sa["client_email"],
        "scope": SCOPE,
        "aud": "https://oauth2.googleapis.com/token",
        "iat": now,
        "exp": now + 3600,
    }
    signing_input = f"{b64url(json.dumps(header).encode())}.{b64url(json.dumps(claims).encode())}"
    signature = sign_rs256(signing_input.encode(), sa["private_key"])
    jwt = f"{signing_input}.{b64url(signature)}"
    resp = http_json(
        "https://oauth2.googleapis.com/token",
        method="POST",
        body={
            "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
            "assertion": jwt,
        },
        form=True,
    )
    token = resp.get("access_token")
    if not token:
        fail("Google nao retornou access_token.")
    return token


def sign_rs256(message: bytes, private_key_pem: str) -> bytes:
    """Assina com RS256 usando openssl (disponivel no runner do GitHub)."""
    import subprocess
    import tempfile

    with tempfile.NamedTemporaryFile("w", suffix=".pem", delete=False) as f:
        f.write(private_key_pem)
        key_path = f.name
    try:
        proc = subprocess.run(
            ["openssl", "dgst", "-sha256", "-sign", key_path],
            input=message,
            capture_output=True,
            timeout=30,
        )
    finally:
        os.unlink(key_path)
    if proc.returncode != 0:
        fail("Falha ao assinar o JWT com openssl.")
    return proc.stdout


def extract_version(release_name):
    """Extrai a versao (ex.: 1.0.12) do nome da release.

    O Play Console pode nomear a release como "1.0.12", "1.0.12 (18)" ou
    "18 (1.0.12)"; o nome cru nao pode ir para latest_version. Sem um
    numero de versao reconhecivel, retorna vazio e o chamador falha com
    orientacao, em vez de gravar lixo no Supabase.
    """
    match = re.search(r"\d+\.\d+(?:\.\d+)?(?:[-+][0-9A-Za-z.-]+)?", release_name or "")
    return match.group(0) if match else ""


def play_production_release(token):
    """Le a faixa de producao via edits (somente leitura; edit e descartado)."""
    base = f"https://androidpublisher.googleapis.com/androidpublisher/v3/applications/{PACKAGE}"
    auth = {"Authorization": f"Bearer {token}"}
    edit = http_json(f"{base}/edits", method="POST", headers=auth, body={})
    edit_id = edit.get("id")
    if not edit_id:
        fail("Play API nao retornou id de edit.")
    try:
        track = http_json(f"{base}/edits/{edit_id}/tracks/{TRACK}", headers=auth)
    finally:
        # Descarta o edit: nada e publicado nem alterado na loja.
        try:
            req = urllib.request.Request(
                f"{base}/edits/{edit_id}", method="DELETE", headers=auth
            )
            urllib.request.urlopen(req, timeout=30).read()
        except Exception:
            pass
    releases = track.get("releases") or []
    # Prefere release completa (status completed); senao, a de maior build.
    best = None
    for rel in releases:
        codes = [int(c) for c in rel.get("versionCodes") or []]
        if not codes:
            continue
        candidate = {
            "build": max(codes),
            "version": extract_version(rel.get("name")),
            "status": rel.get("status"),
        }
        if candidate["status"] == "completed":
            if best is None or candidate["build"] > best["build"]:
                best = candidate
    if best is None:
        fail("Nenhuma release completa encontrada na faixa de producao.")
    if not best["version"]:
        fail(
            "Nao reconheci a versao no nome da release de producao. "
            "No Play Console, renomeie a release para a versao (ex.: 1.0.12) "
            "e rode o workflow de novo."
        )
    return best


def supabase_headers(key):
    headers = {
        "apikey": key,
        "Content-Type": "application/json",
    }
    # Chave legada service_role e um JWT e tambem vai como Bearer.
    # Chave nova sb_secret_... nao e JWT: enviada como Bearer, a
    # plataforma tenta parsear e rejeita com "Invalid JWT"; ela vai
    # somente no header apikey.
    if not key.startswith("sb_"):
        headers["Authorization"] = f"Bearer {key}"
    return headers


def main():
    sa_raw = os.environ.get("GOOGLE_PLAY_SERVICE_ACCOUNT_JSON", "").strip()
    supabase_url = os.environ.get("SUPABASE_URL", "").strip().rstrip("/")
    if supabase_url.endswith("/rest/v1"):
        supabase_url = supabase_url[: -len("/rest/v1")]
    service_key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "").strip()
    if not sa_raw or not supabase_url or not service_key:
        fail("Faltam variaveis: GOOGLE_PLAY_SERVICE_ACCOUNT_JSON, SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY.")
    try:
        sa = json.loads(sa_raw)
    except json.JSONDecodeError:
        fail("GOOGLE_PLAY_SERVICE_ACCOUNT_JSON nao e um JSON valido.")

    token = google_access_token(sa)
    release = play_production_release(token)
    print(f"Play Store (producao): versao {release['version']} build {release['build']}")

    rows = http_json(
        f"{supabase_url}/rest/v1/app_release_settings?id=eq.1"
        "&select=latest_version,latest_build",
        headers=supabase_headers(service_key),
    )
    if not rows:
        fail("app_release_settings id=1 nao encontrado.")
    current_build = int(rows[0]["latest_build"])
    print(f"Supabase atual: versao {rows[0]['latest_version']} build {current_build}")

    if release["build"] <= current_build:
        print("Nada a fazer: a loja nao esta a frente do registro atual.")
        return

    headers = supabase_headers(service_key)
    headers["Prefer"] = "return=representation"
    updated = http_json(
        f"{supabase_url}/rest/v1/app_release_settings?id=eq.1",
        method="PATCH",
        headers=headers,
        body={
            "latest_version": release["version"],
            "latest_build": release["build"],
            "distribution_channel": "google_play",
            "play_store_url": f"https://play.google.com/store/apps/details?id={PACKAGE}",
            "force_update": False,
        },
    )
    if not updated:
        fail("PATCH no Supabase nao retornou linhas atualizadas.")
    print(
        f"Atualizado: latest_version={release['version']} "
        f"latest_build={release['build']}"
    )


if __name__ == "__main__":
    main()
