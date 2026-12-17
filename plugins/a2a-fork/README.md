# a2a-fork

지금 쓰고 있는 Claude Code 세션을 **fork 해서 A2A(Agent2Agent) 서버로 띄우는** 플러그인이다.
다른 에이전트나 사람이 [`a2a` CLI](https://github.com/a2aproject/a2a-cli) 같은 A2A 클라이언트로 이 세션의 맥락(대화·작업 디렉터리)을 가진 에이전트에게 질문하거나 작업을 맡길 수 있다.

## 동작

- 요청이 오면 `claude -p --resume <이 세션> --fork-session` 으로 **사본**을 만들어 답한다. 원래 세션의 대화 기록은 바뀌지 않는다.
- 같은 `contextId` 로 온 다음 요청은 같은 사본을 `--resume` 으로 이어 받는다. 새 context 는 그 시점의 원래 세션에서 새로 fork 한다.
- A2A **JSON-RPC** 바인딩을 구현한다. v1.0 메서드(`SendMessage`·`GetTask`·`CancelTask`·`ListTasks`)와 v0.3 메서드(`message/send`·`tasks/get`·`tasks/cancel`)를 모두 받는다. 스트리밍은 없다(카드에 `streaming: false`). 오래 걸리는 작업은 `working` 상태로 먼저 돌려주고, 클라이언트가 `GetTask` 로 폴링한다.
- 에이전트 카드: `GET /.well-known/agent-card.json` (인증 없음, 세션 내용은 담지 않음).
- 그 밖의 요청은 모두 `Authorization: Bearer <token>` 이 필요하다. 토큰은 아래 순서로 정하고 `~/.claude/a2a-fork/servers/<이름>.json`(권한 0600)에 둔다: `--token-file 경로` > 환경변수 `A2A_FORK_TOKEN` > **고정 토큰** `~/.claude/a2a-fork/token` > 시작마다 무작위. `--random-token` 이면 고정 토큰을 무시하고 이번만 무작위로 만든다.
- 고정 토큰: `python3 scripts/a2a_fork.py set-token <값>` (값 생략 시 무작위 생성, `-` 면 stdin) · `set-token --clear` 로 삭제. 다음 `start` 부터 적용된다. 고정하면 재시작해도 원격 클라이언트의 `--auth` 를 바꾸지 않아도 되지만, 짧은 값은 같은 망에서 추측될 수 있다.
- 기본으로 `0.0.0.0`(모든 IPv4 인터페이스)에 바인딩한다. 로컬만 열려면 `--host 127.0.0.1`. 앞단 IP 필터는 아래 절.

## IP 필터

인증보다 먼저 **연결 단계**에서 거른다. 허용 목록 밖이면 HTTP 를 처리하기 전에 소켓을 닫는다(카드 조회도 막힌다).

허용 대역은 **서버를 띄우는 컴퓨터(호스트)의 IP** 를 보고 정한다.

- **사설 대역 호스트**: 호스트 IP 가 속한 사설 대역 하나와 루프백만 연다. `--allow-ip` 없이 띄우면 자동으로 이렇게 된다 — 호스트가 10.x 이면 `10.0.0.0/8` 만, 192.168.x 이면 `192.168.0.0/16` 만. 호스트가 속하지 않은 다른 사설 대역(예: 10.x 호스트에서 `172.16.0.0/12`·`192.168.0.0/16`)은 열지 않는다. Docker 대역(`172.17.0.0/16`, Docker Desktop `192.168.65.0/24` 등)도 마찬가지로, 컨테이너 안의 클라이언트가 이 서버를 실제로 부를 때만 `--allow-ip` 로 그 대역을 좁혀서 더한다. 기존 서버의 허용 목록을 근거 없이 그대로 옮기지 않는다 — 서버 로그의 `http <IP>` 줄로 실제 접속 주소를 확인한다.
- **공인 대역 호스트**: 자동 허용이 없다(루프백만). 원격 클라이언트의 IP/CIDR 을 `--allow-ip` 로 **직접 지정**해야 한다. 대역 전체(`0.0.0.0/0` 등)를 열지 말고, 가능하면 TLS 프록시 뒤에 두고 `--trusted-proxy`·`--public-url` 을 함께 준다.

| 옵션 | 뜻 |
|---|---|
| `--host ADDR` | 바인딩 주소. 기본 `0.0.0.0` 이면 카드 URL 은 LAN IP 로 만든다 (`--public-url` 로 바꿀 수 있음). `127.0.0.1` 이면 로컬만 |
| `--allow-ip CIDR` | 허용 IP/CIDR. 반복하거나 쉼표로 나열한다. **없으면** 루프백이 아닌 주소에 바인딩할 때 LAN IP 가 RFC 1918 사설 대역이면 **그 대역 전체 + 루프백**을 허용한다: 10.x → `10.0.0.0/8`, 172.16~31.x → `172.16.0.0/12`, 192.168.x → `192.168.0.0/16`. 사설 대역이 아니거나 루프백 바인딩이면 루프백(127.0.0.0/8, ::1)만 |
| `--deny-ip CIDR` | 거부 IP/CIDR. 허용보다 우선한다 |
| `--trusted-proxy CIDR` | 이 범위에서 온 연결만 `X-Forwarded-For` 를 믿는다. 오른쪽부터 읽어 처음 나오는 신뢰 프록시가 아닌 주소를 실제 클라이언트로 보고 다시 거른다. 그 밖의 연결이 보낸 `X-Forwarded-For` 는 무시한다 |

```text
/a2a-fork:serve --host 0.0.0.0 --allow-ip 192.168.0.0/24,10.0.0.5 --deny-ip 192.168.0.99
/a2a-fork:serve --host 127.0.0.1 --trusted-proxy 127.0.0.1 --allow-ip 203.0.113.0/24 --public-url https://a2a.example.com/
```

IPv4-mapped IPv6 주소(`::ffff:a.b.c.d`)는 IPv4 로 보고 비교한다. 차단은 서버 로그(`~/.claude/a2a-fork/logs/<이름>.log`)에 `차단` 으로 남는다. `/a2a-fork:status` 가 바인딩 주소와 필터를 보여 준다.

## 권한

| 모드 | claude 옵션 | 허용 도구 |
|---|---|---|
| `--read-only` | `--permission-mode dontAsk --permission-prompts none --tools Read,Glob,Grep --strict-mcp-config` | `Read`, `Glob`, `Grep` 만 |
| 기본 (`--write`) | `--permission-mode acceptEdits --permission-prompts none` | `Read`, `Glob`, `Grep`, `Edit`, `Write`, `NotebookEdit` (작업 디렉터리 안), `Bash(git:*)`, `Bash(gh:*)` |
| `--allow-tool RULE` (반복) | `--allowedTools` 에 추가 | 예: `'Bash(uv run pytest:*)'`, `'Bash(docker exec:*)'` |
| `--disallow-tool RULE` (반복) | `--disallowedTools` | 허용보다 우선한다. 예: `'Bash(gh:*)'` |

### 읽기 전용 — `--read-only`

사본이 **쓸 수 있는 내장 도구 자체**를 `Read`·`Glob`·`Grep` 으로 제한한다(`--tools`). 허용 목록(`--allowedTools`)만 줄이는 것이 아니라서 사용자·프로젝트 `settings.json` 의 allow 규칙으로도 `Edit`·`Write`·`Bash` 를 다시 열 수 없다. `--strict-mcp-config` 로 사용자 MCP 서버도 싣지 않는다. `git`·`gh` 도 없다.

- 질문만 받는 창구(코드·문서 읽고 답하기)에 쓴다.
- 더 필요하면 `--allow-tool` 로 좁게 연다. 예: `--allow-tool 'Bash(git log:*)' --allow-tool 'Bash(git diff:*)'`. 규칙의 도구 이름(`Bash`)이 `--tools` 에 더해지므로, 이때부터는 `settings.json` 의 Bash allow 규칙도 사본에 적용된다.
- MCP 도구(`mcp__…`)는 `--allow-tool` 로 열 수 없다(MCP 서버를 싣지 않으므로).
- 카드와 사본의 시스템 프롬프트에 `read-only` 로 표시된다.

### 쓰기 모드의 기본 허용 Bash — `git`·`gh`

기본(쓰기) 모드는 `Bash(git:*)`·`Bash(gh:*)` 를 기본 허용한다.

- `git` 은 작업 트리를 바꾸고(`checkout`·`reset`·`commit`) 원격에 올릴 수 있다(`push`).
- `gh` 는 원격 저장소를 바꿀 수 있다(PR·이슈 생성, 병합 등).
- 막으려면 `--disallow-tool 'Bash(git:*)'`·`--disallow-tool 'Bash(gh:*)'` 를 준다. 일부만 막을 수도 있다: `--disallow-tool 'Bash(git push:*)'`.

### 추가 도구 — `--allow-tool`

그 밖의 Bash 명령과 도구는 `--allow-tool` 로만 연다. 규칙은 Claude Code 권한 규칙 문법 그대로다.

- `'Bash(명령 접두:*)'` — 그 접두로 시작하는 명령 전부. 따옴표로 감싸 셸이 `*`·`()` 를 풀지 않게 한다.
- 접두가 넓을수록 넓게 열린다. `'Bash(docker exec:*)'` 는 **모든 컨테이너에서 아무 명령**이나 실행하게 한다 — 컨테이너 안의 접속 정보(`.env`, DB 계정)로 DB 에 붙을 수도 있다는 뜻이다. 필요하면 `'Bash(docker exec 컨테이너이름:*)'` 처럼 좁힌다.
- 읽기 전용 서버에 `--allow-tool` 로 Bash 를 열면 그 명령은 파일·외부 상태를 바꿀 수 있다. 읽기 명령의 접두로만 연다(`git log`·`git diff`, `docker exec 이름 cat` 등).
- 허용한 도구는 `start`·`status` 출력의 `권한` 줄(`read-write + Bash(docker exec:*)`)과 `~/.claude/a2a-fork/servers/<이름>.json` 의 `allow_tool` 에 남는다. 다시 띄울 때 기존 서버의 `allow_tool` 을 옮기되, 지금도 필요한 것만 넣는다.

권한은 **서버를 띄우는 사람이 정한다.** 클라이언트는 바꿀 수 없다. 허용되지 않은 도구는 묻지 않고 거부된다.
사용자·프로젝트 설정(`settings.json` 의 allow 규칙, `CLAUDE.md`)은 사본에도 그대로 적용되므로, 쓰기 모드에서는 거기서 넓게 허용한 도구도 사본이 쓸 수 있다. 읽기 전용은 `--tools` 로 내장 도구 자체를 제한하므로 그 규칙이 `Read`·`Glob`·`Grep`(과 `--allow-tool` 의 도구) 밖으로 넓히지 못한다.

## 사용

```text
/a2a-fork:serve                                    # 쓰기 허용 · 0.0.0.0 · LAN 사설 대역 허용
/a2a-fork:serve --read-only                        # 읽기 전용
/a2a-fork:serve --host 127.0.0.1                   # 로컬만
/a2a-fork:serve --allow-tool 'Bash(uv run pytest:*)' --name review --model sonnet
/a2a-fork:serve --name docker --port 50177 --allow-tool 'Bash(docker exec:*)'           # 컨테이너 안 명령 허용
/a2a-fork:serve --read-only --allow-tool 'Bash(git log:*)' --allow-tool 'Bash(git diff:*)'   # 읽기 전용 + git 조회
/a2a-fork:status
/a2a-fork:stop                                     # 이 세션이 띄운 서버
/a2a-fork:stop --all
```

`serve` 의 그 밖의 옵션: `--port`, `--host`, `--allow-ip`, `--deny-ip`, `--trusted-proxy`, `--public-url`, `--description`, `--max-turns`, `--blocking-wait`(기본 20초), `--task-timeout`(기본 1800초), `--max-concurrent`(기본 2), `--model`.

### 클라이언트

`serve` 가 출력하는 명령을 그대로 쓴다. 토큰은 함께 들어 있는 자격 증명 도우미가 `Authorization` 헤더로 넣어 준다(Bazel credential helper 프로토콜).

자격 증명 도우미는 **서버를 띄운 기기의** `~/.claude/a2a-fork/servers/` 를 읽는다. 다른 기기에서 부르면 헤더를 넣지 못해 `401` 이 난다 — 그때는 서버 기기에서 `token <이름>` 으로 토큰을 꺼내 `--auth "Bearer <토큰>"` 으로 보낸다. 토큰은 서버를 다시 띄울 때마다 바뀐다. 인증 실패는 서버 로그에 `인증 실패 <IP>: <사유>` 로 남는다.

```bash
a2a send -a http://127.0.0.1:<port>/ --credential-helper 127.0.0.1=<plugin>/bin/a2a-fork-credential "이 PR 에서 위험한 변경이 뭐야?"
a2a send -a http://127.0.0.1:<port>/ --credential-helper 127.0.0.1=<plugin>/bin/a2a-fork-credential --context-id <ctx> "그 부분 고쳐 줘"
# 토큰을 직접 쓰려면
a2a send -a http://127.0.0.1:<port>/ --auth "Bearer $(python3 <plugin>/scripts/a2a_fork.py token <이름>)" "질문"
```

### 터미널에서 직접

```bash
python3 scripts/a2a_fork.py start --session <uuid> --cwd <원래 세션 디렉터리> [--read-only]
python3 scripts/a2a_fork.py status | stop <이름> | token <이름> | set-token [값|-] [--clear]
```

`--session auto`(기본)는 `--cwd` 의 가장 최근 대화 기록을 고른다.

## 요구 사항

- `claude` CLI (`--fork-session`·`--permission-prompts` 를 지원하는 버전), Python 3.9+ (표준 라이브러리만 사용)
- 클라이언트용 `a2a` CLI (선택)

## 주의

- 쓰기 모드(기본) 사본은 원래 세션과 **같은 디렉터리**의 파일을 실제로 고친다. 원래 세션에서 작업 중인 파일과 겹치지 않게 쓴다.
- 읽기 전용 모드는 `--allow-tool` 로 연 명령만 예외로 실행한다 (위 「권한」).
- 기본(`0.0.0.0`)처럼 외부에 열면 토큰이 평문 HTTP 로 오간다. 믿을 수 있는 망이 아니면 TLS 프록시 뒤에 두고 `--trusted-proxy`·`--public-url` 을 준다. IP 필터는 인증을 대신하지 않는다 — 토큰 검사는 그대로 한다.
- 서버와 작업 상태는 메모리에만 있다. 서버를 다시 띄우면 이전 task·context 는 사라진다.
- 요청마다 실제 Claude 호출 비용이 든다. 작업 메타데이터의 `costUsd` 로 확인한다.
