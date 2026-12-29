---
title: GraphRAG 수동 설치 가이드
order: 6
---

# GraphRAG 서버 (Tier 1) 수동 설치

자동 설치 (`install-graphrag.sh --apply`)가 실패하면 본 가이드 따라 수동 진행.

## 요구 환경

- Python 3.11+ (venv 지원)
- 4GB+ RAM
- vault root (Obsidian 사용 가정; 인덱스 대상 경로는 vendored CLI의 `--vault` 옵션으로 지정)

## 단계

1. vault 안 `.team-os/graphrag/` 폴더 신설 (또는 git clone 으로 가져옴)
2. `python3 -m venv .venv`
3. `.venv/bin/pip install -r requirements.txt`
4. `bash scripts/install-graphrag.sh --apply` — vendor(`vendor/graphrag/scripts/`)에서 인덱스 빌드 + `search_server` 기동(자동)

## 검증

```bash
curl http://127.0.0.1:8400/health
# 응답: {"status":"ok","index_version":"..."}
```

## 자원 자동 점검 (RAM)

`install-graphrag.sh` preflight 가 RAM 을 자동 점검합니다. **8GB 미만이면 GraphRAG(Tier 1) 비권장** — 메모리 과다로 thrash 위험. 이 경우 자동으로 **Obsidian CLI(Tier 2) 사용을 권고**하고, `--apply` 는 중단됩니다(`GRAPHRAG_FORCE=1` 로 강행 가능). 저사양 머신은 `bash scripts/install-obsidian-cli.sh` 로 Tier 2 를 쓰세요.

## 업데이트할 때

**1. 켜져 있는 서버를 끕니다.** 이미 켜져 있는 검색 서버는 끄기 전까지 옛 버전으로 남아 있습니다. 컴퓨터를 한 번 다시 켜거나, 업데이트하기 전에 아래 명령을 붙여 넣으세요(macOS, Linux, WSL). 설치 프로그램이 켠 서버가 이 색인을 열어 두고 `engine.env`에 적힌 포트에서 듣고 있을 때만 끄고, `kill`과 번호를 보여 줍니다. 번호가 나오지 않으면 아무것도 끄지 않은 것이니 컴퓨터를 다시 켜세요.

A search server that is already running stays the old version until it is stopped. Restart the computer once, or paste this before you update. It stops the server that the installer started, and only when that very process has this index open and listens on the port in `engine.env`. If no number is shown after `kill`, nothing was stopped: restart the computer.

```bash
(cd ~/.cache/thiscode/graphrag && p=$(lsof -t index/vault_graph.db | grep -Fx -f run/graphrag.pid) && ps -ww -o command= -p "$p" | grep -q search_server:app && lsof -t -a -p "$p" -iTCP:"$(sed -n 's/^GRAPHRAG_PORT=//p' engine.env)" -sTCP:LISTEN | xargs -t kill)
```

**2. 업데이트한 뒤 새 버전의 설치 프로그램을 한 번 실행합니다.** 플러그인은 새 버전을 다른 폴더에 깔기 때문에, 그전까지는 옛 폴더의 엔진이 쓰입니다. 그다음 평소처럼 서버를 켜세요. git으로 받으셨으면 그 폴더에서 `git pull` 뒤에 `bash scripts/install-graphrag.sh --apply`를 실행합니다. 플러그인으로 설치하셨으면:

After the update, run the new version's installer once: a plugin update puts the new version into a folder of its own, and the engine in the old folder is used until then. In a git clone, run `bash scripts/install-graphrag.sh --apply` after `git pull`. With the plugin:

```bash
bash "$(ls ~/.claude/plugins/cache/*/thiscode/1.6.2/scripts/install-graphrag.sh | head -n 1)" --apply
```

## 문제 해결

- 8400 포트 충돌: 다른 프로그램이나 다른 볼트 색인의 검색 서버가 8400을 쓰면 `--serve`는 멈춥니다(쓰고 있던 쪽은 그대로 둡니다). KM 2.0.6부터는 `/km:tofugraph serve`가 비어 있는 다음 번호로 켜고 설정에 새 주소를 적습니다. 직접 켤 때는 `GRAPHRAG_PORT_AUTO=1 bash scripts/install-graphrag.sh --serve`로 켠 뒤, 화면에 나온 번호를 km 설정의 endpoint에 적습니다. 별도 서버를 직접 구성했다면 km 설정의 endpoint를 그 URL로 지정합니다
- Index build 실패: vendored CLI에 `--vault <path>`를 명시하고 frontmatter를 검증 (`type:` 누락 노트 점검)
