# Tests - 中文 README 优先策略
"""`fetch_readme` 的中文优先行为：有中文就存中文，没有才回落英文。"""

import asyncio

import httpx

from src.modules.discovery import github_fetcher


def _run(full_name: str, handler, follow_redirects: bool = True):
    async def run():
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(
            transport=transport, follow_redirects=follow_redirects
        ) as client:
            return await github_fetcher.fetch_readme(full_name, client)

    return asyncio.run(run())


def test_prefers_chinese_readme_without_calling_api():
    """有 README_CN.md 时直接存中文，不再调英文 API（省配额）"""
    called = []

    def handler(request: httpx.Request) -> httpx.Response:
        called.append(str(request.url))
        if str(request.url).endswith("/README_CN.md"):
            return httpx.Response(
                200,
                text="# 中文项目\n\n这是中文说明。",
                headers={"content-type": "text/plain; charset=utf-8"},
                request=request,
            )
        if "/readme" in str(request.url) or "/README" in str(request.url):
            return httpx.Response(404, request=request)
        return httpx.Response(404, request=request)

    result = _run("acme/demo", handler)

    assert result is not None
    assert result["content"].startswith("# 中文项目")
    assert result["meta"]["path"] == "README_CN.md"
    assert result["meta"]["lang"] == "zh"
    assert result["meta"]["source"] == "raw-cdn"
    assert not any("api.github.com" in url for url in called)


def test_falls_back_to_english_when_no_chinese_readme():
    """中文候选全都 404 时，回到原有的英文 API 链路，并标 lang=en"""
    import base64

    def handler_b64(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "raw.githubusercontent.com" in url:
            return httpx.Response(404, request=request)
        if "/repos/acme/demo/readme" in url:
            return httpx.Response(
                200,
                json={
                    "content": base64.b64encode(b"# Hello").decode(),
                    "path": "README.md",
                    "sha": "abc1234",
                    "size": 7,
                },
                request=request,
            )
        return httpx.Response(404, request=request)

    result = _run("acme/demo", handler_b64)

    assert result is not None
    assert result["content"] == "# Hello"
    assert result["meta"]["path"] == "README.md"
    assert result["meta"]["lang"] == "en"
    assert result["meta"]["source"] == "github-api"


def test_english_link_hint_finds_nonstandard_chinese_name():
    """英文 README 里链到 docs/README_zh.md（不在候选名单），按链接命中中文版"""
    import base64

    english = "# Demo\n\nEnglish | [中文](docs/README_zh.md)\n"

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "raw.githubusercontent.com" in url and url.endswith("/docs/README_zh.md"):
            return httpx.Response(
                200,
                text="# 中文文档",
                headers={"content-type": "text/plain; charset=utf-8"},
                request=request,
            )
        if "raw.githubusercontent.com" in url:
            return httpx.Response(404, request=request)
        if "/repos/acme/demo/readme" in url:
            return httpx.Response(
                200,
                json={
                    "content": base64.b64encode(english.encode()).decode(),
                    "path": "README.md",
                    "sha": "abc1234",
                    "size": len(english),
                },
                request=request,
            )
        return httpx.Response(404, request=request)

    result = _run("acme/demo", handler)

    assert result is not None
    assert result["meta"]["path"] == "docs/README_zh.md"
    assert result["meta"]["lang"] == "zh"
    assert result["content"] == "# 中文文档"


def test_chinese_probe_stops_on_network_error():
    """raw 连不上时只试一次，不能把超时乘以候选文件名数"""
    calls = []

    class _DownClient:
        async def get(self, url):
            calls.append(url)
            raise httpx.ConnectError("raw unreachable")

    result = asyncio.run(github_fetcher.fetch_chinese_readme("acme/demo", _DownClient()))

    assert result is None
    assert len(calls) == 1


def test_chinese_readme_links_extracts_and_filters():
    text = """
    English | [简体中文](README_CN.md) | [日本語](README.ja.md)
    <a href="docs/README_zh.md">中文</a>
    [other](https://example.com/README_CN.md)
    [anchor](#readme)
    """
    links = github_fetcher.chinese_readme_links(text)
    assert links == ["README_CN.md", "docs/README_zh.md"]
