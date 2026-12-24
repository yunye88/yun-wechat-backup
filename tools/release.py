# -*- coding: utf-8 -*-
"""发版工具：升版本号 → 打包 → 提交 → 打标签 → 推 GitHub → 建 Release。

    python tools/release.py patch "修好了导出时缺图片"      # 日常修改，1.0.0 → 1.0.1
    python tools/release.py minor "新增引导页扫描范围"      # 一批功能，1.0.1 → 1.1.0
    python tools/release.py major "换成新的归档引擎"        # 重大调整，1.1.0 → 2.0.0
    python tools/release.py publish                        # 就用当前版本号发一版

可加 `--no-build` 跳过打包（改的只是文档时），`--dry-run` 只看不干。
版本号的唯一来源是 wxarchive/version.py，脚本会改那里，别手改。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
VERSION_FILE = ROOT / "wxarchive" / "version.py"
EXE_NAME = "云微信备份.exe"
DESKTOP = Path(os.path.expanduser("~")) / "Desktop" / EXE_NAME

PYINSTALLER_CMD = [
    sys.executable, "-m", "PyInstaller",
    "--onefile", "--windowed", "--name", "云微信备份",
    "--icon", str(ROOT / "wxarchive" / "ui" / "web" / "assets" / "logo.ico"),
    "--add-data", "%s;wxarchive/ui/web" % (ROOT / "wxarchive" / "ui" / "web"),
    "--collect-all", "webview", "--collect-all", "numpy",
    "--hidden-import", "clr", "--hidden-import", "clr_loader",
    "--hidden-import", "pythonnet", "--noconfirm", "run.py",
]


# ----------------------------------------------------------------- 小工具
def run(cmd, cwd=ROOT, check=True):
    p = subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    if check and p.returncode != 0:
        print(p.stdout[-1500:])
        print(p.stderr[-1500:])
        raise SystemExit("命令失败：%s" % " ".join(map(str, cmd)))
    return p


def current_version() -> str:
    text = VERSION_FILE.read_text(encoding="utf-8")
    m = re.search(r'__version__\s*=\s*"([^"]+)"', text)
    if not m:
        raise SystemExit("version.py 里没找到 __version__")
    return m.group(1)


def write_version(new: str) -> None:
    text = VERSION_FILE.read_text(encoding="utf-8")
    text = re.sub(r'__version__\s*=\s*"[^"]+"', '__version__ = "%s"' % new, text, count=1)
    VERSION_FILE.write_text(text, encoding="utf-8")


def bump(version: str, kind: str) -> str:
    major, minor, patch = (int(x) for x in version.split("."))
    if kind == "major":
        return "%d.0.0" % (major + 1)
    if kind == "minor":
        return "%d.%d.0" % (major, minor + 1)
    return "%d.%d.%d" % (major, minor, patch + 1)


def remote_repo() -> tuple:
    url = run(["git", "remote", "get-url", "origin"]).stdout.strip()
    m = re.search(r"github\.com[:/]+([^/]+)/([^/\s]+?)(?:\.git)?$", url)
    if not m:
        raise SystemExit("看不懂 origin：%s" % url)
    return m.group(1), m.group(2)


def github_token() -> str:
    """从 git 凭据管理器取，跟 push 用的是同一个 token。"""
    payload = "protocol=https\nhost=github.com\n\n"
    p = subprocess.run(["git", "credential", "fill"], input=payload,
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    for line in p.stdout.splitlines():
        if line.startswith("password="):
            return line[len("password="):].strip()
    return ""


def git_proxy() -> str:
    p = run(["git", "config", "--get", "http.proxy"], check=False)
    return (p.stdout or "").strip()


def opener_for(proxy: str):
    handlers = []
    if proxy:
        handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    return urllib.request.build_opener(*handlers)


def gh_api(token, method, path, payload=None, proxy=""):
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request("https://api.github.com" + path, data=data, method=method)
    req.add_header("Authorization", "Bearer " + token)
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("User-Agent", "yun-wechat-backup-release")
    if data:
        req.add_header("Content-Type", "application/json")
    with opener_for(proxy).open(req, timeout=90) as resp:
        body = resp.read().decode("utf-8")
        return json.loads(body) if body.strip() else {}


def upload_asset(token, upload_url: str, file: Path, proxy=""):
    """GitHub 对非 ASCII 的附件名会回退成 default.exe，所以统一用英文名上传。"""
    upload_url = upload_url.split("{")[0]
    data = file.read_bytes()
    req = urllib.request.Request("%s?name=%s" % (upload_url, urllib.parse.quote(file.name)),
                                 data=data, method="POST")
    req.add_header("Authorization", "Bearer " + token)
    req.add_header("Content-Type", "application/octet-stream")
    req.add_header("User-Agent", "yun-wechat-backup-release")
    with opener_for(proxy).open(req, timeout=600) as resp:
        return json.loads(resp.read().decode("utf-8"))


def asset_name(version: str) -> str:
    return "yun-wechat-backup-%s-windows-x64.exe" % version


# ----------------------------------------------------------------- 步骤
def step_build() -> Path:
    print("· 打包 exe …")
    run(PYINSTALLER_CMD)
    built = ROOT / "dist" / EXE_NAME
    if not built.exists():
        raise SystemExit("没找到打包产物：%s" % built)
    shutil.copy2(built, ROOT / EXE_NAME)
    try:
        shutil.copy2(built, DESKTOP)
        print("· 已放到桌面")
    except OSError as exc:
        print("· 桌面那份没覆盖成功（%s），先关掉正在跑的程序再手动复制" % exc)
    return built


def note_subject(note: str) -> str:
    """从发版说明里取一行当提交标题。

    说明可以是多行 Markdown（Release body 用全文），但提交标题只能有一行，
    所以要跳过空行、标题行、分隔线，去掉加粗与列表符号。
    """
    for line in (note or "").splitlines():
        text = line.strip()
        if not text or text.startswith("#") or set(text) <= set("-*_ "):
            continue
        text = text.lstrip("-*").replace("**", "").strip()
        if text:
            return text[:72]
    return ""


def step_git(version: str, note: str) -> None:
    tag = "v" + version
    subject = note_subject(note)
    run(["git", "add", "-A"])
    st = run(["git", "status", "--porcelain"]).stdout.strip()
    if st:
        msg = "%s：%s" % (tag, subject) if subject else tag
        run(["git", "-c", "core.autocrlf=false", "commit", "-m", msg])
        print("· 已提交：%s" % msg)
    else:
        print("· 没有改动要提交")
    existing = run(["git", "tag", "--list", tag]).stdout.strip()
    if existing:
        print("· 标签 %s 已存在，跳过" % tag)
    else:
        run(["git", "tag", "-a", tag, "-m", subject or tag])
        print("· 已打标签 %s" % tag)
    run(["git", "push", "origin", "HEAD"])
    run(["git", "push", "origin", tag], check=False)


def step_release(version: str, note: str, exe: Path | None) -> None:
    token = github_token()
    if not token:
        print("！没取到 GitHub token，Release 需要手动建：https://github.com/%s/%s/releases/new"
              % remote_repo())
        return
    owner, repo = remote_repo()
    proxy = git_proxy()
    tag = "v" + version
    name = asset_name(version)
    body = (note or "") + "\n\n---\n\n"
    body += "Windows 10/11 单文件程序，下载 `%s` 双击即可，不需要装 Python。\n" % name
    body += "仓库不含任何微信数据，安装后由程序在本机自行扫描。\n"
    payload = {"tag_name": tag, "name": "%s %s" % ("云微信备份", tag),
               "body": body, "draft": False, "prerelease": False}
    try:
        rel = gh_api(token, "POST", "/repos/%s/%s/releases" % (owner, repo), payload, proxy)
        print("· 已建 Release %s" % rel.get("html_url", tag))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:300]
        if exc.code == 422 and "already_exists" in detail:
            print("· Release %s 已存在，只补传文件" % tag)
            rel = gh_api(token, "GET", "/repos/%s/%s/releases/tags/%s" % (owner, repo, tag),
                         proxy=proxy)
        else:
            raise SystemExit("建 Release 失败 %s：%s" % (exc.code, detail))

    if not exe or not Path(exe).exists():
        print("· 没有 exe，跳过上传")
        return

    # 清掉早先误传上去的附件（比如名字被吞成 default.exe 的那种）
    for a in rel.get("assets", []):
        if a["name"] != name:
            try:
                gh_api(token, "DELETE",
                       "/repos/%s/%s/releases/assets/%d" % (owner, repo, a["id"]), proxy=proxy)
                print("· 删掉旧附件 %s" % a["name"])
            except urllib.error.HTTPError:
                pass

    staged = Path(tempfile.gettempdir()) / name
    shutil.copy2(exe, staged)
    print("· 上传 %s（%.1f MB）…" % (name, staged.stat().st_size / 1048576))
    try:
        upload_asset(token, rel["upload_url"], staged, proxy)
        print("· 上传完成：%s" % rel.get("html_url", ""))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:300]
        if exc.code == 422:
            print("· 同名文件已存在，跳过上传")
        else:
            print("！上传失败 %s：%s" % (exc.code, detail))
    finally:
        try:
            staged.unlink()
        except OSError:
            pass


def main() -> int:
    ap = argparse.ArgumentParser(description="云微信备份发版")
    ap.add_argument("kind", nargs="?", default="publish",
                    choices=["publish", "patch", "minor", "major"])
    ap.add_argument("note", nargs="*", help="这一版改了什么")
    ap.add_argument("--no-build", action="store_true", help="跳过打包")
    ap.add_argument("--build-only", action="store_true",
                    help="只打包，不提交、不打标签、不发版")
    ap.add_argument("--dry-run", action="store_true", help="只说不动")
    args = ap.parse_args()

    if args.build_only:
        if args.dry_run:
            print("（演练模式）会打包到 dist\\%s" % EXE_NAME)
            return 0
        exe = step_build()
        print("完成：%s（%.1f MB）" % (exe, exe.stat().st_size / 1048576))
        return 0

    old = current_version()
    new = old if args.kind == "publish" else bump(old, args.kind)
    note = " ".join(args.note).strip()
    print("版本：%s → %s%s" % (old, new, ("　（%s）" % note) if note else ""))

    if args.dry_run:
        print("（演练模式，什么都没做）")
        return 0

    if new != old:
        write_version(new)

    exe = None
    if not args.no_build:
        exe = step_build()
    else:
        cand = ROOT / EXE_NAME
        exe = cand if cand.exists() else None

    step_git(new, note)
    step_release(new, note, exe)
    print("完成：v%s" % new)
    return 0


if __name__ == "__main__":
    sys.exit(main())