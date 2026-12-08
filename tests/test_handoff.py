"""交接：對話紀錄修剪、程式碼打包與放下來（用真的 git）、資料夾合併。"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from hub import handoff, named


def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                          check=True, capture_output=True, text=True).stdout.strip()


def _line(**row) -> bytes:
    return json.dumps(row).encode() + b"\n"


def _user(text):
    return _line(type="user", message={"role": "user", "content": text})


def _use(tid):
    return _line(type="assistant", message={"content": [{"type": "tool_use", "id": tid, "name": "Bash"}]})


def _result(tid):
    return _line(type="user", message={"content": [{"type": "tool_result", "tool_use_id": tid}]})


def test_trim_removes_the_unfinished_tool_call_of_the_handoff_turn():
    done = _user("修 bug") + _use("a") + _result("a")
    assert handoff.trim_dangling(done + _user("/handoff") + _use("b")) == done + _user("/handoff")


def test_trim_keeps_a_finished_transcript_and_drops_a_half_written_line():
    done = _user("hi") + _use("a") + _result("a")
    assert handoff.trim_dangling(done) == done
    assert handoff.trim_dangling(done + b'{"type":"assis') == done


def test_trim_cuts_parallel_calls_back_to_a_consistent_point():
    """A 有結果、B 沒有：切到 B 會把 A 的結果也切掉，所以 A 也要一起退掉。"""
    head = _user("go")
    assert handoff.trim_dangling(head + _use("a") + _use("b") + _result("a")) == head


def test_trim_never_touches_older_interrupted_turns():
    """更早的中斷是 Claude Code 自己容忍的；切那裡會丟掉後面整段對話。"""
    old = _user("一") + _use("lost") + _user("二") + _use("a") + _result("a")
    assert handoff.trim_dangling(old) == old


def _tool(name, **inp):
    return _line(type="assistant", message={"content": [{"type": "tool_use", "id": "x", "name": name, "input": inp}]})


def test_activity_only_counts_writes_and_cd():
    raw = (_tool("Edit", file_path="/tmp/mine/a.py") + _tool("Bash", command="cd /tmp/mine2 && ls; git status")
           + _tool("Bash", command="diff /tmp/looked-at/x y")
           + _tool("Read", file_path="/tmp/only-read/x.py")
           + _line(type="user", message={"content": [{"type": "tool_result", "content": "/tmp/others-worktree"}]})
           + _user("看一下 /tmp/said-in-chat"))
    act = handoff.activity(raw)
    assert act["paths"] == ["/tmp/mine/a.py", "/tmp/mine2"]
    assert "/tmp/looked-at" in act["text"]                              # 髒檔案比對還是看得到 Bash 指令
    assert not any(p in act["text"] for p in ("/tmp/only-read", "/tmp/others-worktree", "/tmp/said-in-chat"))


def test_others_here_only_counts_live_sessions_in_this_checkout(tmp_path, monkeypatch):
    import os
    monkeypatch.setattr(handoff, "HOME", tmp_path)
    folder = tmp_path / ".claude" / "sessions"
    folder.mkdir(parents=True)
    root = tmp_path / "repo"
    (root / "sub").mkdir(parents=True)
    me = {"sessionId": "me", "pid": os.getpid(), "cwd": str(root)}
    (folder / "1.json").write_text(json.dumps(me))
    assert not handoff.others_here(root, "me")                          # 自己不算
    assert not handoff.others_here(None, "me")
    (folder / "2.json").write_text(json.dumps({"sessionId": "b", "pid": os.getpid(), "cwd": str(tmp_path / "other")}))
    assert not handoff.others_here(root, "me")                          # 別的資料夾不算
    (folder / "3.json").write_text(json.dumps({"sessionId": "c", "pid": 99999999, "cwd": str(root)}))
    assert not handoff.others_here(root, "me")                          # 行程已經不在不算
    (folder / "4.json").write_text(json.dumps({"sessionId": "d", "pid": os.getpid(), "cwd": str(root / "sub")}))
    assert handoff.others_here(root.resolve(), "me")


@pytest.fixture
def world(tmp_path, monkeypatch):
    """一個 bare origin、來源 clone、目的地 clone。CODE／WORKTREES 都指到 tmp。"""
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(origin)], check=True, capture_output=True)
    src = tmp_path / "mac" / "proj"
    src.parent.mkdir()
    subprocess.run(["git", "clone", str(origin), str(src)], check=True, capture_output=True)
    (src / "a.py").write_text("v1\n")
    (src / "other.py").write_text("v1\n")
    (src / ".gitignore").write_text("ignored.log\n")
    _git(src, "add", ".")
    _git(src, "commit", "-m", "init")
    _git(src, "branch", "-M", "main")
    _git(src, "push", "-u", "origin", "main")
    code = tmp_path / "code"
    code.mkdir()
    dst = code / "proj"
    subprocess.run(["git", "clone", str(origin), str(dst)], check=True, capture_output=True)
    monkeypatch.setattr(handoff, "CODE", code)
    monkeypatch.setattr(handoff, "WORKTREES", tmp_path / "worktrees")
    return {"src": src, "dst": dst, "origin": origin, "code": code, "tmp": tmp_path}


def _pack(world, text="", **kw):
    out = world["tmp"] / "out"
    out.mkdir(exist_ok=True)
    return handoff.gather_code(world["src"], _tool("Bash", command=text) if text else b"", out, **kw), out


def test_roundtrip_brings_uncommitted_work_as_staged_and_leaves_source_untouched(world):
    src = world["src"]
    (src / "a.py").write_text("v2\n")
    (src / "new.py").write_text("new\n")
    (src / ".env").write_text("SECRET=1\n")
    (src / "ignored.log").write_text("x\n")
    before = _git(src, "status", "--porcelain")

    code, out = _pack(world)
    assert _git(src, "status", "--porcelain") == before                 # 來源的 index 和工作目錄沒被動到
    assert not _git(src, "for-each-ref", "refs/handoff")                # 暫時的 ref 收乾淨了
    item = code["repos"][0]
    assert item["dirty"] and item["skipped"] == [".env"]
    assert sorted(item["kept"]) == ["a.py", "new.py"]

    result = handoff.install_all(code, out, "job", set())
    tree = Path(result["cwd"])
    assert tree != world["dst"] and tree.parent == (world["tmp"] / "worktrees").resolve()
    assert (tree / "a.py").read_text() == "v2\n" and (tree / "new.py").read_text() == "new\n"
    assert not (tree / ".env").exists() and not (tree / "ignored.log").exists()
    assert _git(tree, "rev-parse", "HEAD") == _git(src, "rev-parse", "HEAD")    # 快照沒有留成 commit
    assert sorted(_git(tree, "diff", "--cached", "--name-only").split()) == ["a.py", "new.py"]
    assert (world["dst"] / "a.py").read_text() == "v1\n"                # 目的地的 clone 沒被蓋掉
    assert not _git(world["dst"], "for-each-ref", "refs/handoff")


def test_local_only_commits_travel_without_github(world):
    src = world["src"]
    _git(src, "switch", "-c", "feat/x")
    (src / "a.py").write_text("committed\n")
    _git(src, "commit", "-am", "local only")
    sha = _git(src, "rev-parse", "HEAD")

    code, out = _pack(world)
    assert code["repos"][0]["bundle"]
    result = handoff.install_all(code, out, "job", set())
    tree = Path(result["cwd"])
    assert _git(tree, "rev-parse", "HEAD") == sha and result["repos"][0]["branch"] == "feat/x"
    assert not _git(tree, "status", "--porcelain")


def test_existing_branch_with_different_commits_is_not_moved(world):
    src, dst = world["src"], world["dst"]
    _git(src, "switch", "-c", "feat/x")
    (src / "a.py").write_text("mine\n")
    _git(src, "commit", "-am", "mine")
    _git(dst, "branch", "feat/x")                                       # 目的地已經有同名分支，指向別的 commit
    theirs = _git(dst, "rev-parse", "feat/x")

    code, out = _pack(world)
    result = handoff.install_all(code, out, "job", set())
    assert result["repos"][0]["branch"] == "handoff/job"
    assert _git(dst, "rev-parse", "feat/x") == theirs


def test_shared_checkout_only_takes_files_the_conversation_mentioned(world):
    src = world["src"]
    (src / "a.py").write_text("v2\n")
    (src / "other.py").write_text("別的 session 改的\n")
    code, out = _pack(world, text="我改了 a.py", shared_main=True)
    item = code["repos"][0]
    assert item["kept"] == ["a.py"] and item["left"] == ["other.py"]
    tree = Path(handoff.install_all(code, out, "job", set())["cwd"])
    assert (tree / "a.py").read_text() == "v2\n" and (tree / "other.py").read_text() == "v1\n"


def test_worktree_mentioned_in_conversation_becomes_primary(world, tmp_path):
    src = world["src"]
    wt = tmp_path / "fix-wt"
    _git(src, "worktree", "add", "-b", "fix/y", str(wt))
    (wt / "a.py").write_text("in worktree\n")
    code, out = _pack(world, text=f"cd {wt} 開始改", shared_main=True)
    assert code["repos"][code["primary"]]["src"] == str(wt.resolve())
    tree = Path(handoff.install_all(code, out, "job", set())["cwd"])
    assert (tree / "a.py").read_text() == "in worktree\n"


def test_session_in_a_worktree_does_not_carry_unrelated_dirt_from_the_main_checkout(world, tmp_path):
    src = world["src"]
    wt = tmp_path / "wt"
    _git(src, "worktree", "add", "-b", "fix/z", str(wt))
    (wt / "a.py").write_text("mine\n")
    (src / "other.py").write_text("主 checkout 裡別人的改動\n")
    out = tmp_path / "out5"
    out.mkdir()
    code = handoff.gather_code(wt, b"", out)
    assert [r["src"] for r in code["repos"]] == [str(wt.resolve())]
    assert code["repos"][code["primary"]]["kept"] == ["a.py"]


def test_clean_clone_is_reused_unless_protected(world):
    code, out = _pack(world)
    assert handoff.install_all(code, out, "job", set())["cwd"] == str(world["dst"].resolve())
    protected = handoff.install_all(code, out, "job2", {world["dst"].resolve()})
    assert protected["cwd"] != str(world["dst"].resolve())              # watcher 的 clone 不能當工作目錄


def test_repo_without_origin_lands_at_the_same_place_under_code(world, tmp_path):
    src = tmp_path / "mac" / "solo"
    src.mkdir()
    subprocess.run(["git", "init", "-b", "dev", str(src)], check=True, capture_output=True)
    (src / "a.txt").write_text("one\n")
    _git(src, "add", ".")
    _git(src, "commit", "-m", "first")
    (src / "a.txt").write_text("two\n")
    out = tmp_path / "out2"
    out.mkdir()
    item = handoff.snapshot(src)
    item.update(url="", rel="solo")
    handoff.write_bundle(src, item, out / "repo-0.bundle")
    result = handoff.install_all({"repos": [item], "primary": 0, "folder": None}, out, "job", set())
    dest = world["code"] / "solo"
    assert result["cwd"] == str(dest.resolve())
    assert (dest / "a.txt").read_text() == "two\n"
    assert _git(dest, "log", "--format=%s") == "first" and result["repos"][0]["branch"] == "dev"


def test_plain_folder_skips_secrets_and_merge_keeps_old_files(world, tmp_path):
    src = world["code"] / "plain"
    (src / "sub").mkdir(parents=True)
    (src / "sub" / "a.txt").write_text("new\n")
    (src / ".env").write_text("SECRET=1\n")
    (src / "node_modules").mkdir()
    (src / "node_modules" / "x.js").write_text("x")
    out = tmp_path / "out3"
    out.mkdir()
    code = handoff.gather_code(src, b"", out)
    assert code["folder"]["rel"] == "plain" and code["folder"]["skipped"] == [".env"]
    assert not (out / "folder" / "node_modules").exists()

    (src / "sub" / "a.txt").write_text("old\n")                         # 目的地的舊版
    (src / "keep.txt").write_text("留著\n")
    result = handoff.install_all(code, out, "job", set())
    assert (src / "sub" / "a.txt").read_text() == "new\n"
    assert (src / "sub" / "a.txt.before-handoff").read_text() == "old\n"
    assert (src / "keep.txt").exists() and result["backups"]


def test_folder_holding_other_repos_is_not_copied_wholesale(world, tmp_path):
    out = tmp_path / "out4"
    out.mkdir()
    assert handoff.gather_code(world["code"], b"", out)["folder"] is None    # ~/code 本身
    parent = world["code"] / "group"
    (parent / "repo" / ".git").mkdir(parents=True)
    assert handoff.gather_code(parent, b"", out)["folder"] is None


def test_place_transcript_keeps_a_different_local_copy(tmp_path, monkeypatch):
    monkeypatch.setattr(handoff, "PROJECTS", tmp_path / "projects")
    staging = tmp_path / "in"
    staging.mkdir()
    (staging / "transcript.jsonl").write_text("from mini\n")
    folder = tmp_path / "projects" / handoff.slug("/work/here")
    folder.mkdir(parents=True)
    (folder / "sid.jsonl").write_text("local\n")
    path, backup = handoff.place_transcript(staging, "sid", "/work/here")
    assert path.read_text() == "from mini\n" and backup.read_text() == "local\n"
    assert [p.read_text() for p in folder.glob("sid.jsonl.before-handoff-*")] == ["local\n"]


def test_normalize_url_matches_ssh_and_https_and_drops_credentials():
    want = "github.com/your-org/your-app"
    assert handoff.normalize_url("git@github.com:your-org/your-app.git") == want
    assert handoff.normalize_url("https://github.com/your-org/your-app.git") == want
    assert handoff.normalize_url("https://x:token@github.com/your-org/your-app") == want
    assert "token" not in handoff._clean("fatal: https://x:token@github.com/a/b")


def test_default_name_fits_the_session_name_rule():
    assert handoff.default_name("/Users/me/code/demo/todo_app", "fadf91dc-5") == "todo-app-fadf"
    assert named.NAME_RE.match(handoff.default_name("/x/手機先吃_ios", "ab12cd"))
    assert named.NAME_RE.match(handoff.default_name("/x/" + "long-name" * 5, "ab12cd"))
    assert handoff.NAME_RE.pattern == named.NAME_RE.pattern


def test_kickoff_revokes_approvals_on_mini_and_lists_what_is_missing():
    manifest = {"src_cwd": "/mac/x", "note": "先修 A", "forked": False}
    repo = {"src": "/mac/x", "dest": "/mini/w", "branch": "", "head": "abcdef1234567", "kept": ["a.py"],
            "skipped": [".env"], "left": ["b.py"], "reused": False}
    text = handoff.kickoff(manifest, {"cwd": "/mini/w", "repos": [repo]}, to_mini=True)
    assert "不算數" in text and handoff.MINI_LACKS in text and "先修 A" in text   # 缺什麼：ALEX_HANDOFF_HOST_LACKS 或一般提醒
    assert "detached" in text and ".env" in text and "b.py" in text
    back = handoff.kickoff({**manifest, "forked": True}, {"cwd": "/mac/w", "repos": []}, to_mini=False)
    assert "你不是 Alex" in back and "不算數" not in back


def test_clone_is_not_reused_when_behind_or_holding_someone_elses_work(world):
    src, dst = world["src"], world["dst"]
    (src / "a.py").write_text("v2\n")
    _git(src, "commit", "-am", "next")
    _git(src, "push", "origin", "main")                                 # 目的地落後一個 commit
    code, out = _pack(world)
    behind = Path(handoff.install_all(code, out, "job1", set())["cwd"])
    assert behind != dst.resolve() and _git(behind, "rev-parse", "HEAD") == _git(src, "rev-parse", "HEAD")
    _git(dst, "pull", "-q", "origin", "main")
    (dst / "wip.txt").write_text("別人的\n")                            # 同一個 commit，但有別人的改動
    dirty = Path(handoff.install_all(code, out, "job2", set())["cwd"])
    assert dirty != dst.resolve() and not (dirty / "wip.txt").exists() and (dst / "wip.txt").exists()


def test_failed_fresh_install_leaves_nothing_to_be_mistaken_for_a_clone(world, tmp_path):
    item = {"url": "/nonexistent/x.git", "rel": "fresh", "sha": "0" * 40, "head": None, "branch": "main",
            "dirty": False, "bundle": None, "ref": None, "kept": [], "skipped": [], "left": [], "src": "/x"}
    with pytest.raises(handoff.HandoffError):
        handoff.install_repo(item, tmp_path, "job", set())
    assert not (world["code"] / "fresh").exists()


def test_deleted_but_registered_worktree_does_not_abort_the_handoff(world, tmp_path):
    src = world["src"]
    wt = tmp_path / "gone"
    _git(src, "worktree", "add", "-b", "fix/gone", str(wt))
    shutil.rmtree(wt)
    code, _ = _pack(world, text=f"cd {wt} && ls")
    assert [r["src"] for r in code["repos"]] == [str(src.resolve())]


def test_only_looking_at_another_worktree_does_not_make_it_primary(world, tmp_path):
    src = world["src"]
    wt = tmp_path / "wt2"
    _git(src, "worktree", "add", "-b", "other/s", str(wt))
    (wt / "other.txt").write_text("別的 session\n")
    (src / "my.txt").write_text("我的\n")
    raw = _tool("Write", file_path=str(src / "my.txt")) + _tool("Bash", command=f"diff {wt}/other.txt x")
    out = tmp_path / "out6"
    out.mkdir()
    code = handoff.gather_code(src, raw, out)
    assert [r["src"] for r in code["repos"]] == [str(src.resolve())] and code["primary"] == 0


def test_path_prefix_does_not_match_a_sibling_worktree(tmp_path):
    a, b = tmp_path / "wt", tmp_path / "wt2"
    a.mkdir()
    b.mkdir()
    assert handoff._rank([a.resolve(), b.resolve()], [str(b / "x.py")]) == {b.resolve(): 0}


def test_most_recently_touched_tree_wins_when_both_changed(world, tmp_path):
    src = world["src"]
    wt = tmp_path / "wt3"
    _git(src, "worktree", "add", "-b", "fix/w", str(wt))
    (wt / "a.py").write_text("wt\n")
    (src / "a.py").write_text("main\n")
    out = tmp_path / "out7"
    out.mkdir()
    older = _tool("Write", file_path=str(wt / "a.py")) + _tool("Write", file_path=str(src / "a.py"))
    assert handoff.gather_code(src, older, out)["repos"][handoff.gather_code(src, older, out)["primary"]]["src"] == str(src.resolve())


def test_workspace_folder_holding_repos_still_carries_the_repo_it_edited(world, tmp_path):
    parent = world["code"] / "workspace"
    app = parent / "app"
    app.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "-b", "dev", str(app)], check=True)
    (app / "a.txt").write_text("one\n")
    _git(app, "add", ".")
    _git(app, "commit", "-qm", "first")
    (app / "feature.txt").write_text("新功能\n")
    out = tmp_path / "out8"
    out.mkdir()
    code = handoff.gather_code(parent, _tool("Write", file_path=str(app / "feature.txt")), out)
    assert [r["src"] for r in code["repos"]] == [str(app.resolve())] and code["primary"] == 0
    assert code["repos"][0]["kept"] == ["feature.txt"]


def test_concurrent_handoffs_do_not_share_a_ref(world, tmp_path):
    src = world["src"]
    (src / "a.py").write_text("v2\n")
    item = handoff.snapshot(src)
    other = dict(item)
    handoff.write_bundle(src, item, tmp_path / "repo-0.bundle")
    handoff.write_bundle(src, other, tmp_path / "repo-0b.bundle")
    assert item["ref"] != other["ref"]
    assert not _git(src, "for-each-ref", "refs/handoff")


@pytest.mark.parametrize("name", [".env", ".env.local", ".envrc", "AuthKey_ABC.p8", "service-account.json",
                                  "firebase-adminsdk-x.json", ".pypirc", ".git-credentials", "a.keystore", "a.jks",
                                  "a.pfx", "terraform.tfvars", "token.txt", "auth.json", ".htpasswd", "sub/id_rsa",
                                  "x.pem", "my_secret.py"])
def test_secret_files_are_recognised(name):
    assert handoff.SECRET_RE.search(name)


@pytest.mark.parametrize("name", ["environment.py", "token_counter.py", "authors.json", "src/secrets_doc/readme.md",
                                  "keyboard.py", "account.json"])
def test_ordinary_files_are_not_mistaken_for_secrets(name):
    assert not handoff.SECRET_RE.search(name)


def test_snapshot_does_not_rewrite_the_real_index(world):
    src = world["src"]
    (src / "a.py").write_text("v2\n")
    index = src / ".git" / "index"
    os.utime(src / "other.py")                                          # stat 變了但內容沒變：git diff 會想刷新 index
    before = index.read_bytes()
    handoff.snapshot(src)
    assert index.read_bytes() == before


def test_awkward_filenames_survive(world):
    src = world["src"]
    for name in (" leading space.txt", "中文 檔名.txt", "-dash.txt"):
        (src / name).write_text("內容\n")
    (src / "other.py").unlink()                                         # 刪除也要帶到
    code, out = _pack(world)
    tree = Path(handoff.install_all(code, out, "job", set())["cwd"])
    for name in (" leading space.txt", "中文 檔名.txt", "-dash.txt"):
        assert (tree / name).read_text() == "內容\n"
    assert not (tree / "other.py").exists()


def test_nested_repo_is_reported_not_fatal(world):
    src = world["src"]
    subprocess.run(["git", "init", "-q", str(src / "vendored")], check=True)
    (src / "vendored" / "x.txt").write_text("x\n")
    (src / "a.py").write_text("v2\n")
    item = handoff.snapshot(src)
    assert item["kept"] == ["a.py"] and "vendored/" in item["skipped"]


def test_detached_source_is_not_labelled_main_on_a_fresh_machine(world, tmp_path):
    src = tmp_path / "mac" / "solo2"
    src.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "dev", str(src)], check=True)
    (src / "a.txt").write_text("one\n")
    _git(src, "add", ".")
    _git(src, "commit", "-qm", "first")
    _git(src, "checkout", "-q", "--detach")
    out = tmp_path / "out9"
    out.mkdir()
    item = handoff.snapshot(src)
    item.update(url="", rel="solo2")
    handoff.write_bundle(src, item, out / "repo-0.bundle")
    result = handoff.install_all({"repos": [item], "primary": 0, "folder": None}, out, "job", set())
    assert result["repos"][0]["branch"] == "handoff/job"


def test_kickoff_explains_staged_and_renamed_branch_and_the_old_stop_instruction():
    repo = {"src": "/mac/x", "dest": "/mini/w", "src_branch": "feat/a", "branch": "handoff/job", "head": "abc",
            "kept": ["a.py"], "skipped": [], "left": [], "reused": False}
    text = handoff.kickoff({"src_cwd": "/mac/x"}, {"cwd": "/mini/w", "repos": [repo]}, to_mini=True)
    assert "不用問 owner" in text and "feat/a" in text and "handoff/job" in text and "不適用" in text
