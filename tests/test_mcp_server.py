import asyncio

import pytest

from mail_archive.mcp_server import _date, create_server


def test_date_validation():
    assert _date("2024-05-06", "after").isoformat() == "2024-05-06"
    assert _date(None, "after") is None
    with pytest.raises(ValueError, match="YYYY-MM-DD"):
        _date("May 6", "after")


def test_server_exposes_only_bounded_read_tools():
    server = create_server("postgresql:///mail_archive")
    tools = asyncio.run(server.list_tools())
    names = {tool.name for tool in tools}
    assert names == {
        "search_mail", "find_purchase_receipts", "get_message", "get_attachment_text"
    }
