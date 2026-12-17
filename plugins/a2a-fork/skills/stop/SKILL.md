---
description: A2A fork 서버를 끈다. 인자 없이 부르면 이 세션의 서버, --all 이면 전부.
argument-hint: "[이름...] [--all]"
disable-model-invocation: true
allowed-tools: Bash(python3 ${CLAUDE_PLUGIN_ROOT}/scripts/a2a_fork.py:*)
---

!`python3 ${CLAUDE_PLUGIN_ROOT}/scripts/a2a_fork.py stop --session ${CLAUDE_SESSION_ID} $ARGUMENTS`

위 출력이 종료 처리 결과다(이름 없이 부르면 이 세션이 띄운 서버가 대상). 프로세스를 따로 확인하거나 명령을 더 실행하지 말고 결과를 한 줄로 알린다. 대상이 없다고 나오면 `/a2a-fork:status` 로 이름을 확인하라고 안내한다.
