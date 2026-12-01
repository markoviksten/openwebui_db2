# Open WebUI with IBM Db2

Open WebUI fork that stores **everything in IBM Db2**:

- **Relational data** (users, chats, files, config, ...) via SQLAlchemy dialect `db2://` (sync) / `db2+ibm_db_async://` (async).
- **RAG vectors** via the new `VECTOR_DB=db2` backend (Db2 12.1.5+ `VECTOR(n, FLOAT32)` + `VECTOR_DISTANCE`).

Includes a one-script OpenShift installer that also deploys a Db2 Community Edition container.

## Architecture

```mermaid
flowchart LR
    U["Browser"] -->|HTTPS| R["OpenShift Route<br/>edge TLS"]
    R --> S["Service openwebui:8080"]
    subgraph NS["Namespace openwebui-db2"]
        S --> OW["Pod openwebui<br/>FastAPI + Svelte UI<br/>slim image"]
        OW -->|SQLAlchemy async<br/>db2+ibm_db_async| DB[("StatefulSet db2-0<br/>Db2 Community 12.1.5<br/>database OWUIDB")]
        OW -->|VECTOR_DB=db2<br/>VECTOR + VECTOR_DISTANCE| DB
        OW --- PV1[("PVC openwebui-data 5Gi<br/>uploaded files, cache")]
        DB --- PV2[("PVC db2-data 30Gi")]
        BC["BuildConfig + ImageStream<br/>in-cluster build"] -.->|image| OW
    end
    OW -->|chat, embeddings| LLM["Ollama / OpenAI-compatible / vLLM<br/>external to this namespace"]
```

| Layer | Component | Stored in Db2 |
|---|---|---|
| Relational | users, auth, chats, chat messages, files (metadata), knowledge, notes, folders, groups, models, config | 52 tables in schema `DB2INST1` |
| Vector | RAG chunks and embeddings | table `DOCUMENT_CHUNK` (`EMBEDDING VECTOR(768, FLOAT32)`, `TEXT`, `VMETADATA` CLOB) |
| Files | uploaded original files | **not in Db2**: PVC `openwebui-data` (`/app/backend/data/uploads`) |
| LLM / embedding | chat completions, `nomic-embed-text` | external service, nothing stored in Db2 |

RAG flow: upload -> text extraction (pypdf, docx2txt, text) -> chunking -> embedding model -> `INSERT` into `DOCUMENT_CHUNK`. A question is embedded, `VECTOR_DISTANCE(EMBEDDING, ?, COSINE)` returns the nearest chunks (filtered by `COLLECTION_NAME`), and they go into the LLM prompt.

## Install on OpenShift

```bash
oc login --token=... --server=...
./install.sh                      # Linux/macOS
.\install.ps1                     # Windows PowerShell
```

Options: `-n NAMESPACE` (default `openwebui-db2`), `-d EMBED_DIM` (default `768`), `-o OLLAMA_URL`, `-m EMBED_MODEL`.
See [`db2.env.example`](db2.env.example) for the equivalent environment variables.

The script is idempotent. It:

1. creates the namespace and generates secrets once (`owui-secrets`: Db2 password, `WEBUI_SECRET_KEY`),
2. deploys Db2 (`deploy/openshift/db2.yaml`; needs the `privileged` SCC for the `db2` service account),
3. builds the image on-cluster (`USE_SLIM=true`, `INSTALL_DB2=true`; build pod needs ~8-16 GiB RAM),
4. deploys Open WebUI (`deploy/openshift/openwebui.yaml`) and prints the route URL.

The first user to sign up becomes admin.

## Configuration

| Variable | Default | Purpose |
|---|---|---|
| `DATABASE_URL` | - | `db2://USER:PASS@HOST:50000/DBNAME` |
| `VECTOR_DB` | `chroma` | Set to `db2` |
| `DB2_VECTOR_INITIALIZE_MAX_VECTOR_LENGTH` | `768` | Embedding dimensions (must match the embedding model) |
| `DB2_VECTOR_DISTANCE_STRATEGY` | `cosine` | Vector distance metric |
| `ENABLE_DB_MIGRATIONS` | `true` | On Db2 an empty DB is bootstrapped from the models and stamped at Alembic head |
| `RAG_EMBEDDING_ENGINE` | `ollama` | Slim image has no local embedding models |
| `DEFAULT_MODEL_PARAMS` | `{"function_calling":"legacy"}` | Prompt-based tool use. Servers such as vLLM without `--enable-auto-tool-choice` reject native `tool_choice: auto`. Per-model override in Admin > Models. The value is also persisted in the DB config once saved in the UI, and then wins over the env var |

## Inspect the Db2 tables

**1. Db2 command line inside the pod (no setup):**

```bash
oc exec -it -n openwebui-db2 db2-0 -- su - db2inst1
db2 connect to OWUIDB
db2 "list tables"
db2 "select count(*) from document_chunk"
db2 "select id, email, role from \"USER\""      # USER is a reserved word: quote it
db2 "select collection_name, count(*) from document_chunk group by collection_name"
db2 "describe table document_chunk"
```

**2. From your laptop with a GUI (DBeaver, DataGrip, VS Code SQLTools):**

```bash
oc port-forward -n openwebui-db2 svc/db2 50000:50000
oc get secret owui-secrets -n openwebui-db2 -o jsonpath='{.data.DB2INST1_PASSWORD}'   # base64, decode it
```

Connection: driver `Db2 LUW`, host `localhost`, port `50000`, database `OWUIDB`, user `db2inst1`, schema `DB2INST1`.

Useful tables: `USER`, `AUTH`, `CHAT`, `CHAT_MESSAGE`, `FILE`, `KNOWLEDGE`, `KNOWLEDGE_FILE`, `NOTE`, `GROUP`, `CONFIG`, `DOCUMENT_CHUNK`. Reserved words (`USER`, `GROUP`, `FILE`) need double quotes in some tools.

## Implementation Details

| File | Role |
|---|---|
| `backend/open_webui/internal/db2_dialect.py` | Sync dialect: type mapping (`CLOB(32M)`, key `VARCHAR(512)`), JSON operators via `JSON_VALUE`/`JSON_QUERY`, `IS TRUE` rewrite |
| `backend/open_webui/internal/db2_async.py` | Async dialect (thread-wrapped `ibm_db_dbi` + pool) |
| `backend/open_webui/internal/db2_schema.py` | Empty-DB bootstrap (`create_all` + Alembic stamp head) |
| `backend/open_webui/internal/db_compat.py` | `is_db2()`, `insert_ignore_conflicts()`, `JsonValue`/`JsonQuery` helpers |
| `backend/open_webui/retrieval/vector/dbs/db2.py` | Vector backend |
| `backend/tests/db2/` | Offline dialect tests (`pytest backend/tests/db2`) |

## Known limitations

- **Schema bootstrap, not Alembic history:** the ~80 upstream revisions are PostgreSQL/SQLite specific, so Db2 is created directly from the models. Future upstream migrations will not apply automatically to Db2.
- **CLOB size:** text/JSON columns are `CLOB(32M)`; the `ibm_db` driver allocates bind buffers proportional to the declared size (512M caused OOM kills).
- **Analytics** (`analytics_sessions`) iterates at most 200 output items per message (Db2 has no `JSON_TABLE`).
- **Recursive queries** (group/folder hierarchies) are capped at 50 levels on Db2.
- **Chat search** on Db2 is ordered by `updated_at`, without title-match-first relevance ordering.
- **Legacy embedded-message chat search** (pre-`chat_message` table data) returns no results on Db2.
- **Slim image only:** local sentence-transformers / reranker models are not included; use Ollama or another external embedding engine. Only PDF, DOCX, TXT/MD/HTML/CSV uploads are parsed locally (`pypdf`, `docx2txt`); PDF image OCR and other formats need an external extractor (Tika, Docling, ...).
- Db2 Community Edition is for development/evaluation; use a licensed Db2 for production.

## Production target architecture (proposal, not yet deployed)

```mermaid
flowchart TB
    U["Users"] -->|HTTPS| RT["OpenShift Route / Ingress<br/>TLS, sticky sessions"]
    RT --> SVC["Service openwebui"]

    subgraph APP["Open WebUI tier: 2..N replicas, HPA"]
        direction LR
        P1["Pod openwebui 1"]
        P2["Pod openwebui 2"]
        PN["Pod openwebui N"]
    end
    SVC --> P1
    SVC --> P2
    SVC --> PN

    RD[("Redis<br/>sessions + WebSocket<br/>ENABLE_WEBSOCKET_SUPPORT")]
    P1 --- RD
    P2 --- RD
    PN --- RD

    FS[("Shared file storage<br/>RWX PVC e.g. ODF/NFS<br/>or S3 via STORAGE_PROVIDER")]
    P1 --- FS
    P2 --- FS
    PN --- FS

    subgraph DBT["Db2 tier: licensed Db2 Standard/Advanced"]
        direction LR
        PRI[("Db2 primary<br/>8+ CPU, 32+ GiB")]
        STB[("Db2 standby<br/>HADR")]
        PRI <-->|HADR sync| STB
    end
    P1 -->|relational + vector| PRI
    P2 -->|relational + vector| PRI
    PN -->|relational + vector| PRI

    subgraph OPS["Operations"]
        BK["Scheduled BACKUP DATABASE<br/>to object storage"]
        IDX["Scheduled vector index rebuild<br/>DOCUMENT_CHUNK_VEC_IDX"]
        CLN["Cleanup job for orphan files<br/>and chunks"]
        MON["Monitoring + alerts<br/>pod, Db2, LLM latency"]
    end
    PRI --- BK
    PRI --- IDX
    PRI --- CLN
    P1 -.->|metrics| MON
    PRI -.->|metrics| MON

    subgraph LLMT["Model tier: scales separately"]
        LB["Load balancer / gateway"]
        G1["GPU inference<br/>vLLM / Ollama"]
        EMB["Embedding service<br/>nomic-embed-text"]
        LB --> G1
    end
    P1 -->|chat completions| LB
    P2 -->|chat completions| LB
    PN -->|chat completions| LB
    P1 -->|embeddings| EMB
    P2 -->|embeddings| EMB
    PN -->|embeddings| EMB

    EXT["Optional: Tika / Docling<br/>for PPTX, scanned PDF, OCR"] -.-> P1
    EXT -.-> P2
    EXT -.-> PN
```

| # | Production change | Why | Current state |
|---|---|---|---|
| 1 | Licensed Db2 instead of Community Edition | Community is non-production, capped at 16 GB / 4 cores | Community 12.1.5, pod limit 4 CPU / 8 GiB |
| 2 | HADR standby + scheduled backups | No data loss on node or volume failure | Single `db2-0`, no backup |
| 3 | Scheduled vector index rebuild | Insert journal grows and ANN queries slow down over time | Index created once at start |
| 4 | Multiple Open WebUI replicas + Redis | Throughput and availability | 1 replica |
| 5 | Shared RWX storage or S3 for uploads | RWO volume cannot be shared by several pods | `openwebui-data` 5Gi RWO |
| 6 | Larger connection pools | RAG queries queue on 5 pooled connections | `DB2_VECTOR_POOL_SIZE=5` |
| 7 | GPU model tier scaled separately | The LLM, not the database, limits concurrent users | External Ollama / vLLM, CPU models are slow |
| 8 | Orphan cleanup job | Deleting a knowledge base leaves its files and chunks | Manual deletion in Admin > Files |
| 9 | External extractor (Tika/Docling) | Slim image parses only PDF, DOCX, text | `pypdf`, `docx2txt` only |
| 10 | Load test with real data | Sizing figures in this README are estimates | Not done |

Open risk: the Db2 schema is created from the models, not from the Alembic history. Upstream Open WebUI upgrades that change tables must be applied to Db2 by hand.

---

For standard Open WebUI documentation, see [README.upstream.md](README.upstream.md) or visit [docs.openwebui.com](https://docs.openwebui.com/).
