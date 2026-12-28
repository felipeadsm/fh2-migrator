# Migrador do DJI FlightHub 2: da Cloud para o On-Premises

[English](README.md) | **Português**

O `fh2-migrator` é uma ferramenta de linha de comando que migra projetos do **DJI FlightHub 2 Cloud** para o **DJI FlightHub 2 On-Premises**
(OP): mídia, rotas de voo, modelos 2D/3D, anotações de mapa e histórico de voos.

Foi feita para bibliotecas grandes (centenas de milhares de arquivos, vários TiB): toda etapa pode ser interrompida,
retomada, repetida e verificada. Já foi usada em projetos reais, não só contra simulações.

> **Projeto não oficial.** Sem vínculo, endosso ou suporte da DJI. Parte do inventário da Cloud usa rotas que a DJI não
> documenta e que podem mudar sem aviso. Use só com organizações e dados que você tem autorização para acessar, e
> comece por um projeto de teste.

## O que é migrado

| Dado | Cloud → On-Premises | Situação |
|---|---|---|
| Pastas e arquivos de mídia | Hierarquia preservada | Envio conferido em instalação real com lotes pequenos; vazão em volume ainda não medida |
| Rotas de voo (waypoint, mapeamento 2D/3D, faixa, sólido) | Import de KMZ, com as pastas recriadas | Conferido em instalação real |
| Anotações de mapa (pontos, linhas, polígonos, círculos) | Camadas e elementos, idempotente | Conferido em instalação real (`--experimental`) |
| Modelos 2D/3D | Pastas da biblioteca recriadas; `obj`/`ply` podem ser convertidos para 3D Tiles | Conferido com modelos pequenos (`--experimental`) |
| Áreas de voo (geofence) | Melhor esforço | Não confirmado (`--experimental`) |
| Histórico de voos | Exportado em CSV, GeoJSON, KML e GPX | Sem equivalente de escrita no OP |
| Lixeira | Só inventário, com a data de eliminação definitiva | Nunca é baixada nem restaurada |
| Seus próprios pontos (postes, torres, ativos) | CSV → anotações de mapa (`points`) | Testado só contra o servidor falso; o comando que o antecedeu enviou mais de 2 mil pontos a uma instalação real |

Conferido nas versões V2.0.0 e V2.1.0 do OP. **Não** migra usuários, organizações, dispositivos, licenças nem transmissões ao vivo.

## Segurança

- **A Cloud é somente leitura.** Nenhum comando escreve nela nem apaga nada dela.
- Nada é apagado no OP. Os comandos que escrevem nele mostram o host e os projetos e pedem confirmação.
- Nome de projeto errado vira erro, não projeto novo, com `CREATE_MISSING_PROJECTS=false` (valor do `.env.example`).
- Os tokens ficam só em arquivos `.env` ignorados pelo git. São mascarados na saída e nunca vão para o banco de estado.
- As chamadas de API nunca seguem redirecionamentos, então o token não é repassado a outro host.

## Como funciona

```mermaid
flowchart LR
    cloud[("FlightHub 2 Cloud<br/>somente leitura")]
    analyze["1. analyze"]
    state[("Estado local<br/>SQLite")]
    download["2. download"]
    disk[("Disco local")]
    upload["3. upload"]
    stream["stream<br/>arquivo a arquivo"]
    onprem[("FlightHub 2<br/>On-Premises")]
    verify["4. verify<br/>relatórios, somente leitura"]

    cloud --> analyze --> state
    cloud --> download --> disk --> upload --> onprem
    cloud --> stream --> onprem
    state -. "itens pendentes" .-> download & upload & stream
    state -.-> verify
    onprem -.-> verify
```

Cada item tem uma linha num banco SQLite local, com id de origem, id de destino, tamanho e situação. O envio de mídia
segue o fluxo da própria plataforma: credencial temporária STS, envio ao storage compatível com S3 e callback de registro.

**Guarde o banco de estado com o mesmo cuidado dos dados.** O OP não deduplica por conteúdo: perder o estado e enviar
de novo cria duplicatas.

## Início rápido

Requisitos: Docker, um token da organização na Cloud e, para enviar, o host, o token e o UUID da organização no OP.

```bash
git clone https://github.com/felipeadsm/fh2-migrator.git
cd fh2-migrator
docker build -t fh2mig-dev .
cp .env.example .env && chmod 600 .env      # depois preencha

# atalho usado nos exemplos abaixo
fh2mig() { docker run --rm -it --user "$(id -u):$(id -g)" -v "$PWD":/work -w /work fh2mig-dev "$@"; }

fh2mig check                 # valida .env, token e projetos visíveis (somente leitura)
fh2mig analyze --no-probe    # inventário completo, sem baixar nada
```

<details><summary>Atalho para PowerShell</summary>

```powershell
function fh2mig { docker run --rm -it -v "${PWD}:/work" -w /work fh2mig-dev @args }
```
</details>

O `analyze` mostra um inventário como este (números ilustrativos) e grava listas em CSV para você avaliar:

```text
Projeto     Tipo                     Itens      Volume
Projeto A   Fotos/vídeos/arquivos   26,661   894.0 GiB
Projeto A   Rotas (KMZ)                 37     4.1 MiB
```

## Fluxo recomendado

1. **Analise** e avalie os CSVs em `REPORT_DIR` antes de gastar horas de transferência.
2. **Meça** a vazão real: `fh2mig measure` baixa até 128 MB e descarta.
3. **Baixe uma amostra**: `fh2mig download -p "Projeto A" --groups media --limit 200` e depois `fh2mig verify --deep`.
4. **Envie a um projeto de teste**: `fh2mig check --onprem` e depois `fh2mig upload -p "Projeto A" --groups waylines`.
5. **Migre**, primeiro o que é pequeno e volátil (rotas, anotações) e por último a mídia pesada.
6. **Verifique**: `fh2mig verify --check-dest`.
7. Rode `analyze` de novo perto do fim da licença: a Cloud continua recebendo arquivos enquanto estiver ativa.

### Duas fases ou streaming?

| | `download` + `upload` | `stream` |
|---|---|---|
| Espaço em disco | Cópia completa dos dados | Só os arquivos em trânsito |
| Tempo | Download mais upload | Cerca do mais lento dos dois |
| Cópia local da Cloud | Sim | Não |

## Comandos

| Comando | O que faz | Escreve no OP |
|---|---|---|
| `check [--onprem]` | Valida configuração, token, projetos e disco | Não |
| `analyze` | Inventário completo da Cloud e estimativa de tempo | Não |
| `measure` | Mede a vazão real de download | Não |
| `status` | Progresso e tempo restante a partir do estado local | Não |
| `download` | Baixa para o disco, retomável, com SHA-256 | Não |
| `upload` | Envia o que foi baixado | **Sim** |
| `stream` | Baixa e envia arquivo a arquivo | **Sim** |
| `folders` | Cria só a árvore organizada de pastas da mídia, sem as que a plataforma gera | **Sim** |
| `points` | Cria pontos no mapa a partir de um CSV | **Sim** |
| `convert-models` | Converte os modelos baixados para 3D Tiles, só no disco | Não |
| `export-flights` | Refaz CSV, GeoJSON, KML e GPX dos voos já baixados, offline | Não |
| `verify` | Confere os arquivos, a deriva da Cloud e, com `--check-dest`, o destino | Não |
| `run` | Analisa, confirma, migra e verifica | **Sim** |

<details><summary>Opções frequentes</summary>

| Opção | Comandos | Efeito |
|---|---|---|
| `--env-file ARQ` (repetível) | todos | Configuração em camadas; o último valor não vazio vence |
| `-p, --project NOME` (repetível) | maioria | Restringe a projetos, por nome ou UUID |
| `-x, --exclude CAMINHO` (repetível) | analyze, status, download, upload, stream, run | Deixa uma pasta da mídia de fora; aceita `*` e `?` |
| `--groups LISTA` | analyze, download, upload, stream | Restringe os grupos, como `media,waylines,models,map,areas` |
| `--no-probe` | analyze | Não mede a vazão |
| `--limit N` | download, points, convert-models | Processa no máximo N itens |
| `--retry-failed` | download, upload | Recoloca as falhas na fila |
| `--experimental` | upload | Permite modelos, anotações e áreas de voo |
| `--convert-models` | upload | Converte os modelos antes de enviar |
| `--dry-run` | folders, points, convert-models | Só mostra o plano |
| `--deep` | verify | Recalcula todos os SHA-256 |
| `--check-dest`, `--no-check-source` | verify | Confere o destino; não consulta a Cloud |
| `--yes` | comandos que escrevem | Não pede confirmação |

A lista completa está em `fh2mig COMANDO --help`.
</details>

## Configuração

O [`.env.example`](.env.example) traz todas as variáveis. As principais:

| Variável | Para que serve |
|---|---|
| `CLOUD_HOST`, `CLOUD_USER_TOKEN` | Origem. Host raiz da sua região, sem `/openapi/v2.0` |
| `ONPREM_HOST`, `ONPREM_USER_TOKEN`, `ONPREM_ORG_UUID` | Destino. Use o endereço do backend (OpenAPI); a porta pode ser diferente da interface web |
| `CREATE_MISSING_PROJECTS` | `false`: o projeto precisa já existir no OP. A criação pela API nunca foi conferida em instalação real |
| `PROJECT_MAP` | `Nome na Cloud=Nome no OP;...` quando os nomes diferem |
| `EXCLUDE` | Pastas da mídia a deixar de fora, separadas por `;` |
| `DOWNLOAD_DIR`, `STATE_DB`, `REPORT_DIR` | Caminhos locais |
| `CONCURRENCY` | Transferências em paralelo |

**Várias organizações da Cloud, um só destino:** deixe o destino em `.env.onprem` e use um arquivo por organização,
cada um com `STATE_DB`, `DOWNLOAD_DIR` e `REPORT_DIR` próprios:

```bash
fh2mig check --onprem --env-file .env.onprem --env-file .env.org-b
```

## Importar pontos de um CSV

```csv
name,lat,lon,alt,layer,color
Torre 1,-20.0000,-10.0000,,Ativos/Torres,#FF0000
Torre 2,-20.0010,-10.0010,55.5,Ativos/Torres,
```

```bash
fh2mig points -p "Projeto A" --csv data/pontos.csv --dry-run
fh2mig points -p "Projeto A" --csv data/pontos.csv
```

- Obrigatórias: `name`, `lat`, `lon`. Opcionais: `alt`, `layer`, `color`, `icon`, `desc`.
- Outros nomes de coluna: `--columns name=ID,lat=LATITUDE,lon=LONGITUDE`.
- Sem `alt`, o ponto fica preso ao terreno.
- Pontos cujo nome já existe no retrato da Cloud ou no OP são pulados.
- `--relocate` move os pontos criados por este comando para a camada que está agora no CSV. Não toca em mais nada.

## Modelos 3D

O OP só processa 3D Tiles. Outros pacotes do DJI Terra são enviados sem erro, mas falham ao descompactar (código 221005).

| Formato na Cloud | O que a ferramenta faz | Resultado no OP |
|---|---|---|
| `b3dm`, `pnts`, TIFF 2D | Envia como está | Aceito |
| `obj`, `ply` (malha com textura) | Converte para `b3dm` | Aceito, com textura e posição |
| `normal_ply` (nuvem de pontos) | Converte para `pnts` | Aceito, com cor |
| `osgb` | Sem conversor | Recusado |

A conversão usa uma segunda imagem, com bibliotecas extras:

```bash
docker compose build fh2mig-3d
docker compose run --rm fh2mig-3d convert-models --dry-run
docker compose run --rm fh2mig-3d upload -p "Projeto A" --groups models --experimental --convert-models
```

Os serviços do compose gravam tudo em `./data/downloads`, `./data/state` e `./data/reports`, sejam quais forem os caminhos
do seu `.env`. Use-os também nas etapas anteriores ou mantenha os caminhos padrão.

A conversão descarta os relatórios `AT/`, as normais dos pontos e os níveis de detalhe. Ela não corrige a altura: compare
o resultado com a Cloud no mapa. Só modelos pequenos foram testados; pacotes acima de 4 GiB são recusados por padrão.

## O que aprendemos sobre as APIs

Útil para quem está criando a própria integração. É comportamento medido, não documentação oficial.

**Cloud**
- A paginação da mídia é instável: páginas repetem e pulam itens. O inventário percorre pasta a pasta até os ids únicos baterem com o total declarado.
- A lista pública `/model` devolve no máximo 10 itens. A biblioteca completa vem de `/model/api/v1/workspaces/{projeto}/files`.
- As rotas de mídia e mapa ficam na raiz do host (`/media/api/v1`, `/map/api/v1`), fora de `/openapi/v2.0`.
- A lixeira é eliminada de vez após `expire_days` (30 por padrão) e não entra na contagem da mídia.

**On-Premises**
- O callback de mídia ignora `parent_id`. O arquivo é posicionado por `path`, e as pastas são casadas pelo nome.
- O callback de mídia precisa de `file_type`; sem ele, um vídeo é registrado como imagem.
- O import de rotas recusa nome com `_` ou já existente em qualquer ponto da biblioteca (código 214003). A ferramenta renomeia.
- Em anotações presas ao terreno, o Z lido de volta foi o Z da Cloud mais a ondulação do geoide no local. É troca de referência vertical, não erro de envio.
- Vídeos podem ser aceitos e continuar ocultos quando o processamento de vídeo da própria instalação falha.

Mais detalhes, em inglês: [contrato do OP](skills/fh2-migrate/references/onprem-contract.md) e
[solução de problemas](skills/fh2-migrate/references/troubleshooting.md).

## Limitações conhecidas e próximos passos

- [ ] Medir vazão e retomada com um envio real em volume
- [ ] Enviar anotações criadas na Cloud depois do primeiro envio
- [ ] Confirmar o formato das áreas de voo e a criação de projeto em instalação real
- [ ] Testar modelos grandes e arquivos `.las`
- [ ] Traduzir as mensagens da CLI para o inglês

Relatos e resultados com outras versões do FlightHub 2 são bem-vindos nas issues. Antes, remova tokens, hosts,
coordenadas e nomes de projetos.

## Desenvolvimento

Os testes são de ponta a ponta: rodam a CLI de verdade contra um servidor HTTP local que imita a Cloud, o CDN, o OP e o
storage S3. Nenhum teste acessa a internet.

```bash
docker run --rm --entrypoint python -v "$PWD":/work -w /work fh2mig-dev -m pytest -q -p no:cacheprovider
```

Os testes de conversão 3D são pulados nesta imagem; use a `fh2mig-3d` para rodá-los.

```text
src/fh2mig/          cli.py, cloud.py (leitura), onprem.py (escrita), state.py, convert3d.py
src/fh2mig/phases/   analyze, download, upload, points, verify
tests/               testes de ponta a ponta e o servidor FlightHub 2 falso
skills/fh2-migrate/  skill para agentes de IA
```

## Skill para agentes de IA

O repositório traz a [`fh2-migrate`](skills/fh2-migrate/SKILL.md), uma skill que ensina agentes de código, como Claude Code,
Codex e Cursor, a conduzir uma migração com segurança, do primeiro inventário à conferência final. A skill é escrita em
inglês, mas o agente responde no seu idioma.

- **Pergunta antes de cada escrita.** O agente confirma host, projeto e grupos de dados a cada lote.
- **Mantém segredos fora da conversa.** Nunca lê nem imprime tokens.
- **Faz backup do estado** antes de qualquer comando que o altere.
- **Separa fato de suposição.** O que nunca foi conferido em instalação real está marcado como não validado.

| Arquivo | Conteúdo |
|---|---|
| [`SKILL.md`](skills/fh2-migrate/SKILL.md) | Regras de segurança e o roteiro passo a passo |
| [`commands.md`](skills/fh2-migrate/references/commands.md) | Comandos prontos para PowerShell e Docker |
| [`onprem-contract.md`](skills/fh2-migrate/references/onprem-contract.md) | Comportamento medido da API do OP |
| [`verification.md`](skills/fh2-migrate/references/verification.md) | Como ler o relatório do `verify` |
| [`state-study.md`](skills/fh2-migrate/references/state-study.md) | Esquema do estado e consultas SQL |
| [`troubleshooting.md`](skills/fh2-migrate/references/troubleshooting.md) | Códigos de erro e o que fazer |
| [`scripts/`](skills/fh2-migrate/scripts) | Backup do estado e estudo de um projeto, somente leitura |

**Como usar.** Abra o agente na raiz do repositório e peça, por exemplo, *"Estude o Projeto A antes de migrarmos para o
On-Premises"*. Agentes que leem o [`AGENTS.md`](AGENTS.md) encontram a skill sozinhos. Para registrá-la como skill nativa do
Claude Code, copie a pasta:

```bash
mkdir -p .claude/skills && cp -r skills/fh2-migrate .claude/skills/
```

## Créditos

Inspirado no [caioboamorte/fh2-project-migrator](https://github.com/caioboamorte/fh2-project-migrator) (MIT), que cobre
projetos e mídia com um script interativo. Este é uma implementação separada, com escopo mais amplo.

## Licença

[MIT](LICENSE). DJI e FlightHub são marcas de seus respectivos donos.
