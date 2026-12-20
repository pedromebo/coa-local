#!/bin/sh
# Regenerates local/serve/Dockerfile from COA's context-manager Dockerfile, changing only
# the base image platform (arm64 -> amd64). Run from the repository root.
set -e
{
  printf '%s\n' "# GENERATED from packages/context-manager/Dockerfile by local/serve/sync-dockerfile.sh:" \
    "# identical except the base image platform (AgentCore runs arm64; this stack runs amd64)." \
    "# Re-run the script after updating COA."
  sed 's#^FROM --platform=linux/arm64 #FROM --platform=linux/amd64 #' packages/context-manager/Dockerfile
} > local/serve/Dockerfile
