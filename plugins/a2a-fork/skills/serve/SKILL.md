---
description: 지금 세션을 fork 해 A2A 서버로 띄운다. 클라이언트(a2a CLI 등)가 이 세션의 맥락을 가진 에이전트에게 질문·작업을 보낼 수 있다. 기본 쓰기 허용·0.0.0.0 바인딩(LAN 이 사설 대역이면 그 대역 허용), --read-only 로 읽기 전용.
argument-hint: "[--read-only] [--allow-tool 'Bash(docker exec:*)'] [--disallow-tool 'Bash(gh:*)'] [--host 127.0.0.1 | --allow-ip 192.168.0.0/24] [--name 이름] [--port N] [--token-file 경로 | --random-token]"
disable-model-invocation: true
allowed-tools: Bash(python3 ${CLAUDE_PLUGIN_ROOT}/scripts/a2a_fork.py:*)
---

## 서버 시작 결과

!`python3 ${CLAUDE_PLUGIN_ROOT}/scripts/a2a_fork.py start --session ${CLAUDE_SESSION_ID} $ARGUMENTS`

## 할 일

위 결과를 사용자에게 짧게 정리해 알린다.

- 성공했으면 URL·권한 모드(read-only / read-write)·클라이언트 명령(`a2a send ...`)을 그대로 보여 준다. 토큰 원문은 출력에 없으면 옮기지 않는다.
- 요청마다 이 세션의 **사본**(`claude -p --resume <이 세션> --fork-session`)이 답한다. 이 세션의 대화 기록은 바뀌지 않는다. 같은 `--context-id` 로 보낸 다음 요청은 같은 사본을 이어 받는다.
- read-write 이면: 사본이 이 작업 디렉터리의 파일을 실제로 고칠 수 있다고 한 줄 경고한다. `git`·`gh` 가 기본 허용이라 작업 트리·원격 저장소를 바꿀 수 있다는 점도 함께 적는다. read-only 이면 사본은 `Read`·`Glob`·`Grep`(과 `--allow-tool` 로 연 것)만 쓸 수 있다고 적는다. 추가 허용 도구(`--allow-tool`)·금지 도구(`--disallow-tool`)가 있으면 함께 적고, 넓은 규칙(예: `Bash(docker exec:*)` = 모든 컨테이너에서 아무 명령)이면 그 범위를 한 줄로 알린다.
- 출력의 `IP 필터:` 줄(허용·거부·신뢰 프록시)과 `주의:` 줄이 있으면 그대로 옮긴다. 허용 목록이 루프백뿐이면(사설 LAN 이 아니라 사설 대역 자동 허용이 없을 때) 원격에서는 접속할 수 없다고 알려 준다.
- IP 필터 원칙: 허용 대역은 호스트 IP 로 정한다. **사설 대역 호스트**는 그 호스트가 속한 사설 대역 + 루프백만(자동 허용과 같다) — 다른 사설 대역이나 Docker 대역(172.x·192.168.65.x 등)을 덧붙이지 않는다. 다시 띄울 때도 기존 허용 목록을 그대로 옮기지 말고, 필요하면 서버 로그의 `http <IP>` 줄로 실제 접속 주소를 확인한다. **공인 대역 호스트**는 자동 허용이 없으므로 원격 클라이언트 IP/CIDR 을 `--allow-ip` 로 직접 지정해야 한다고 알려 준다.
- 실패했으면 오류 줄과 로그 경로를 보여 주고 원인을 한 줄로 설명한다. 서버를 다시 띄우려고 직접 명령을 실행하지 않는다.
- 끝내는 법: `/a2a-fork:stop`.
