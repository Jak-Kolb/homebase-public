"""Hub pages share the Settings menu: colour scheme (theme.js) and Log out."""

from __future__ import annotations

import re

import pytest
from tests.conftest import signup


@pytest.mark.parametrize("path", ["/", "/notes", "/board", "/approvals"])
async def test_hub_pages_have_settings_menu(client, path):
    await signup(client, "admin1", "1234")  # first account is the admin
    resp = await client.get(path)
    assert resp.status == 200
    html = await resp.text()
    assert re.search(r'<script src="/static/theme\.js\?v=[0-9a-f]{12}"></script>', html.split("</head>")[0])
    assert 'id="settingsBtn"' in html and 'id="themePick"' in html
    assert '<form method="post" action="/logout">' in html


async def test_theme_script_is_served(client):
    resp = await client.get("/static/theme.js")
    assert resp.status == 200
    js = await resp.text()
    assert "homebase.theme" in js
    # Log out goes through fetch: the plain form POST carries Origin: null and is refused.
    assert "fetch(\"/api/logout\"" in js
