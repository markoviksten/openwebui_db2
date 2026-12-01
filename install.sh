#!/usr/bin/env bash
# One-shot installer: Open WebUI + IBM Db2 (relational + vector store) on OpenShift.
# Usage: ./install.sh [-n NAMESPACE] [-d EMBEDDING_DIMENSIONS] [-o OLLAMA_URL] [-m EMBEDDING_MODEL]
# Requires: oc (logged in to the cluster). Idempotent: safe to re-run.
set -euo pipefail

NAMESPACE="${NAMESPACE:-openwebui-db2}"
EMBED_DIM="${EMBED_DIM:-768}"
OLLAMA_URL="${OLLAMA_URL:-http://ollama.ollama.svc:11434}"
EMBED_MODEL="${EMBED_MODEL:-nomic-embed-text:latest}"

while getopts "n:d:o:m:h" opt; do
  case "$opt" in
    n) NAMESPACE="$OPTARG" ;;
    d) EMBED_DIM="$OPTARG" ;;
    o) OLLAMA_URL="$OPTARG" ;;
    m) EMBED_MODEL="$OPTARG" ;;
    *) sed -n '2,4p' "$0"; exit 0 ;;
  esac
done

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
command -v oc >/dev/null || { echo "oc CLI not found" >&2; exit 1; }
oc whoami >/dev/null 2>&1 || { echo "Not logged in: run 'oc login ...' first" >&2; exit 1; }

echo "==> Namespace: $NAMESPACE"
oc get project "$NAMESPACE" >/dev/null 2>&1 || oc new-project "$NAMESPACE" >/dev/null

echo "==> Secrets (generated once, never overwritten)"
if ! oc get secret owui-secrets -n "$NAMESPACE" >/dev/null 2>&1; then
  oc create secret generic owui-secrets -n "$NAMESPACE" \
    --from-literal=DB2INST1_PASSWORD="$(head -c 24 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 24)" \
    --from-literal=WEBUI_SECRET_KEY="$(head -c 32 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 32)"
fi

echo "==> Db2 (Community Edition needs the privileged SCC)"
oc apply -n "$NAMESPACE" -f "$ROOT/deploy/openshift/db2.yaml"
oc adm policy add-scc-to-user privileged -z db2 -n "$NAMESPACE" >/dev/null || \
  echo "WARN: could not grant the privileged SCC; ask a cluster admin to run: oc adm policy add-scc-to-user privileged -z db2 -n $NAMESPACE"
oc rollout restart statefulset/db2 -n "$NAMESPACE" >/dev/null 2>&1 || true

echo "==> Open WebUI manifests"
oc apply -n "$NAMESPACE" -f "$ROOT/deploy/openshift/openwebui.yaml"
oc set env deployment/openwebui -n "$NAMESPACE" \
  DB2_VECTOR_INITIALIZE_MAX_VECTOR_LENGTH="$EMBED_DIM" \
  OLLAMA_BASE_URL="$OLLAMA_URL" RAG_OLLAMA_BASE_URL="$OLLAMA_URL" \
  RAG_EMBEDDING_MODEL="$EMBED_MODEL" >/dev/null

echo "==> Waiting for Db2 (first start takes several minutes)"
oc rollout status statefulset/db2 -n "$NAMESPACE" --timeout=20m

echo "==> Building the image in-cluster"
oc start-build openwebui -n "$NAMESPACE" --from-dir="$ROOT" --follow

echo "==> Waiting for Open WebUI"
oc rollout status deployment/openwebui -n "$NAMESPACE" --timeout=20m

HOST="$(oc get route openwebui -n "$NAMESPACE" -o jsonpath='{.spec.host}')"
echo
echo "Open WebUI is ready: https://$HOST"
echo "The first account you create becomes the administrator."
