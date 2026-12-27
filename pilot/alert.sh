#!/bin/sh
# One Slack message when the runner fails, then quiet for six hours: a broken
# runner fails again every minute. Kept apart from runner.py so that it still
# works when runner.py or its environment is what broke.
set -eu
stamp="$HOME/.local/state/dct-runner/alerted"
if [ -n "$(find "$stamp" -mmin -360 2>/dev/null)" ]; then
    exit 0
fi
slack-bot post '#agent-operations' "${DCT_ALERT_MENTION:-} The DCT runner failed on $(uname -n). See: journalctl --user -u dct-runner"
mkdir -p "${stamp%/*}"
touch "$stamp"
