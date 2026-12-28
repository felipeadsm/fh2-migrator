# Verification after the upload

Everything here is read-only. Do not fix, resend or delete anything based on what the verification shows: report to the
user and ask. Report fields are in Portuguese, exactly as the tool prints them.

## 1. What `verify --check-dest --no-check-source` checks

It prints JSON to the terminal and writes a report to `data/<org>/reports/verify-YYYYMMDD-HHMMSS.md`. For each project
with a resolved destination (`dest_uuid` in the state; without it you get `"aviso": "projeto ainda não existe no
destino"`, meaning the project does not exist on the destination yet):

| Field | How to read it |
|---|---|
| `midia_no_op` vs `midia_enviada_(arquivos+pastas)` | Total in the OP listing vs files and folders sent according to the state. More on the OP may be content that already existed (such as `Record`). Less is a problem. Uploaded videos may not appear (see troubleshooting). |
| `rotas_no_op` vs `rotas_enviadas` | The same, for routes. Route folders may be included in the OP total. |
| `arvore.ok` | `true` only with none of the problems below. |
| `pastas_ausentes` | Missing folders: sent, but no longer on the OP (deleted there or stale state). |
| `pastas_fora_do_lugar` | Misplaced folders: the parent is not the expected one. |
| `pastas_renomeadas_pelo_op` | Warning: the OP changed the folder name (matched by id). |
| `pastas_com_arquivos_faltando`, `pastas_com_bytes_diferentes` | Folders with fewer files, or a different byte count, than what was sent. |
| `pastas_com_arquivos_a_mais_(informativo)` | Folders with extra files. Informational only. |
| `listagens_incompletas`, `listagens_que_ignoraram_parent_id` | Incomplete listings, or listings that ignored `parent_id`. The OP listing is not reliable there: draw no conclusions about those folders. |
| `anotacoes` | Check of the map annotations; see section 2. |
| `falhas.upload` | Upload failures grouped by kind and error; see troubleshooting. |

## 2. Annotations

The `anotacoes` block compares what left the Cloud with what is on the OP, element by element, and writes
`data/<org>/reports/anotacoes-<project>.csv`. Points created by `fh2mig points` appear as having no origin: they did not
come from the Cloud.

| Field / status | Meaning | What to do |
|---|---|---|
| `tolerancia_m` (0.5) | An altitude difference up to 0.5 m counts as equal. | - |
| `elementos_na_origem` vs `elementos_no_op_casados` | Total at the origin vs elements found on the OP by the recorded id. | The difference should equal `sem_par_no_op + sem_registro_no_estado + sem_dest_id`. |
| `sem_par_no_op` | Sent (the state has the OP id) but **gone from the OP**. | List by layer (`exemplos.sem_par`) and take it to the user. Do not resend on your own: resending requires removing the record from the state (write, backup, authorization). |
| `sem_registro_no_estado` | **Not sent** (no record in the state). | Check the type (outside `ELEMENT_TYPE_MAP`?) and the upload failures. |
| `sem_dest_id` | Recorded without an OP id. | Investigate in the state. |
| `sem_z` | No altitude to compare: circles and 2D lines, points without Z, or a different number of vertices. | Usually normal; compare `vertices_origem` and `vertices_op` in the CSV. |
| `igual` | Difference within the tolerance. | - |
| `divergente` | Difference above the tolerance. | See the distribution below. |
| `desvio_de_altitude_m_arredondado_(n)` | Histogram of the OP - origin differences, in meters. | Identify the peak. |
| `desvio_dominante_m` | The peak of the histogram. | If it matches the local geoid undulation (N), it is a change of vertical reference made by the OP. Do not correct Z. |
| `divergentes_fora_do_padrao` | Differences more than 1 m away from the dominant deviation. | List `exemplos.divergentes_fora_do_padrao` (name, difference, `clamp`) and take it to the user. |
| `camadas_com_falta` | Layers with fewer elements on the OP than at the origin. | Take it to the user; watch the system layers (`default`, `share`, `dji_app`). |
| `elementos_no_op_sem_origem_(informativo)` / `a_mais_no_op` | They exist on the OP and did not come from the migration. | Informational (created by hand on the OP or by `fh2mig points`). |
| `por_tipo` | Origin, on the OP, divergent and without Z, by type (0, 1, 2, 7). | See where the problem concentrates. |

Columns of `anotacoes-<project>.csv`: `camada` (layer), `nome` (name), `tipo` (type), `id_origem`, `id_op`, `situacao`
(status), `alt_origem_m`, `alt_op_m`, `dif_op_menos_origem_m` (OP minus origin), `clamp_to_ground`, `vertices_origem`,
`vertices_op`. Useful to filter by `situacao` and compare vertex counts.

## 3. Before calling a group migrated

- Routes: `rotas_no_op` consistent with `rotas_enviadas`, failures at zero or explained, renames (`wl_renamed`) reported
  to the user.
- Annotations: section 2 checked, losses and divergences reported.
- Media: `arvore.ok`, or every problem explained; videos checked in the OP listing.
- Models: expected 221005 failures reported; disk cost measured on the virtual machine.
