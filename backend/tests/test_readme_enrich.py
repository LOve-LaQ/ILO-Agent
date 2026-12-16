# Tests - README 富化的失败可见性
"""`attach_readmes` 的汇总告警。

【为什么值得单独测】这个函数的失败是**刻意静默**的：`fetch_readme` 吞掉所有异常
返回 None，`gather(..., return_exceptions=True)` 再把每条异常丢掉，于是「50 张新卡
一张 README 都没抓到」与「50 张全抓到了」在批次状态上完全一样（都是 succeeded）。
真实故障就发生过一次：容器出网代理端口在代理软件重启后失效，连续多批采集成功入库，
卡片却全部只有一句简介，直到用户点开抽屉才看见 —— 而那时已经很难倒推是哪一批坏的。

所以这里断言的是「能不能在日志里看见」，而不是「功能是否正常」。
"""

import asyncio
from typing import Any, Dict, List

import httpx
import pytest
from loguru import logger

from src.modules.discovery import github_fetcher


def _repo(item_id: str) -> Dict[str, Any]:
    return {
        "id": item_id,
        "type": "repo",
        "source_url": f"https://github.com/acme/{item_id}",
    }


@pytest.fixture
def captured() -> List[str]:
    """把 loguru 消息收进列表（默认 sink 打到 stderr，测试里看不见内容）"""
    messages: List[str] = []
    sink_id = logger.add(
        lambda message: messages.append(message.record["message"]),
        level="INFO",
    )
    yield messages
    logger.remove(sink_id)


def test_all_readmes_missing_logs_error(captured, monkeypatch):
    """全部失败必须是 ERROR，且要指出往哪查（代理 / token）"""

    async def _no_readme(full_name: str, client) -> None:
        return None

    monkeypatch.setattr(github_fetcher, "fetch_readme", _no_readme)

    items = [_repo("a"), _repo("b"), _repo("c")]
    result = asyncio.run(github_fetcher.attach_readmes(items))

    assert result is items
    assert all("raw_content" not in item for item in items)
    assert any("README 富化全部失败（0/3）" in m for m in captured)
    assert any("ILO_HTTP_PROXY" in m for m in captured)


def test_partial_readmes_logs_ratio(captured, monkeypatch):
    """部分成功只报比例，不进 ERROR 分支"""

    async def _one_of_two(full_name: str, client):
        if full_name.endswith("/a"):
            return {"content": "# hi", "meta": {"path": "README.md"}}
        return None

    monkeypatch.setattr(github_fetcher, "fetch_readme", _one_of_two)

    items = [_repo("a"), _repo("b")]
    asyncio.run(github_fetcher.attach_readmes(items))

    assert items[0]["raw_content"] == "# hi"
    assert items[0]["content_meta"] == {"path": "README.md"}
    assert "raw_content" not in items[1]
    assert any("README 富化完成：1/2" in m for m in captured)
    assert not any("全部失败" in m for m in captured)


def test_article_items_are_not_enriched(captured, monkeypatch):
    """文章没有 README，不该发请求，也不该报「全部失败」"""

    called: List[str] = []

    async def _spy(full_name: str, client):
        called.append(full_name)
        return None

    monkeypatch.setattr(github_fetcher, "fetch_readme", _spy)

    items = [{"id": "dev-1", "type": "article", "source_url": "https://dev.to/x"}]
    asyncio.run(github_fetcher.attach_readmes(items))

    assert called == []
    assert captured == []


def test_raw_cdn_unreachable_stops_after_first_attempt():
    """raw CDN 连不上时不能把超时乘以候选文件名数

    实测过的真实事故：容器出不了 raw.githubusercontent.com 时，一条记录的兜底要空转
    5 × 25s = 125s，一批一千条的回填卡了十分钟还没走完。候选文件名都在同一台主机上，
    主机不可达就该立刻放弃，只有 404 才值得换下一个名字。
    """
    calls: List[str] = []

    class _DownClient:
        async def get(self, url):
            calls.append(url)
            raise httpx.ConnectError("raw cdn unreachable")

    result = asyncio.run(github_fetcher._readme_via_raw("acme/x", _DownClient()))

    assert result is None
    assert len(calls) == 1, f"应当只试一次，实际试了 {len(calls)} 次"


def test_raw_cdn_404_still_tries_next_filename():
    """404 是「这个名字不存在」，必须继续换名 —— 否则 readme.md 小写的仓库会漏"""
    calls: List[str] = []

    class _NotFoundClient:
        async def get(self, url):
            calls.append(url)
            return httpx.Response(404, request=httpx.Request("GET", url))

    result = asyncio.run(github_fetcher._readme_via_raw("acme/x", _NotFoundClient()))

    assert result is None
    assert len(calls) == len(github_fetcher.README_FILENAMES)


def test_fetcher_client_follows_redirects():
    """仓库改名后会回 301，客户端必须跟随

    实测证据：回填 1027 条后仍报「无 README」的 120 条里，抽查的
    `browser-use/agency`、`keshav-exe/mdxcn`、`Nehanth/swarmllm` 全是 301 ——
    仓库还在、README 也在 27k~34k 字符，只是 owner/repo 改了名。httpx 默认
    **不**跟随重定向，于是「改了名」被当成「没 README」，而卡片上的 source_url
    也一直指着旧名字，永远不会自愈。
    """
    fetcher = github_fetcher.GitHubFetcher()
    try:
        assert fetcher.httpx_client.follow_redirects is True
    finally:
        asyncio.run(fetcher.httpx_client.aclose())


def test_readme_follows_301_even_when_caller_client_does_not():
    """301 兜底不能依赖调用方配置 —— 回填脚本就漏配过一次，误报 120 条"""

    def handler(request: httpx.Request) -> httpx.Response:
        if "/repos/old/name/readme" in str(request.url):
            return httpx.Response(
                301,
                headers={"location": "https://api.github.com/repositories/42/readme"},
                request=request,
            )
        return httpx.Response(
            200,
            json={
                "content": "IyBoZWxsbw==",  # "# hello"
                "path": "README.md",
                "sha": "abc1234",
                "size": 6,
            },
            request=request,
        )

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler), follow_redirects=False
        ) as client:
            return await github_fetcher.fetch_readme("old/name", client)

    result = asyncio.run(run())

    assert result is not None
    assert result["content"] == "# hello"
    assert result["meta"]["path"] == "README.md"


def test_attach_readmes_marks_only_real_targets(monkeypatch):
    """统计分母靠这个私有标记，不能靠 `type == repo` 反推

    解析不出 owner/repo 的仓库链接（github.com/topics/... 之类）根本没有 README
    可抓，把它们算进分母会让失败率永远不归零 —— 一个常亮的指标等于没有指标。
    """

    async def _ok(full_name: str, client):
        return {"content": "# x", "meta": {"path": "README.md"}}

    monkeypatch.setattr(github_fetcher, "fetch_readme", _ok)

    items = [
        {"id": "gh-1", "type": "repo", "source_url": "https://github.com/acme/a"},
        {"id": "gh-2", "type": "repo", "source_url": "https://github.com/topics/ai"},
        {"id": "dev-1", "type": "article", "source_url": "https://dev.to/x"},
    ]
    asyncio.run(github_fetcher.attach_readmes(items))

    assert items[0].get("_readme_target") is True, "正常仓库必须被标记"
    assert "_readme_target" not in items[1], "解析不出 owner/repo 的链接不算分母"
    assert "_readme_target" not in items[2], "文章没有 README，不该发请求也不该计入"
