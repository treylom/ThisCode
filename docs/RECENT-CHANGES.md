# Recent Changes — read this on install

> Purpose: a short digest of recent behavior/contract changes so a freshly
> installed agent (and a human operator) auto-reflects them. This is a
> changelog of *what an installed bot must do differently now*, not a full
> design doc. Newest first. Plain language; first use of a jargon term is
> explained inline.

## How these reach a fresh install

Most of the items below only take effect once the hooks are wired. After
install, run the **`/thiscode:install-hooks` skill**
(`skills/install-hooks/SKILL.md`; it safely merges into
`~/.claude/settings.json`, keeping any hooks you already have). That wires:

- **SessionStart** → `hooks/bot-session-init.sh`: injects the persona
  (`soul.md`), the working-directory memory index, and the situational rules
  router `rules/INDEX.md`. ("SessionStart" = a hook Claude Code runs once when a
  session starts.) This is *why* recent `rules/` changes auto-apply — a new
  session reads the current INDEX, never a frozen copy.
- **Stop** → `hooks/meeting-stop-reread.sh`: during an active meeting, asks the
  bot to re-read the meeting progress file before it ends a turn. ("Stop" = a
  hook that runs when the model is about to stop responding.)

If hooks are not wired, the bot still runs but the items below do **not**
auto-activate. The `/thiscode:setup` skill drives this step.

---

## 2026-12-30 — ThisCode 1.6.2 The reply check is lighter in long conversations

- The hook that checks for an unanswered Discord or Slack message before the bot ends its turn
  (`hooks/reply-gate.sh`) now reads the conversation record from its end, not all of it at once. On our Mac, with
  a record of 129 MB, it used less than 50 MB of memory instead of 1.3 GB and took around 0.4 seconds instead of 0.6 to 1.6.
  A record with a very long single line needs more.
- New and optional: `REPLY_GATE_OWNER_IDS`. Set it to your own account ID and the check counts only the messages
  from that account and Slack direct messages. Messages between bots no longer trip the check. Without it, every message
  that came in from Discord or Slack counts, as before. Put it in the `.claude/settings.json` of the bot's folder, with a comma
  between IDs, and start the bot again. The README says how to remove it and what the check does not see:

  ```json
  { "env": { "REPLY_GATE_OWNER_IDS": "U0123ABCDEF,123456789012345678" } }
  ```

- Fixed: Claude Code could not read the name and description of the `thiscode-agy` skill, because of a quotation mark in the wrong place.
- To get these changes, update the plugin and start the bot again. If you use the search engine (GraphRAG) and installed
  ThisCode as a plugin, also run the new version's installer once:
  Claude Code removes the old version's folder about two weeks after an update, and the engine there goes with it.

  ```bash
  bash "$(ls ~/.claude/plugins/cache/*/thiscode/1.6.2/scripts/install-graphrag.sh | head -n 1)" --apply
  ```

**한국어 — 긴 대화에서 답장 확인이 가벼워졌습니다**

- 봇이 응답을 끝내기 전에 답하지 않은 Discord·Slack 메시지가 있는지 확인하는 자동 검사(훅,
  `hooks/reply-gate.sh`)가 이제 대화 기록을 한꺼번에 읽지 않고 끝에서부터 읽습니다. 저희 맥에서 129MB짜리 기록으로 재 보니 메모리는 1.3GB에서 50MB
  아래로, 시간은 0.6~1.6초에서 0.4초 안팎으로 줄었습니다. 기록에 아주 긴 줄이 있으면 메모리를 더 씁니다.
- 새 설정 `REPLY_GATE_OWNER_IDS`가 생겼습니다. 꼭 설정하지 않아도 됩니다. 내 계정 ID를 적어 두면 그 계정이 보낸 메시지와 Slack
  DM만 확인하므로, 봇끼리 주고받은 메시지 때문에 답장 확인에 걸리지 않습니다. 적지 않으면 예전처럼
  Discord·Slack에서 들어온 메시지를 모두 확인합니다. 봇 폴더의 `.claude/settings.json`에 위의 첫 예시처럼 적고(ID가 여럿이면 쉼표로 구분) 봇을 다시 켜세요.
  해제하는 법과 이 검사가 확인하지 못하는 점은 README.ko.md의 `reply-gate.sh` 항목에 있습니다.
- 고침: 따옴표 하나가 잘못된 자리에 있어 Claude Code가 `thiscode-agy` 스킬의 이름과 설명을 읽지 못하던 문제를 고쳤습니다.
- 이번 변경을 적용하려면 플러그인을 업데이트하고 봇을 다시 켜세요. 검색 엔진(GraphRAG)을 쓰면서 ThisCode를
  플러그인으로 설치하셨다면, 위의 둘째 명령으로 새 버전 설치 프로그램도 한 번 실행하세요. Claude Code는 업데이트 뒤
  2주쯤 지나면 옛 버전 폴더를 지우는데, 이때 그 안에 들어 있던 검색 엔진도 함께 지워집니다.

---

## 2026-12-26 — ThisCode 1.6.1 GraphRAG install and index fixes

- **Turned off: the engine no longer writes into your notes.** `build --apply` and
  `sync --apply` used to add `graph_entity`, `graph_community` and `graph_connections`
  to the header of a note (the lines between the two `---` at the top). To do that they
  wrote the top of the note anew, which could change or remove what was there. Now
  `build --apply` builds the index as usual and says in one line that the notes were not
  written, and `sync --apply` stops with exit code 3 (`sync --direction to-db`, which only
  reads your notes, works as before). Search does not need those lines.
  Without `--apply` nothing was ever written into your notes, and KM does not add it by
  itself.
- **If you ever used `--apply`** after `build` or `sync`, check your notes once, and soon:
  [how to find and restore them](#2026-12-25--check-your-notes-if-you-built-the-index-with---apply)
  ([한국어](#노트-확인-안내)). This version does not bring back what was changed.
- `update` and `build` no longer empty the index when the vault folder is not there (a
  moved folder, a drive that is not connected, a typing mistake), or when it has no notes
  that can be read and the index has some. They stop with exit code 2, say which folder they
  looked in, and leave the index as it was: the database and the vector files. (A database
  that another program has open is looked at in a copy in the system's temporary folder,
  which is removed again.) If your index was
  emptied that way before, build it once more with the right folder. Your notes were not
  touched.
- `update` keeps notes in the index when their folder is there but cannot be opened right
  now, and says how many. A note that is a link leaves the index when the file it points to
  is not there; it comes back with the next `update` after the file is back.
- `bootstrap --force` builds the new index in the system's temporary folder and puts it in at the end, all at once. So
  the old one stays when you stop it, or when it could not read or write all of the notes that were in it; it says which. If
  one of them cannot be read any more, fix or delete that note first. (While it works it needs room for a second index in
  the temporary folder, and at the end as much next to the index. If it is killed, a folder `tmp…` can stay there.)
- A note that is not UTF-8 text (any more) keeps the vector it has until it can be read again.
  `update` names such notes in one line and leaves what the index has of them as it is. If you
  moved a note and it cannot be read in its new folder, the index keeps the old place until it can. For the
  same reason a note that you deleted stays while another one of its name cannot be read: `update` names both.
  (Notes that you move into a folder that cannot be opened are deleted for `update`, until it can be opened.)
- A file whose name is not UTF-8 text (Linux allows that) is left out and named. It used to stop `update`.
- On a Mac some programs write a name like `회의록` in another way when they move the file (each letter in
  parts). The relations you added to the note stay in the index then too, under the name as it was written before.
- When you edit a note with `aliases`, its links and its other names stay in the index.
- When you move a note to another folder, `update` keeps its links. Before, they were gone from
  the index without a word. If you moved notes with an earlier version, `build` once brings
  the links back.
- A link, a tag or a sentence that you take out of a note leaves the index with the next `update`
  or `build`. An earlier version could leave them in it: `build` once takes them out. Three cases
  are different. A link that you gave a type yourself (`relabel/`) stays. When you only change
  the `graph_connections` line of a header, `update` does not see it; it goes with the next other
  change of the note, or with `bootstrap --force`. And in a header that cannot be read, `update` does not see a
  change; `build` does.
- `build` over an index that is there now also takes out the notes that are not in the folder any
  more, as `update` does. If you give it another folder, the index is that folder's afterwards.
- When notes in different folders have the same name (`shop/README.md` and `blog/README.md`)
  and share a link or a tag, `update` keeps it as long as one of them still has it.
- Not repaired yet, and the same in 1.6.0: `graph_connections` that you write in the header of a note are taken into the
  index by `sync --direction to-db` and by the search server when it takes in changed notes, not by `build` or `update`.
  Even then they can be missing when another note that links to this one, or one with the same name, was read before it;
  which note is read first depends on your disk. Only entries written as `"name (type)"` are read. A `[[link]]` in the
  text of the note is not affected.
- `update` and `bootstrap --force` keep the relations you added to the index yourself, whatever
  their type, and the types you gave to links with the tools in `relabel/`, with the words and
  numbers written there. Notes of one name are one entry in the index: when one of them goes, they are the other one's.
  When no note has the name any more, they are set aside in the index file, where search does not see them, and a note of
  that name gets them back. So they stay however often you move a note, also while the index is being made, and a new note
  with the name of a deleted one has them too. A note that got another name counts as a new one, as before: what you added
  stays with the old name. (A
  `related_to` or `mentions` without any words that starts at an entry whose id is not the engine's
  counts as one from an old `.cortex.db` and follows the text of the note. One with an id, a type and words just as
  the engine writes them counts as the engine's, also with the type `cites`, which the first version gave every link.
  If you added a column to a table of the index, it stays, with what you wrote there in rows of your own (if you
  rename or drop it while a note is away, your row comes back without that value, which is kept in the table `set_aside`); the rows
  that the engine makes from a note are made anew, without it, as before. If a trigger of your own in the index refuses a
  row that you added, the row waits in `set_aside` too, and the first `update` without the trigger puts it back.
  Known limit: this does not hold for a trigger on the table `set_aside` itself, or one that deletes a row after it was
  updated. With such a trigger a row that you added can be lost without a word.)
- `update` takes in a note as a whole or not at all: its links, its other names and its entry in
  the index. If the index cannot be written for one, it stays as it was, `update` names it and ends with exit code 1, and
  the next `update` tries again. After an `update` that was stopped half way, the next one goes
  on from there (a sentence that two notes share can be missing until the next `build`). `build` and `bootstrap` also name the notes that could not be written, and end with exit code 1.
  A note that you change or move while they run is right after the next `update` or `build`.
- Building the index of a large vault is much faster. The last step took longer and
  longer with more notes: on our busy Mac a vault of 1,000 notes went from 60 to 10
  seconds without the vectors, and one of 8,000 notes, which had not finished after an
  hour, took six minutes. The index and the screens are the same.
- When a note's header cannot be read, the build now says so in one line with the first
  few names. Search does not use the title and tags written there. It does use the file
  name and the text. Some of these notes used to be left out of the graph index, and an
  impossible date such as `2026-02-30` stopped the build. Now they are in it. That is so too for a
  header that can be read but not kept in the index, for example one with both a number and a word as keys.
- **When you update, do two things.** First, a search server that is already running stays
  the old version until it is stopped. Restart the computer once, or paste this before you
  update (macOS, Linux or WSL):

  ```bash
  (cd ~/.cache/thiscode/graphrag && p=$(lsof -t index/vault_graph.db | grep -Fx -f run/graphrag.pid) && ps -ww -o command= -p "$p" | grep -q search_server:app && lsof -t -a -p "$p" -iTCP:"$(sed -n 's/^GRAPHRAG_PORT=//p' engine.env)" -sTCP:LISTEN | xargs -t kill)
  ```

  It stops the server that the installer started, and only when that very process has this
  index open and listens on the port in `engine.env`. Then it shows `kill` and a number.
  If no number is shown, nothing was stopped: restart the computer.

  Second, after the update run the new version's installer once. A plugin update puts the new
  version into a folder of its own, and the engine in the old folder is used until the new
  installer has run:

  ```bash
  bash "$(ls ~/.claude/plugins/cache/*/thiscode/1.6.2/scripts/install-graphrag.sh | head -n 1)" --apply
  ```

  If you use a git clone of ThisCode, run `bash scripts/install-graphrag.sh --apply` in its
  folder after `git pull`. Then start the server as you always do.

  **업데이트할 때 할 일은 두 가지입니다.** 첫째, 이미 켜져 있는 검색 서버는 끄기 전까지 옛 버전으로 남아
  있습니다. 컴퓨터를 한 번 다시 켜거나, 업데이트하기 전에 위의 첫 명령을 터미널에 붙여 넣으세요. 설치
  프로그램이 켠 서버가 이 색인을 열어 두고 `engine.env`에 적힌 포트에서 듣고 있을 때만 끄고, `kill`과
  번호를 보여 줍니다. 번호가 나오지 않으면 아무것도 끄지 않은 것이니 컴퓨터를 다시 켜세요.

  둘째, 업데이트한 뒤 새 버전의 설치 프로그램을 한 번 실행하세요. 플러그인은 새 버전을 다른 폴더에
  깔기 때문에, 그전까지는 옛 폴더의 엔진이 쓰입니다. 플러그인으로 설치하셨으면 위의 둘째 명령을, git으로
  받으셨으면 그 폴더에서 `git pull` 뒤에 `bash scripts/install-graphrag.sh --apply`를 실행하면 됩니다.
  그다음 평소처럼 서버를 켜세요.
- Otherwise there is nothing to do if the engine is already installed and works: the
  screens and the search answers are the same as in 1.6.0.
- On Ubuntu and Debian without the `python3-venv` package,
  `install-graphrag.sh --apply` no longer stops and asks for an administrator's
  install. It says so in one line, downloads pip's installer from
  `https://bootstrap.pypa.io/get-pip.py` and puts pip only into the engine's own
  Python folder. If that download fails, it says which package to install, as
  before. Computers that have the package see no difference.
- Inside WSL the installer warns when less than 5 GB is left on Windows C:. The
  free space Linux shows there is the virtual disk's and can be far larger than
  what the PC has left. It also says so in one line when the space on C: cannot
  be read (no `/mnt/c`). It only warns.
- On Linux (WSL too) without an NVIDIA graphics card, a first install now takes
  the CPU build of torch and no longer downloads that card's packages, which are
  several GB. It says so in one line. If the CPU build cannot be downloaded, the
  install goes on as before. An engine that already has torch keeps it, and Macs
  and computers with an NVIDIA card see no difference. If the card or its driver
  is added later, switch to the graphics-card build like this:
  `~/.cache/thiscode/graphrag/venv/bin/python -m pip uninstall -y torch`, then
  `install-graphrag.sh --apply` again.
- When another program uses port 8400, the search server can start on the next
  free port. KM 2.0.6 asks for this (`GRAPHRAG_PORT_AUTO=1`) and writes the new
  address into its own settings. The other program is left alone. One line says
  which port was taken, and later starts stay on it: the number is kept in
  `~/.cache/thiscode/graphrag/engine.env`. A search server that already serves
  the same index is used as it is, also when it is busy and answers late; one line
  says so when the wait is longer than ten seconds. Without the switch the start
  stops, as before. `--help` names the new switch.
- Changed behavior, for people with more than one index: a search server counts as
  running only when the program that listens on the port has this very index open,
  also while it is still loading its models. When that cannot be told, it is
  treated like any other program.
  - Without the switch, when another index's search server has the port,
    `--serve` and `--apply` used to say "already healthy". Now they leave it
    alone, start nothing and stop with exit code 7, as they do for any other
    program. `--apply` says first that the engine itself is installed.
  - `--serve` no longer stops another index's server that it started earlier, and
    does not stop this index's server when it has to move and there is no port to
    move to.
    When this index's server cannot be seen to listen on its port, for example because
    it is just starting or stopping, `--serve` leaves it alone, starts nothing and stops
    with exit code 7. A server that is slow to stop is waited for, up to two minutes.
  - `--apply` does not write a port into `engine.env` that somebody else is using.
    It keeps the port this index had, or leaves the line out until the server
    has started.
  - `--check` says "running" only for this index's server.
- Changed behavior: running `install-graphrag.sh` again without `GRAPHRAG_PORT`
  keeps the port in `engine.env` of the same index, in every mode. Before, a
  second `--apply` put it back to 8400. If you never chose another port, or the
  number there cannot be a port, it is 8400 as before.
---

## 2026-12-25 — Check your notes if you built the index with --apply

[한국어 안내](#노트-확인-안내)

**Who should check:** anyone who ran the search engine (GraphRAG) with `--apply` after
`build` or `sync`, for example `cli.py ... build --apply`, `cli.py ... sync --apply` or
`tofugraph.sh build --apply`. (Also `frontmatter_sync.py ... to-frontmatter --apply`.)
Our own page `docs/BENCHMARK.md` told you to do so until today. We are sorry.
These do not write into your notes: `build` and `sync` without `--apply`,
`sync --direction to-db`, and `install-graphrag.sh --apply`, which is a different command.

**What can have happened:** before 1.6.1, `--apply` wrote `graph_entity`, `graph_community` and
`graph_connections` into the header of a note (the part between the two `---` at the
top). To do that it wrote the whole header anew, so in the notes it wrote to:

- Values in the header can have changed, for example `12:30` to `750`, `0012` to `10`,
  `1.10` to `1.1`, `no` to `false`. Lines starting with `#` were dropped.
- If the header had a mistake in it, for example `title: Meeting: day one` or a
  template's `{{title}}`, the old header is gone and only the graph lines are left.
- **Your own text can be gone** if the note began with a `---` line used as a divider, or with
  an empty header (`---` twice). Everything up to the next line starting with `---` was read
  as the header, so it could be dropped in the same way.
- If the file was saved as "UTF-8 with BOM", there are now two headers: the new one, and
  the old one right below it.
- Apart from that, the text below the header is still there, but blank lines and the indentation at its
  very beginning were removed, and Windows line endings (CRLF) can have become LF.

**Look soon.** Obsidian's File recovery keeps old copies for 7 days unless you changed the
setting, and only on the device where they were made.

**1. Find the notes to check.** This only reads. Replace only `<your vault folder>` with
the path of your vault and paste it into the terminal (macOS, Linux or WSL). It uses the
Python that `install-graphrag.sh` made for the engine. If you built the index with another
Python, such as `.venv/bin/python3`, write that one at the start instead. It leaves out only
`.obsidian`, `.trash`, `.venv` and Google Drive's temporary folders. The engine does not read them
either:

```bash
~/.cache/thiscode/graphrag/venv/bin/python -I - "<your vault folder>" <<'PY'
import os, pathlib, re, sys
try: import yaml
except ImportError: sys.exit("This Python has no PyYAML. Use the Python you built the index with.")
root = pathlib.Path(sys.argv[1]).expanduser()
if not root.is_dir(): sys.exit(f"Folder not found: {root}")
KEYS = {"graph_entity", "graph_community", "graph_connections"}
seen, only, some, unclear, unread = 0, [], [], [], []
for folder, inner, files in os.walk(root, onerror=lambda e: unread.append(e.filename)):
    inner[:] = sorted(d for d in inner if d not in {".obsidian", ".trash", ".venv", ".tmp.drivedownload", ".tmp.driveupload"})
    unread += [pathlib.Path(folder, d) for d in inner if os.path.islink(os.path.join(folder, d))]
    for p in (pathlib.Path(folder, f) for f in sorted(files) if f.endswith(".md")):
        try: lines = [x.rstrip(" \t") for x in p.read_text("utf-8-sig").split("\n")]
        except (OSError, UnicodeError): unread.append(p); continue
        seen += 1
        if lines[0] != "---": continue
        try: top = yaml.compose("\n".join(lines[1:lines.index("---", 1)]), yaml.BaseLoader)
        except (yaml.YAMLError, ValueError, RecursionError): unclear.append(p); continue
        keys = {k.value if isinstance(k, yaml.ScalarNode) else None for k, _ in top.value} if isinstance(top, yaml.MappingNode) else set()
        if keys & KEYS: (some if keys - KEYS else only).append(p)
print(f"Notes looked at: {seen}")
for name, notes in ("A. Only the graph lines are in the header", only), ("B. Graph lines and others", some), ("C. Could not tell: the header cannot be read", unclear), ("Not checked (notes and folders)", unread):
    print(f"{name}: {len(notes)}", *notes, sep="\n  ")
if unread: sys.exit("CHECK NOT FINISHED: the notes and folders under \"Not checked\" were not looked at.")
PY
```

This is a list of notes to check, not of damaged notes, and not a record of what the
command changed. **If the list is long,** do not open the notes one by one. First compare copies
from before and after the day you ran the command, from git or a backup, and look at the notes
that differ. Notes you edited yourself in that time are among them.

- Start with A. A note that never had a header is also there. It has no old header to put
  back, but that does not mean the rest is untouched: Windows line endings can have become LF.
- In B, look at times, numbers that start with 0, version numbers and yes/no values.
- In C, the header has a mistake in it or its closing `---` is missing, so the command could not
  tell. Many of these may have nothing to do with `--apply`.
- In A, B and C alike: if you have an older copy, compare both the header and the text below it.
  The note itself does not show whether text at its beginning is gone. Do not change a note
  before you have seen what is different.

**If the last line says CHECK NOT FINISHED,** some notes or folders were not looked at, for
example because this account may not read them or because a folder is a link. Run the command
again on the folder a link points to, or check those by hand.

**A result of 0 does not prove that nothing changed.** The list cannot show notes whose
graph lines, or whose `---` on the very first line, were removed later. If you know when you ran the command, compare copies of your
notes from before and after that day.

**2. Put the old header back.** Change one note at a time.

- First make a copy of the note as it is now, so that you do not lose what you wrote since.
- Find an older copy. In Obsidian, on the device where you used the note: Settings → Core
  plugins → File recovery → Snapshots → View, then **Copy** it into a new note. Do not use
  **Restore**: it replaces the whole note. Only a snapshot from before you ran the command
  has the old text; a later one shows the note as it was already changed. A note that you did
  not open or edit in Obsidian in the days before may have no such snapshot. Older copies may
  also be in Obsidian Sync's version history, git, Time Machine or your own backup.
- Compare the two and put back what changed in the header, and any text that is gone. A note must have only one header:
  if the old one is right below the new one, keep only the one you want.
- If you cannot tell where a header ends or which one is right, stop. Keep both copies and
  leave the note as it is.

**Since ThisCode 1.6.1** the engine no longer writes into your notes, also with `--apply`.
With an older version, build the index without `--apply`. Search does not need the graph
lines. Updating does not bring back what was already changed.

### 노트 확인 안내

**확인하실 분:** 검색 엔진(GraphRAG)을 쓰면서 `build`나 `sync` 뒤에 `--apply`를 붙인 적이 있는
분입니다. 예: `cli.py ... build --apply`, `cli.py ... sync --apply`, `tofugraph.sh build --apply`.
(`frontmatter_sync.py ... to-frontmatter --apply`도 같습니다.)
오늘까지 저희 문서 `docs/BENCHMARK.md`가 이렇게 실행하라고 안내했습니다. 죄송합니다.
노트에 쓰지 않는 것은 `--apply`를 붙이지 않은 `build`와 `sync`, `sync --direction to-db`,
그리고 다른 명령인 `install-graphrag.sh --apply`입니다.

**생겼을 수 있는 일:** 1.6.1 전의 `--apply`는 노트 머리말(맨 위 `---` 두 줄 사이)에 `graph_entity`,
`graph_community`, `graph_connections`를 써넣었습니다. 이때 머리말 전체를 다시 쓰면서, 그 노트에
이런 변화가 생겼을 수 있습니다.

- 머리말의 값이 바뀜. 예를 들어 `12:30`은 `750`, `0012`는 `10`, `1.10`은 `1.1`, `no`는 `false`가
  됩니다. `#`으로 시작하는 메모 줄은 사라집니다.
- 머리말 문법이 틀린 노트(예: `title: 회의: 첫째 날`, 템플릿의 `{{title}}`)는 원래 머리말이
  사라지고 graph 줄만 남습니다.
- **직접 쓴 글이 사라졌을 수 있습니다.** 노트가 가름줄로 쓴 `---`나 빈 머리말(`---` 두 줄)로
  시작했다면, 다음에 `---`로 시작하는 줄이 나올 때까지의 글을 머리말로 읽어 똑같이 지웠을 수 있습니다.
- «UTF-8(BOM)»으로 저장한 파일은 머리말이 둘이 됩니다. 새 머리말 바로 아래에 원래 머리말이
  남아 있습니다.
- 그 밖의 본문은 남아 있습니다. 다만 본문 맨 앞의 빈 줄과 들여쓰기가 사라지고, 윈도우 줄
  끝(CRLF)이 LF로 바뀌었을 수 있습니다.

**되도록 빨리 확인하세요.** Obsidian의 «파일 복원»은 설정을 바꾸지 않았다면 예전 내용을 7일 동안만,
그 내용이 저장된 기기에만 보관합니다.

**1. 확인할 노트를 찾습니다.** 읽기만 하는 명령입니다. `<볼트 폴더>` 자리만 내 볼트의 경로로 바꿔
터미널(macOS, Linux, WSL)에 붙여 넣으세요. `install-graphrag.sh`가 엔진용으로 만든 파이썬을 씁니다.
색인을 다른 파이썬(예: `.venv/bin/python3`)으로 만드셨다면 맨 앞을 그 파이썬으로 바꾸세요.
`.obsidian`, `.trash`, `.venv`와 구글 드라이브의 임시 폴더만 빼고 봅니다. 엔진도 읽지 않는 폴더입니다.

```bash
~/.cache/thiscode/graphrag/venv/bin/python -I - "<볼트 폴더>" <<'PY'
import os, pathlib, re, sys
try: import yaml
except ImportError: sys.exit("이 파이썬에는 PyYAML이 없습니다. 색인을 만들 때 쓴 파이썬으로 실행하세요.")
root = pathlib.Path(sys.argv[1]).expanduser()
if not root.is_dir(): sys.exit(f"폴더를 찾을 수 없습니다: {root}")
KEYS = {"graph_entity", "graph_community", "graph_connections"}
seen, only, some, unclear, unread = 0, [], [], [], []
for folder, inner, files in os.walk(root, onerror=lambda e: unread.append(e.filename)):
    inner[:] = sorted(d for d in inner if d not in {".obsidian", ".trash", ".venv", ".tmp.drivedownload", ".tmp.driveupload"})
    unread += [pathlib.Path(folder, d) for d in inner if os.path.islink(os.path.join(folder, d))]
    for p in (pathlib.Path(folder, f) for f in sorted(files) if f.endswith(".md")):
        try: lines = [x.rstrip(" \t") for x in p.read_text("utf-8-sig").split("\n")]
        except (OSError, UnicodeError): unread.append(p); continue
        seen += 1
        if lines[0] != "---": continue
        try: top = yaml.compose("\n".join(lines[1:lines.index("---", 1)]), yaml.BaseLoader)
        except (yaml.YAMLError, ValueError, RecursionError): unclear.append(p); continue
        keys = {k.value if isinstance(k, yaml.ScalarNode) else None for k, _ in top.value} if isinstance(top, yaml.MappingNode) else set()
        if keys & KEYS: (some if keys - KEYS else only).append(p)
print(f"살펴본 노트: {seen}")
for name, notes in ("A. 머리말에 graph 줄만 있음", only), ("B. graph 줄과 다른 줄이 함께 있음", some), ("C. 판별하지 못함: 머리말을 읽을 수 없음", unclear), ("확인하지 못함(노트와 폴더)", unread):
    print(f"{name}: {len(notes)}", *notes, sep="\n  ")
if unread: sys.exit("검사 미완료: «확인하지 못함»에 나온 노트와 폴더는 살펴보지 못했습니다.")
PY
```

여기 나온 것은 확인해 볼 노트입니다. 모두 잘못된 것은 아니고, 명령이 무엇을 바꿨는지 적힌 기록도
아닙니다. **목록이 길면** 한 장씩 열지 말고, git이나 백업에서 명령을 실행한 날의 앞뒤 사본을 먼저
견줘 내용이 다른 노트부터 보세요. 그사이 직접 고친 노트도 함께 나옵니다.

- A부터 보세요. 원래 머리말이 없던 노트도 A에 나옵니다. 그런 노트는 되살릴 예전 머리말이 없지만,
  나머지가 그대로라는 뜻은 아닙니다. 윈도우 줄 끝(CRLF)이 LF로 바뀌었을 수 있습니다.
- B에서는 시각, 0으로 시작하는 번호, 버전 번호, yes/no 값을 보세요.
- C는 머리말의 문법이 틀렸거나 닫는 `---`가 없어서 판별하지 못한 노트입니다. `--apply`와 상관없는
  노트도 많을 수 있습니다.
- A, B, C 모두 예전 사본이 있으면 머리말과 그 아래의 글을 함께 견주세요. 맨 앞의 글이 사라졌는지는
  지금 노트만 봐서는 알 수 없습니다. 무엇이 다른지 확인하기 전에는 노트를 고치지 마세요.

**마지막 줄에 «검사 미완료»가 나오면** 살펴보지 못한 노트나 폴더가 있는 것입니다. 읽을 권한이 없거나
폴더가 링크일 때 그렇습니다. 링크가 가리키는 폴더로 명령을 다시 실행하거나 직접 확인하세요.

**0개로 나와도 바뀐 노트가 없다는 뜻은 아닙니다.** 나중에 graph 줄이나 맨 첫 줄의 `---`를 지운
노트는 이 명령으로 알 수 없습니다. 언제 실행했는지 아신다면 그날 앞뒤의 노트 사본을 견줘 보세요.

**2. 예전 머리말을 되살립니다.** 노트를 하나씩 고치세요.

- 먼저 지금 노트의 사본을 만들어 두세요. 그 뒤에 쓴 내용을 잃지 않기 위해서입니다.
- 예전 내용을 찾습니다. 그 노트를 쓰던 기기의 Obsidian에서 설정 → 코어 플러그인 → 파일 복원 →
  스냅샷 → 뷰로 들어가, **복사**를 눌러 새 노트에 붙여 넣으세요. **복원**은 누르지 마세요. 노트
  전체가 예전 것으로 바뀝니다. 명령을 실행하기 전의 스냅샷에만 예전 내용이 있습니다. 그 뒤의
  스냅샷은 이미 바뀐 내용입니다. 실행 전 며칠 동안 Obsidian에서 열거나 고치지 않은 노트는 그런
  스냅샷이 없을 수 있습니다. Obsidian Sync의 버전 기록, git, Time Machine, 직접 만든 백업에도
  남아 있을 수 있습니다.
- 둘을 견줘 머리말에서 바뀐 것과 사라진 글을 되돌리세요. 머리말은 하나만 있어야 합니다. 새 머리말 바로 아래에
  원래 것이 또 있으면, 쓸 것 하나만 남기세요.
- 머리말이 어디서 끝나는지, 어느 쪽이 맞는지 모르겠으면 고치지 마세요. 사본 둘을 보관하고 노트는
  그대로 두세요.

**ThisCode 1.6.1부터는** `--apply`를 붙여도 노트를 건드리지 않습니다. 그 전 버전을 쓰신다면 `--apply`
없이 색인을 만드세요. 검색에는 graph 줄이 필요하지 않습니다. 업데이트해도 이미 바뀐 내용이 저절로
돌아오지는 않습니다.

---

## 2026-12-18 — ThisCode 1.6.0 GraphRAG engine fixes for KM 2.0.2 deep search

- KM 2.0.2's deep-search step rerank needs this engine. Update ThisCode, then
  restart the search server (`install-graphrag.sh --serve`, or KM's
  `/km:tofugraph` serve). With an older engine KM still searches but skips the
  step rerank.
- On Apple GPUs (MPS) the cross-encoder now runs in a few fixed input shapes,
  so server memory stops growing with every rerank request. In our test runs
  the ranking order was unchanged and scores differed only below the fifth
  decimal place. Switch: `GRAPHRAG_RERANK_FIXED_SHAPES` (default on for MPS
  only).
- `KURE-Reranker-nano` scored noise under transformers 5.6.2 (wrong
  special-token template). The shared reranker loader now restores the
  template the model ships with. The server also checks a tokenizer fingerprint: on a mismatch it
  switches off KURE only, keeps serving search, and `/health` shows
  `kure_tokenizer`.
- New `POST /api/rerank` and `snapshot_id` / `note_id` / `snapshot_note_count`
  on `GET /api/search` for KM's deep search (contract:
  `docs/07-graphrag-operations.md`).
- Search returns one row per note. The default rerank orders by the
  cross-encoder score only (structure breaks ties); `GRAPHRAG_RERANK_MODE=legacy`
  restores the old order. The sum of first-stage structural boosts is capped
  (`GRAPHRAG_STRUCT_BOOST_CAP`, 0.03).
- `install-graphrag.sh`: `--apply` writes `engine.env` (where KM finds the
  engine) and fetches `KURE-Reranker-nano` once (`GRAPHRAG_PREFETCH_KURE=0`
  skips it); new `--serve` restarts only the server this script started.
  `cli.py build` now fills the word index and vectors on a fresh database.
- What an installed bot must do differently now: restart the GraphRAG server
  after updating.

## 2026-11-11 — ThisCode 1.5.0 three automatic attempts before a hand-off, per-step automation tables, Korean screen names, developer-terms question, three wider bot permissions only on a yes, token saved outside the chat

- When a step gets stuck, the bot no longer hands it to the user right away.
  It tries three times on its own with the automation browser (read the screen
  again and retry → another way in the same browser → the next browser),
  records each attempt, and asks `scripts/install-gate.sh --handoff <gate>`
  before handing over. Human-only stops (login, the human check, a password, a
  permission prompt) are handed over at once and are not counted.
  The attempt lines are a procedure record the bot writes itself; the script
  cannot check that the browser was really driven three times.
- Every skill with `### Step` headings ships an `automation.yaml`: for each step, `auto`,
  `auto_then_human` or `human_only`, the gate name, and the text shown when a
  step is handed over. A test fails when the table and the SKILL.md step
  headings differ. In create-bot, the portal, new-application and token steps
  also have `handoff_after_attempts`, the text used after three failed
  attempts.
- New-application window of the Discord developer portal: the bot asks a
  yes/no question before the developer-terms box. Only after a yes does it tick
  the box and click Create. After a no it clicks nothing and waits for the user
  to do both; with no answer it clicks nothing. The box does not show up in the
  page text, so when Create stays disabled the bot counts the input elements in
  the window to find it.
- Discord developer-portal buttons and windows are also named in Korean where
  the Korean label was seen on a real Korean-language screen ("New
  Application" = «신규 애플리케이션»); labels not yet seen in Korean stay in
  English and are marked unconfirmed.
- The bot invite link keeps the 11 default permissions
  (`permissions=395137117248`). Before the link is made the bot names three
  wider ones — Mention Everyone, Pin Messages, Manage Webhooks — says what each
  lets the bot do, and asks once. Only a yes adds them
  (`permissions=2252195487804480`), and the 14 chosen permissions are shown
  before the link is made. No answer, a no, or anything else keeps the 11.
- The bot token is never taken through the conversation: the bot presses the
  portal's Copy button, and one script, `scripts/discord-token-capture.sh`,
  moves the token from the clipboard into the bot's `.env` without showing
  it. How it does that:
  - `arm <bot>` puts a fresh
    one-time marker in the clipboard and notes it for that bot, the Copy button
    is pressed, and `capture <bot>` — only if that bot was armed within the last
    10 minutes — checks the marker and the shape, writes a 0600 `.env`, empties
    the clipboard and prints the length and the file path, never the value.
    `arm` writes its new record under another name, runs the command that puts
    the marker in the clipboard, and only after that command succeeds gives the
    new record the name that `capture` reads. An `arm` that fails or is stopped
    before that point does not give its new record that name; it may leave an
    unfinished file under the other name, which the next `arm` removes. A
    record from an earlier `arm` that succeeded can remain if the new `arm`
    stops before removing it. The
    arm record is deleted once a copied value has been read; the result of that
    delete is not checked. Without a fresh arm for the same bot it refuses
    before reading the clipboard, so an old token left there is not saved
    without `arm`. Arm one bot at a time: while two bots are armed together, a
    token copied for one can be captured under the other's name.
    Two `arm` runs for the same bot at the same time are not supported. A
    clipboard command that reports success without writing anything is not
    detected.
  - Before it reads an arm record, `capture` checks that `~/.thiscode` and the
    arm folder in it are real folders owned by the user, with owner-only
    permission bits (rwx------; the sticky and set-id bits are not looked at) and, on
    macOS, carry no ACL, and that the record is 0600. It only checks; it repairs
    nothing and refuses with `not-armed` before reading the clipboard. `arm` is
    what repairs the folders. When `~/.thiscode` or the arm folder was open
    before, `arm` locks the one that was open without making it 0700 yet (a
    `~/.thiscode` that already is 0700 is not touched), removes everything in
    the arm folder and checks that it is empty, and only then sets the arm
    folder and, last, `~/.thiscode` to 0700. If something cannot be removed it does not arm,
    tries to close the arm folder (mode 000), says whether that worked, and
    prints one line on how to move the folder away; until a later `arm` has
    emptied it, `capture` refuses. `install-gate.sh` repairs `~/.thiscode` as
    well; when it does so for a folder that was open, it closes the arm folder
    first, so the next `arm` empties it. Like the mode and ACL handling below, these
    checks go by `OSTYPE` and `uname`: with a changed `OSTYPE` or a different
    `uname` on PATH they are switched off, which takes someone who can already
    change the user's own environment.
  - Clipboard commands: macOS, WSL, Linux (Wayland, then xclip). Without one
    the script stops, and the user can run `paste <bot>`, a hidden prompt, in
    their own terminal instead. Its terminal check only guards against an
    accidental pipe; it is not a boundary against a program running as the same
    user. Exit 5 means saved, but the clipboard could not be emptied.
  - `commands/start.md` and `commands/add-bot.md` use the same script instead
    of a heredoc. Reset Token is pressed once in its step,
    and the browser is not switched while the token is on screen.
  - The bot folder is 0700 and `.env` 0600. On macOS the script also removes
    file ACLs from the folder, the temp file and `.env` and checks again — mode
    600 alone does not remove an inherited ACL that lets others read the file. If an ACL cannot be
    removed the script exits 3; a `.env` it has already written is then deleted,
    other keys in it included, and that delete is not checked. Whether the
    machine is macOS is taken from the shell's `OSTYPE`, and whether modes mean
    anything from `uname`, so a changed `OSTYPE` or a different `uname` on PATH
    switches this handling off. ACLs on Linux and Windows are not looked at.
  - The token protection above (the arm check, the folder checks and the ACL
    removal) covers the Discord token route
    (`scripts/discord-token-capture.sh`) only. The Slack token steps in
    `skills/slack-configure` do not have the arm check or the ACL removal yet.
- `scripts/patch-discord-bot-drop.sh` (the patch that lets one bot read
  another bot's messages in a server) now patches every copy of the Discord
  plugin it finds — the marketplaces copy and each version under `cache/`.
  Before, it stopped at the first copy, which left the cache copy — the one a
  running bot loads — unpatched while reporting "patched".
- A failed attempt is recorded with a code from a fixed list of 13, such as
  `click-no-effect` (`install-gate.sh --reason-codes` prints the list; the
  same list is in `configs/install.yaml`). Free text is refused with exit 2
  and is not written.
- The install log `~/.thiscode/install-log.jsonl` is kept 0600 and its folder
  `~/.thiscode` 0700, whatever the umask. A symlink, a non-regular file,
  another owner or a second hard link is refused: `--attempted` exits 3, and
  `--handoff` and `--audit` do not read it. A folder set through
  `THISCODE_INSTALL_LOG` keeps its mode and is refused when group or others can
  write there. On macOS file ACLs on `~/.thiscode` and the log are removed as
  well. A hand-over at a human-only stop (or in manual mode) is still allowed
  when it cannot be recorded, so a person is not blocked by a log problem.
  A hand-over after three attempts, by contrast, is refused when the attempts
  cannot be recorded.
- `install-gate.sh` checks a gate name as a whole for `--handoff` and
  `--attempted`: letters, digits and underscores only, else exit 2.
- Four more places are handed over at once: the automation browser's permission
  window (`browser_permission_prompt`), the first trust prompt of a new work
  folder (`claude_workspace_trust_confirm`), Claude login (`claude_auth_login`)
  and restarting the session (`claude_session_restart`). bootstrap,
  install-hooks, meetings and self-update get `automation.yaml` tables too.
- The first trust prompt of a new work folder is answered by its label
  ("Yes, I trust this folder"), not by a line number.
- Unchanged: login, the human check (hCaptcha) and the token-reset
  confirmation stay human-only.
- What an installed bot must do differently now: try three times before
  handing a step over and say what was tried; ask before the terms box and
  before the three wider permissions; record a failure with a code, not a
  sentence; never ask for the token in chat.
- Not measured: the WSL clipboard branch on a real WSL machine (tests use
  stand-in commands).

---

## 2026-11-05 — ThisCode 1.4.2 browser auto-detect (ego lite → Aside → existing path)

- Before opening a website (create-bot portal step, help STEP 2.5, Slack app
  creation), the bot runs `node <plugin root>/scripts/browser-detect.mjs` once
  and uses the first browser that is installed and answers: ego lite → Aside →
  the existing path (a connected browser-automation tool, else the Playwright
  MCP install step). The user does not choose or configure a browser.
- The detector prints the CLI's absolute path, so it works on Macs where
  `~/.local/bin` is not on PATH. Every check has a time limit (15 s default),
  so a stuck CLI cannot stall setup.
- When ego lite is closed, its browser command opens the app window (measured
  on macOS).
- When ego lite stops for the user (a site permission prompt, a device
  chooser), the bot does not switch to the next browser: it tells the user
  what to click in the ego lite window (number button → the space marked
  "Need your action" → handle the prompt → "Return to agent") and resumes
  the same task space. It never clicks "Allow" on the user's behalf.
  (Measured on a macOS run: the old "on failure,
  next slot" line sent a permission-prompt stop to Aside.)
- Unchanged: the three human-only gates (login, hCaptcha, token-reset
  confirmation) and the copy-to-file path that keeps the bot token out of the
  model's view.
- What an installed bot must do differently now: check the detector's output
  before opening a site.
- Windows: PATH lookup only (not yet measured on Windows).

## 2026-09-05 — ThisCode 1.4.1 documentation and ownership clarifications

- Reconciled the Korean and English manuals: ThisCode's local installer scripts
  install the selected search tools; the km plugin's `/km:search` runs the
  fallback, while `/km:setup` configures storage, MCP integrations, and
  settings without installing GraphRAG or other search tiers.
- The current km fallback order is Tier 1 GraphRAG → Tier 2 Obsidian CLI →
  Tier 3 Obsidian MCP → Tier 4 text search.
  ThisCode's `vault-search MCP`
  installer provides a separate local tool; it is not a `/km:search` fallback
  tier. Older entries below keep the tier numbering they were written with.
- Documented the actual Codex export conditions: check mode is the default,
  and `--apply` reports an empty export only for the selected Codex layers
  outside the `repo` layer. The empty-export list remains a supported diagnostic
  result, not a removed command surface.
- Aligned public references on the `km` plugin id and marked the benchmark
  discussion as historical, with its 2026-05-13 result file as provenance.
- Kept archived local-tool benchmark IDs and figures explicitly historical while
  separating the current km order in setup, architecture, glossary, and
  chapter-mapping copy; README setup links now target the live setup heading.
- Matched the Korean README hook inventory to all seven registered hooks and
  generalized private deployment examples in the public Slack setup skills.
- Clarified that `/thiscode:install-hooks` is the
  `skills/install-hooks/SKILL.md` skill entry, and kept the multi-harness
  entry documents discoverable from the package metadata.
- Updated the 1.4.1 plugin and marketplace metadata, added fail-closed
  frontmatter/version validation for contract mirrors, and expanded CI with
  positive/negative Hermes registration checks, contract-version checks, Node
  regressions, and clone-relative installer checks. Read-only installer modes
  now parse arguments before probing and do not create setup logs.

---

## 2026-09-05 — ThisCode 1.4.0 KM boundary

### Removed (no replacement)

- The `knowledge-manager-lite` and `knowledge-manager-plain` variants.
- The seven KM-family `.agents/*.yaml` registrations: `knowledge-manager`,
  `knowledge-manager-at`, `knowledge-manager-bootstrap`, `knowledge-manager-lite`,
  `knowledge-manager-plain`, `search`, and `search-lite`.
- Hermes search/ingest runtime registrations, including the former search and
  ingest tools and commands.

### Changed

- The Codex export list is now empty. The `--check` and `--apply` commands
  remain: default check mode reports "nothing to export", while `--apply`
  reports the same only when `harness` is `codex` or `both` and
  `codex_skill_layer` is not `repo`.

### Moved to the km plugin

- `knowledge-manager`, `knowledge-manager-at`, and `search`.
- `km` configuration creation is `/km:setup`.

The former ThisCode lite flow is historical; ThisCode 1.4.0 does not provide a
separate lite entry. ThisCode retains its bot-harness operations and
the local-tool installer scripts. The km plugin owns fallback execution and
storage/MCP/settings configuration; `/km:setup` does not install GraphRAG or
other search tiers.

---

## 2026-06-10 — Fresh-install audit fixes (vendored vault-search MCP + portability)

- **vault-search MCP is now vendored** at `vendor/vault-search-mcp/` and
  `scripts/install-vault-search.sh` builds it from there. The old path (git
  clone of `treylom/vault-search-mcp`) pointed at a repo that does not exist
  publicly, so a fresh **legacy Tier-2** install always failed. (The historical
  ThisCode contract put the local embedding server in the third slot; this entry
  preserves its original numbering and does not describe the current km order.) Registration now uses
  **`claude mcp add`** when the `claude` CLI exists (Claude Code does NOT read
  `claude_desktop_config.json`; that file is only a Claude Desktop fallback).
  The server receives your vault path via the `VAULT_PATH` env var.
- **Script root auto-detection**: `install-vault-search.sh` and
  `km-version.sh` now derive the repo root from their own location, so the
  documented plugin install path (`~/.claude/plugins/thiscode`) works without
  setting `CLAUDE_DISCODE_HOME`.
- **Discord setup docs now include Privileged Gateway Intents**: enable
  "Message Content Intent" in the Developer Portal (Bot tab) or the bot reads
  no channel messages even with a valid token. Added to
  `commands/create-bot.md`, `commands/start.md` + troubleshooting tables.
- **Generalized personal defaults**: orchestrator-only hooks now gate on
  `ORCHESTRATOR_BOT` env (was a hardcoded bot name); automation-loop bots are
  `HK_AUTOMATION_BOTS` (comma list, was hardcoded); soul templates no longer
  reference maintainer-personal skills; memory hooks honor
  `VAULT_ROOT` before the default vault path.
- **New docs**: multi-bot setup (§4.5) + knowledge-manager variant matrix
  (§4.6) in SETUP-CONFIG-GUIDE.md; "what works without Obsidian" table in
  SETUP-BEGINNER.md; `/prompt` now has a dedicated
  `Bot-Persona-Generator.md` route for drafting soul.md / CLAUDE.md.

## 2026-05-21 — README-first AI install prompt

README and setup docs now start with a copy-paste prompt for Claude Code or
Codex. The prompt tells the installing AI to read the repo docs first, proceed
step by step, ask before credentials or system-package changes, and finish with
the documented verification command.

Why it matters: a new user can paste one clear instruction into an AI assistant
instead of guessing which script to run first. The script path remains the same:
clone the repo, run the guided setup, then run `healthcheck.sh`.

## 2026-05-19 — Meeting Stop-hook output contract fixed (⑨b)

**What changed.** `hooks/meeting-stop-reread.sh` now emits the correct Stop
primitive: `{"decision":"block","reason":"<reread instruction>"}` on stdout to
extend one turn, or **empty stdout + `exit 0`** to allow the session to stop.

**Why it matters.** The Stop event has **no** `hookSpecificOutput` variant
(only `PreToolUse` / `UserPromptSubmit` / `Post*` events do). The earlier shape
was schema-rejected, so the meeting re-read was never actually injected. If you
carried an older copy, replace it. The shipped test now asserts the schema
(`decision:block`, no `hookSpecificOutput`), so a regression fails CI.

**Safety invariant.** It requests continuation only when *all* are true: bot
session, an active meeting file exists, and the Stop is not already recursive
(`stop_hook_active` guard makes it single-shot). Any other case — non-bot, no
meeting, recursion, parse failure, missing `jq` — allows stop. The hook can
never trap a session.

**Codex companion note.** On the Codex side (ThisCodex) the same hook is used,
but Codex additionally requires the hook to be **trusted via `/hooks`** (a
`trusted_hash` in `~/.codex/config.toml`) or it silently does not run even when
wired. ThisCode (Claude Code) does not need that trust step.

## 2026-05-19 — Meeting protocol rule + hooks shipped

- New `rules/meeting-protocol.md` (+ a trigger row in `rules/INDEX.md`):
  SessionStart injection contract, dispatch verification ("dispatched ≠
  working" — confirm with a concrete execution signal), append-only progress
  rows with **KST** timestamps, and the Stop-hook reread rule above.
- `hooks/bot-session-init.sh` now also injects generic active-meeting state and
  the rules INDEX (path-derived, graceful no-op when absent).

## 2026-05-1x — tmux-only setup, safe/YOLO, progress cadence (④⑥⑧)

- One-flow setup for tmux-only environments (no cmux required): aliases,
  safe-vs-YOLO mode selection, and Discord connection. "YOLO" =
  full-host-access mode; it is always an explicit opt-in, never the default.
- `/thiscode setup` is a step-by-step installer-facing skill (generated via the
  mandatory `/prompt` workflow).
- Setup now asks `progress_report_cadence`: `per_task` / `1m` / `3m` / `5m` /
  `off` / `custom`. `per_task` means a meaningful subtask or milestone
  completion — not every raw model turn boundary.

## Progressive-disclosure rules system (convention)

Operating rules live in `rules/` as a tiny always-loaded router (`INDEX.md`) +
on-demand topical files. The meta file (`CLAUDE.md`) points only at the router,
never the rule bodies — this prevents context bloat and recall decay. See
[rules-system.md](rules-system.md).
