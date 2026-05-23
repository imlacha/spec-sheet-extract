"""
src/mcp_client.py
─────────────────────────────────────────────────────────────────────────────
MultiServerMCPClient：管理多個本地 FastMCP stdio 子進程的異步客戶端

設計要點：
  1. 使用 sys.executable 確保子進程在相同的 conda 環境中執行。
  2. 強制注入 PYTHONIOENCODING=utf-8 解決 Windows CP950 編碼問題。
  3. 每個伺服器使用獨立的 asyncio.Task + ClientSession 維持連線。
  4. 提供 call_tool(server, tool, args) 統一調用接口。
  5. 提供 get_server_status() 供 Gradio Dashboard 監控。
─────────────────────────────────────────────────────────────────────────────
"""

import sys
import os
import json
import logging
import asyncio
import anyio
import tempfile
from pathlib import Path
from typing import Any, Optional
from dataclasses import dataclass, field

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

log = logging.getLogger("UltraExtractor.MCPClient")

# ─── 確保 root 在 sys.path ──────────────────────────────────────────────────
ROOT_DIR = Path(__file__).resolve().parent.parent
MCP_SERVER_SCRIPT = str(ROOT_DIR / "src" / "mcp_server.py")


def get_stderr_logs(stderr_file, limit: int = 30) -> str:
    """從臨時檔案中讀取最後 N 行的子進程 stderr 日誌"""
    if not stderr_file:
        return ""
    try:
        stderr_file.seek(0)
        content = stderr_file.read()
        if not content:
            return ""
        lines = content.splitlines()
        if len(lines) > limit:
            lines = lines[-limit:]
        return "\n".join(lines)
    except Exception as e:
        return f"(無法讀取日誌: {e})"


@dataclass
class ServerInfo:
    """儲存一個伺服器連線的狀態資訊"""
    name: str
    server_type: str          # "doc" / "extract" / "audit"
    session: Optional[ClientSession] = None
    tools: list = field(default_factory=list)
    is_connected: bool = False
    error: Optional[str] = None
    stderr_file: Optional[Any] = None
    _read_stream: Any = None
    _write_stream: Any = None
    _cm: Any = None           # 用於管理 stdio_client context manager
    _lock: Any = None         # 每個伺服器獨立的鎖，防止同一 session 並行競爭


class MultiServerMCPClient:
    """
    管理多個 FastMCP stdio 子進程的異步多服務客戶端。
    """

    SERVER_CONFIGS = {
        "doc": "DocServer",
        "extract": "ExtractServer",
        "audit": "AuditServer",
    }

    def __init__(self):
        self._servers: dict[str, ServerInfo] = {}

    async def start(self):
        """初始化並啟動所有三個 FastMCP 伺服器子進程"""
        log.info("🔌 MultiServerMCPClient: 啟動所有 MCP 子進程伺服器...")
        tasks = [self._connect_server(server_type) for server_type in self.SERVER_CONFIGS]
        await asyncio.gather(*tasks, return_exceptions=True)
        connected = sum(1 for s in self._servers.values() if s.is_connected)
        log.info(f"✅ MultiServerMCPClient 初始化完成：{connected}/{len(self.SERVER_CONFIGS)} 個伺服器已連線。")

    async def stop(self):
        """關閉所有伺服器連線與子進程"""
        log.info("🔌 MultiServerMCPClient: 關閉所有 MCP 子進程伺服器...")
        for server_type, info in self._servers.items():
            try:
                if info.session is not None:
                    await info.session.__aexit__(None, None, None)
            except Exception as e:
                log.warning(f"  ⚠️ 關閉 {info.name} session 時發生錯誤: {e}")
            try:
                if info._cm is not None:
                    await info._cm.__aexit__(None, None, None)
                    log.info(f"  ✓ 已關閉 {info.name} 伺服器。")
            except Exception as e:
                log.warning(f"  ⚠️ 關閉 {info.name} 時發生錯誤: {e}")
            try:
                if info.stderr_file is not None:
                    info.stderr_file.close()
            except Exception as e:
                log.warning(f"  ⚠️ 關閉 {info.name} stderr 檔案時發生錯誤: {e}")
        self._servers.clear()

    async def _connect_server(self, server_type: str):
        """啟動單個 FastMCP 子進程並建立 MCP ClientSession 連線"""
        server_name = self.SERVER_CONFIGS[server_type]
        
        if server_type in self._servers:
            info = self._servers[server_type]
        else:
            info = ServerInfo(name=server_name, server_type=server_type)
            self._servers[server_type] = info

        # 清理並建立一個新的臨時檔案用於捕獲 stderr (w+t 模式)
        try:
            if info.stderr_file is not None:
                info.stderr_file.close()
        except:
            pass

        try:
            stderr_file = tempfile.TemporaryFile(mode="w+t", encoding="utf-8", newline="")
            info.stderr_file = stderr_file
        except Exception as te:
            log.warning(f"  ⚠️ 無法為 {server_name} 建立臨時 stderr 檔案: {te}")
            stderr_file = sys.stderr
            info.stderr_file = None

        try:
            # 建立環境變數：確保 UTF-8 編碼，繼承當前進程的所有環境變數
            env = os.environ.copy()
            env["PYTHONIOENCODING"] = "utf-8"
            env["PYTHONUTF8"] = "1"

            # 使用 sys.executable 確保子進程在相同的 conda 環境中執行
            params = StdioServerParameters(
                command=sys.executable,
                args=[MCP_SERVER_SCRIPT, server_type],
                env=env,
            )

            log.info(f"  ▶ 正在啟動 {server_name} (python {MCP_SERVER_SCRIPT} {server_type})...")

            # 建立 stdio_client context manager，傳入臨時檔案
            cm = stdio_client(params, errlog=stderr_file)
            read_stream, write_stream = await cm.__aenter__()

            # 初始化 MCP ClientSession
            session = ClientSession(read_stream, write_stream)
            await session.__aenter__()
            await session.initialize()

            # 枚舉可用工具
            tools_response = await session.list_tools()
            tools = tools_response.tools if hasattr(tools_response, "tools") else []

            # 更新伺服器資訊
            info.session = session
            info.tools = tools
            info.is_connected = True
            info._read_stream = read_stream
            info._write_stream = write_stream
            info._cm = cm
            info._lock = asyncio.Lock()  # 每個伺服器獨立的鎖，防止同一 session 並行競爭
            info.error = None

            tool_names = [t.name for t in tools]
            log.info(f"  🟢 {server_name} 連線成功！可用工具: {tool_names}")

        except Exception as e:
            info.is_connected = False
            stderr_err = get_stderr_logs(info.stderr_file)
            err_msg = f"{e}"
            if stderr_err:
                err_msg += f"\n[Subprocess Stderr]:\n{stderr_err}"
            info.error = err_msg
            log.error(f"  🔴 {server_name} 連線失敗: {err_msg}")

    async def reconnect_server(self, server_type: str):
        """重新連線/重啟單個 MCP 伺服器子進程 (自癒機制)"""
        log.warning(f"🔌 正在重新連接 {server_type} 伺服器...")
        info = self._servers.get(server_type)
        if info:
            # 1. 關閉舊的連線與進程
            try:
                if info.session is not None:
                    await info.session.__aexit__(None, None, None)
            except Exception as e:
                log.debug(f"  關閉舊 session 時忽略錯誤: {e}")
            try:
                if info._cm is not None:
                    await info._cm.__aexit__(None, None, None)
            except Exception as e:
                log.debug(f"  關閉舊連線時忽略錯誤: {e}")
            
            # 2. 重置狀態
            info.session = None
            info.is_connected = False
            info.error = None
            info.tools = []
            
            # 3. 重新連接
            await self._connect_server(server_type)

    async def ping_server(self, server_type: str) -> bool:
        """
        活體心跳檢測：主動發送 list_tools 異步請求並設 2.0s 超時。
        若檢測失敗，自動更新 is_connected 狀態。
        """
        info = self._servers.get(server_type)
        if not info or not info.is_connected or info.session is None:
            return False
            
        try:
            # 2 秒超時限制
            await asyncio.wait_for(info.session.list_tools(), timeout=2.0)
            return True
        except Exception as e:
            log.warning(f"⚠️ {info.name} 心跳檢測失敗: {e}")
            info.is_connected = False
            stderr_err = get_stderr_logs(info.stderr_file)
            err_msg = f"心跳超時或失敗: {e}"
            if stderr_err:
                err_msg += f"\n[Subprocess Stderr]:\n{stderr_err}"
            info.error = err_msg
            return False

    async def call_tool(
        self,
        server_type: str,
        tool_name: str,
        arguments: dict[str, Any]
    ) -> Any:
        """
        向指定伺服器發送工具調用請求，包含自動重連與自癒重試。
        """
        if server_type not in self._servers:
            raise ValueError(f"未知的伺服器類型: {server_type}，可用: {list(self._servers.keys())}")

        info = self._servers[server_type]

        # 1. 斷線預檢與自動拉起
        if not info.is_connected or info.session is None:
            log.warning(f"⚠️ {info.name} 尚未連線或斷開，啟動自動重啟...")
            await self.reconnect_server(server_type)
            if not info.is_connected or info.session is None:
                raise ConnectionError(
                    f"{info.name} 伺服器重新連線失敗。錯誤: {info.error}"
                )

        log.info(f"  📡 調用 {info.name}.{tool_name}({list(arguments.keys())})")
        lock = info._lock or asyncio.Lock()

        # 輔助：解析結果
        def parse_res(result):
            if hasattr(result, "content") and result.content:
                content_item = result.content[0]
                if hasattr(content_item, "text"):
                    try:
                        return json.loads(content_item.text)
                    except json.JSONDecodeError:
                        return content_item.text
                elif hasattr(content_item, "data"):
                    return content_item.data
            return result

        # 2. 執行呼叫 (含斷線捕獲自癒)
        try:
            async with lock:
                res = await info.session.call_tool(tool_name, arguments)
            return parse_res(res)
        except (ConnectionError, BrokenPipeError, anyio.BrokenResourceError) as e:
            log.warning(f"⚠️ 調用 {info.name}.{tool_name} 時連線中斷: {e}。啟動自動重啟並重試...")
            await self.reconnect_server(server_type)
            if not info.is_connected or info.session is None:
                raise ConnectionError(
                    f"{info.name} 重啟後仍無法連線。原始錯誤: {e}，重啟錯誤: {info.error}"
                )
            
            # 重試呼叫
            log.info(f"  📡 (重試) 調用 {info.name}.{tool_name}({list(arguments.keys())})")
            async with lock:
                res = await info.session.call_tool(tool_name, arguments)
            return parse_res(res)

    def get_server_status(self) -> list[dict]:
        """
        回傳所有伺服器的狀態資訊，供 Gradio Dashboard 顯示。
        """
        status_list = []
        for server_type, info in self._servers.items():
            tool_info = []
            for t in info.tools:
                tool_info.append({
                    "name": t.name,
                    "description": getattr(t, "description", "")
                })
            status_list.append({
                "name": info.name,
                "server_type": server_type,
                "is_connected": info.is_connected,
                "tools": tool_info,
                "error": info.error,
            })

        # 若尚未初始化，補全預期的伺服器條目
        existing_types = {s["server_type"] for s in status_list}
        for server_type, server_name in self.SERVER_CONFIGS.items():
            if server_type not in existing_types:
                status_list.append({
                    "name": server_name,
                    "server_type": server_type,
                    "is_connected": False,
                    "tools": [],
                    "error": "尚未啟動",
                })

        return status_list

    async def __aenter__(self):
        await self.start()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        await self.stop()


# ─── 全局客戶端實例（供 FastAPI lifespan 管理）───────────────────────────────
_global_client: Optional[MultiServerMCPClient] = None


def get_client() -> MultiServerMCPClient:
    """取得全局 MultiServerMCPClient 實例（必須在 start() 之後調用）"""
    if _global_client is None:
        raise RuntimeError("MultiServerMCPClient 尚未初始化，請先調用 init_global_client()。")
    return _global_client


async def init_global_client() -> MultiServerMCPClient:
    """在 FastAPI lifespan 中初始化全局客戶端"""
    global _global_client
    _global_client = MultiServerMCPClient()
    await _global_client.start()
    return _global_client


async def close_global_client():
    """在 FastAPI lifespan 中關閉全局客戶端"""
    global _global_client
    if _global_client is not None:
        await _global_client.stop()
        _global_client = None
