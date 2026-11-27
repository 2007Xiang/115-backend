"""VS Code NVIDIA Coding Agent (standalone, no .env / environment key reads).

Run: python nvidia_coding_agent.py
Dependency: requests
API key is entered at startup with getpass, never stored in a file.
Only operates on ./workspace with approval-gated writes / checks.
"""
from __future__ import annotations

import getpass
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import requests

ROOT = Path(__file__).resolve().parent
WORKSPACE = ROOT / "workspace"
API_URL = "https://integrate.api.nvidia.com/v1/chat/completions"
DEFAULT_MODEL = "minimaxai/minimax-m3.1-flash"
MAX_FILE_BYTES = 100_000
MAX_OUTPUT_CHARS = 12_000
MAX_STEPS = 12

SYSTEM_PROMPT = """你是使用者 Windows 專案中的 Python Coding Agent。
僅允許在 workspace 目錄內查看、建立及修改檔案。
先閱讀相關既有檔案再修改；只在使用者明確核准後寫入檔案或執行測試。
可執行語法檢查、pytest、git status，不得要求執行任意命令。
不得讀取、要求或輸出 API Key，不得將秘密寫入檔案。
沒有測試過的結果不可聲稱已通過測試。
"""

TOOLS = [
    {"type": "function", "function": {"name": "list_files", "description": "List files inside workspace.", "parameters": {
        "type": "object", "properties": {"subdir": {"type": "string", "description": "Subdirectory; empty string means root."}}, "required": ["subdir"], "additionalProperties": False}}},
    {"type": "function", "function": {"name": "read_file", "description": "Read a UTF-8 file inside workspace.", "parameters": {
        "type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"], "additionalProperties": False}}},
    {"type": "function", "function": {"name": "write_file", "description": "Write a UTF-8 file after confirmation. Overwrites existing file.", "parameters": {
        "type": "object", "properties": {"path": {"type": "string"}, "content": {"type": "string"}}, "required": ["path", "content"], "additionalProperties": False}}},
    {"type": "function", "function": {"name": "run_check", "description": "Run syntax check, pytest, or git status after confirmation.", "parameters": {
        "type": "object", "properties": {"check": {"type": "string", "enum": ["syntax", "pytest", "git_status"]}}, "required": ["check"], "additionalProperties": False}}},
]


def safe_path(relative: str) -> Path:
    if not isinstance(relative, str) or not relative or Path(relative).is_absolute() or ":" in relative or "\\" in relative:
        raise ValueError("必須使用 workspace 內的相對路徑（用 / 分隔）")
    parts = Path(relative).parts
    if any(p in (".", "..") or p.startswith(".") for p in parts):
        raise ValueError("不允許隱藏路徑或上一層路徑")
    result = (WORKSPACE / relative).resolve()
    if not result.is_relative_to(WORKSPACE.resolve()):
        raise ValueError("不允許存取 workspace 外的檔案")
    return result


def confirm(message: str) -> bool:
    print("\n[需要授權]", message)
    return input("輸入 yes 才執行：").strip().lower() == "yes"


def handle_tool(name: str, args: dict[str, Any]) -> str:
    try:
        if name == "list_files":
            subdir = args["subdir"]
            base = WORKSPACE if subdir == "" else safe_path(subdir)
            if not base.is_dir():
                return "錯誤：目錄不存在"
            items = []
            for p in sorted(base.rglob("*")):
                rel = p.relative_to(WORKSPACE)
                if any(part.startswith(".") or part in ("__pycache__", ".venv") for part in rel.parts):
                    continue
                if p.is_symlink():
                    continue
                items.append(rel.as_posix() + ("/" if p.is_dir() else ""))
                if len(items) >= 200:
                    break
            return "\n".join(items) or "(空目錄)"

        if name == "read_file":
            file = safe_path(args["path"])
            if not file.is_file():
                return "錯誤：檔案不存在"
            if file.stat().st_size > MAX_FILE_BYTES:
                return "錯誤：檔案超過 100 KB"
            return file.read_text(encoding="utf-8")

        if name == "write_file":
            file = safe_path(args["path"])
            content = args["content"]
            if not isinstance(content, str):
                return "錯誤：content 必須是文字"
            if file.suffix.lower() not in (".py", ".txt", ".md", ".json", ".toml", ".yaml", ".yml", ".csv"):
                return "錯誤：不允許這種副檔名"
            if len(content.encode("utf-8")) > MAX_FILE_BYTES:
                return "錯誤：內容超過 100 KB"
            if not confirm(f"寫入 {file.relative_to(WORKSPACE)}，{len(content)} 個字元"):
                return "使用者拒絕寫入"
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(content, encoding="utf-8")
            return f"已寫入：{file.relative_to(WORKSPACE)}"

        if name == "run_check":
            check = args["check"]
            choices = {
                "syntax": [sys.executable, "-m", "compileall", "-q", "."],
                "pytest": [sys.executable, "-m", "pytest", "-q"],
                "git_status": ["git", "status", "--short"],
            }
            if check not in choices:
                return "不允許的命令"
            cmd = choices[check]
            if not confirm(f"在 workspace 執行：{' '.join(cmd)}"):
                return "使用者拒絕執行"
            try:
                proc = subprocess.run(cmd, cwd=WORKSPACE, capture_output=True, text=True,
                                      encoding="utf-8", errors="replace", timeout=25,
                                      stdin=subprocess.DEVNULL)
                return f"exit_code={proc.returncode}\n{(proc.stdout + proc.stderr)[:MAX_OUTPUT_CHARS]}"
            except subprocess.TimeoutExpired:
                return "執行逾時（25 秒）"

        return f"未知工具：{name}"
    except (OSError, ValueError, KeyError, TypeError, UnicodeError) as exc:
        return f"工具錯誤：{type(exc).__name__}: {exc}"


def call_model(messages: list[dict], api_key: str, model: str, *, tools: bool = True) -> dict:
    payload: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "stream": False,
        "max_tokens": 2048,
    }
    if tools:
        payload["tools"] = TOOLS
        payload["tool_choice"] = "auto"
    try:
        response = requests.post(API_URL,
                                 headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                                 json=payload, timeout=90)
    except requests.RequestException as exc:
        raise RuntimeError(f"連線失敗：{exc}") from exc
    if response.status_code >= 400:
        # Do not include the request headers or API key in the error message.
        detail = response.text[:700]
        raise RuntimeError(f"NVIDIA API HTTP {response.status_code}: {detail}")
    try:
        return response.json()["choices"][0]["message"]
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise RuntimeError("API 回傳資料格式非預期") from exc


def chat_turn(history: list[dict], prompt: str, api_key: str, model: str) -> None:
    history.append({"role": "user", "content": prompt})
    for _ in range(MAX_STEPS):
        response = call_model(history, api_key, model)
        history.append(response)
        calls = response.get("tool_calls") or []
        if not calls:
            print("\nAgent：", response.get("content") or "(沒有文字回覆)")
            return
        for tool_call in calls:
            fn = tool_call.get("function") or {}
            name = fn.get("name", "")
            try:
                args = json.loads(fn.get("arguments") or "{}")
                if not isinstance(args, dict):
                    raise ValueError("argument must be object")
                print(f"\n[工具] {name}", {k: "(內容略)" if k == "content" else v for k, v in args.items()})
                result = handle_tool(name, args)
            except (ValueError, TypeError, json.JSONDecodeError) as exc:
                result = f"工具參數錯誤：{exc}"
            print("[工具結果]", result[:500])
            history.append({"role": "tool", "tool_call_id": tool_call["id"], "content": result})
    print(f"已達 {MAX_STEPS} 輪工具呼叫上限，請輸入下一步指令。")


def main() -> None:
    WORKSPACE.mkdir(parents=True, exist_ok=True)
    print("NVIDIA Coding Agent | VS Code 單檔版")
    print("API Key 只從本次鍵盤輸入取得；不讀取 .env、環境變數或其他設定檔。")
    api_key = getpass.getpass("請輸入 NVIDIA Build API Key（輸入時不顯示）：").strip()
    if not api_key:
        print("未輸入 API Key，結束執行。")
        return
    model = input(f"模型 ID（Enter 使用 {DEFAULT_MODEL}）：").strip() or DEFAULT_MODEL
    print("工作資料夾：", WORKSPACE)
    print("輸入 exit 離開，clear 清除對話，test 測試聊天 API。")
    history = [{"role": "system", "content": SYSTEM_PROMPT}]
    while True:
        try:
            prompt = input("\n你 > ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\n已退出")
            break
        if prompt.lower() in ("exit", "quit"):
            break
        if prompt.lower() == "clear":
            history = history[:1]
            print("已清除對話")
            continue
        if not prompt:
            continue
        try:
            if prompt.lower() == "test":
                result = call_model([{"role": "user", "content": "Reply with OK"}], api_key, model, tools=False)
                print("聊天 API 成功：", (result.get("content") or "(空回覆)")[:300])
            else:
                chat_turn(history, prompt, api_key, model)
        except RuntimeError as exc:
            print("\nAPI 或執行錯誤：", exc)
            if "HTTP 401" in str(exc):
                print("401 代表聊天端點認證未通過。若金鑰直接輸入仍是 401，請檢查 NVIDIA Build 權限或服務狀態。")
            # Clear incomplete tool-call messages to keep the next request valid.
            history = history[:1]
    print("Agent 已結束。本次 API Key 沒有寫入檔案。")


if __name__ == "__main__":
    main()
