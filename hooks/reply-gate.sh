#!/bin/bash
# reply-gate.sh — Stop hook (B2, soft→hard): 외부 채널(Discord) 사용자 인바운드에
#   reply 도구로 응답하지 않은 채 종료하려 하면 1턴 연장 + 발송 리마인드 주입.
# 근거: discord-comms.md §1 — 사용자는 터미널이 아니라 Discord 를 본다. 04-synthesis B2 (전봇 회귀 ★★).
# fail-open: transcript 부재/파싱실패/python 부재/재귀/비-Discord turn → 정상 종료 허용.
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib/hookkit.sh"
hk_failopen
hk_read_input
hk_stop_active && hk_allow_stop
TRANSCRIPT="$(hk_transcript)"
[ -n "$TRANSCRIPT" ] || hk_allow_stop
[ -f "$TRANSCRIPT" ] || hk_allow_stop
command -v python3 >/dev/null 2>&1 || hk_allow_stop

RESULT="$(TR="$TRANSCRIPT" python3 2>/dev/null <<'PY'
import json, os, re
path = os.environ["TR"]
# 선택: REPLY_GATE_OWNER_IDS(쉼표로 구분한 주인 계정 ID)를 주면 주인이 보낸 글과 Slack DM 만 인바운드로 센다(봇끼리 글은 안 셈).
# 비었거나 없으면 모든 외부 채널 인바운드를 센다.
OWNER_IDS = {x.strip() for x in os.environ.get("REPLY_GATE_OWNER_IDS", "").split(",") if x.strip()}
HEAD_RE = re.compile(r'<channel((?:\s+[\w:.-]+="[^"]*")+)\s*>')
ATTR_RE = re.compile(r'([\w:.-]+)="([^"]*)"')
SPACE_RE = re.compile(r'\s*')
REMINDER, REMINDER_END = "<system-reminder>", "</system-reminder>"
SLACK = {"slack-channel", "slack"}   # Slack 브리지의 서버 이름(source 는 «서버» 또는 «plugin:플러그인:서버»)


def head_at(text):
    """글이 채널 태그로 시작하는 자리(앞의 빈칸과 system-reminder 는 건너뜀)."""
    at = SPACE_RE.match(text).end()
    while text.startswith(REMINDER, at):
        end = text.find(REMINDER_END, at)
        if end < 0:
            break
        at = SPACE_RE.match(text, end + len(REMINDER_END)).end()
    return at


def from_owner(m, content):
    """주인이 채널로 보낸 글인가. 한 줄에서 글 맨 앞의 채널 태그 하나만 본다 — 본문이나 뒤 블록에 예로 적힌 태그는 누가 적었든 안 본다.
    Claude Code 는 채널 글의 줄에 origin.kind = "channel" 을 적는다. 다른 kind(다른 세션이 보낸 글 등)와, 출처를 적는 판인데 origin 이 없는 글(터미널에서 친 글)은 채널 글이 아니다.
    출처 칸이 아예 없는 줄은 태그로 시작해 </channel> 로 끝날 때만 채널 글로 본다."""
    origin = m.get("origin")
    if isinstance(origin, dict):
        if origin.get("kind") != "channel":
            return False
    elif "promptSource" in m or "turnOrigin" in m:
        return False
    texts = [content] if isinstance(content, str) else [b["text"] for b in content if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str)]
    text = next((t for t in texts if head_at(t) < len(t)), "")   # 빈칸과 system-reminder 뿐인 블록은 건너뛴 첫 글
    head = HEAD_RE.match(text, head_at(text))
    if not head or not (isinstance(origin, dict) or text.rstrip().endswith("</channel>")):
        return False
    attrs = dict(ATTR_RE.findall(head[1]))
    if attrs.get("source", "").rsplit(":", 1)[-1] in SLACK:   # Slack: user = 계정 ID · channel 이 D 로 시작하면 DM
        return attrs.get("user") in OWNER_IDS or bool(re.fullmatch(r"D[0-9A-Z]+", attrs.get("channel", "")))
    return attrs.get("user_id") in OWNER_IDS   # Discord 등: user 는 표시 이름이라 안 본다


BLOCK = 1 << 20   # 뒤에서부터 1MB 씩 읽는다(기록 전체를 메모리에 올리지 않는다)


def lines_from_end(f):
    """파일 끝에서부터 LF 단위의 온전한 줄. 조각 경계에 걸린 줄은 앞 조각과 붙인 뒤에만 내준다."""
    pos = f.seek(0, os.SEEK_END)
    tail = []   # 아직 시작을 못 찾은 줄의 조각들(뒤 조각부터)
    while pos > 0:
        step = min(BLOCK, pos)
        pos -= step
        f.seek(pos)
        parts = f.read(step).split(b"\n")
        if len(parts) == 1:
            tail.append(parts[0])
            continue
        yield b"".join([parts[-1]] + tail[::-1])
        for i in range(len(parts) - 2, 0, -1):
            yield parts[i]
        tail = [parts[0]]
    yield b"".join(tail[::-1])


def event(ln):
    """한 줄 -> inbound / reply / None."""
    try:
        m = json.loads(ln)
    except Exception:
        return None
    if m.get("type") not in ("user", "assistant"):
        return None
    msg = m.get("message", {})
    if not isinstance(msg, dict):
        return None
    role = msg.get("role")
    content = msg.get("content")
    if role == "user":
        try:
            if isinstance(content, str):
                blob = content
            elif isinstance(content, list) and not any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
                blob = json.dumps(content, ensure_ascii=False)
            else:
                blob = ""  # tool_result 등 비-인바운드 = 인용된 <channel source=> 유령 인바운드 회귀 차단 (2026-08-06)
        except Exception:
            blob = ""
        if "<channel source=" in blob and (not OWNER_IDS or from_owner(m, content)):        # 외부 채널 인바운드 (tool_result 등은 미해당)
            return "inbound"
    elif role == "assistant":
        if isinstance(content, list):
            for b in content:
                if isinstance(b, dict) and b.get("type") == "tool_use":
                    name = b.get("name", "") or ""
                    # react (non-verbal ack) also counts as reaching the user (2026-08-08):
                    # a deliberate emoji-ack to a pure acknowledgement is not "no response" —
                    # treating it as a violation pushed agents into infinite thank-you loops.
                    # Any external-channel reply tool counts (Discord plugin or the Slack
                    # bridge, 2026-09-23): the inbound gate above already accepts every
                    # <channel source=...> tag, so the answer side must accept every bridge.
                    if ("discord" in name or "slack-channel" in name) and ("reply" in name or "react" in name):
                        return "reply"
    return None


def last_event(f):
    """끝에서부터 읽어 처음 만나는 사건. reply 가 먼저면 답함, inbound 가 먼저면 미답."""
    for raw in lines_from_end(f):
        # 빠른 거르개: 이 글자들이 하나도 없는 줄은 inbound 도 reply 도 될 수 없다(\u = 이스케이프로 적힌 경우)
        if not (b"channel source=" in raw or b"discord" in raw or b"slack-channel" in raw or b"\\u" in raw):
            continue
        # 옛 판과 같은 줄 나눔(str.splitlines: U+2028 등도 줄 끝)
        for ln in reversed(raw.decode("utf-8").splitlines()):
            ln = ln.strip()
            if ln:
                found = event(ln)
                if found:
                    return found
    return None


def breaks_scan(m):
    """옛 판이 죽던 줄인가: 객체가 아닌 JSON, 또는 도구 이름이 숫자·true 라서 답 도구인지 따질 수 없는 줄."""
    if not isinstance(m, dict):
        return True
    msg = m.get("message")
    if m.get("type") not in ("user", "assistant") or not isinstance(msg, dict) or msg.get("role") != "assistant" or not isinstance(msg.get("content"), list):
        return False
    return any(isinstance(b, dict) and b.get("type") == "tool_use" and b.get("name") and not isinstance(b["name"], (str, list, dict)) for b in msg["content"])


def readable(f):
    """막기 직전 확인: 옛 판은 UTF-8 이 깨졌거나 위 꼴의 줄이 있으면 죽고 통과시켰다. 같게 둔다."""
    f.seek(0)
    for raw in f:
        for ln in raw.decode("utf-8").splitlines():
            ln = ln.strip()
            if not ln or (ln.startswith("{") and '"name"' not in ln and "\\u" not in ln):   # 이름 칸이 없는 객체는 볼 것이 없다(\u = 이스케이프로 적힌 경우)
                continue
            try:
                m = json.loads(ln)
            except Exception:
                continue
            if breaks_scan(m):
                return False
    return True


try:
    with open(path, "rb") as f:
        violation = last_event(f) == "inbound" and readable(f)
except (OSError, UnicodeDecodeError):
    raise SystemExit(0)
print("VIOLATION" if violation else "OK")
PY
)" || true

if [ "$RESULT" = "VIOLATION" ]; then
  hk_log "B2 reply-gate: 외부 채널(Discord/Slack) 인바운드 미응답 종료 시도 → block"
  hk_block_stop "[reply 게이트 · discord-comms §1] 외부 채널(Discord/Slack) 사용자 인바운드에 그 채널의 reply 도구(mcp__plugin_discord_discord__reply / mcp__slack-channel__reply)로 응답하지 않은 채 종료하려 합니다. 사용자는 터미널이 아니라 그 채널을 보므로 터미널 출력만으로는 도달하지 않습니다. 응답이 필요하면 인바운드가 온 채널의 reply 로 발송하세요. 이미 다른 방식(REST 등)으로 보냈거나 응답이 불필요하면 이 메시지를 무시하고 정상 종료해도 됩니다."
fi
hk_allow_stop
