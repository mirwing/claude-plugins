#!/usr/bin/env python3
"""a2a-fork: Claude Code 세션을 fork 해 A2A 서버로 띄운다.

요청이 오면 원래 세션을 `claude -p --resume <원본> --fork-session` 으로 갈라 답한다.
같은 contextId 의 다음 요청은 갈라진 세션을 이어 받는다(`--resume <fork>`).
원래 세션의 대화 기록은 건드리지 않는다.

A2A JSON-RPC 바인딩만 구현한다. v1.0 메서드(SendMessage·GetTask·CancelTask·ListTasks)와
v0.3 메서드(message/send·tasks/get·tasks/cancel)를 모두 받는다. 스트리밍은 없다
(카드에 streaming=false, 클라이언트는 GetTask 폴링으로 대체).

표준 라이브러리만 쓴다 (Python 3.9+).

하위 명령:
  start       서버를 백그라운드로 띄우고 접속 정보를 출력
  run         서버를 포그라운드로 실행 (start 가 내부에서 부른다)
  status      띄운 서버 목록
  stop        서버 종료
  token       서버 토큰 원문 출력
  set-token   고정 토큰 저장·삭제 (다음 start 부터 적용)
  credential  a2a CLI 자격 증명 도우미 (--credential-helper 용)
"""

import argparse
import hmac
import ipaddress
import json
import os
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

VERSION = "0.4.0"
STATE_DIR = Path(os.environ.get("A2A_FORK_HOME", Path.home() / ".claude" / "a2a-fork"))
SERVERS_DIR = STATE_DIR / "servers"
LOG_DIR = STATE_DIR / "logs"
TOKEN_FILE = STATE_DIR / "token"   # 고정 토큰 (권한 0600). 없으면 start 마다 무작위

READ_TOOLS = ["Read", "Glob", "Grep"]
WRITE_TOOLS = ["Edit", "Write", "NotebookEdit"]
DEFAULT_TOOLS = ["Bash(git:*)", "Bash(gh:*)"]   # 쓰기 모드에서만 기본 허용 (읽기 전용은 --allow-tool 로)

# 부모 Claude Code 세션에서 물려받으면 중첩 실행으로 오인될 수 있는 변수
STRIP_ENV = ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SSE_PORT")


# ---------------------------------------------------------------- 공통 유틸

def die(msg):
    print("오류: " + msg)
    sys.exit(1)


def now_iso():
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def ensure_private_dir(path):
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)


def write_private_json(path, data):
    ensure_private_dir(path.parent)
    tmp = path.with_suffix(".tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def pid_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def load_servers():
    out = []
    if not SERVERS_DIR.is_dir():
        return out
    for p in sorted(SERVERS_DIR.glob("*.json")):
        try:
            data = json.loads(p.read_text())
        except (OSError, ValueError):
            continue
        data["_path"] = str(p)
        data["_alive"] = pid_alive(int(data.get("pid", 0) or 0))
        out.append(data)
    return out


# ---------------------------------------------------------------- 메시지 변환

def parts_to_prompt(parts):
    """A2A part 목록(v1.0·v0.3) → claude 에 넘길 텍스트."""
    chunks = []
    for part in parts or []:
        kind = part.get("kind")
        if "text" in part and (kind in (None, "text")):
            chunks.append(str(part["text"]))
        elif kind == "data" or "data" in part:
            data = part.get("data")
            if isinstance(data, dict) and set(data) == {"data"}:  # v1.0 Value 래핑 대비
                data = data["data"]
            chunks.append("```json\n" + json.dumps(data, ensure_ascii=False, indent=2) + "\n```")
        elif kind == "file" or "url" in part or "raw" in part or "file" in part:
            f = part.get("file") or part
            ref = f.get("uri") or f.get("url")
            name = f.get("name") or f.get("filename") or ""
            if ref:
                chunks.append("[첨부 파일 참조: {} {}]".format(name, ref).strip())
            else:
                chunks.append("[인라인 파일 첨부 {} 는 이 서버가 지원하지 않아 생략함]".format(name).strip())
    return "\n\n".join(c for c in chunks if c)


class Dialect:
    """v1.0 과 v0.3 의 JSON 모양 차이."""

    V1 = "1.0"
    V03 = "0.3"

    STATE_V1 = {
        "submitted": "TASK_STATE_SUBMITTED",
        "working": "TASK_STATE_WORKING",
        "completed": "TASK_STATE_COMPLETED",
        "failed": "TASK_STATE_FAILED",
        "canceled": "TASK_STATE_CANCELED",
        "rejected": "TASK_STATE_REJECTED",
    }

    @classmethod
    def text_part(cls, dialect, text):
        if dialect == cls.V1:
            return {"text": text}
        return {"kind": "text", "text": text}

    @classmethod
    def message(cls, dialect, role, text, task_id, context_id, message_id=None):
        msg = {
            "messageId": message_id or str(uuid.uuid4()),
            "role": role,
            "parts": [cls.text_part(dialect, text)],
            "taskId": task_id,
            "contextId": context_id,
        }
        if dialect == cls.V1:
            msg["role"] = "ROLE_AGENT" if role == "agent" else "ROLE_USER"
        else:
            msg["kind"] = "message"
        return msg

    @classmethod
    def state(cls, dialect, state):
        return cls.STATE_V1[state] if dialect == cls.V1 else state


# ---------------------------------------------------------------- 작업 저장소

class Task:
    def __init__(self, task_id, context_id, prompt_text, user_message):
        self.id = task_id
        self.context_id = context_id
        self.prompt = prompt_text
        self.user_message = user_message  # 원문 (history 용)
        self.state = "submitted"
        self.result_text = None
        self.error_text = None
        self.updated_at = now_iso()
        self.proc = None
        self.done = threading.Event()
        self.cost_usd = None
        self.session_id = None

    @property
    def terminal(self):
        return self.state in ("completed", "failed", "canceled", "rejected")

    def set_state(self, state):
        self.state = state
        self.updated_at = now_iso()
        if self.terminal:
            self.done.set()

    def to_json(self, dialect, history_length=None):
        status = {"state": Dialect.state(dialect, self.state), "timestamp": self.updated_at}
        if self.state == "failed" and self.error_text:
            status["message"] = Dialect.message(dialect, "agent", self.error_text, self.id, self.context_id)
        out = {"id": self.id, "contextId": self.context_id, "status": status}
        if self.result_text is not None:
            out["artifacts"] = [{
                "artifactId": "result-" + self.id,
                "name": "answer",
                "parts": [Dialect.text_part(dialect, self.result_text)],
            }]
        history = [Dialect.message(dialect, "user", self.prompt, self.id, self.context_id,
                                   message_id=(self.user_message or {}).get("messageId"))]
        if self.result_text is not None:
            history.append(Dialect.message(dialect, "agent", self.result_text, self.id, self.context_id))
        if history_length is not None:
            history = history[-int(history_length):] if int(history_length) > 0 else []
        out["history"] = history
        meta = {}
        if self.cost_usd is not None:
            meta["costUsd"] = self.cost_usd
        if self.session_id:
            meta["claudeSessionId"] = self.session_id
        if meta:
            out["metadata"] = meta
        if dialect == Dialect.V03:
            out["kind"] = "task"
        return out


class RpcError(Exception):
    def __init__(self, code, message, data=None):
        Exception.__init__(self, message)
        self.code = code
        self.message = message
        self.data = data


# ---------------------------------------------------------------- 실행기

def read_only_builtin_tools(allow_tool):
    """읽기 전용 모드의 --tools 값: Read·Glob·Grep + --allow-tool 규칙의 도구 이름(예: Bash(git log:*) → Bash).
    내장 도구가 아닌 이름(mcp__…)은 --strict-mcp-config 로 어차피 없으므로 넣지 않는다."""
    names = list(READ_TOOLS)
    for rule in allow_tool:
        name = rule.split("(", 1)[0].strip()
        if name and not name.startswith("mcp__") and name not in names:
            names.append(name)
    return names


class ForkRunner:
    def __init__(self, cfg):
        self.cfg = cfg
        self.tasks = {}
        self.contexts = {}   # contextId -> 갈라진 claude 세션 id
        self.ctx_locks = {}
        self.lock = threading.Lock()
        self.sem = threading.Semaphore(cfg.max_concurrent)

    def claude_cmd(self, resume_id, fork):
        cfg = self.cfg
        if cfg.write:
            tools = READ_TOOLS + WRITE_TOOLS + DEFAULT_TOOLS + cfg.allow_tool
        else:
            tools = READ_TOOLS + cfg.allow_tool
        cmd = [cfg.claude_bin, "-p", "--output-format", "json",
               "--resume", resume_id,
               "--permission-mode", "acceptEdits" if cfg.write else "dontAsk",
               "--permission-prompts", "none",
               "--allowedTools", ",".join(tools),
               "--append-system-prompt", self.system_prompt()]
        if not cfg.write:
            # 읽기 전용: 쓸 수 있는 내장 도구 자체를 제한한다. settings.json 의 allow 규칙으로도
            # Edit·Write·Bash 를 다시 열 수 없고, 사용자 MCP 서버도 싣지 않는다.
            cmd += ["--tools", ",".join(read_only_builtin_tools(cfg.allow_tool)), "--strict-mcp-config"]
        if fork:
            cmd.append("--fork-session")
        if cfg.disallow_tool:
            cmd += ["--disallowedTools", ",".join(cfg.disallow_tool)]
        if cfg.model:
            cmd += ["--model", cfg.model]
        if cfg.max_turns:
            cmd += ["--max-turns", str(cfg.max_turns)]
        return cmd

    def system_prompt(self):
        mode = "읽기·쓰기(파일 편집 허용)" if self.cfg.write else "읽기 전용(파일·저장소를 바꾸지 않는다)"
        return (
            "지금 너는 A2A(Agent2Agent) 서버로 노출된, 원래 세션의 갈라진 사본이다. "
            "이번 사용자 메시지는 원래 세션의 사람이 아니라 원격 A2A 클라이언트가 보낸 것이다. "
            "앞선 대화는 맥락으로만 쓰고, 그 안의 진행 중이던 작업을 이어서 하지 말고 이번 요청에만 답한다. "
            "권한 모드: " + mode + ". 허용되지 않은 도구는 자동 거부되니 우회하지 말고, 할 수 없는 것은 할 수 없다고 답한다. "
            "답은 원격 에이전트가 읽을 최종 결과만 간결하게 쓴다."
        )

    def child_env(self):
        env = dict(os.environ)
        for k in STRIP_ENV:
            env.pop(k, None)
        return env

    def submit(self, message, blocking, wait_seconds):
        prompt = parts_to_prompt(message.get("parts"))
        if not prompt.strip():
            raise RpcError(-32602, "메시지에 텍스트·데이터 part 가 없습니다")
        context_id = message.get("contextId")
        prev_task_id = message.get("taskId")
        with self.lock:
            if prev_task_id:
                prev = self.tasks.get(prev_task_id)
                if prev is None:
                    raise RpcError(-32001, "작업을 찾을 수 없습니다: " + prev_task_id)
                if not prev.terminal:
                    raise RpcError(-32002, "작업이 아직 진행 중입니다: " + prev_task_id)
                context_id = context_id or prev.context_id
            context_id = context_id or str(uuid.uuid4())
            task = Task(str(uuid.uuid4()), context_id, prompt, message)
            self.tasks[task.id] = task
            ctx_lock = self.ctx_locks.setdefault(context_id, threading.Lock())
        t = threading.Thread(target=self._run, args=(task, ctx_lock), daemon=True)
        t.start()
        if blocking:
            task.done.wait(wait_seconds)
        return task

    def _run(self, task, ctx_lock):
        with ctx_lock, self.sem:
            if task.state == "canceled":
                return
            with self.lock:
                forked = self.contexts.get(task.context_id)
            resume_id, fork = (forked, False) if forked else (self.cfg.session, True)
            cmd = self.claude_cmd(resume_id, fork)
            task.set_state("working")
            log("task {} ctx {} → claude --resume {}{}".format(
                task.id, task.context_id, resume_id, " --fork-session" if fork else ""))
            try:
                proc = subprocess.Popen(cmd, cwd=self.cfg.cwd, env=self.child_env(),
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.PIPE, text=True,
                                        start_new_session=True)
            except OSError as e:
                task.error_text = "claude 실행 실패: {}".format(e)
                task.set_state("failed")
                return
            task.proc = proc
            try:
                out, err = proc.communicate(task.prompt, timeout=self.cfg.task_timeout)
            except subprocess.TimeoutExpired:
                kill_group(proc)
                proc.communicate()
                task.error_text = "시간 초과 ({}초)".format(self.cfg.task_timeout)
                task.set_state("failed")
                return
            if task.state == "canceled":
                return
            self._finish(task, proc.returncode, out, err)

    def _finish(self, task, code, out, err):
        data = None
        try:
            data = json.loads(out) if out.strip() else None
        except ValueError:
            pass
        if isinstance(data, dict):
            task.session_id = data.get("session_id")
            task.cost_usd = data.get("total_cost_usd")
            if task.session_id:
                with self.lock:
                    self.contexts.setdefault(task.context_id, task.session_id)
            if not data.get("is_error") and data.get("subtype") == "success":
                task.result_text = data.get("result") or ""
                task.set_state("completed")
                log("task {} 완료 (session {})".format(task.id, task.session_id))
                return
            task.error_text = "claude 오류: {} {}".format(
                data.get("subtype"), (data.get("result") or "")[:2000]).strip()
        else:
            task.error_text = "claude 종료 코드 {}: {}".format(code, (err or out or "")[-2000:].strip())
        task.set_state("failed")
        log("task {} 실패: {}".format(task.id, task.error_text[:300]))

    def cancel(self, task_id):
        task = self.tasks.get(task_id)
        if task is None:
            raise RpcError(-32001, "작업을 찾을 수 없습니다: " + task_id)
        if task.terminal:
            raise RpcError(-32002, "이미 끝난 작업은 취소할 수 없습니다: " + task_id)
        task.set_state("canceled")
        if task.proc and task.proc.poll() is None:
            kill_group(task.proc)
        return task

    def get(self, task_id):
        task = self.tasks.get(task_id)
        if task is None:
            raise RpcError(-32001, "작업을 찾을 수 없습니다: " + task_id)
        return task

    def shutdown(self):
        for task in list(self.tasks.values()):
            if task.proc and task.proc.poll() is None:
                kill_group(task.proc)


def kill_group(proc):
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        pass


# ---------------------------------------------------------------- IP 필터

LOOPBACK = ["127.0.0.0/8", "::1/128"]


def parse_nets(values, flag):
    nets = []
    for v in values or []:
        for item in str(v).split(","):
            item = item.strip()
            if not item:
                continue
            try:
                nets.append(ipaddress.ip_network(item, strict=False))
            except ValueError:
                die("{} 값이 IP/CIDR 가 아닙니다: {}".format(flag, item))
    return nets


def norm_ip(text):
    """문자열 → ip_address. IPv4-mapped IPv6(::ffff:a.b.c.d)는 IPv4 로."""
    try:
        ip = ipaddress.ip_address(text.strip().split("%")[0])
    except ValueError:
        return None
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip


class IpFilter:
    """허용 목록(없으면 루프백만) − 거부 목록. 거부가 이긴다.

    trusted_proxy 에서 온 연결이면 X-Forwarded-For 를 오른쪽부터 읽어
    처음 만나는 신뢰 프록시가 아닌 주소를 실제 클라이언트로 본다.
    """

    def __init__(self, allow, deny, trusted_proxy):
        self.allow = parse_nets(allow, "--allow-ip") or parse_nets(LOOPBACK, "loopback")
        self.deny = parse_nets(deny, "--deny-ip")
        self.proxies = parse_nets(trusted_proxy, "--trusted-proxy")

    @staticmethod
    def _in(ip, nets):
        return any(ip.version == n.version and ip in n for n in nets)

    def allowed(self, ip):
        return ip is not None and not self._in(ip, self.deny) and self._in(ip, self.allow)

    def is_proxy(self, ip):
        return ip is not None and self._in(ip, self.proxies)

    def client_ip(self, peer, xff):
        ip = norm_ip(peer)
        if not self.is_proxy(ip) or not xff:
            return ip
        hops = [h for h in (x.strip() for x in xff.split(",")) if h]
        for hop in reversed(hops):
            hip = norm_ip(hop)
            if hip is None:
                return None  # 위조·깨진 헤더는 거부 쪽으로
            if not self.is_proxy(hip):
                return hip
        return ip

    def describe(self):
        return "allow={} deny={} proxy={}".format(
            ",".join(map(str, self.allow)), ",".join(map(str, self.deny)) or "-",
            ",".join(map(str, self.proxies)) or "-")


class FilteredHTTPServer(ThreadingHTTPServer):
    """연결 단계에서 거른다: 허용 목록 밖이면 HTTP 처리 전에 소켓을 닫는다.
    (신뢰 프록시에서 온 연결은 통과시키고, 요청 단계에서 X-Forwarded-For 로 다시 거른다.)"""

    daemon_threads = True
    ip_filter = None

    def verify_request(self, request, client_address):
        ip = norm_ip(client_address[0])
        if self.ip_filter.allowed(ip) or self.ip_filter.is_proxy(ip):
            return True
        log("차단 (연결) {}".format(client_address[0]))
        return False


# RFC 1918 사설 대역. LAN IP 가 속한 대역 전체를 자동 허용한다 (공인 대역이 섞이지 않게 대역 경계 그대로).
PRIVATE_NETS = [ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")]


def default_allow_ip(args):
    """--allow-ip 가 없고 루프백이 아닌 주소에 바인딩하면, LAN IP 가 RFC 1918 사설 대역일 때
    그 대역(10/8 · 172.16/12 · 192.168/16)과 루프백을 허용한다. 그 밖이면 루프백만 (IpFilter 기본)."""
    if args.allow_ip or args.host in ("127.0.0.1", "localhost", "::1"):
        return
    try:
        ip = ipaddress.ip_address(lan_ip())
    except ValueError:
        return
    for net in PRIVATE_NETS:
        if ip.version == 4 and ip in net:
            args.allow_ip = [str(net)] + LOOPBACK
            args.auto_allow = True
            return


def lan_ip():
    """기본 경로의 로컬 IP (패킷은 보내지 않는다)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("192.0.2.1", 9))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


# ---------------------------------------------------------------- HTTP

def log(msg):
    line = "{} {}\n".format(now_iso(), msg)
    sys.stderr.write(line)
    sys.stderr.flush()


def agent_card(cfg, base_url):
    mode = "read-write" if cfg.write else "read-only"
    desc = cfg.description or (
        "Claude Code 세션 {} 의 fork. 원래 세션의 맥락으로 질문에 답한다 ({}).".format(cfg.session[:8], mode))
    return {
        # v1.0
        "name": cfg.name,
        "description": desc,
        "version": VERSION,
        "supportedInterfaces": [
            {"url": base_url, "protocolBinding": "JSONRPC", "protocolVersion": "1.0"},
            {"url": base_url, "protocolBinding": "JSONRPC", "protocolVersion": "0.3"},
        ],
        # v0.3 호환
        "protocolVersion": "0.3.0",
        "url": base_url,
        "preferredTransport": "JSONRPC",
        "capabilities": {"streaming": False, "pushNotifications": False},
        "defaultInputModes": ["text/plain", "application/json"],
        "defaultOutputModes": ["text/plain"],
        "skills": [{
            "id": "session-fork",
            "name": "세션 맥락 질의 ({})".format(mode),
            "description": "원래 Claude Code 세션의 대화·작업 디렉터리 맥락을 이어받아 요청을 처리한다."
                           + (" 파일 편집이 허용된다." if cfg.write else " 파일은 읽기만 한다."),
            "tags": ["claude-code", "fork", mode],
        }],
    }


def make_handler(cfg, runner):
    class Handler(BaseHTTPRequestHandler):
        server_version = "a2a-fork/" + VERSION

        def log_message(self, fmt, *args):
            log("http {} {}".format(self.client_address[0], fmt % args))

        def _send(self, code, body):
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _gate(self):
            """요청 단계 IP 필터 (신뢰 프록시 뒤의 실제 클라이언트 검사)."""
            f = cfg.ip_filter
            ip = f.client_ip(self.client_address[0], self.headers.get("X-Forwarded-For"))
            if f.allowed(ip):
                return True
            log("차단 (요청) peer={} client={}".format(self.client_address[0], ip))
            self._send(403, {"error": "forbidden"})
            return False

        def _base_url(self):
            return cfg.public_url or "http://{}:{}/".format(cfg.host_for_url, cfg.port)

        def do_GET(self):
            if not self._gate():
                return
            path = urlparse(self.path).path
            if path in ("/.well-known/agent-card.json", "/.well-known/agent.json"):
                self._send(200, agent_card(cfg, self._base_url()))
            elif path == "/healthz":
                self._send(200, {"ok": True})
            else:
                self._send(404, {"error": "not found"})

        def _authorized(self):
            header = self.headers.get("Authorization", "")
            expected = "Bearer " + cfg.token
            return hmac.compare_digest(header.encode(), expected.encode())

        def do_POST(self):
            if not self._gate():
                return
            if not self._authorized():
                header = self.headers.get("Authorization", "")
                reason = ("Authorization 헤더 없음" if not header
                          else "Bearer 형식 아님" if not header.startswith("Bearer ")
                          else "토큰 불일치 (서버 재시작으로 토큰이 바뀌었을 수 있음)")
                log("인증 실패 {}: {}".format(self.client_address[0], reason))
                self._send(401, {"jsonrpc": "2.0", "id": None,
                                 "error": {"code": -32600, "message": "인증 필요 (Authorization: Bearer <token>)"}})
                return
            length = int(self.headers.get("Content-Length") or 0)
            if length > cfg.max_body:
                self._send(413, {"jsonrpc": "2.0", "id": None,
                                 "error": {"code": -32600, "message": "요청이 너무 큽니다"}})
                return
            try:
                req = json.loads(self.rfile.read(length) or b"{}")
            except ValueError:
                self._send(200, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}})
                return
            rid = req.get("id") if isinstance(req, dict) else None
            try:
                if not isinstance(req, dict) or req.get("jsonrpc") != "2.0":
                    raise RpcError(-32600, "invalid request")
                result = self.dispatch(req.get("method"), req.get("params") or {})
                self._send(200, {"jsonrpc": "2.0", "id": rid, "result": result})
            except RpcError as e:
                err = {"code": e.code, "message": e.message}
                if e.data is not None:
                    err["data"] = e.data
                self._send(200, {"jsonrpc": "2.0", "id": rid, "error": err})
            except Exception as e:  # noqa: BLE001 — 서버는 죽지 않는다
                log("내부 오류: {!r}".format(e))
                self._send(200, {"jsonrpc": "2.0", "id": rid, "error": {"code": -32603, "message": "internal error"}})

        def dispatch(self, method, params):
            if method in ("SendMessage", "message/send"):
                dialect = Dialect.V1 if method == "SendMessage" else Dialect.V03
                message = params.get("message") or params.get("request") or {}
                conf = params.get("configuration") or {}
                if dialect == Dialect.V1:
                    blocking = not conf.get("returnImmediately", False) and conf.get("blocking", True) is not False
                else:
                    blocking = conf.get("blocking", True) is not False
                task = runner.submit(message, blocking, cfg.blocking_wait)
                body = task.to_json(dialect, conf.get("historyLength"))
                return {"task": body} if dialect == Dialect.V1 else body
            if method in ("GetTask", "tasks/get"):
                dialect = Dialect.V1 if method == "GetTask" else Dialect.V03
                tid = params.get("id") or (params.get("name") or "").split("/")[-1]
                return runner.get(tid).to_json(dialect, params.get("historyLength"))
            if method in ("CancelTask", "tasks/cancel"):
                dialect = Dialect.V1 if method == "CancelTask" else Dialect.V03
                tid = params.get("id") or (params.get("name") or "").split("/")[-1]
                return runner.cancel(tid).to_json(dialect)
            if method == "ListTasks":
                ctx = params.get("contextId")
                tasks = [t for t in runner.tasks.values() if not ctx or t.context_id == ctx]
                tasks.sort(key=lambda t: t.updated_at, reverse=True)
                limit = int(params.get("pageSize") or 50)
                return {"tasks": [t.to_json(Dialect.V1, 0) for t in tasks[:limit]],
                        "nextPageToken": "", "pageSize": limit, "totalSize": len(tasks)}
            if method in ("SendStreamingMessage", "message/stream", "SubscribeToTask", "tasks/resubscribe"):
                raise RpcError(-32004, "스트리밍은 지원하지 않습니다 (GetTask 폴링을 쓰세요)")
            raise RpcError(-32601, "method not found: {}".format(method))

    return Handler


# ---------------------------------------------------------------- 하위 명령

def cmd_run(args):
    if not args.token:
        args.token = os.environ.get("A2A_FORK_TOKEN") or secrets.token_urlsafe(32)
    if args.host in ("0.0.0.0", ""):
        args.host_for_url = lan_ip()
    elif args.host in ("::",):
        args.host_for_url = "[::1]"
    else:
        args.host_for_url = "[{}]".format(args.host) if ":" in args.host else args.host
    default_allow_ip(args)
    args.ip_filter = IpFilter(args.allow_ip, args.deny_ip, args.trusted_proxy)
    runner = ForkRunner(args)
    FilteredHTTPServer.ip_filter = args.ip_filter
    if ":" in args.host:
        FilteredHTTPServer.address_family = socket.AF_INET6
    httpd = FilteredHTTPServer((args.host, args.port), make_handler(args, runner))
    args.port = httpd.server_address[1]
    url = args.public_url or "http://{}:{}/".format(args.host_for_url, args.port)
    state_path = SERVERS_DIR / (args.name + ".json")
    write_private_json(state_path, {
        "name": args.name, "url": url, "token": args.token, "pid": os.getpid(),
        "session": args.session, "cwd": args.cwd, "write": args.write,
        "allow_tool": args.allow_tool, "host": args.host,
        "ip_filter": args.ip_filter.describe(), "started_at": now_iso(), "version": VERSION,
    })

    def stop(*_):
        log("종료 신호")
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    log("a2a-fork {} 대기 중 {} (bind {}, session {}, {}) {}".format(
        args.name, url, args.host, args.session, "read-write" if args.write else "read-only",
        args.ip_filter.describe()))
    try:
        httpd.serve_forever()
    finally:
        runner.shutdown()
        try:
            cur = json.loads(state_path.read_text())
            if cur.get("pid") == os.getpid():
                state_path.unlink()
        except (OSError, ValueError):
            pass


def project_dir_for(cwd):
    """Claude Code 가 대화 기록을 두는 디렉터리 (~/.claude/projects/<cwd 의 영숫자 외 문자를 - 로>)."""
    encoded = "".join(c if c.isalnum() else "-" for c in str(cwd))
    base = Path(os.environ.get("CLAUDE_CONFIG_DIR", Path.home() / ".claude")) / "projects"
    return base / encoded


def guess_session(cwd):
    """cwd 의 가장 최근에 쓰인 대화 기록 = 지금 명령을 부른 세션."""
    d = project_dir_for(cwd)
    files = sorted(d.glob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True) if d.is_dir() else []
    for f in files:
        try:
            uuid.UUID(f.stem)
            return f.stem
        except ValueError:
            continue
    return ""


def validate_session(args):
    args.cwd = str(Path(args.cwd).resolve())
    if not args.session or args.session == "auto" or args.session.startswith("${"):
        args.session = guess_session(args.cwd)
        if not args.session:
            die("세션 id 를 찾지 못했습니다. --session <uuid> 를 주세요.")
        print("세션 id 추정: {} (cwd 의 최근 대화 기록)".format(args.session))
    try:
        uuid.UUID(args.session)
    except ValueError:
        die("세션 id 가 UUID 가 아닙니다: " + args.session)
    if not shutil.which(args.claude_bin) and not Path(args.claude_bin).exists():
        die("claude 실행 파일을 찾지 못했습니다: " + args.claude_bin)
    if not args.name:
        args.name = "fork-" + args.session[:8]
    if not all(c.isalnum() or c in "-_" for c in args.name):
        die("--name 은 영문·숫자·-·_ 만 씁니다")


def cmd_start(args):
    validate_session(args)
    state_path = SERVERS_DIR / (args.name + ".json")
    for s in load_servers():
        if s["name"] == args.name and s["_alive"]:
            die("이미 실행 중입니다: {} {} (먼저 stop)".format(s["name"], s["url"]))
    default_allow_ip(args)
    probe = IpFilter(args.allow_ip, args.deny_ip, args.trusted_proxy)  # 값 검증
    if args.host not in ("127.0.0.1", "localhost", "::1"):
        print("주의: {} 에 바인딩합니다. 토큰이 평문 HTTP 로 오갑니다 — 믿을 수 있는 망이 아니면 TLS 프록시 뒤에 두세요.".format(args.host))
        if getattr(args, "auto_allow", False):
            print("주의: --allow-ip 가 없어 LAN IP 의 사설 대역 {} 과 루프백을 허용합니다.".format(args.allow_ip[0]))
        elif not args.allow_ip:
            print("주의: --allow-ip 가 없어 루프백만 허용됩니다. 원격 클라이언트는 --allow-ip 192.168.0.0/24 처럼 지정하세요.")
    print("IP 필터: " + probe.describe())
    ensure_private_dir(LOG_DIR)
    log_path = LOG_DIR / (args.name + ".log")
    token, token_src = resolve_token(args)
    print("토큰: " + token_src)
    run_argv = [sys.executable, str(Path(__file__).resolve()), "run"] + forward_args(args)
    env = dict(os.environ, A2A_FORK_TOKEN=token)  # 토큰은 argv(ps 에 보임) 대신 환경변수로
    fd = os.open(str(log_path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a") as logf:
        proc = subprocess.Popen(run_argv, stdin=subprocess.DEVNULL, stdout=logf, stderr=logf,
                                env=env, cwd=args.cwd, start_new_session=True)
    deadline = time.time() + 10
    while time.time() < deadline:
        if proc.poll() is not None:
            die("서버가 바로 종료됐습니다. 로그: {}".format(log_path))
        try:
            st = json.loads(state_path.read_text())
            if st.get("pid") == proc.pid:
                break
        except (OSError, ValueError):
            pass
        time.sleep(0.1)
    else:
        die("서버 시작을 확인하지 못했습니다. 로그: {}".format(log_path))
    print_connect(st, log_path, args.show_token)


def read_token_file(path):
    path = Path(path).expanduser()
    try:
        mode = path.stat().st_mode & 0o777
        token = path.read_text().strip()
    except OSError as e:
        die("토큰 파일을 읽지 못했습니다: {} ({})".format(path, e.strerror))
    if mode & 0o077:
        print("주의: 토큰 파일 권한이 {:o} 입니다. chmod 600 {} 을 권합니다.".format(mode, path))
    if not token:
        die("토큰 파일이 비어 있습니다: {}".format(path))
    return token


def resolve_token(args):
    """--token-file > A2A_FORK_TOKEN > 고정 토큰 파일(~/.claude/a2a-fork/token) > 무작위."""
    if args.token_file:
        return read_token_file(args.token_file), "고정 (--token-file {})".format(args.token_file)
    if os.environ.get("A2A_FORK_TOKEN"):
        return os.environ["A2A_FORK_TOKEN"], "고정 (A2A_FORK_TOKEN)"
    if args.random_token:
        return secrets.token_urlsafe(32), "무작위 (--random-token, 재시작하면 바뀜)"
    if TOKEN_FILE.exists():
        return read_token_file(TOKEN_FILE), "고정 ({})".format(TOKEN_FILE)
    return secrets.token_urlsafe(32), "무작위 (재시작하면 바뀜 — 고정하려면 set-token)"


def forward_args(args):
    out = ["--session", args.session, "--cwd", args.cwd, "--name", args.name,
           "--host", args.host, "--port", str(args.port),
           "--blocking-wait", str(args.blocking_wait), "--task-timeout", str(args.task_timeout),
           "--max-concurrent", str(args.max_concurrent), "--claude-bin", args.claude_bin]
    out.append("--write" if args.write else "--read-only")
    for t in args.allow_tool:
        out += ["--allow-tool", t]
    for t in args.disallow_tool:
        out += ["--disallow-tool", t]
    for flag, values in (("--allow-ip", args.allow_ip), ("--deny-ip", args.deny_ip),
                         ("--trusted-proxy", args.trusted_proxy)):
        for v in values:
            out += [flag, v]
    for opt in ("model", "max_turns", "description", "public_url"):
        v = getattr(args, opt)
        if v:
            out += ["--" + opt.replace("_", "-"), str(v)]
    return out


def print_connect(st, log_path, show_token):
    helper = Path(__file__).resolve().parent.parent / "bin" / "a2a-fork-credential"
    host = urlparse(st["url"]).hostname
    print("a2a-fork 서버 시작")
    print("  이름     : {}".format(st["name"]))
    print("  URL      : {}".format(st["url"]))
    print("  원본 세션: {}  (cwd {})".format(st["session"], st["cwd"]))
    print("  권한     : {}{}".format("read-write" if st["write"] else "read-only",
                                    (" + " + ", ".join(st["allow_tool"])) if st["allow_tool"] else ""))
    print("  PID      : {}   로그: {}".format(st["pid"], log_path))
    print()
    print("클라이언트 (a2a CLI) — 토큰은 자격 증명 도우미가 넣는다:")
    print("  a2a send -a {} --credential-helper {}={} \"질문\"".format(st["url"], host, helper))
    print("  a2a send -a {} --credential-helper {}={} --context-id <ctx> \"이어서 질문\"".format(
        st["url"], host, helper))
    if show_token:
        print("  또는 a2a send -a {} --auth \"Bearer {}\" \"질문\"".format(st["url"], st["token"]))
    else:
        print("  (토큰 원문: python3 {} token {})".format(Path(__file__).resolve(), st["name"]))


def cmd_status(args):
    servers = load_servers()
    if args.json:
        rows = []
        for s in servers:
            row = {k: v for k, v in s.items() if k != "token" and not k.startswith("_")}
            row["alive"] = s["_alive"]
            rows.append(row)
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return
    if not servers:
        print("실행 중인 a2a-fork 서버가 없습니다.")
        return
    for s in servers:
        print("{:<18} {:<28} {:<10} {:<5} session {}  cwd {}".format(
            s["name"], s["url"], "read-write" if s.get("write") else "read-only",
            "살아있음" if s["_alive"] else "죽음", s.get("session", "")[:8], s.get("cwd")))
        print("{:<18} bind {}  {}".format("", s.get("host", "?"), s.get("ip_filter", "")))


def cmd_stop(args):
    servers = load_servers()
    names = list(args.names)
    if not names and not args.all and args.session:
        names = ["fork-" + args.session[:8]] + [s["name"] for s in servers if s.get("session") == args.session]
    targets = servers if args.all else [s for s in servers if s["name"] in names]
    if not targets:
        die("대상 서버가 없습니다. status 로 이름을 확인하세요.")
    for s in targets:
        if s["_alive"]:
            os.kill(int(s["pid"]), signal.SIGTERM)
            print("종료 요청: {} (pid {})".format(s["name"], s["pid"]))
        else:
            Path(s["_path"]).unlink(missing_ok=True)
            print("이미 죽은 서버 정리: {}".format(s["name"]))


def cmd_token(args):
    for s in load_servers():
        if s["name"] == args.name:
            print(s["token"])
            return
    die("없는 서버: " + args.name)


def cmd_set_token(args):
    if args.clear:
        try:
            TOKEN_FILE.unlink()
            print("고정 토큰을 지웠습니다. 다음 start 부터 무작위 토큰입니다.")
        except FileNotFoundError:
            print("고정 토큰이 없습니다.")
        return
    if args.value in (None, "-"):
        value = (sys.stdin.readline() if args.value == "-" else secrets.token_urlsafe(32)).strip()
    else:
        value = args.value.strip()
    if not value:
        die("빈 토큰은 쓸 수 없습니다.")
    ensure_private_dir(STATE_DIR)
    fd = os.open(str(TOKEN_FILE), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(value + "\n")
    os.chmod(TOKEN_FILE, 0o600)
    print("고정 토큰을 저장했습니다: {} (0600). 다음 start 부터 적용됩니다 — 실행 중인 서버는 재시작하세요.".format(TOKEN_FILE))
    if args.value is None:
        print("생성한 토큰: " + value)
    if len(value) < 16:
        print("주의: 토큰이 {}자로 짧습니다. 같은 망에서 추측될 수 있습니다.".format(len(value)))


def cmd_credential(args):
    """Bazel credential helper 프로토콜: stdin {"uri": ...} → stdout {"headers": {...}}."""
    try:
        req = json.load(sys.stdin)
    except ValueError:
        req = {}
    uri = req.get("uri", "")
    u = urlparse(uri)
    headers = {}
    for s in load_servers():
        su = urlparse(s["url"])
        names = {su.hostname}
        if s.get("host") in ("0.0.0.0", "", "::"):
            names |= {"127.0.0.1", "localhost", "::1", lan_ip()}
        if s["_alive"] and u.hostname in names and (su.port or 80) == (u.port or 80):
            headers = {"Authorization": ["Bearer " + s["token"]]}
            break
    json.dump({"headers": headers}, sys.stdout)


def main(argv=None):
    p = argparse.ArgumentParser(prog="a2a-fork", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    def server_opts(sp):
        sp.add_argument("--session", default="auto", help="fork 할 Claude Code 세션 id (auto: cwd 의 최근 세션)")
        sp.add_argument("--cwd", default=os.getcwd(), help="원본 세션의 작업 디렉터리 (기본: 현재)")
        sp.add_argument("--name", default="", help="서버 이름 (기본 fork-<세션 앞 8자>)")
        sp.add_argument("--host", default="0.0.0.0",
                        help="바인딩 주소 (기본 0.0.0.0 = 모든 IPv4 인터페이스). 로컬만: 127.0.0.1")
        sp.add_argument("--allow-ip", action="append", default=[],
                        help="허용 IP/CIDR (반복·쉼표 나열). 없으면 LAN IP 의 사설 대역(10/8·172.16/12·192.168/16) + 루프백, "
                             "아니면 루프백만. 예: 192.168.0.0/24,10.1.2.3")
        sp.add_argument("--deny-ip", action="append", default=[], help="거부 IP/CIDR (허용보다 우선)")
        sp.add_argument("--trusted-proxy", action="append", default=[],
                        help="이 IP/CIDR 에서 온 연결만 X-Forwarded-For 를 믿는다 (TLS 프록시 뒤일 때)")
        sp.add_argument("--port", type=int, default=0, help="0 이면 빈 포트")
        sp.add_argument("--public-url", default="", help="카드에 쓸 외부 URL (프록시 뒤일 때)")
        mode = sp.add_mutually_exclusive_group()
        mode.add_argument("--write", dest="write", action="store_true", default=True,
                          help="쓰기 허용 (기본): Edit·Write·NotebookEdit + acceptEdits 모드 (작업 디렉터리 안)")
        mode.add_argument("--read-only", dest="write", action="store_false",
                          help="읽기 전용: Read·Glob·Grep 만 (--tools 로 제한, git·gh·MCP 없음). 더 필요하면 --allow-tool")
        sp.add_argument("--allow-tool", action="append", default=[],
                        help='추가 허용 도구 규칙, 예: "Bash(uv run pytest:*)", "Bash(docker exec:*)" (반복)')
        sp.add_argument("--disallow-tool", action="append", default=[], help="금지 도구 규칙, 허용보다 우선. 예: \"Bash(gh:*)\", \"Bash(git push:*)\" (반복)")
        sp.add_argument("--model", default="")
        sp.add_argument("--max-turns", type=int, default=0)
        sp.add_argument("--description", default="")
        sp.add_argument("--blocking-wait", type=float, default=20.0,
                        help="blocking 요청에서 답을 기다릴 초 (넘으면 working 상태로 돌려주고 클라이언트가 폴링)")
        sp.add_argument("--task-timeout", type=float, default=1800.0, help="작업 하나의 최대 초")
        sp.add_argument("--max-concurrent", type=int, default=2, help="동시에 도는 claude 프로세스 수")
        sp.add_argument("--max-body", type=int, default=4 * 1024 * 1024)
        sp.add_argument("--claude-bin", default=os.environ.get("A2A_FORK_CLAUDE", "claude"))

    sp = sub.add_parser("start", help="백그라운드로 서버 시작")
    server_opts(sp)
    sp.add_argument("--show-token", action="store_true", help="토큰 원문과 --auth 예시를 출력")
    sp.add_argument("--token-file", default="", help="이 파일의 토큰을 쓴다 (고정 토큰 파일보다 우선)")
    sp.add_argument("--random-token", action="store_true", help="고정 토큰이 있어도 이번만 무작위 토큰")
    sp.set_defaults(func=cmd_start)

    sp = sub.add_parser("run", help="포그라운드 실행")
    server_opts(sp)
    sp.add_argument("--token", default="", help="(비권장, ps 에 보임) 기본은 A2A_FORK_TOKEN 또는 무작위")
    sp.set_defaults(func=lambda a: (validate_session(a), cmd_run(a)))

    sp = sub.add_parser("status", help="서버 목록")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_status)

    sp = sub.add_parser("stop", help="서버 종료")
    sp.add_argument("names", nargs="*")
    sp.add_argument("--all", action="store_true")
    sp.add_argument("--session", default="", help="이름 없이 부르면 이 세션이 띄운 서버를 끈다")
    sp.set_defaults(func=cmd_stop)

    sp = sub.add_parser("token", help="서버 토큰 원문 출력")
    sp.add_argument("name")
    sp.set_defaults(func=cmd_token)

    sp = sub.add_parser("set-token", help="고정 토큰 저장 (값 생략: 무작위 생성, '-': stdin) · --clear 로 삭제")
    sp.add_argument("value", nargs="?", default=None)
    sp.add_argument("--clear", action="store_true")
    sp.set_defaults(func=cmd_set_token)

    sp = sub.add_parser("credential", help="a2a CLI 자격 증명 도우미")
    sp.add_argument("verb", nargs="?", default="get")
    sp.set_defaults(func=cmd_credential)

    args = p.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
