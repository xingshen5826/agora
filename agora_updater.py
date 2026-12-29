"""Agora Engine 一键安全更新器（零第三方依赖 · GUI + CLI 双模式）。

功能：
1. 自动联网检查 GitHub (xingshen5826/agora) 最新版本与 CHANGELOG；
2. 支持在线一键安全升级，也支持导入离线 Release ZIP 包安全升级；
3. 严格保护用户文件：绝不触碰 .env / .agora_profiles.json / custom/ / sim_outputs/；
4. 升级前自动完整备份到 .backup/，随时一键回滚；
5. 升级完成后自动运行零依赖内核自检。

用法：
  双击 更新Agora.bat            -> 打开图形界面
  python agora_updater.py       -> 打开图形界面
  python agora_updater.py --check
  python agora_updater.py --upgrade [--tag v2.1.1]
  python agora_updater.py --upgrade-from-zip path/to/Agora_v2.1.1_Release.zip
  python agora_updater.py --rollback
  python agora_updater.py --self-check
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from typing import Callable, List, Optional, Tuple

REPO_SLUG = "xingshen5826/agora"
PROJECT_ROOT = Path(__file__).resolve().parent
BACKUP_ROOT = PROJECT_ROOT / ".backup"

# 允许更新的白名单（只更新官方引擎、开发者工具与文档，绝不删除用户自建文件）
ALLOWED_DIRS = ("agora_engine", "docs", "tests", "presets", "tools")
ALLOWED_ROOT_FILES = {
    "run_llm_12polis.py",
    "setup_api_gui.py",
    "agora_updater.py",
    "更新Agora.bat",
    "pyproject.toml",
    "requirements.txt",
    "README.md",
    "CHANGELOG.md",
    "SETUP_FOR_AGENT.md",
    ".env.example",
}

# 永久保护黑名单（无论如何绝不覆盖、绝不删除）
PROTECTED_TOP_LEVEL = {
    ".env",
    ".agora_profiles.json",
    "custom",
    "sim_outputs",
    ".backup",
    ".venv",
    "venv",
    ".git",
    "snapshots",
}


def get_local_version(root: Path = PROJECT_ROOT) -> str:
    """读取本地 agora_engine/__version__.py 中的版本号。"""
    ver_file = root / "agora_engine" / "__version__.py"
    if ver_file.exists():
        text = ver_file.read_text(encoding="utf-8", errors="ignore")
        m = re.search(r'__version__\s*=\s*["\']([^"\']+)["\']', text)
        if m:
            return m.group(1).strip()
    return "2.0.0"


def parse_semver(ver: str) -> Tuple[int, int, int, str]:
    """将 v2.1.1 / 2.0.0-alpha 解析为可比较元组。"""
    clean = ver.strip().lstrip("vV")
    m = re.match(r"^(\d+)\.(\d+)\.(\d+)(?:-(.+))?$", clean)
    if not m:
        return (0, 0, 0, clean)
    major, minor, patch = int(m.group(1)), int(m.group(2)), int(m.group(3))
    suffix = m.group(4) or ""
    # 无后缀正式版 > 有后缀预发布版
    return (major, minor, patch, "" if not suffix else f"~{suffix}")


def compare_versions(a: str, b: str) -> int:
    """比较版本号：a > b 返回 1，a < b 返回 -1，相等返回 0。"""
    pa, pb = parse_semver(a), parse_semver(b)
    if pa[:3] != pb[:3]:
        return 1 if pa[:3] > pb[:3] else -1
    if pa[3] == pb[3]:
        return 0
    if pa[3] == "":
        return 1
    if pb[3] == "":
        return -1
    return 1 if pa[3] > pb[3] else -1


def _http_get_text(url: str, timeout: int = 12) -> str:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Agora-Engine-Updater/1.0",
            "Accept": "application/vnd.github+json",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def _http_download(url: str, dest: Path, timeout: int = 45) -> None:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "Agora-Engine-Updater/1.0"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp, open(dest, "wb") as f:
        shutil.copyfileobj(resp, f)


def fetch_remote_tags(repo: str = REPO_SLUG) -> List[str]:
    """从 GitHub 获取所有标签（按版本号从高到低排序）；限流时回退读取 main 分支版本号。"""
    tags: List[str] = []
    try:
        raw = _http_get_text(f"https://api.github.com/repos/{repo}/tags?per_page=30")
        data = json.loads(raw)
        if isinstance(data, list):
            tags = [item["name"] for item in data if isinstance(item, dict) and "name" in item]
    except Exception:
        pass

    if not tags:
        # 回退方案：直接读取 main 分支上的 __version__.py
        try:
            ver_py = _http_get_text(
                f"https://raw.githubusercontent.com/{repo}/main/agora_engine/__version__.py"
            )
            m = re.search(r'__version__\s*=\s*["\']([^"\']+)["\']', ver_py)
            if m:
                tags = [f"v{m.group(1).strip().lstrip('vV')}"]
        except Exception:
            pass

    # 过滤掉明显非语义化版本并降序排列
    semver_tags = [t for t in tags if re.match(r"^v?\d+\.\d+\.\d+", t)]
    semver_tags.sort(key=lambda t: (parse_semver(t)[:3], 1 if "-" not in t else 0), reverse=True)
    return semver_tags


def fetch_remote_changelog(repo: str = REPO_SLUG, ref: str = "main") -> str:
    """获取远端 CHANGELOG.md 内容。"""
    try:
        return _http_get_text(f"https://raw.githubusercontent.com/{repo}/{ref}/CHANGELOG.md", timeout=10)
    except Exception:
        local_cl = PROJECT_ROOT / "CHANGELOG.md"
        if local_cl.exists():
            return local_cl.read_text(encoding="utf-8", errors="ignore")
        return "（无法联网读取更新日志，请检查网络或使用离线 ZIP 导入升级）"


def _is_allowed_relpath(rel: Path) -> bool:
    parts = rel.parts
    if not parts:
        return False
    top = parts[0]
    if top in PROTECTED_TOP_LEVEL:
        return False
    if len(parts) == 1:
        return top in ALLOWED_ROOT_FILES
    return top in ALLOWED_DIRS and "__pycache__" not in parts


def _detect_zip_root(extract_dir: Path) -> Path:
    """自动识别 ZIP 解压后的项目根目录（兼容带顶层文件夹或不带顶层文件夹的 ZIP）。"""
    if (extract_dir / "agora_engine").is_dir():
        return extract_dir
    for child in extract_dir.iterdir():
        if child.is_dir() and (child / "agora_engine").is_dir():
            return child
    raise ValueError("ZIP 包中未找到 agora_engine/ 目录，请确认这是有效的 Agora 发布包。")


def apply_upgrade_from_zip(
    zip_path: Path,
    target_label: str = "custom-zip",
    root: Path = PROJECT_ROOT,
    log: Callable[[str], None] = print,
) -> Tuple[str, str, Path]:
    """从 ZIP 包执行安全增量升级：先备份旧版白名单文件，再仅覆盖官方白名单文件。"""
    old_ver = get_local_version(root)
    backup_root = root / ".backup"
    ts = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_dir = backup_root / f"v{old_ver}_{ts}"

    with tempfile.TemporaryDirectory(prefix="agora_upd_") as tmp:
        tmp_path = Path(tmp)
        log(f"[1/4] 正在解压更新包: {zip_path.name} ...")
        with zipfile.ZipFile(zip_path, "r") as zf:
            zf.extractall(tmp_path)

        src_root = _detect_zip_root(tmp_path)
        new_ver = get_local_version(src_root)

        # 收集需要更新的白名单文件
        files_to_copy: List[Path] = []
        for p in src_root.rglob("*"):
            if p.is_file():
                rel = p.relative_to(src_root)
                if _is_allowed_relpath(rel):
                    files_to_copy.append(rel)

        if not files_to_copy:
            raise RuntimeError("更新包中未检测到任何有效的引擎文件。")

        # 备份将被覆盖的旧版文件
        log(f"[2/4] 正在备份当前版本 (v{old_ver}) 到 {backup_dir.relative_to(root)} ...")
        backup_dir.mkdir(parents=True, exist_ok=True)
        backed_up: List[str] = []
        added_files: List[str] = []
        for rel in files_to_copy:
            dst = root / rel
            if dst.exists() and dst.is_file():
                b_dst = backup_dir / "files" / rel
                b_dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(dst, b_dst)
                backed_up.append(rel.as_posix())
            else:
                added_files.append(rel.as_posix())

        meta = {
            "timestamp": ts,
            "from_version": old_ver,
            "to_version": new_ver,
            "target_label": target_label,
            "backed_up_files": backed_up,
            "added_files": added_files,
        }
        (backup_dir / "backup_meta.json").write_text(
            json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
        )

        # 写入新文件（严格跳过受保护文件）
        log(f"[3/4] 正在安全更新 {len(files_to_copy)} 个官方内核文件（.env / custom/ / sim_outputs/ 保持不动）...")
        for rel in files_to_copy:
            src = src_root / rel
            dst = root / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)

    log(f"[4/4] 升级完成: v{old_ver} -> v{new_ver}")
    return old_ver, new_ver, backup_dir


def upgrade_online(
    tag: Optional[str] = None,
    repo: str = REPO_SLUG,
    root: Path = PROJECT_ROOT,
    log: Callable[[str], None] = print,
) -> Tuple[str, str, Path]:
    """从 GitHub 下载指定 tag（或最新版）源码压缩包并执行安全升级。"""
    if not tag:
        tags = fetch_remote_tags(repo)
        tag = tags[0] if tags else "main"

    if tag == "main":
        url = f"https://github.com/{repo}/archive/refs/heads/main.zip"
    else:
        url = f"https://github.com/{repo}/archive/refs/tags/{tag}.zip"

    log(f"正在从 GitHub 下载 {tag} ({url}) ...")
    with tempfile.TemporaryDirectory(prefix="agora_dl_") as tmp:
        zip_path = Path(tmp) / f"agora_{tag}.zip"
        _http_download(url, zip_path)
        return apply_upgrade_from_zip(zip_path, target_label=tag, root=root, log=log)


def list_backups(root: Path = PROJECT_ROOT) -> List[Path]:
    """按时间倒序返回可用的备份目录。"""
    b_root = root / ".backup"
    if not b_root.is_dir():
        return []
    dirs = [d for d in b_root.iterdir() if d.is_dir() and (d / "backup_meta.json").exists()]
    dirs.sort(key=lambda p: p.name, reverse=True)
    return dirs


def rollback_latest(
    backup_dir: Optional[Path] = None,
    root: Path = PROJECT_ROOT,
    log: Callable[[str], None] = print,
) -> Tuple[str, str]:
    """从最近一次（或指定）备份一键回滚。"""
    if backup_dir is None:
        backups = list_backups(root)
        if not backups:
            raise FileNotFoundError("未找到任何本地备份（.backup/ 为空），无法回滚。")
        backup_dir = backups[0]

    meta = json.loads((backup_dir / "backup_meta.json").read_text(encoding="utf-8"))
    cur_ver = get_local_version(root)
    restore_ver = meta.get("from_version", "unknown")
    log(f"正在从备份 {backup_dir.name} 回滚 (v{cur_ver} -> v{restore_ver}) ...")

    # 恢复被覆盖的旧文件
    files_root = backup_dir / "files"
    for rel_str in meta.get("backed_up_files", []):
        rel = Path(rel_str)
        if not _is_allowed_relpath(rel):
            continue
        src = files_root / rel
        dst = root / rel
        if src.exists():
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)

    # 清理升级时新增的官方文件
    for rel_str in meta.get("added_files", []):
        rel = Path(rel_str)
        if not _is_allowed_relpath(rel):
            continue
        dst = root / rel
        if dst.exists() and dst.is_file():
            dst.unlink()

    log(f"回滚成功！当前版本已恢复为 v{get_local_version(root)}")
    return cur_ver, get_local_version(root)


def run_self_check(root: Path = PROJECT_ROOT, log: Callable[[str], None] = print) -> bool:
    """运行零第三方依赖的核心单元测试。"""
    log("正在运行零依赖内核自检...")
    code = (
        "import sys, inspect\n"
        "sys.modules['abcFinance'] = None\n"
        "sys.modules['aggregate'] = None\n"
        "import tests.test_v2_universal as t2, tests.test_v14_tools as t14\n"
        "n = 0\n"
        "for mod in (t2, t14):\n"
        "    for name, fn in inspect.getmembers(mod, inspect.isfunction):\n"
        "        if name.startswith('test_'):\n"
        "            fn(); n += 1\n"
        "print(f'SELF_CHECK_OK:{n}')\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(root),
        capture_output=True,
        text=True,
    )
    if proc.returncode == 0 and "SELF_CHECK_OK:" in proc.stdout:
        count = proc.stdout.strip().split("SELF_CHECK_OK:")[-1]
        log(f"内核自检通过！全部 {count} 项零依赖单元测试 OK。")
        return True
    log("内核自检失败：\n" + (proc.stderr or proc.stdout))
    return False


def launch_gui() -> None:
    """启动零依赖 tkinter 图形更新窗口。"""
    import tkinter as tk
    from tkinter import filedialog, messagebox, scrolledtext, ttk

    win = tk.Tk()
    win.title("Agora Engine 一键安全更新器")
    win.geometry("680x540")
    win.resizable(True, True)

    local_ver_var = tk.StringVar(value=f"v{get_local_version()}")
    remote_ver_var = tk.StringVar(value="（点击“检查更新”获取）")
    selected_tag_var = tk.StringVar(value="")

    # 顶部版本栏
    top = ttk.LabelFrame(win, text="版本状态", padding=10)
    top.pack(fill="x", padx=12, pady=(10, 6))

    ttk.Label(top, text="当前本地版本：").grid(row=0, column=0, sticky="w")
    ttk.Label(top, textvariable=local_ver_var, font=("Microsoft YaHei UI", 10, "bold")).grid(
        row=0, column=1, sticky="w", padx=(4, 24)
    )
    ttk.Label(top, text="GitHub 最新版本：").grid(row=0, column=2, sticky="w")
    ttk.Label(
        top, textvariable=remote_ver_var, font=("Microsoft YaHei UI", 10, "bold"), foreground="#0b5ed7"
    ).grid(row=0, column=3, sticky="w", padx=(4, 16))

    ttk.Label(top, text="目标版本：").grid(row=1, column=0, sticky="w", pady=(8, 0))
    tag_combo = ttk.Combobox(top, textvariable=selected_tag_var, width=20, state="readonly")
    tag_combo.grid(row=1, column=1, sticky="w", pady=(8, 0))

    ttk.Label(
        top,
        text="安全保护：绝不修改 .env / custom/ / sim_outputs/，升级前自动备份到 .backup/",
        foreground="#555555",
    ).grid(row=1, column=2, columnspan=2, sticky="w", padx=(8, 0), pady=(8, 0))

    # 按钮栏
    btns = ttk.Frame(win, padding=(12, 4))
    btns.pack(fill="x")

    # 中部更新日志
    cl_frame = ttk.LabelFrame(win, text="更新日志（CHANGELOG）", padding=6)
    cl_frame.pack(fill="both", expand=True, padx=12, pady=4)
    cl_box = scrolledtext.ScrolledText(cl_frame, height=11, wrap="word", font=("Consolas", 9))
    cl_box.pack(fill="both", expand=True)

    # 底部执行日志
    log_frame = ttk.LabelFrame(win, text="运行日志", padding=6)
    log_frame.pack(fill="both", expand=False, padx=12, pady=(4, 10))
    log_box = scrolledtext.ScrolledText(log_frame, height=7, wrap="word", font=("Consolas", 9))
    log_box.pack(fill="both", expand=True)

    def append_log(msg: str) -> None:
        def _do() -> None:
            log_box.insert("end", msg + "\n")
            log_box.see("end")
        win.after(0, _do)

    def set_changelog(text: str) -> None:
        def _do() -> None:
            cl_box.delete("1.0", "end")
            cl_box.insert("1.0", text)
        win.after(0, _do)

    def refresh_local_ver() -> None:
        win.after(0, lambda: local_ver_var.set(f"v{get_local_version()}"))

    def run_bg(fn: Callable[[], None]) -> None:
        threading.Thread(target=fn, daemon=True).start()

    def on_check() -> None:
        def _task() -> None:
            append_log("正在连接 GitHub 检查最新版本...")
            tags = fetch_remote_tags()
            if tags:
                latest = tags[0]
                local = get_local_version()
                cmp_res = compare_versions(latest, local)
                status = f"{latest}（有新版本可升级）" if cmp_res > 0 else f"{latest}（已是最新）"
                win.after(0, lambda: remote_ver_var.set(status))
                win.after(0, lambda: tag_combo.configure(values=tags))
                win.after(0, lambda: selected_tag_var.set(latest))
                append_log(f"检查完成：本地 v{local}，远端最新 {latest}（共发现 {len(tags)} 个版本标签）。")
            else:
                win.after(0, lambda: remote_ver_var.set("连接失败（可用离线 ZIP 升级）"))
                append_log("无法获取 GitHub 版本列表，请检查网络，或点击“离线 ZIP 升级”。")
            cl_text = fetch_remote_changelog()
            set_changelog(cl_text)
        run_bg(_task)

    def on_upgrade_online() -> None:
        tag = selected_tag_var.get().strip() or None
        if not messagebox.askyesno(
            "确认升级",
            f"即将安全升级到 {tag or 'GitHub 最新版'}。\n"
            "升级前会自动备份当前引擎，不会修改 .env 与 custom/。\n是否继续？",
        ):
            return

        def _task() -> None:
            try:
                old_v, new_v, bdir = upgrade_online(tag=tag, log=append_log)
                refresh_local_ver()
                ok = run_self_check(log=append_log)
                win.after(
                    0,
                    lambda: messagebox.showinfo(
                        "升级完成",
                        f"已从 v{old_v} 升级到 v{new_v}\n"
                        f"旧版备份位置：{bdir.name}\n"
                        f"内核自检：{'全部通过' if ok else '存在警告（请看日志）'}",
                    ),
                )
            except Exception as exc:
                append_log(f"升级失败：{exc}")
                win.after(0, lambda: messagebox.showerror("升级失败", str(exc)))
        run_bg(_task)

    def on_upgrade_zip() -> None:
        path = filedialog.askopenfilename(
            title="选择 Agora Release ZIP 压缩包",
            filetypes=[("ZIP 压缩包", "*.zip"), ("所有文件", "*.*")],
        )
        if not path:
            return

        def _task() -> None:
            try:
                old_v, new_v, bdir = apply_upgrade_from_zip(Path(path), log=append_log)
                refresh_local_ver()
                ok = run_self_check(log=append_log)
                win.after(
                    0,
                    lambda: messagebox.showinfo(
                        "离线升级完成",
                        f"已从 v{old_v} 升级到 v{new_v}\n"
                        f"旧版备份位置：{bdir.name}\n"
                        f"内核自检：{'全部通过' if ok else '存在警告（请看日志）'}",
                    ),
                )
            except Exception as exc:
                append_log(f"离线升级失败：{exc}")
                win.after(0, lambda: messagebox.showerror("离线升级失败", str(exc)))
        run_bg(_task)

    def on_rollback() -> None:
        backups = list_backups()
        if not backups:
            messagebox.showwarning("无可用备份", "当前 .backup/ 目录下没有可回滚的历史备份。")
            return
        latest_b = backups[0]
        if not messagebox.askyesno(
            "确认回滚", f"将回滚到最近一次备份：\n{latest_b.name}\n\n是否继续？"
        ):
            return

        def _task() -> None:
            try:
                old_v, new_v = rollback_latest(latest_b, log=append_log)
                refresh_local_ver()
                run_self_check(log=append_log)
                win.after(
                    0,
                    lambda: messagebox.showinfo("回滚完成", f"已从 v{old_v} 回滚至 v{new_v}。"),
                )
            except Exception as exc:
                append_log(f"回滚失败：{exc}")
                win.after(0, lambda: messagebox.showerror("回滚失败", str(exc)))
        run_bg(_task)

    def on_self_check() -> None:
        run_bg(lambda: run_self_check(log=append_log))

    ttk.Button(btns, text="检查更新", command=on_check).pack(side="left", padx=(0, 6))
    ttk.Button(btns, text="一键安全升级", command=on_upgrade_online).pack(side="left", padx=6)
    ttk.Button(btns, text="离线 ZIP 升级", command=on_upgrade_zip).pack(side="left", padx=6)
    ttk.Button(btns, text="一键回滚", command=on_rollback).pack(side="left", padx=6)
    ttk.Button(btns, text="运行内核自检", command=on_self_check).pack(side="right")

    # 启动后自动检查一次更新
    win.after(200, on_check)
    win.mainloop()


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Agora Engine 一键安全更新器")
    parser.add_argument("--check", action="store_true", help="检查 GitHub 最新版本")
    parser.add_argument("--upgrade", action="store_true", help="从 GitHub 在线安全升级")
    parser.add_argument("--tag", type=str, default=None, help="指定升级的目标版本标签（如 v2.1.1）")
    parser.add_argument("--upgrade-from-zip", type=str, default=None, help="从本地 ZIP 包离线安全升级")
    parser.add_argument("--rollback", action="store_true", help="回滚到最近一次升级前的备份")
    parser.add_argument("--self-check", action="store_true", help="运行零依赖内核单元测试")
    args = parser.parse_args(argv)

    if not any([args.check, args.upgrade, args.upgrade_from_zip, args.rollback, args.self_check]):
        launch_gui()
        return 0

    if args.check:
        local = get_local_version()
        tags = fetch_remote_tags()
        latest = tags[0] if tags else "unknown"
        print(f"当前本地版本: v{local}")
        print(f"GitHub 最新版本: {latest}")
        if tags and compare_versions(latest, local) > 0:
            print("状态: 有新版本可升级（运行 python agora_updater.py --upgrade 一键升级）")
        elif tags:
            print("状态: 已是最新版本")
        return 0

    if args.upgrade_from_zip:
        apply_upgrade_from_zip(Path(args.upgrade_from_zip))
        return 0 if run_self_check() else 1

    if args.upgrade:
        upgrade_online(tag=args.tag)
        return 0 if run_self_check() else 1

    if args.rollback:
        rollback_latest()
        return 0 if run_self_check() else 1

    if args.self_check:
        return 0 if run_self_check() else 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
