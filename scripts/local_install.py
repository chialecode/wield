"""wield 的 Windows 本机交付入口。默认只检查。依赖 Python 3.12 和 Git。"""

import argparse
from contextlib import closing
import hashlib
import json
import msvcrt
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import winreg

ROOT = Path(__file__).resolve().parents[1]
DATA = Path(os.environ["LOCALAPPDATA"])
CHANNEL = "wield"
PROGRAM = DATA / "Programs" / CHANNEL
RECEIPT = ROOT / ".local/reports/install.json"
USER_VERSION = "PRAGMA user_version"
# Database, source of the supported version, declaration, read-only query.
SCHEMAS = [
    (
        "workspace/workspace.db",
        "packages/wield-app/src/wield/core/db.py",
        r"^LATEST_SCHEMA_VERSION = (\d+)$",
        USER_VERSION,
    ),
]


def require(ok, message):
    if not ok:
        raise ValueError(message)


def git(*args):
    result = subprocess.run(["git", "-C", ROOT, *args], capture_output=True, encoding="utf-8", check=False)
    if result.returncode:
        raise ValueError(result.stderr.strip() or f"git {args[0]} 失败")
    return result.stdout.strip()


def revision(ref):
    return git("rev-parse", "--verify", "--end-of-options", ref + "^{commit}")


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def installed_version():
    key = r"Software\Microsoft\Windows\CurrentVersion\Uninstall"
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key + "\\app.desktop." + CHANNEL.lower()) as entry:
        folder = Path(winreg.QueryValueEx(entry, "InstallLocation")[0])
        require(folder == PROGRAM, "安装目录已变更，请先核对通道和资料目录")
        return winreg.QueryValueEx(entry, "DisplayVersion")[0]


def installed_files():
    require(
        not os.environ.get("WIELD_HOME") and not (PROGRAM / ".wield-portable").exists(),
        "检测到数据重定向或便携模式，请核对实际使用的资料库",
    )
    exe = PROGRAM / "wield.exe"
    require(exe.is_file(), "已安装的程序文件缺失")
    return {"channel": CHANNEL, "version": installed_version(), "sha256": digest(exe)}


def verified_install(head, *, initial=False):
    state = installed_files()
    version = state["version"]
    require(re.fullmatch(r"0[.]1[.][1-9][0-9]*", version), "仅接收本产品正式版")
    receipt = read_json(RECEIPT)
    require(receipt.get("installed") is True and receipt.get("skipped") is False, "本次安装失败或已跳过")
    require(
        not receipt.get("error") and not receipt.get("dirty") and not receipt.get("testIdentity"),
        "需要目标通道的干净回执",
    )
    require(receipt.get("relaunched") is True, "回执未确认已装程序启动")
    require(
        receipt["identity"] == state["channel"].lower() and receipt["newVersion"] == version, "回执通道或版本不一致"
    )
    commit = receipt.get("gitHeadSha")
    require(re.fullmatch(r"[a-f0-9]{7,40}", commit or ""), "安装回执缺少提交")
    sha = revision(commit)
    require((PROGRAM / "VERSION.txt").read_text().strip() == version, "安装目录版本与回执不一致")
    build = read_json(PROGRAM / "build.json")
    require(build["version"] == version and build["commit"] == sha, "已装程序与构建回执不一致")
    if not initial:
        require(version == (ROOT / "VERSION").read_text(encoding="utf-8").strip(), "回执版本与 VERSION 不符")
        require(sha == head, "安装回执不是本次提交")
    return dict(state, commit=sha)


def schema_checks(candidate):
    details = []
    for filename, source, pattern, query in SCHEMAS:
        try:
            declaration = git("show", candidate + ":" + source)
        except ValueError as exc:
            raise ValueError(f"候选提交无法读取 {filename} 对应的版本声明 {source}") from exc
        values = re.findall(pattern, declaration, re.MULTILINE)
        require(len(values) == 1, f"请复核 {source} 的数据库版本声明")
        maximum = int(values[0])
        db = DATA / CHANNEL / filename
        require(db.is_file(), f"{filename} 路径需核实")
        with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=2)) as conn:
            conn.execute("PRAGMA query_only=ON")
            row = conn.execute(query).fetchone()
        require(row and row[0] is not None, f"{filename} 版本未知")
        actual = int(row[0])
        require(0 < actual <= maximum, f"{filename} 实际 v{actual}，候选支持 v{maximum}")
        details.append(f"{db.name} {actual}/{maximum}")
    return ", ".join(details)


def check(state, candidate):
    issues = []
    schemas = ""
    previous = state["commit"]
    require(re.fullmatch(r"[0-9a-f]{40}", previous), "安装基线缺少完整提交号")
    if subprocess.run(["git", "-C", ROOT, "merge-base", "--is-ancestor", previous, candidate], check=False).returncode:
        issues.append("没有包含已装提交 " + previous[:10])
    try:
        schemas = schema_checks(candidate)
    except (ValueError, sqlite3.Error) as exc:
        issues.append(str(exc))
    require(not issues, "，".join(issues))
    return schemas


def clean_local(head):
    require(git("branch", "--show-current") == "main" and revision("HEAD") == head, "请先整合到 main 并复核提交")
    require(not git("status", "--porcelain"), "工作树有未提交变更")


def install(old, head):
    require(old["commit"] != head, "此提交已安装")
    version = (ROOT / "VERSION").read_text(encoding="utf-8").strip()
    require(re.fullmatch(r"0[.]1[.][1-9][0-9]*", version), "VERSION 应为 0.1.N 的正式版号")
    require(
        tuple(map(int, version.split("."))) > tuple(map(int, old["version"].split("."))), "本机交付请先递增 VERSION"
    )
    flags = subprocess.CREATE_NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS
    builder = [sys.executable, "-B", "scripts/package.py", "--version", version]
    subprocess.run(builder, cwd=ROOT, check=True, creationflags=flags)
    command = [*builder, "--install-only"]
    clean_local(head)
    require(all(old.get(key) == value for key, value in installed_files().items()), "构建期间已装副本发生变化")
    check(old, head)
    previous_receipt = digest(RECEIPT) if RECEIPT.is_file() else None
    subprocess.run(command, cwd=ROOT, check=True, creationflags=flags)
    clean_local(head)
    require(digest(RECEIPT) != previous_receipt, "安装命令没有生成新回执")
    return verified_install(head)


def read_baseline(target):
    require(target.is_file(), "找不到安装基线。已装版本请先核对安装来源再执行 init")
    state = read_json(target)
    require(
        all(state.get(k) == v for k, v in installed_files().items()),
        "安装已变化，请复核现场与成功回执后用 sync 同步基线",
    )
    return state


def process(action, ref):
    head = revision(ref)
    common = Path(git("rev-parse", "--path-format=absolute", "--git-common-dir"))
    target = common / "local/install/baseline.json"
    if action == "check":
        state = read_baseline(target)
        schemas = check(state, head)
    else:
        target.parent.mkdir(parents=True, exist_ok=True)
        with (target.parent / "install.lock").open("a+b") as lock:
            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise ValueError("同一项目的交付锁不可用，请核实并发安装") from exc
            clean_local(head)
            if action == "init":
                require(not target.exists(), "已建立基线")
                state = verified_install(head, initial=True)
            elif action == "sync":
                previous = read_json(target)
                check(previous, head)
                state = verified_install(head)
                require(
                    state["sha256"] != previous["sha256"] or state["version"] != previous["version"],
                    "安装文件和版本与已记录的基线相同",
                )
            else:
                old = read_baseline(target)
                check(old, head)
                state = install(old, head)
            schemas = check(state, head)
            clean_local(head)
            temp = target.with_suffix(".tmp")
            temp.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
            temp.replace(target)
    print(f"{CHANNEL}  {state['version']}  回执 {state['commit'][:10]} -> {ref} {head[:10]}  {schemas}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["check", "init", "install", "sync"], nargs="?", default="check")
    parser.add_argument("--ref", default="HEAD", help="只读比较另一个本地提交或分支")
    args = parser.parse_args()
    if args.action != "check" and args.ref != "HEAD":
        parser.error("初始化、同步和交付须从 main 的 HEAD 执行")
    try:
        process(args.action, args.ref)
    except (ValueError, KeyError, TypeError, OSError, sqlite3.Error, subprocess.CalledProcessError) as exc:
        print(f"{CHANNEL}  停止  {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    if not sys.stdout.isatty():
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    sys.exit(main())
