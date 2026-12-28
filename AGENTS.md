# Instruções para agentes (Claude Code, Codex, Cursor e outros)

O `fh2-migrator` migra dados do DJI FlightHub 2 Cloud para o FlightHub 2 On-Premises (OP).
English overview: [README.md](README.md). Em português: [README.pt.md](README.pt.md).

## Skills deste repositório

| Skill | Quando usar |
|---|---|
| [skills/fh2-migrate/SKILL.md](skills/fh2-migrate/SKILL.md) | Migrar, transferir, conferir ou estudar dados de um projeto do FH2 Cloud para o OP (rotas, anotações, mídia, modelos 3D), ou qualquer pedido que cite fh2-migrator, fh2mig ou `state.db`. |

Ao receber um desses pedidos, leia o `SKILL.md` inteiro antes de rodar qualquer comando e siga as regras de
segurança dele. O formato (frontmatter `name` e `description` + Markdown) segue o padrão Agent Skills.

## Regras que valem para qualquer tarefa neste repositório

- A Cloud é somente leitura. Escrita no OP só com confirmação do usuário (host, projeto e grupos) para cada lote.
- Nunca leia, imprima nem commite `.env*` (exceto `.env.example`) nem `data/`.
- Nada de dado de operação em código, testes ou documentação: nomes de projetos, coordenadas, IPs ou pessoas reais.
- Commit só quando o usuário pedir; `git push` nunca sem pedido explícito.
- Backup de `data/<org>/state/state.db` antes de mexer no estado.
- Código e mensagens da CLI são em português; a skill é em inglês; o README existe em inglês e em português: mude os dois juntos.
- Mudou um comando, opção ou contrato medido: atualize também `skills/fh2-migrate/`.
- Testes: `docker run --rm --entrypoint sh -v "${PWD}:/work" -w /work fh2mig-dev -c 'python -m pytest -q -p no:cacheprovider'`.
