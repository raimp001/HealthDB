#!/bin/bash
# One isolated replicate: a fresh copy of a condition snapshot under an
# opaque directory name, a fresh `claude -p` process with project settings
# only, no MCP servers, no skills, six file/shell tools, and the task text
# as the entire prompt. Logs are written outside the checkout.
#   run_replicate.sh <snapshot_dir> <task_file> <run_id> <log_dir>
set -uo pipefail
SNAP=$1; TASK=$2; ID=$3; LOGS=$4
RUN=/home/user/ev/$ID                      # under /home/user: project CLAUDE.md is honoured there
DEPS=/home/user/.evdeps/node_modules
mkdir -p /home/user/ev "$LOGS"
[ -d "$DEPS" ] || { mkdir -p /home/user/.evdeps && cp -al /home/user/HealthDB/node_modules "$DEPS"; }
rm -rf "$RUN"; cp -a "$SNAP" "$RUN"; ln -s "$DEPS" "$RUN/node_modules"
cd "$RUN"
start=$(date +%s)
timeout 2700 env -u CLAUDE_CODE_ADDITIONAL_DIRECTORIES_CLAUDE_MD -u CLAUDE_ADDITIONAL_DIRECTORIES \
  claude -p "$(cat "$TASK")" --output-format stream-json --verbose --no-session-persistence \
  --setting-sources project --strict-mcp-config --disable-slash-commands \
  --tools "Bash,Read,Edit,Write,Glob,Grep" --allowedTools "Bash Read Edit Write Glob Grep" \
  --permission-mode acceptEdits > "$LOGS/$ID.jsonl" 2> "$LOGS/$ID.stderr"
code=$?
printf '{"id":"%s","exit":%d,"seconds":%d}\n' "$ID" "$code" "$(( $(date +%s) - start ))" > "$LOGS/$ID.exit.json"
