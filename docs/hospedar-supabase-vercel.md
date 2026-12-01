# Hospedar o Ditto no Supabase e na Vercel

Passo a passo para publicar o painel e a API na Vercel, com o banco e os arquivos no Supabase. Os comandos são para Windows (PowerShell). Plataformas conferidas em 01/12/2026.

> **Supabase e Vercel não bastam sozinhos.** O Ditto tem um terceiro processo, o **worker** (`python -m app.worker`), que fica ligado o tempo todo, consulta a fila e mantém a conexão com a extensão do Chrome. Ele não cabe em uma função da Vercel nem do Supabase. Sem ele, o painel abre, mas nenhuma tarefa anda. Ele roda no seu computador (de graça, só para você) ou em um servidor de containers ([passo 7](#7-worker)).

| Parte do Ditto | Onde fica |
|---|---|
| Painel (React) | Vercel, projeto `ditto-painel` |
| API (FastAPI) | Vercel, projeto `ditto-api` |
| Banco PostgreSQL | Supabase |
| Arquivos (downloads, telas, fotos) | Supabase Storage |
| Worker | Seu computador ou um servidor de containers |

```mermaid
flowchart LR
  P[Painel<br/>Vercel] -->|HTTPS| A[API<br/>Vercel]
  X[Extensão<br/>no Chrome] -->|HTTPS: gravação| A
  X <-->|WebSocket| W[Worker]
  A --> DB[(Supabase<br/>Postgres)]
  A --> S[(Supabase<br/>Storage)]
  W --> DB
  W --> S
```

`ditto-api` e `ditto-painel` são nomes de exemplo. Se já estiverem em uso na Vercel, escolha outros e troque em todos os lugares.

---

## 0. Antes de começar

- Contas no [Supabase](https://supabase.com), na [Vercel](https://vercel.com) e no GitHub, com o repositório do Ditto.
- No computador: o ambiente local já funcionando (veja [Rodando localmente](../README.md#-rodando-localmente)).
- O código mais novo precisa estar na branch que a Vercel publica (por padrão, `main`).
- Opcionais: chave da IA (Groq), Brevo (e-mail) e Client ID do Google.

> **Cadastro por e-mail depende do Brevo.** Em produção, a conta só é criada se o código de confirmação for enviado. Sem Brevo funcionando, só entra quem usar o Google.

---

## 1. Supabase: projeto e banco

1. **New project**. Em *Region*, escolha **South America (São Paulo)**: confira que não ficou em outra região. Gere uma senha longa para o banco e guarde.
2. Na mesma tela, em *Data access*: deixe **Enable Data API** desmarcado e **marque** *Enable RLS on new tables automatically*. Se aparecer *Automatically expose new tables*, deixe desmarcado.
3. Se a Data API tiver ficado ligada, desligue em **Integrations → Data API**. O Ditto fala direto com o Postgres e não usa essa API. Ligada e mal configurada, ela deixaria as tabelas acessíveis pela internet.
4. Em **Database → Settings → Connection pooling** (menu do banco, não *Project Settings*), aumente o *Pool size* de 15 para **25**. A API e o worker dividem essas conexões.
5. No topo do projeto, clique em **Connect → Direct (Connection string)**, troque o *Connection method* para **Session pooler** e copie o endereço (`...pooler.supabase.com:5432`).
6. Ajuste o endereço para o formato do Ditto: troque o começo para `postgresql+psycopg://` e acrescente `?sslmode=require` no fim.

```
postgresql+psycopg://postgres.SEU_REF:SENHA@SEU_HOST.pooler.supabase.com:5432/postgres?sslmode=require
```

Se a senha tiver `@ : / # ?` ou `%`, codifique antes:

```powershell
python -c "import getpass, urllib.parse; print(urllib.parse.quote(getpass.getpass('Senha: '), safe=''))"
```

Use o **Session pooler** (porta 5432). A conexão direta só funciona com IPv6 no plano grátis, e o *Transaction pooler* (6543) quebra o Ditto sem uma mudança no código (veja [Problemas comuns](#problemas-comuns)).

---

## 2. Segredos de produção

Gere chaves **novas**, diferentes das do seu `.env` local. Se você já tem um Ditto publicado com dados, leia antes [Se já existe um Ditto publicado](#se-já-existe-um-ditto-publicado).

```powershell
cd backend
.venv\Scripts\activate
python -c "import secrets; print(secrets.token_urlsafe(64))"                                  # JWT_SECRET
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"     # FERNET_KEYS
```

Guarde as duas em um cofre de senhas. **Perder a `FERNET_KEYS` torna ilegíveis as senhas de portais salvas.**

Crie o arquivo `backend/.env.producao` (o git e o Docker já ignoram esse nome):

```ini
ENVIRONMENT=production
DATABASE_URL=postgresql+psycopg://postgres.SEU_REF:SENHA@SEU_HOST.pooler.supabase.com:5432/postgres?sslmode=require
JWT_SECRET=cole-aqui
FERNET_KEYS=cole-aqui
PANEL_URL=https://ditto-painel.vercel.app
CORS_ORIGINS=["https://ditto-painel.vercel.app"]
S3_BUCKET=ditto-arquivos
S3_ENDPOINT_URL=https://SEU_REF.storage.supabase.co/storage/v1/s3
S3_REGION=sa-east-1
S3_ACCESS_KEY_ID=preencher-no-passo-4
S3_SECRET_ACCESS_KEY=preencher-no-passo-4
EXTENSION_RUNNER_PORT=8765
EXTENSION_RELAY_HOST=127.0.0.1
EXTENSION_ORIGINS=["chrome-extension://kgnecihkofjmeingdbebfimggnaompic"]
LLM_API_KEY=cole-aqui
LLM_MODEL=openai/gpt-oss-120b
GOOGLE_CLIENT_ID=cole-aqui
BREVO_API_KEY=cole-aqui
EMAIL_FROM=seu-remetente-verificado@exemplo.com
```

Regras do arquivo: sem aspas em volta dos valores, sem comentário no fim da linha e **sem linhas vazias depois do `=`**. Apague a linha do que não for usar. O que não estiver aqui é lido do seu `.env` local.

### Como usar o arquivo no terminal

Os passos 3, 4 e 7 pedem um terminal apontando para a produção. Dentro de `backend`, com o ambiente ativado:

```powershell
Get-Content .env.producao -Encoding utf8 |
  Where-Object { $_ -match '^[A-Z0-9_]+=' } |
  ForEach-Object { $nome, $valor = $_ -split '=', 2; Set-Item "Env:$nome" $valor }
```

> Esse terminal agora mexe no banco de verdade. Não rode testes nem a API local nele, e feche quando terminar.

---

## 3. Criar as tabelas

A Vercel não roda as migrações. Rode do seu computador, no terminal do passo 2:

```powershell
python -m alembic upgrade head
python -m alembic current       # deve mostrar a revisão mais nova, marcada com (head)
```

Depois, no Supabase, abra o **SQL Editor** e rode:

```sql
-- Segunda proteção: tranca todas as tabelas para as chaves públicas do Supabase
do $$
declare t record;
begin
  for t in select tablename from pg_tables where schemaname = 'public' loop
    execute format('alter table public.%I enable row level security', t.tablename);
  end loop;
end $$;

revoke all on all tables in schema public from anon, authenticated;
alter default privileges for role postgres in schema public
  revoke all on tables from anon, authenticated;

-- Conferência: todas as linhas precisam mostrar true
select tablename, rowsecurity from pg_tables where schemaname = 'public' order by 1;
```

O Ditto continua funcionando, porque entra como dono das tabelas. **Repita esse SQL sempre que uma migração criar tabela nova.**

---

## 4. Supabase Storage

A API e o worker ficam em máquinas diferentes, então os arquivos vão para um bucket.

1. **Storage → New bucket**: nome `ditto-arquivos`, com *Public bucket* **desligado**.
2. Nas configurações do Storage, na parte de **S3**: ligue a conexão pelo protocolo S3, copie o *Endpoint* e a *Region*, e crie uma **New access key**.
3. Preencha as quatro linhas `S3_*` no `.env.producao`.

> Essas chaves dão acesso total a todos os buckets e ignoram as regras de acesso do Supabase. Só podem ficar na API e no worker, nunca em variável `VITE_`.

No terminal em `backend`, carregue o `.env.producao` de novo (o comando do passo 2) e teste gravar, ler e apagar:

```powershell
python -c "from app.services import storage; storage.save_bytes('teste/ola.txt', b'funcionou'); print(b''.join(storage.open_for_read('teste/ola.txt'))); storage.delete_tree('teste')"
```

Resultado esperado: `b'funcionou'`.

---

## 5. API na Vercel

### 5.1. Dois arquivos novos no repositório

`backend/.vercelignore`

```gitignore
# Obrigatório: este pyproject.toml só configura lint e testes. Se a Vercel o enxergar, ignora o
# requirements.txt e não instala nenhuma dependência
pyproject.toml

.env*
.venv/
storage/
tests/
__pycache__/
```

`backend/vercel.json` (deixa a API em São Paulo, perto do banco)

```json
{
  "$schema": "https://openapi.vercel.sh/vercel.json",
  "regions": ["gru1"]
}
```

Faça o commit e o push dos dois.

### 5.2. Criar o projeto

1. **Add New → Project** e importe o repositório.
2. *Project Name*: `ditto-api`. *Root Directory*: **`backend`**. A Vercel reconhece o FastAPI em `app/main.py`; não precisa de comando de build.
3. Em *Environment Variables*, cadastre as variáveis abaixo **só para o ambiente Production** (assim um deploy de teste não mexe no banco de verdade).

| Variável | Valor |
|---|---|
| `ENVIRONMENT` | `production` |
| `DATABASE_URL` | O mesmo do `.env.producao` |
| `JWT_SECRET`, `FERNET_KEYS` | Os mesmos do `.env.producao` |
| `PANEL_URL` | `https://ditto-painel.vercel.app` |
| `CORS_ORIGINS` | `["https://ditto-painel.vercel.app"]` (sem barra no fim) |
| `S3_BUCKET`, `S3_ENDPOINT_URL`, `S3_REGION`, `S3_ACCESS_KEY_ID`, `S3_SECRET_ACCESS_KEY` | Os mesmos do `.env.producao` |
| `EXTENSION_RUNNER_PORT` | `8765`. A API não abre essa porta, mas sem a variável o "Criar com IA" é recusado |
| `LLM_API_KEY`, `LLM_MODEL` | Os mesmos do `.env.producao` |
| `GOOGLE_CLIENT_ID`, `BREVO_API_KEY`, `EMAIL_FROM` | Se for usar |
| `TRUSTED_PROXY_HOPS` | `1` (limite de tentativas por pessoa, e não pelo proxy) |
| `MAX_UPLOAD_BYTES` | `4194304` (a Vercel corta pedidos acima de 4,5 MB) |
| `MAX_BODY_BYTES` | `4400000` |

Não cadastre `EXTENSION_RELAY_HOST` na API.

4. **Deploy**. Depois abra:
   - `https://ditto-api.vercel.app/api/v1/health` → `{"status":"ok"}`
   - `https://ditto-api.vercel.app/api/v1/health/db` → `{"status":"ok","database":"connected"}`

O `/docs` responde 404 em produção. É o esperado.

---

## 6. Painel na Vercel

### 6.1. Arquivo novo

`frontend/vercel.json`. Troque `https://ditto-api.vercel.app` (aparece uma vez, no `connect-src`) pelo endereço da sua API, sem `/api/v1`.

```json
{
  "$schema": "https://openapi.vercel.sh/vercel.json",
  "framework": "vite",
  "installCommand": "dnf install -y zip && npm ci",
  "buildCommand": "npm run build && node scripts/empacotar-extensao.mjs ../extension .pacote && mkdir -p dist/downloads && cd .pacote && zip -qr ../dist/downloads/ditto-extensao.zip ditto-extensao",
  "outputDirectory": "dist",
  "rewrites": [{ "source": "/((?!assets/|downloads/).*)", "destination": "/index.html" }],
  "headers": [
    {
      "source": "/(.*)",
      "headers": [
        {
          "key": "Content-Security-Policy",
          "value": "default-src 'self'; script-src 'self' https://accounts.google.com/gsi/client; style-src 'self' 'unsafe-inline' https://fonts.googleapis.com https://accounts.google.com/gsi/style; font-src 'self' https://fonts.gstatic.com; img-src 'self' data: blob: https://*.googleusercontent.com; connect-src 'self' https://ditto-api.vercel.app https://accounts.google.com/gsi/; frame-src https://accounts.google.com/gsi/; object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'"
        },
        { "key": "X-Content-Type-Options", "value": "nosniff" },
        { "key": "X-Frame-Options", "value": "DENY" },
        { "key": "Referrer-Policy", "value": "strict-origin-when-cross-origin" },
        { "key": "Permissions-Policy", "value": "camera=(), microphone=(), geolocation=(), payment=(), usb=()" },
        { "key": "Strict-Transport-Security", "value": "max-age=31536000; includeSubDomains" }
      ]
    },
    {
      "source": "/assets/(.*)",
      "headers": [{ "key": "Cache-Control", "value": "public, max-age=31536000, immutable" }]
    },
    {
      "source": "/downloads/(.*)",
      "headers": [
        { "key": "Content-Disposition", "value": "attachment" },
        { "key": "Cache-Control", "value": "no-cache" }
      ]
    }
  ]
}
```

Ele repete os cabeçalhos de segurança do [nginx](../frontend/nginx-seguranca.conf) e monta o `.zip` da extensão já apontando para o seu Ditto. Faça o commit e o push.

### 6.2. Criar o projeto

1. **Add New → Project**, o mesmo repositório.
2. *Project Name*: `ditto-painel`. *Root Directory*: **`frontend`**.
3. Na seção do Root Directory, confirme que **Include source files outside of the Root Directory in the Build Step** está ligado (o build lê a pasta `extension/`).
4. Variáveis de ambiente (todas **públicas**: vão para o navegador):

| Variável | Valor |
|---|---|
| `VITE_API_URL` | `https://ditto-api.vercel.app/api/v1` |
| `PAINEL_URL` | `https://ditto-painel.vercel.app` |
| `VITE_RELE_URL` | Worker no seu PC: `ws://127.0.0.1:8765/extension`<br>Worker em servidor: `wss://worker.seudominio.com/extension` |
| `VITE_GOOGLE_CLIENT_ID` | O mesmo de `GOOGLE_CLIENT_ID`, se usar |

5. **Deploy**. Confira que o painel abre, que recarregar uma página interna não dá 404 e que `https://ditto-painel.vercel.app/downloads/ditto-extensao.zip` baixa um arquivo.

Se o endereço final do painel for diferente do planejado, corrija `PANEL_URL` e `CORS_ORIGINS` na API e `PAINEL_URL` no painel, e faça **Redeploy** dos dois. Mudança de variável só vale em um deploy novo.

---

## 7. Worker

Rode **um só** worker. Escolha uma opção.

### Opção A: no seu computador (grátis, só para você)

Funciona apenas para o Chrome **deste computador**, e só enquanto ele estiver ligado com o worker aberto. Antes, pare o worker local de desenvolvimento e o `docker compose` (usam a mesma porta).

Em um terminal novo, dentro de `backend`:

```powershell
.venv\Scripts\activate
Get-Content .env.producao -Encoding utf8 |
  Where-Object { $_ -match '^[A-Z0-9_]+=' } |
  ForEach-Object { $nome, $valor = $_ -split '=', 2; Set-Item "Env:$nome" $valor }
python -m app.worker
```

Deve aparecer `Worker no ar.` e `Esperando a extensão na porta 8765.` Deixe o terminal aberto.

### Opção B: em um servidor (para outras pessoas usarem)

Serve qualquer lugar que mantenha um container ligado o tempo todo e receba WebSocket com HTTPS: Railway, Fly.io, Render ou uma VPS.

| Ajuste | Valor |
|---|---|
| Imagem | [backend/Dockerfile](../backend/Dockerfile) |
| Comando | `python -m app.worker` (o padrão da imagem sobe a API) |
| Variáveis | As do `.env.producao`, com as três mudanças abaixo |
| `EXTENSION_RELAY_HOST` | `0.0.0.0` |
| `EXTENSION_RUNNER_PORT` | `8765`, ou a porta que o serviço exigir |
| `TRUSTED_PROXY_HOPS` | `1` |
| Endereço público | Um domínio HTTPS apontando para essa porta |
| Instâncias | 1, sem hibernar |
| Verificação de saúde | Nenhuma por HTTP: a porta só fala WebSocket em `/extension` |

Exemplo em uma VPS com Docker. Copie as variáveis para um arquivo `.env.worker` no servidor, já com as mudanças da tabela:

```bash
docker build -t ditto-backend ./backend
docker run -d --name ditto-worker --restart unless-stopped --stop-timeout 30 \
  --env-file .env.worker -p 127.0.0.1:8765:8765 ditto-backend python -m app.worker
```

E o [Caddy](https://caddyserver.com) na frente, que cuida do certificado:

```
worker.seudominio.com {
    reverse_proxy 127.0.0.1:8765
}
```

Depois, ajuste `VITE_RELE_URL` no painel para `wss://worker.seudominio.com/extension` e faça **Redeploy**.

---

## 8. Ligar os serviços externos e a extensão

1. **Google** (se usar): no Google Cloud Console, no Client ID, acrescente o endereço do painel em *Origens JavaScript autorizadas*.
2. **Brevo** (se usar): verifique o remetente e **desligue o bloqueio por IP autorizado** nas configurações de segurança. A Vercel não tem IP fixo, e o Brevo recusaria os envios.
3. **Extensão**: no painel, abra **Extensão**, baixe e carregue em `chrome://extensions`. Remova antes a cópia carregada da pasta `extension/`: as duas têm o mesmo ID.
4. Na página da conta, clique em **Ligar neste Chrome** e confirme. Confira se o e-mail mostrado é o da conta em que você está no painel.

---

## Conferência final

- [ ] `/api/v1/health` e `/api/v1/health/db` respondem `ok`
- [ ] Data API desligada e SQL do passo 3 mostrando `true` em tudo
- [ ] Cadastro ou login funciona
- [ ] A extensão aparece ligada, na conta certa
- [ ] Gravar uma tarefa, rodar e **baixar o arquivo gerado** (passa por API, worker e Storage)
- [ ] "Criar com IA" completa um pedido simples
- [ ] A [política de privacidade](../frontend/src/components/privacidade/secoesPolitica.jsx) cita os serviços em uso (hoje cita o Railway)

---

## Publicar uma versão nova

1. Se houver migração nova: terminal com `.env.producao`, `python -m alembic upgrade head`, e o SQL do passo 3.
2. Push na branch publicada: a Vercel atualiza API e painel sozinha.
3. Atualize e **reinicie o worker** (ele não recarrega sozinho).
4. Se a pasta `extension/` mudou, baixe de novo pelo painel e recarregue no Chrome.

---

## Se já existe um Ditto publicado

Para levar os dados de outro lugar (Railway, por exemplo), faça isto **antes do passo 3**, com o Supabase ainda sem tabelas e o Ditto antigo parado:

1. Reaproveite a **mesma `FERNET_KEYS`**. Reaproveitar o `JWT_SECRET` evita derrubar os logins.
2. Copie o banco (`pg_dump` da mesma versão do servidor de origem, ou mais nova). Os endereços aqui começam com `postgresql://`, sem `+psycopg`:

```powershell
pg_dump --format=custom --no-owner --no-privileges --schema=public --file=ditto.dump "ENDERECO_DO_BANCO_ANTIGO"
pg_restore --no-owner --no-privileges --dbname="ENDERECO_DO_SUPABASE" ditto.dump
```

Um aviso de que o schema `public` já existe é esperado; leia os outros erros.

3. Rode o passo 3 inteiro (a migração aplica só o que faltar).
4. Copie os arquivos do bucket antigo para `ditto-arquivos`, **mantendo os mesmos caminhos** (o `rclone` faz isso entre dois S3).
5. Apague o `ditto.dump`: ele contém todos os dados. Só desligue o ambiente antigo depois da conferência final.

---

## Limites e custos

| Limite | Valor |
|---|---|
| Vercel Hobby (grátis) | **Só uso pessoal, não comercial.** Uso em empresa exige o plano Pro |
| Vercel: tamanho do pedido | 4,5 MB |
| Vercel: duração de uma requisição | 300 s no Hobby |
| Supabase Free: banco / arquivos | 500 MB / 1 GB (arquivo de até 50 MB) |
| Supabase Free: tráfego | 5 GB por mês |
| Supabase Free: inatividade | O projeto pausa após 1 semana parado |
| Supabase Free: backup | **Não há.** Faça `pg_dump` você mesmo. O Pro (a partir de US$ 25/mês) tem backup diário |

- **Tráfego do worker:** parado, com uma conta ligada e rodando 24 h, troca cerca de **2,2 GB por mês** saindo do banco (medido em banco local, sem contar a criptografia da conexão). Cada conta ligada a mais aumenta isso. `WORKER_POLL_SECONDS=10` reduz para cerca de um quinto, com respostas mais lentas.
- **Limite de tentativas de login:** o contador fica na memória da API. Na Vercel, cada instância conta separado, então a proteção é mais fraca do que com um servidor único. Para um uso aberto ao público, o contador precisa ir para o banco ou para um Redis.

---

## Problemas comuns

| Sintoma | Causa provável e solução |
|---|---|
| API dá erro 500 e o log mostra `ModuleNotFoundError` | O `backend/.vercelignore` não está no repositório ou não foi aplicado. Se persistir, declare as dependências do `requirements.txt` em uma seção `[project]` do `pyproject.toml` |
| API não inicia, com mensagem "preencha..." | Falta uma variável obrigatória. A mensagem no log diz qual |
| `/health` ok e `/health/db` com erro | `DATABASE_URL`: confira o `+psycopg`, a senha codificada e se é o *Session pooler* |
| `max clients reached` | Aumente o *Pool size*. Se não bastar, use o *Transaction pooler* (6543) **só na API**, depois de trocar em [database.py](../backend/app/core/database.py) para `connect_args={"connect_timeout": 5, "prepare_threshold": None}` |
| `prepared statement ... already exists` | Está usando a porta 6543 sem a mudança acima |
| Painel diz que não conseguiu falar com a API | `CORS_ORIGINS` diferente do endereço do painel, ou `VITE_API_URL` errada. Corrija e faça Redeploy. Confira também o `connect-src` no `vercel.json` |
| Build do painel falha em `cd .pacote` | Falta `VITE_API_URL`, `VITE_RELE_URL` ou `PAINEL_URL`, ou o endereço não usa `https`/`wss` |
| `InvalidAccessKeyId` ao gravar arquivos | A chave S3 foi apagada no Supabase ou o `.env.producao` não foi salvo com a nova |
| `must have required property 'Body'` ao apagar arquivos | Código antigo. O [storage.py](../backend/app/services/storage.py) precisa declarar `Content-Type: application/xml` no apagamento em lote (corrigido em 01/12/2026) |
| Erro 413 ao enviar planilha ou foto | Arquivo acima de 4 MB |
| Código de confirmação não chega | Brevo: remetente, chave e bloqueio por IP |
| Botão do Google não funciona | Falta a origem no Google Cloud, ou os dois Client IDs são diferentes |
| Extensão fica "esperando o Ditto responder" | Worker desligado, `VITE_RELE_URL` errada (exige baixar a extensão de novo) ou `EXTENSION_ORIGINS` diferente |
| Pedido parado em "Na fila" | Extensão ligada a outra conta (e-mail e Google podem ser contas diferentes) ou worker desligado |

---

## Documentação das plataformas

- [FastAPI na Vercel](https://vercel.com/docs/frameworks/backend/fastapi) · [Limites das funções](https://vercel.com/docs/functions/limitations) · [Uso permitido no Hobby](https://vercel.com/docs/limits/fair-use-guidelines)
- [Conexões do Supabase](https://supabase.com/docs/guides/database/connecting-to-postgres) · [S3 no Storage](https://supabase.com/docs/guides/storage/s3/authentication) · [Segurança da Data API](https://supabase.com/docs/guides/api/securing-your-api) · [Preços](https://supabase.com/pricing)
