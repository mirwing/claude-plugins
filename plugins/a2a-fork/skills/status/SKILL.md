---
description: 이 플러그인으로 띄운 A2A fork 서버 목록(URL·권한·생존 여부)을 보인다.
disable-model-invocation: true
allowed-tools: Bash(python3 ${CLAUDE_PLUGIN_ROOT}/scripts/a2a_fork.py:*)
---

!`python3 ${CLAUDE_PLUGIN_ROOT}/scripts/a2a_fork.py status`

위 목록을 그대로 보여 준다. 토큰은 표시하지 않는다.
