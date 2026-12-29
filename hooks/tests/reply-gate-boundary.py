"""reply-gate 1MB 조각 경계 사례. 큰 기록은 저장소에 두지 않고 여기서 임시로 만들어 훅에 넣는다.

사용: reply-gate-boundary.py straddle|long-work|hangul-split|open-tags  — 훅의 출력을 그대로 찍는다(넷 다 막아야 한다).
open-tags = 주인 글 뒤에 닫히지 않은 채널 태그가 1MB 이어지는 봇 글. 글 길이에 비례하는 시간 안에 끝나야 한다(LIMIT 초를 넘기면 실패).
"""
import json
import os
import subprocess
import sys
import tempfile

BLOCK = 1 << 20
LIMIT = 30
HOOK = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "reply-gate.sh")


def line(obj):
    return json.dumps(obj, ensure_ascii=False).encode("utf-8") + b"\n"


def inbound(text):
    return line({"type": "user", "message": {"role": "user", "content": '<channel source="slack">' + text + "</channel>"}})


def work(size):
    """답 도구가 없는 작업 줄. 줄 길이(줄바꿈 포함)를 정확히 size 바이트로 맞춘다."""
    def make(pad):
        return line({"type": "assistant", "message": {"role": "assistant", "content": [
            {"type": "tool_use", "id": "x", "name": "Bash", "input": {"command": "a" * pad}}]}})
    return make(size - len(make(0)))


def build(kind):
    if kind == "long-work":                       # 받은 글 뒤로 답 없이 3.5MB
        data = inbound("go") + work(1000) * 3670
        assert len(data) > 3.5 * 1000 * 1000
        return data
    if kind == "open-tags":
        owner = line({"type": "user", "message": {"role": "user", "content": '<channel source="slack" user="U000OWNER">go</channel>'}})
        return owner + line({"type": "user", "message": {"role": "user", "content": "<channel source=" * 65536}})
    head = inbound("가" * 2000)
    # 뒤에서 첫 조각 경계(끝에서 BLOCK 바이트)가 받은 글 줄의 한가운데 오게 뒤 줄 길이를 잡는다
    first_hangul = head.index("가".encode("utf-8"))
    at = first_hangul + 3 * 1000 + (1 if kind == "hangul-split" else 0)
    after = BLOCK - (len(head) - at)
    data = work(500) + head + work(after)
    cut = data[len(data) - BLOCK]
    assert len(data) - BLOCK - 500 == at, "경계 자리가 어긋남"
    assert (0x80 <= cut <= 0xBF) == (kind == "hangul-split"), "글자 안/밖 자리가 어긋남"
    return data


with tempfile.TemporaryDirectory() as tmp:
    path = os.path.join(tmp, "transcript.jsonl")
    with open(path, "wb") as f:
        f.write(build(sys.argv[1]))
    run = subprocess.run(["bash", HOOK], input=json.dumps({"transcript_path": path, "stop_hook_active": False}),
                         capture_output=True, text=True, timeout=LIMIT)
    sys.stdout.write(run.stdout)
