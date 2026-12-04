"""最小 WebDAV 客户端：只实现备份功能需要的五个动作。

备份功能的上传 / 列目录 / 下载 / 删除都走 WebDAV 的标准方法：
``MKCOL``（建目录）、``PUT``（上传）、``PROPFIND``（列目录）、``GET``（下载）、
``DELETE``（删除）。不引入新依赖（铁律 12），用现有的 ``httpx`` 手写。

本模块是叶子工具：只依赖标准库与 ``httpx``，不 import 任何上层模块。
鉴权用 HTTP Basic；出口过滤由调用方（``backup.py``）通过 ``egress.wrap_client`` 套上。
"""
from __future__ import annotations

import asyncio
import xml.etree.ElementTree as ET
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import unquote, urlparse

import httpx

class WebDavError(RuntimeError):
    """WebDAV 操作失败：消息面向管理员，说明动作、远端路径与服务器原因。"""


@dataclass(slots=True)
class RemoteEntry:
    """``PROPFIND`` 列出的一个远端条目。"""

    path: str
    is_dir: bool
    size: int


#: 上传分块大小（1 MB）：流式上传备份包，内存占用恒定
_UPLOAD_CHUNK_SIZE = 1024 * 1024


def _retry_after_seconds(response: httpx.Response, default: float = 10.0, cap: float = 60.0) -> float:
    """从 ``Retry-After`` 头取等待秒数（支持秒数与 HTTP 日期两种格式）。

    没给头或解析不了时用默认值；超长（服务器甩锅式的一小时）截到上限，
    避免接口请求挂在等待上几分钟不动。
    """
    raw = response.headers.get("Retry-After", "").strip()
    if not raw:
        return default
    try:
        return min(float(raw), cap)
    except ValueError:
        pass
    try:
        target = parsedate_to_datetime(raw)
        delta = (target - datetime.now(timezone.utc)).total_seconds()
        return min(max(delta, 0.0), cap)
    except (TypeError, ValueError):
        return default


def _join_url(base: str, *segments: str) -> str:
    """拼接 base 与若干路径段（base 可带路径前缀，段不需要斜杠）。"""
    url = base.rstrip("/")
    for seg in segments:
        url = f"{url}/{seg.strip('/')}"
    return url


def _parents(path: str) -> list[str]:
    """返回路径的全部祖先目录（从浅到深），如 ``a/b/c.txt`` → ``['a', 'a/b']``。"""
    parts = [p for p in path.strip("/").split("/") if p]
    parts = parts[:-1]  # 去掉文件名本身
    result: list[str] = []
    current = ""
    for part in parts:
        current = f"{current}/{part}"
        result.append(current)
    return result


class WebDavClient:
    """一个 WebDAV 端点的异步客户端。``base_url`` 可以带路径前缀（如 ``/dav/coda``）。"""

    def __init__(
        self,
        base_url: str,
        username: str | None = None,
        password: str | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/") + "/"
        auth = (username, password) if username or password else None
        if client is None:
            client = httpx.AsyncClient(timeout=httpx.Timeout(60.0, read=300.0), follow_redirects=True)
        self._client = client
        self._credentials = auth
        if auth:
            self._client.auth = httpx.BasicAuth(*auth)

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _request(
        self,
        method: str,
        url: str,
        *,
        body_factory: Callable[[], object] | None = None,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        """发一次请求，内置 Digest 认证与限流重试。

        ``body_factory`` 是请求体的**工厂**：每次（含重试）调用它重新生成请求体。
        上传用异步生成器流式发送，而生成器只能消费一次——直接把 body 传进来，
        Digest / 429 重试时会重发一个已被耗尽的流（服务器收到 0 字节，备份悄悄变成空文件）。
        固定 body（如 PROPFIND 的空串）由本方法自己构造，不走工厂。
        """
        # 每次尝试都重新生成请求体：重试时拿到的是新流 / 新 bytes，而不是耗尽的旧流
        def build_kwargs() -> dict[str, object]:
            kwargs: dict[str, object] = {"headers": headers}
            if body_factory is not None:
                kwargs["content"] = body_factory()
            return kwargs

        try:
            response = await self._client.request(method, url, **build_kwargs())  # type: ignore[arg-type]
            # 服务器要求 Digest 认证时（Alist / 部分 NAS / 坚果云），Basic 会被 401 拒掉。
            # 按响应头的 WWW-Authenticate 自动换 DigestAuth 重试一次，对调用方透明。
            if (
                response.status_code == 401
                and self._credentials
                and "digest" in response.headers.get("WWW-Authenticate", "").lower()
            ):
                response = await self._client.request(
                    method, url, auth=httpx.DigestAuth(*self._credentials), **build_kwargs()  # type: ignore[arg-type]
                )
            # 限流（坚果云免费版每 30 分钟限 600 次请求等）：按 Retry-After 等待后
            # 重试一次；仍被限就抛出带等待建议的错误，绝不把 429 当成普通失败吞掉。
            if response.status_code == 429:
                wait = _retry_after_seconds(response)
                await asyncio.sleep(wait)
                response = await self._client.request(method, url, **build_kwargs())  # type: ignore[arg-type]
                if response.status_code == 429:
                    raise WebDavError(
                        f"WebDAV 服务器限流（HTTP 429，要求等待约 {wait} 秒）："
                        "这是服务端的请求频率限制（坚果云免费版为每 30 分钟 600 次），"
                        "请稍等几分钟再试，或降低备份频率 / 换用不限流的 WebDAV 服务。"
                    )
            return response
        except httpx.HTTPError as exc:
            raise WebDavError(
                f"WebDAV 请求失败（{method} {url}）：{type(exc).__name__}: {exc or '连接中断'}"
            ) from exc

    @asynccontextmanager
    async def _streaming_request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
    ) -> AsyncIterator[httpx.Response]:
        """流式版 ``_request``：响应体不进内存，供下载大文件边收边写。

        认证与限流重试逻辑与 ``_request`` 一致（GET 无请求体，重发无副作用）；
        响应必须在 ``async with`` 块内消费完。
        """
        try:
            response = await self._client.send(
                self._client.build_request(method, url, headers=headers), stream=True
            )
            if (
                response.status_code == 401
                and self._credentials
                and "digest" in response.headers.get("WWW-Authenticate", "").lower()
            ):
                await response.aclose()
                response = await self._client.send(
                    self._client.build_request(
                        method, url, headers=headers, auth=httpx.DigestAuth(*self._credentials)
                    ),
                    stream=True,
                )
            if response.status_code == 429:
                wait = _retry_after_seconds(response)
                await response.aclose()
                await asyncio.sleep(wait)
                response = await self._client.send(
                    self._client.build_request(method, url, headers=headers), stream=True
                )
                if response.status_code == 429:
                    await response.aclose()
                    raise WebDavError(
                        f"WebDAV 服务器限流（HTTP 429，要求等待约 {wait} 秒）："
                        "这是服务端的请求频率限制（坚果云免费版为每 30 分钟 600 次），"
                        "请稍等几分钟再试，或降低备份频率 / 换用不限流的 WebDAV 服务。"
                    )
            try:
                yield response
            finally:
                await response.aclose()
        except httpx.HTTPError as exc:
            raise WebDavError(
                f"WebDAV 请求失败（{method} {url}）：{type(exc).__name__}: {exc or '连接中断'}"
            ) from exc

    def _auth_failed(self, url: str, response: httpx.Response) -> WebDavError:
        """把 401 翻译成可操作提示：先怀疑口令，再提示认证方式与重定向。"""
        www_auth = response.headers.get("WWW-Authenticate", "")
        scheme = www_auth.split(" ")[0].lower() if www_auth else ""
        return WebDavError(
            f"WebDAV 认证被拒（HTTP 401，服务器期望 {scheme or '未知'} 认证）："
            "请核对用户名与口令；地址建议用 WebDAV 服务的直连地址"
            "（不要指向会 302 跳转到登录页的页面地址）。"
        )

    async def ensure_dir(self, dir_path: str) -> None:
        """逐级创建远端目录（幂等：405 = 已存在，视为成功）。"""
        for parent in _parents(dir_path):
            url = _join_url(self.base_url, parent)
            response = await self._request("MKCOL", url)
            if response.status_code not in (201, 405):
                raise WebDavError(
                    f"WebDAV 创建目录失败（{parent}）：HTTP {response.status_code}，"
                    f"{response.text[:200] or '服务器未返回原因'}"
                )

    async def put_file(self, local_path: Path, remote_path: str) -> None:
        """上传一个本地文件；远端目录不存在时自动逐级创建。

        用**文件对象流式上传**（不把整个文件读进内存），并显式带上 ``Content-Length``
        —— 避免分块传输编码，很多 WebDAV 服务端（Alist 等）对大文件的 chunked PUT
        支持不佳。备份包可能几百 MB，超时按文件大小放宽（见 ``client_for`` 的 write 超时）。
        """
        await self.ensure_dir(remote_path)
        url = _join_url(self.base_url, remote_path)
        size = local_path.stat().st_size

        # 异步分块流：不把几百 MB 整读进内存；httpx 的 AsyncClient 只认异步可迭代内容。
        # 工厂形式交给 _request：Digest / 429 重试时重新开文件读一遍（生成器只能消费一次）。
        async def chunked() -> AsyncIterator[bytes]:
            with open(local_path, "rb") as payload:
                while block := payload.read(_UPLOAD_CHUNK_SIZE):
                    yield block

        response = await self._request(
            "PUT", url, body_factory=chunked, headers={"Content-Length": str(size)}
        )
        if response.status_code == 401:
            raise self._auth_failed(url, response)
        if response.status_code not in (200, 201, 204):
            raise WebDavError(
                f"WebDAV 上传失败（{remote_path}）：HTTP {response.status_code}，"
                f"{response.text[:200] or '服务器未返回原因'}"
            )

    async def get_file(self, remote_path: str, local_path: Path) -> None:
        """下载一个远端文件到本地（流式分块写盘，不把整个备份包读进内存）。

        完整备份包可能几百 MB：整读进 ``response.content`` 会把内存顶穿（NAS /
        小内存机器直接 OOM）。这里用 ``client.stream`` 边收边写，内存占用恒定。
        """
        url = _join_url(self.base_url, remote_path)
        # GET 无请求体，Digest / 429 重试由 _streaming_request 内部处理（重发无副作用）。
        async with self._streaming_request("GET", url) as response:
            if response.status_code == 401:
                raise self._auth_failed(url, response)
            if response.status_code != 200:
                raise WebDavError(
                    f"WebDAV 下载失败（{remote_path}）：HTTP {response.status_code}"
                )
            local_path.parent.mkdir(parents=True, exist_ok=True)
            # 流式落盘：按上传同款分块大小边收边写，内存占用与文件体积无关。
            with open(local_path, "wb") as sink:
                async for chunk in response.aiter_bytes(_UPLOAD_CHUNK_SIZE):
                    sink.write(chunk)

    async def delete(self, remote_path: str) -> None:
        """删除一个远端文件（404 视为已删除，幂等成功）。"""
        url = _join_url(self.base_url, remote_path)
        response = await self._request("DELETE", url)
        if response.status_code == 401:
            raise self._auth_failed(url, response)
        if response.status_code not in (200, 202, 204, 404):
            raise WebDavError(
                f"WebDAV 删除失败（{remote_path}）：HTTP {response.status_code}"
            )

    async def list_dir(self, dir_path: str) -> list[RemoteEntry]:
        """列出一个远端目录的内容（``PROPFIND Depth:1``）；目录不存在返回空列表。"""
        url = _join_url(self.base_url, dir_path)
        # 空 body 走工厂发（与旧实现一致：显式 Content-Length: 0，部分严格的
        # WebDAV 服务端要求 PROPFIND 必须带这个头）。
        response = await self._request(
            "PROPFIND", url, body_factory=lambda: b"", headers={"Depth": "1"}
        )
        if response.status_code == 404:
            return []
        if response.status_code == 401:
            raise self._auth_failed(url, response)
        if response.status_code not in (207, 200):
            raise WebDavError(
                f"WebDAV 列目录失败（{dir_path}）：HTTP {response.status_code}"
            )
        return _parse_propfind(response.text, url, urlparse(self.base_url).path)


def _parse_propfind(xml_text: str, request_url: str, base_path: str) -> list[RemoteEntry]:
    """解析 ``PROPFIND`` 的 multistatus 响应（尽力而为：命名空间差异按局部名匹配）。"""
    entries: list[RemoteEntry] = []
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise WebDavError(f"WebDAV 响应不是合法 XML，无法列目录：{exc}") from exc
    for response_node in root.iter():
        if not response_node.tag.endswith("}response") and response_node.tag != "response":
            continue
        href = ""
        is_dir = False
        size = 0
        for child in response_node.iter():
            tag = child.tag.rsplit("}", 1)[-1]
            if tag == "href" and not href:
                href = (child.text or "").strip()
            elif tag == "resourcetype":
                is_dir = any(
                    grandchild.tag.rsplit("}", 1)[-1] == "collection"
                    for grandchild in child
                )
            elif tag == "getcontentlength":
                try:
                    size = int(child.text or "0")
                except ValueError:
                    size = 0
        if not href:
            continue
        # href 可能是完整 URL（相对 base 的去掉 base 前缀）、也可能是路径；
        # 目录自身那条（Depth:1 里的父目录）跳过（统一折成 path 再比）。
        if href.startswith(("http://", "https://")):
            href = urlparse(href).path
        self_path = urlparse(request_url).path.rstrip("/")
        if href.rstrip("/") == self_path:
            continue
        # 剥掉 base_url 自带的路径前缀，让返回的 path 相对 base（与 put/get 一致）
        base_path = base_path.rstrip("/")
        if base_path and href.startswith(base_path):
            href = href[len(base_path):]
        entries.append(
            RemoteEntry(
                path=unquote(href).lstrip("/"),
                is_dir=is_dir,
                size=size,
            )
        )
    return entries
