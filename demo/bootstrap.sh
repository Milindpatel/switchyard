#!/bin/sh
# Runs once in the gateway image before the apps start: one team per app, each with a budget,
# and a fresh gateway key per app written to the shared /keys volume for the app to read.
set -eu
team() { switchyard teams create "$@" 2>/dev/null || true; }
team docs-search --models fast --rpm 300
team research-agent --models smart --rpm 300
switchyard teams set-budget docs-search --daily 1 --alert-percent 80
switchyard teams set-budget research-agent --daily 5 --alert-percent 80
switchyard keys create docs-search --name citewise --quiet > /keys/citewise
switchyard keys create research-agent --name agentwatch --quiet > /keys/agentwatch
echo "teams and keys ready"
