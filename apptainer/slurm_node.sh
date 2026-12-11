#!/usr/bin/env bash
# Executed by srun once per node, before entering the container.
set -euo pipefail
RUNTIME="$1"
REPO_DIR="$2"
IMAGE="$3"
RUN_DIR="$4"
NODES="$5"
WORKERS="$6"
DB_USER="$7"
shift 7
NODE_ID="${SLURM_PROCID:?srun must set SLURM_PROCID}"
if [[ ! "$NODE_ID" =~ ^[0-9]+$ ]] || ((NODE_ID >= NODES)); then
    echo "Invalid node ID: $NODE_ID for $NODES nodes" >&2
    exit 2
fi
# Name the node's directory after its host. srun places one task per node,
# so the name is unique within a job; if tasks ever share a machine (tests,
# oversubscribed allocations), later ones append their node ID.
HOST_NAME="$(hostname -s 2>/dev/null || hostname)"
HOST_NAME="${HOST_NAME//[^A-Za-z0-9._-]/_}"
NODE_DIR="$RUN_DIR/node-$HOST_NAME"
if ! mkdir "$NODE_DIR" 2>/dev/null; then
    NODE_DIR="$RUN_DIR/node-$HOST_NAME-$NODE_ID"
    mkdir "$NODE_DIR"
fi
# The node ID (which part of the circuit this node decomposes) for the collector.
printf '%s\n' "$NODE_ID" > "$NODE_DIR/node-id.tmp"
mv "$NODE_DIR/node-id.tmp" "$NODE_DIR/node-id"
mkdir -p "$NODE_DIR/pgdata" "$NODE_DIR/pgrun"
if [[ -f "$RUN_DIR/db-password" ]]; then
    # Lets the job's central collector reach this node's database (see run_node.sh).
    (umask 077; cp "$RUN_DIR/db-password" "$NODE_DIR/db-password")
fi
echo "Node $NODE_ID/$NODES on $(hostname): $WORKERS workers; data: $NODE_DIR; progress: $NODE_DIR/progress.txt"
exec "$RUNTIME" exec --cleanenv --containall \
    --env "PANDORA_NODE_ID=$NODE_ID" --env "PANDORA_NODE_COUNT=$NODES" \
    --env "PANDORA_WORKER_COUNT=$WORKERS" \
    --env "PANDORA_PROGRESS_INTERVAL=${PANDORA_PROGRESS_INTERVAL:-30}" \
    --env "PANDORA_COLLECTOR=${PANDORA_COLLECTOR:-1}" \
    --env "PANDORA_NODE_HOST=$(hostname)" \
    --env "PANDORA_FINAL_COLLECT_WAIT=${PANDORA_FINAL_COLLECT_WAIT:-900}" \
    --bind "$REPO_DIR:/pandora" --bind "$NODE_DIR:/pandora-run" \
    "$IMAGE" bash /pandora/apptainer/run_node.sh "$DB_USER" "$@"
