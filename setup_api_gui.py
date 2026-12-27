"""Agora 多厂商 API 档案管理与快捷切换弹窗（零额外依赖，使用 Python 内置 tkinter）。

特性：
- 支持保存多个厂商档案（如 DeepSeek、通义千问、硅基流动、智谱、火山方舟等）到本地 `.agora_profiles.json`，
  绝不覆盖或删除已存的 DeepSeek 密钥；
- 首次启动会自动将现有 `.env` 导入为对应档案；
- 选择任意档案并点击「保存并设为当前启用」即可一键切换 `.env` 当前生效的模型与密钥。
"""

from __future__ import annotations

import json
from pathlib import Path
import tkinter as tk
from tkinter import messagebox, ttk

BASE_DIR = Path(__file__).resolve().parent
ENV_PATH = BASE_DIR / ".env"
PROFILES_PATH = BASE_DIR / ".agora_profiles.json"

PRESET_TEMPLATES: dict[str, tuple[str, str]] = {
    "DeepSeek": ("https://api.deepseek.com", "deepseek-chat"),
    "通义千问 (百炼)": ("https://dashscope.aliyuncs.com/compatible-mode/v1", "qwen3.8-flash"),
    "硅基流动 (SiliconFlow)": ("https://api.siliconflow.cn/v1", "deepseek-ai/DeepSeek-V3"),
    "智谱 AI": ("https://open.bigmodel.cn/api/paas/v4", "glm-4-flash"),
    "火山方舟 (豆包)": ("https://ark.cn-beijing.volces.com/api/v3", "doubao-1-5-lite-32k-250115"),
}

DEFAULT_GUARDRAILS = {
    "AGORA_MODEL_OVERRIDES_JSON": "{}",
    "AGORA_MAX_TOKENS_PER_CALL": "380",
    "AGORA_TEMPERATURE": "0.35",
    "AGORA_CONCURRENCY": "12",
    "AGORA_MAX_TOTAL_TOKENS": "3200000",
    "AGORA_TIMEOUT_SECONDS": "45.0",
}


def load_existing_env(path: Path) -> dict[str, str]:
    data: dict[str, str] = {}
    if not path.exists():
        return data
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        data[k.strip()] = v.strip()
    return data


def _guess_profile_name(base_url: str) -> str:
    u = base_url.lower()
    if "deepseek" in u:
        return "DeepSeek"
    if "dashscope" in u or "aliyun" in u:
        return "通义千问 (百炼)"
    if "siliconflow" in u:
        return "硅基流动 (SiliconFlow)"
    if "bigmodel" in u:
        return "智谱 AI"
    if "volces" in u:
        return "火山方舟 (豆包)"
    return "自定义厂商"


def load_profiles() -> tuple[dict[str, dict[str, str]], str]:
    profiles: dict[str, dict[str, str]] = {}
    active = "通义千问 (百炼)"

    # 先放入模板空位（不覆盖已有密钥）
    for name, (url, mdl) in PRESET_TEMPLATES.items():
        profiles[name] = {"base_url": url, "api_key": "", "model": mdl}

    if PROFILES_PATH.exists():
        try:
            saved = json.loads(PROFILES_PATH.read_text(encoding="utf-8"))
            for name, cfg in (saved.get("profiles") or {}).items():
                if isinstance(cfg, dict):
                    profiles[name] = {
                        "base_url": str(cfg.get("base_url", "")),
                        "api_key": str(cfg.get("api_key", "")),
                        "model": str(cfg.get("model", "")),
                    }
            if saved.get("active"):
                active = str(saved["active"])
        except Exception:
            pass

    # 若现有 .env 中有有效密钥且尚未导入，自动导入保留（绝不丢失原 DeepSeek 配置）
    env_data = load_existing_env(ENV_PATH)
    env_key = env_data.get("AGORA_API_KEY", "").strip()
    env_url = env_data.get("AGORA_API_BASE_URL", "").strip()
    env_mdl = env_data.get("AGORA_DEFAULT_MODEL", "").strip()
    if env_key and env_key != "sk-your-deepseek-key-here" and env_url:
        gname = _guess_profile_name(env_url)
        if not profiles.get(gname, {}).get("api_key"):
            profiles[gname] = {
                "base_url": env_url,
                "api_key": env_key,
                "model": env_mdl or PRESET_TEMPLATES.get(gname, ("", ""))[1],
            }

    return profiles, active


def save_profiles(profiles: dict[str, dict[str, str]], active: str) -> None:
    PROFILES_PATH.write_text(
        json.dumps({"active": active, "profiles": profiles}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def write_active_env(base_url: str, api_key: str, model: str, max_tokens_total: str) -> None:
    existing = load_existing_env(ENV_PATH)
    merged = {**DEFAULT_GUARDRAILS, **existing}
    merged["AGORA_API_BASE_URL"] = base_url.strip()
    merged["AGORA_API_KEY"] = api_key.strip()
    merged["AGORA_DEFAULT_MODEL"] = model.strip()
    merged["AGORA_MAX_TOTAL_TOKENS"] = max_tokens_total.strip() or "3200000"

    ordered_keys = [
        "AGORA_API_BASE_URL",
        "AGORA_API_KEY",
        "AGORA_DEFAULT_MODEL",
        "AGORA_MODEL_OVERRIDES_JSON",
        "AGORA_MAX_TOKENS_PER_CALL",
        "AGORA_TEMPERATURE",
        "AGORA_CONCURRENCY",
        "AGORA_MAX_TOTAL_TOKENS",
        "AGORA_TIMEOUT_SECONDS",
    ]
    lines = [
        "# 由 Agora 多厂商 API 档案管理器自动生成（请勿提交到代码仓库）",
        "",
    ]
    for key in ordered_keys:
        lines.append(f"{key}={merged[key]}")
    for key, val in merged.items():
        if key not in ordered_keys:
            lines.append(f"{key}={val}")

    ENV_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> None:
    profiles, active_name = load_profiles()
    # 默认打开定位到「通义千问 (百炼)」方便用户直接填写，同时 DeepSeek 已自动保留在档案中
    initial_selected = "通义千问 (百炼)" if "通义千问 (百炼)" in profiles else active_name

    root = tk.Tk()
    root.title("Agora 多厂商 API 档案管理与一键切换")
    root.geometry("560x390")
    root.resizable(False, False)
    root.attributes("-topmost", True)
    root.after(400, lambda: root.attributes("-topmost", False))

    style = ttk.Style()
    try:
        style.theme_use("vista")
    except tk.TclError:
        pass

    main_frame = ttk.Frame(root, padding=18)
    main_frame.pack(fill="both", expand=True)

    ttk.Label(
        main_frame,
        text="多厂商 API 档案库（保留 DeepSeek，随时一键切换）",
        font=("Microsoft YaHei UI", 10, "bold"),
    ).grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 8))

    status_var = tk.StringVar()

    def refresh_status() -> None:
        saved_names = [n for n, c in profiles.items() if c.get("api_key")]
        saved_text = "、".join(saved_names) if saved_names else "无"
        status_var.set(f"已存密钥档案：{saved_text}")

    refresh_status()
    ttk.Label(main_frame, textvariable=status_var, foreground="#2b6cb0").grid(
        row=1, column=0, columnspan=2, sticky="w", pady=(0, 10)
    )

    # 选择档案
    ttk.Label(main_frame, text="选择要编辑/启用的厂商：").grid(row=2, column=0, sticky="w", pady=6)
    profile_var = tk.StringVar(value=initial_selected)
    profile_combo = ttk.Combobox(
        main_frame,
        textvariable=profile_var,
        values=list(profiles.keys()),
        state="readonly",
        width=40,
    )
    profile_combo.grid(row=2, column=1, sticky="ew", pady=6)

    # API Base URL
    ttk.Label(main_frame, text="API 地址 (Base URL)：").grid(row=3, column=0, sticky="w", pady=6)
    base_url_var = tk.StringVar()
    ttk.Entry(main_frame, textvariable=base_url_var, width=42).grid(row=3, column=1, sticky="ew", pady=6)

    # API Key（附带一键粘贴按钮 + 右键菜单，避免中文输入法下 Ctrl+V 失效）
    ttk.Label(main_frame, text="API 密钥 (Key)：").grid(row=4, column=0, sticky="w", pady=6)
    key_frame = ttk.Frame(main_frame)
    key_frame.grid(row=4, column=1, sticky="ew", pady=6)
    api_key_var = tk.StringVar()
    api_key_entry = ttk.Entry(key_frame, textvariable=api_key_var, show="*", width=32)
    api_key_entry.pack(side="left", fill="x", expand=True)

    def paste_key_from_clipboard() -> None:
        try:
            clip = root.clipboard_get().strip()
            if clip:
                api_key_var.set(clip)
        except tk.TclError:
            messagebox.showwarning("剪贴板为空", "未检测到剪贴板文本，请先复制 API 密钥后再点粘贴。")

    ttk.Button(key_frame, text="粘贴", command=paste_key_from_clipboard, width=6).pack(side="right", padx=(6, 0))

    # 右键菜单支持
    ctx_menu = tk.Menu(root, tearoff=0)
    ctx_menu.add_command(label="从剪贴板粘贴", command=paste_key_from_clipboard)
    ctx_menu.add_command(label="清空", command=lambda: api_key_var.set(""))

    def show_ctx_menu(event: tk.Event) -> None:
        ctx_menu.tk_popup(event.x_root, event.y_root)

    api_key_entry.bind("<Button-3>", show_ctx_menu)

    show_key_var = tk.BooleanVar(value=False)

    def toggle_show_key() -> None:
        api_key_entry.configure(show="" if show_key_var.get() else "*")

    ttk.Checkbutton(
        main_frame,
        text="显示密钥明文",
        variable=show_key_var,
        command=toggle_show_key,
    ).grid(row=5, column=1, sticky="w", pady=(0, 4))

    # 模型 ID
    ttk.Label(main_frame, text="模型名称 (Model)：").grid(row=6, column=0, sticky="w", pady=6)
    model_var = tk.StringVar()
    ttk.Entry(main_frame, textvariable=model_var, width=42).grid(row=6, column=1, sticky="ew", pady=6)

    # Token 上限护栏
    ttk.Label(main_frame, text="单局 Token 上限护栏：").grid(row=7, column=0, sticky="w", pady=6)
    env_now = load_existing_env(ENV_PATH)
    max_tok_var = tk.StringVar(value=env_now.get("AGORA_MAX_TOTAL_TOKENS", "3200000"))
    ttk.Entry(main_frame, textvariable=max_tok_var, width=42).grid(row=7, column=1, sticky="ew", pady=6)

    def load_into_fields(_event: object = None) -> None:
        name = profile_var.get()
        cfg = profiles.get(name, {})
        base_url_var.set(cfg.get("base_url", ""))
        api_key_var.set(cfg.get("api_key", ""))
        model_var.set(cfg.get("model", ""))

    profile_combo.bind("<<ComboboxSelected>>", load_into_fields)
    load_into_fields()

    btn_frame = ttk.Frame(main_frame)
    btn_frame.grid(row=8, column=0, columnspan=2, sticky="e", pady=(18, 0))

    def on_save_and_activate() -> None:
        name = profile_var.get()
        url = base_url_var.get().strip()
        key = api_key_var.get().strip()
        mdl = model_var.get().strip()
        mtok = max_tok_var.get().strip()
        if not url or not key or not mdl:
            messagebox.showwarning("信息不完整", "请填全当前厂商的 API 地址、API 密钥和模型名称。")
            return
        profiles[name] = {"base_url": url, "api_key": key, "model": mdl}
        save_profiles(profiles, active=name)
        write_active_env(url, key, mdl, mtok)
        refresh_status()
        print(f"PROFILE_ACTIVATED:{name}|{mdl}", flush=True)
        messagebox.showinfo(
            "切换成功",
            f"已保存所有厂商档案（原 DeepSeek 已完整保留），\n当前已切换启用：【{name}】({mdl})！\n\n回到对话告诉我是否开跑 v1.1 吧。",
        )
        root.destroy()

    def on_cancel() -> None:
        print("CONFIG_CANCELLED", flush=True)
        root.destroy()

    ttk.Button(btn_frame, text="取消", command=on_cancel, width=10).pack(side="right", padx=(8, 0))
    ttk.Button(btn_frame, text="保存并设为当前启用", command=on_save_and_activate, width=20).pack(side="right")

    main_frame.columnconfigure(1, weight=1)
    api_key_entry.focus_set()
    root.mainloop()


if __name__ == "__main__":
    main()
