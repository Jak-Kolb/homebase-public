from __future__ import annotations

import json
import logging
import subprocess
from dataclasses import replace
from pathlib import Path

from aiohttp import web

from homebase import chat, chatbot_setup, doctor
from homebase.server import make_app
from tests.conftest import login, signup


def _origin(client) -> dict[str, str]:
    return {
        "Origin": str(client.make_url("/")).rstrip("/"),
        "Content-Type": "application/json",
    }


def _unconfigured(config, tmp_path: Path):
    return replace(
        config,
        llm_url="",
        llm_model="",
        api_settings_path=tmp_path / "chat_api.json",
    )


async def _as(client, username: str, pin: str):
    await client.post("/api/logout", headers=_origin(client), json={})
    resp = await signup(client, username, pin)
    if resp.status == 409:
        resp = await login(client, username, pin)
    assert resp.status in {200, 201}


def _parse_ndjson(text: str) -> list[dict]:
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def test_setup_script_model_step_is_optional_and_skippable():
    repo_root = Path(__file__).resolve().parents[2]
    setup_script = repo_root / "setup"
    res = subprocess.run(["bash", str(setup_script), "--help"], capture_output=True, text=True, check=False)
    assert res.returncode == 0
    assert "--skip-model" in res.stdout
    assert "optional" in res.stdout.lower()

    body = setup_script.read_text(encoding="utf-8")
    assert "Model (for Ask — optional)" in body
    # Both Ollama-present and Ollama-absent branches default to 's' (skip).
    assert 'pick=$(ask "Pick a number, u for another OpenAI-compatible URL, or s to skip (set up later in Ask)" s)' in body
    assert 'pick=$(ask "u for an OpenAI-compatible URL, or s to skip (set up later in Ask)" s)' in body
    assert chat.CONTEXT_WINDOW_TOKENS == 32_768


def test_doctor_check_model_treats_unconfigured_as_warn_and_accepts_wizard_backend(config, tmp_path):
    cfg = _unconfigured(config, tmp_path)
    chk = doctor.check_model(cfg, offline=True)
    assert chk.status == doctor.WARN
    assert "optional" in chk.message.lower()
    assert "Set up personal chatbot" in chk.fix

    chat._write_api_settings(
        cfg,
        {
            "provider": "ollama",
            "api_key": "",
            "model": "qwen3.5:9b",
            "base_url": "http://127.0.0.1:11434/v1/",
            "use_for_ask": True,
            "cloud_disclosure_accepted": False,
        },
    )
    chk2 = doctor.check_model(cfg, offline=True)
    assert chk2.status == doctor.OK
    assert "qwen3.5:9b" in chk2.message


def test_hardware_detection_and_model_filtering_across_gpu_tiers():
    # 1. NVIDIA 16 GB: gpt-oss:20b (tight 32K-64K note), qwen3.5:9b (128K on 16 GB), gemma4:12b; excludes 32B.
    hw_16 = chatbot_setup.detect_hardware(
        run_cmd=lambda argv: (0, "NVIDIA GeForce RTX 5070 Ti, 16384") if argv[0] == "nvidia-smi" else (1, ""),
        system="Linux",
        machine="x86_64",
        ram_gb=32.0,
        amd_sysfs_gb=0.0,
    )
    assert hw_16.vendor == "nvidia"
    assert hw_16.vram_gb == 16.0
    recs_16 = chatbot_setup.recommend_models(hw_16, installed={"qwen3.5:9b"})
    ids_16 = [m["id"] for m in recs_16]
    assert "gpt-oss:20b" in ids_16
    assert "qwen3.5:9b" in ids_16
    assert "gemma4:12b" in ids_16
    assert "qwen3:32b" not in ids_16
    by_id = {m["id"]: m for m in recs_16}
    assert by_id["qwen3.5:9b"]["installed"] is True
    assert by_id["gpt-oss:20b"]["installed"] is False
    assert "64K" in by_id["gpt-oss:20b"]["recommended_context"]
    assert "128K" in by_id["qwen3.5:9b"]["recommended_context"]

    # 2. NVIDIA 8 GB: drops gpt-oss:20b and gemma4:12b; keeps qwen3.5:9b and smaller models.
    hw_8 = chatbot_setup.detect_hardware(
        run_cmd=lambda argv: (0, "NVIDIA GeForce RTX 4060, 8192") if argv[0] == "nvidia-smi" else (1, ""),
        system="Linux",
        machine="x86_64",
        ram_gb=16.0,
        amd_sysfs_gb=0.0,
    )
    ids_8 = [m["id"] for m in chatbot_setup.recommend_models(hw_8)]
    assert "qwen3.5:9b" in ids_8
    assert "qwen3:4b" in ids_8
    assert "gpt-oss:20b" not in ids_8
    assert "gemma4:12b" not in ids_8
    assert "qwen3:32b" not in ids_8

    # 3. NVIDIA 24 GB: unlocks qwen3:32b.
    hw_24 = chatbot_setup.detect_hardware(
        run_cmd=lambda argv: (0, "NVIDIA GeForce RTX 4090, 24576") if argv[0] == "nvidia-smi" else (1, ""),
        system="Linux",
        machine="x86_64",
        ram_gb=64.0,
        amd_sysfs_gb=0.0,
    )
    assert "qwen3:32b" in [m["id"] for m in chatbot_setup.recommend_models(hw_24)]

    # 4. AMD ROCm JSON detection.
    rocm_json = json.dumps({"card0": {"VRAM Total Memory (B)": str(16 * 1024**3)}})
    hw_amd = chatbot_setup.detect_hardware(
        run_cmd=lambda argv: (0, rocm_json) if argv[0] == "rocm-smi" else (1, ""),
        system="Linux",
        machine="x86_64",
        ram_gb=32.0,
        amd_sysfs_gb=0.0,
    )
    assert hw_amd.vendor == "amd"
    assert hw_amd.vram_gb == 16.0
    assert "gpt-oss:20b" in [m["id"] for m in chatbot_setup.recommend_models(hw_amd)]

    # 5. AMD sysfs fallback when rocm-smi is missing.
    hw_amd_sysfs = chatbot_setup.detect_hardware(
        run_cmd=lambda _argv: (1, ""),
        system="Linux",
        machine="x86_64",
        ram_gb=32.0,
        amd_sysfs_gb=12.0,
    )
    assert hw_amd_sysfs.vendor == "amd"
    assert hw_amd_sysfs.vram_gb == 12.0
    ids_amd_sysfs = [m["id"] for m in chatbot_setup.recommend_models(hw_amd_sysfs)]
    assert "gemma4:12b" in ids_amd_sysfs
    assert "gpt-oss:20b" not in ids_amd_sysfs

    # 6. Apple Silicon unified memory (16 GB unified -> 12 GB usable -> gemma4:12b fits, gpt-oss:20b excluded).
    hw_apple = chatbot_setup.detect_hardware(
        run_cmd=lambda argv: (0, str(16 * 1024**3)) if argv[0] == "sysctl" else (1, ""),
        system="Darwin",
        machine="arm64",
        ram_gb=16.0,
        amd_sysfs_gb=0.0,
    )
    assert hw_apple.vendor == "apple"
    assert hw_apple.vram_gb == 12.0
    ids_apple = [m["id"] for m in chatbot_setup.recommend_models(hw_apple)]
    assert "gemma4:12b" in ids_apple
    assert "qwen3.5:9b" in ids_apple
    assert "gpt-oss:20b" not in ids_apple

    # 7. CPU-only fallback: only cpu_ok models + plain note.
    hw_cpu = chatbot_setup.detect_hardware(
        run_cmd=lambda _argv: (1, ""),
        system="Linux",
        machine="x86_64",
        ram_gb=16.0,
        amd_sysfs_gb=0.0,
    )
    assert hw_cpu.vendor == "cpu"
    assert hw_cpu.vram_gb == 0.0
    assert "CPU" in hw_cpu.note
    recs_cpu = chatbot_setup.recommend_models(hw_cpu)
    assert recs_cpu
    assert all(m["cpu_ok"] for m in recs_cpu)
    assert "gpt-oss:20b" not in [m["id"] for m in recs_cpu]
    assert "qwen3.5:9b" not in [m["id"] for m in recs_cpu]


def test_custom_base_url_and_ollama_model_validation():
    url, is_cloud = chatbot_setup.validate_custom_base_url("https://api.example.com/v1/chat/completions")
    assert url == "https://api.example.com/v1/"
    assert is_cloud is True

    local_url, is_local_cloud = chatbot_setup.validate_custom_base_url("http://127.0.0.1:8000/v1")
    assert local_url == "http://127.0.0.1:8000/v1/"
    assert is_local_cloud is False

    for bad in [
        "http://api.example.com/v1",
        "https://user:pass@api.example.com/v1",
        "ftp://api.example.com/v1",
        "not-a-url",
    ]:
        try:
            chatbot_setup.validate_custom_base_url(bad)
        except ValueError:
            pass
        else:
            raise AssertionError(f"expected ValueError for {bad!r}")

    assert chatbot_setup.validate_ollama_model_name("qwen3.5:9b") == "qwen3.5:9b"
    for bad_name in ["", " ", "../evil", "bad model", ";rm -rf"]:
        try:
            chatbot_setup.validate_ollama_model_name(bad_name)
        except ValueError:
            pass
        else:
            raise AssertionError(f"expected ValueError for {bad_name!r}")


async def test_unconfigured_history_and_admin_origin_gates(config, tmp_path, aiohttp_client, monkeypatch):
    cfg = _unconfigured(config, tmp_path)
    monkeypatch.setenv("OLLAMA_HOST", "http://127.0.0.1:9")
    monkeypatch.setattr(chatbot_setup.shutil, "which", lambda _cmd: None)
    monkeypatch.setattr(
        chatbot_setup,
        "detect_hardware",
        lambda: chatbot_setup.HardwareInfo("cpu", "CPU only", 0.0, 16.0, "CPU fallback"),
    )

    client = await aiohttp_client(make_app(cfg))
    await _as(client, "owner", "1111")

    # Owner sees configured=False and can_setup=True.
    hist = await client.get("/api/chat/demo/history")
    assert hist.status == 200
    hdata = await hist.json()
    assert hdata["configured"] is False
    assert hdata["can_setup"] is True

    # Posting to Ask while unconfigured returns 503 with unconfigured=True, can_setup=True.
    post = await client.post("/api/chat/demo", json={"message": "hi"}, headers=_origin(client))
    assert post.status == 503
    pdata = await post.json()
    assert pdata["unconfigured"] is True
    assert pdata["can_setup"] is True

    # Setup status reports Ollama absent with install steps.
    st = await client.get("/api/chat/setup/status")
    assert st.status == 200
    sdata = await st.json()
    assert sdata["configured"] is False
    assert sdata["ollama"]["installed"] is False
    assert sdata["ollama"]["running"] is False
    assert sdata["ollama"]["install_steps"]
    assert "study notes" in sdata["disclosure"].lower()
    assert [p["id"] for p in sdata["providers"]] == ["openai", "anthropic", "gemini", "xai", "custom"]

    # Missing Origin header is rejected on mutating setup routes.
    no_origin = await client.post(
        "/api/chat/setup/ollama/select",
        json={"model": "qwen3.5:9b"},
        headers={"Content-Type": "application/json"},
    )
    assert no_origin.status == 403

    # Non-admin sees can_setup=False and gets 403 on all /api/chat/setup/* endpoints.
    await _as(client, "member", "2222")
    mhist = await client.get("/api/chat/demo/history")
    assert mhist.status == 200
    mdata = await mhist.json()
    assert mdata["configured"] is False
    assert mdata["can_setup"] is False

    mpost = await client.post("/api/chat/demo", json={"message": "hi"}, headers=_origin(client))
    assert mpost.status == 503
    assert (await mpost.json())["can_setup"] is False

    assert (await client.get("/api/chat/setup/status")).status == 403
    assert (await client.post("/api/chat/setup/cloud/test", json={}, headers=_origin(client))).status == 403
    assert (await client.post("/api/chat/setup/cloud", json={}, headers=_origin(client))).status == 403
    assert (await client.post("/api/chat/setup/ollama/select", json={}, headers=_origin(client))).status == 403
    assert (await client.post("/api/chat/setup/ollama/pull", json={}, headers=_origin(client))).status == 403
    assert (await client.delete("/api/chat/setup", headers=_origin(client))).status == 403


async def test_cloud_wizard_anthropic_disclosure_0600_and_streaming(
    config, tmp_path, aiohttp_server, aiohttp_client, monkeypatch, caplog
):
    # Built from parts so the source never looks like a real key (secret scanners, the pre-push hook).
    secret_key = "sk-ant-" + "test-secret-0123456789abcdef"
    seen: dict = {"models_headers": None, "messages_headers": None, "messages_body": None}

    stub = web.Application()

    async def models_handler(request: web.Request) -> web.Response:
        seen["models_headers"] = dict(request.headers)
        if request.headers.get("x-api-key") != secret_key:
            return web.json_response({"error": {"message": f"bad key {secret_key}"}}, status=401)
        return web.json_response({"data": [{"id": "claude-sonnet-4-6"}, {"id": "claude-haiku-4-5"}]})

    async def messages_handler(request: web.Request) -> web.StreamResponse:
        seen["messages_headers"] = dict(request.headers)
        seen["messages_body"] = await request.json()
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await resp.prepare(request)
        events = [
            {"type": "content_block_delta", "delta": {"type": "thinking_delta", "thinking": "secret thought"}},
            {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "Anthropic "}},
            {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "works!"}},
        ]
        for ev in events:
            await resp.write(f"data: {json.dumps(ev)}\n\n".encode("utf-8"))
        return resp

    stub.router.add_get("/v1/models", models_handler)
    stub.router.add_post("/v1/messages", messages_handler)
    server = await aiohttp_server(stub)

    patched_providers = dict(chat.API_PROVIDERS)
    patched_providers["anthropic"] = replace(
        chat.API_PROVIDERS["anthropic"], base_url=str(server.make_url("/v1/"))
    )
    monkeypatch.setattr(chat, "API_PROVIDERS", patched_providers)

    cfg = _unconfigured(config, tmp_path)
    client = await aiohttp_client(make_app(cfg))
    await _as(client, "owner", "1111")

    with caplog.at_level(logging.DEBUG):
        # 1. Test key loads models via Anthropic headers.
        tested = await client.post(
            "/api/chat/setup/cloud/test",
            json={"provider": "anthropic", "api_key": secret_key},
            headers=_origin(client),
        )
        assert tested.status == 200
        tdata = await tested.json()
        assert tdata["models"] == ["claude-sonnet-4-6", "claude-haiku-4-5"]
        assert tdata["default_model"] == "claude-sonnet-4-6"
        assert tdata["is_cloud"] is True
        assert seen["models_headers"].get("anthropic-version") == chat.ANTHROPIC_VERSION
        assert secret_key not in json.dumps(tdata)

        # 2. Saving without explicit disclosure confirmation is refused.
        refused = await client.post(
            "/api/chat/setup/cloud",
            json={"provider": "anthropic", "api_key": secret_key, "model": "claude-haiku-4-5"},
            headers=_origin(client),
        )
        assert refused.status == 400
        assert "disclosure" in (await refused.text()).lower()
        assert not cfg.api_settings_path.exists()
        assert chat.is_ask_configured(cfg) is False

        # 3. Saving with disclosure_accepted=True writes 0600 settings and enables Ask.
        saved = await client.post(
            "/api/chat/setup/cloud",
            json={
                "provider": "anthropic",
                "api_key": secret_key,
                "model": "claude-haiku-4-5",
                "disclosure_accepted": True,
            },
            headers=_origin(client),
        )
        assert saved.status == 200
        sdata = await saved.json()
        assert sdata["configured"] is True
        assert sdata["provider"] == "anthropic"
        assert sdata["model"] == "claude-haiku-4-5"
        assert sdata["key_hint"] == f"…{secret_key[-4:]}"
        assert secret_key not in json.dumps(sdata)
        assert (cfg.api_settings_path.stat().st_mode & 0o777) == 0o600
        assert (cfg.api_settings_path.parent.stat().st_mode & 0o777) == 0o700

        # 4. Ask now reports configured=True and streams visible text (thinking stripped).
        hist = await client.get("/api/chat/demo/history")
        assert (await hist.json())["configured"] is True

        ask = await client.post("/api/chat/demo", json={"message": "Hello Claude"}, headers=_origin(client))
        assert ask.status == 200
        events = _parse_ndjson(await ask.text())
        text = "".join(ev["d"] for ev in events if ev.get("t") == "text")
        assert text == "Anthropic works!"
        assert "secret thought" not in text
        assert seen["messages_headers"].get("x-api-key") == secret_key
        assert seen["messages_body"]["model"] == "claude-haiku-4-5"
        assert "system" in seen["messages_body"]

        # 5. Fail closed if disclosure flag in saved file is revoked.
        raw = json.loads(cfg.api_settings_path.read_text(encoding="utf-8"))
        raw["cloud_disclosure_accepted"] = False
        cfg.api_settings_path.write_text(json.dumps(raw), encoding="utf-8")
        assert chat.is_ask_configured(cfg) is False

        # 6. Clearing setup removes saved settings.
        cleared = await client.delete("/api/chat/setup", headers=_origin(client))
        assert cleared.status == 200
        assert (await cleared.json())["configured"] is False
        assert not cfg.api_settings_path.exists()

    # Secret must never appear in any log record.
    for record in caplog.records:
        assert secret_key not in record.getMessage()


async def test_cloud_wizard_custom_openai_compatible_url(config, tmp_path, aiohttp_server, aiohttp_client):
    stub = web.Application()

    async def models_handler(request: web.Request) -> web.Response:
        return web.json_response({"data": [{"id": "custom-tutor-7b"}]})

    async def chat_handler(request: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await resp.prepare(request)
        await resp.write(
            f"data: {json.dumps({'choices': [{'delta': {'content': 'Custom OK'}}]})}\n\n".encode("utf-8")
        )
        await resp.write(b"data: [DONE]\n\n")
        return resp

    stub.router.add_get("/v1/models", models_handler)
    stub.router.add_post("/v1/chat/completions", chat_handler)
    server = await aiohttp_server(stub)

    cfg = _unconfigured(config, tmp_path)
    client = await aiohttp_client(make_app(cfg))
    await _as(client, "owner", "1111")

    # Rejects remote http:// URL.
    bad = await client.post(
        "/api/chat/setup/cloud/test",
        json={"provider": "custom", "base_url": "http://remote.example.com/v1", "api_key": "sk-custom-0123456789"},
        headers=_origin(client),
    )
    assert bad.status == 400

    # Loopback OpenAI-compatible URL works without forcing cloud disclosure.
    base_url = str(server.make_url("/v1"))
    tested = await client.post(
        "/api/chat/setup/cloud/test",
        json={"provider": "custom", "base_url": base_url, "api_key": ""},
        headers=_origin(client),
    )
    assert tested.status == 200
    assert (await tested.json())["models"] == ["custom-tutor-7b"]

    saved = await client.post(
        "/api/chat/setup/cloud",
        json={"provider": "custom", "base_url": base_url, "model": "custom-tutor-7b"},
        headers=_origin(client),
    )
    assert saved.status == 200
    ask = await client.post("/api/chat/demo", json={"message": "ping"}, headers=_origin(client))
    assert ask.status == 200
    events = _parse_ndjson(await ask.text())
    assert "".join(ev["d"] for ev in events if ev.get("t") == "text") == "Custom OK"


async def test_ollama_pull_streaming_progress_and_ask_activation(
    config, tmp_path, aiohttp_server, aiohttp_client, monkeypatch
):
    pulled: list[str] = []
    pull_mode = {"fail": False, "incomplete": False}

    stub = web.Application()

    async def tags_handler(_request: web.Request) -> web.Response:
        return web.json_response({"models": [{"name": "qwen3.5:9b"}]})

    async def pull_handler(request: web.Request) -> web.StreamResponse:
        body = await request.json()
        pulled.append(body["name"])
        resp = web.StreamResponse(headers={"Content-Type": "application/x-ndjson"})
        await resp.prepare(request)
        if pull_mode["fail"]:
            await resp.write((json.dumps({"error": "manifest not found"}) + "\n").encode("utf-8"))
            return resp
        lines = [
            {"status": "pulling manifest"},
            {"status": "downloading digest", "completed": 500, "total": 1000},
            {"status": "verifying sha256 digest", "completed": 1000, "total": 1000},
        ]
        if not pull_mode["incomplete"]:
            lines.append({"status": "success"})
        for item in lines:
            await resp.write((json.dumps(item) + "\n").encode("utf-8"))
        return resp

    async def chat_handler(request: web.Request) -> web.StreamResponse:
        body = await request.json()
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await resp.prepare(request)
        reply = f"Local {body['model']} ready"
        await resp.write(
            f"data: {json.dumps({'choices': [{'delta': {'content': reply}}]})}\n\n".encode("utf-8")
        )
        await resp.write(b"data: [DONE]\n\n")
        return resp

    stub.router.add_get("/api/tags", tags_handler)
    stub.router.add_post("/api/pull", pull_handler)
    stub.router.add_post("/v1/chat/completions", chat_handler)
    server = await aiohttp_server(stub)

    monkeypatch.setenv("OLLAMA_HOST", str(server.make_url("")).rstrip("/"))
    monkeypatch.setattr(
        chatbot_setup,
        "detect_hardware",
        lambda: chatbot_setup.HardwareInfo("nvidia", "RTX 5070 Ti", 16.0, 32.0),
    )

    cfg = _unconfigured(config, tmp_path)
    client = await aiohttp_client(make_app(cfg))
    await _as(client, "owner", "1111")

    # 1. Status detects running Ollama, installed model, and filtered recommendations.
    st = await client.get("/api/chat/setup/status")
    assert st.status == 200
    sdata = await st.json()
    assert sdata["ollama"]["running"] is True
    assert sdata["ollama"]["installed_models"] == ["qwen3.5:9b"]
    rec_by_id = {m["id"]: m for m in sdata["recommended_models"]}
    assert rec_by_id["qwen3.5:9b"]["installed"] is True
    assert "gpt-oss:20b" in rec_by_id
    assert "qwen3:32b" not in rec_by_id

    # 2. Failed pull emits error and does NOT mark Ask configured.
    pull_mode["fail"] = True
    failed = await client.post(
        "/api/chat/setup/ollama/pull",
        json={"model": "gemma4:12b"},
        headers=_origin(client),
    )
    assert failed.status == 200
    fevents = _parse_ndjson(await failed.text())
    assert any(ev.get("t") == "error" and "manifest not found" in ev.get("error", "") for ev in fevents)
    assert chat.is_ask_configured(cfg) is False

    # 3. Incomplete pull (stream closes before status=success) emits error and does NOT save.
    pull_mode["fail"] = False
    pull_mode["incomplete"] = True
    inc = await client.post(
        "/api/chat/setup/ollama/pull",
        json={"model": "gemma4:12b"},
        headers=_origin(client),
    )
    assert inc.status == 200
    ievents = _parse_ndjson(await inc.text())
    assert any(ev.get("t") == "error" for ev in ievents)
    assert chat.is_ask_configured(cfg) is False

    # 4. Successful pull streams progress percentages -> done, saves settings, and enables Ask.
    pull_mode["incomplete"] = False
    ok = await client.post(
        "/api/chat/setup/ollama/pull",
        json={"model": "gemma4:12b"},
        headers=_origin(client),
    )
    assert ok.status == 200
    events = _parse_ndjson(await ok.text())
    percents = [ev["percent"] for ev in events if ev.get("t") == "progress" and ev.get("percent") is not None]
    assert percents == [50, 100]
    assert events[-1] == {"t": "done", "configured": True, "model": "gemma4:12b", "provider": "ollama"}
    assert pulled[-1] == "gemma4:12b"
    assert chat.is_ask_configured(cfg) is True

    # 5. Ask immediately streams from mocked local Ollama.
    ask = await client.post("/api/chat/demo", json={"message": "hello local"}, headers=_origin(client))
    assert ask.status == 200
    aevents = _parse_ndjson(await ask.text())
    assert "".join(ev["d"] for ev in aevents if ev.get("t") == "text") == "Local gemma4:12b ready"

    # 6. Switching to an already-installed model via /ollama/select works immediately.
    sel = await client.post(
        "/api/chat/setup/ollama/select",
        json={"model": "qwen3.5:9b"},
        headers=_origin(client),
    )
    assert sel.status == 200
    assert (await sel.json())["model"] == "qwen3.5:9b"
    ask2 = await client.post("/api/chat/demo", json={"message": "switch check"}, headers=_origin(client))
    assert ask2.status == 200
    aevents2 = _parse_ndjson(await ask2.text())
    assert "".join(ev["d"] for ev in aevents2 if ev.get("t") == "text") == "Local qwen3.5:9b ready"


async def test_chat_widget_wizard_ui_contract_and_csp(config, tmp_path, aiohttp_client):
    cfg = _unconfigured(config, tmp_path)
    client = await aiohttp_client(make_app(cfg))
    await _as(client, "owner", "1111")

    js_resp = await client.get("/static/chat_widget.js")
    assert js_resp.status == 200
    js = await js_resp.text()
    assert "Set up personal chatbot" in js
    assert "Cloud API" in js
    assert "Local Ollama" in js
    assert "/api/chat/setup/status" in js
    assert "/api/chat/setup/cloud/test" in js
    assert "/api/chat/setup/cloud" in js
    assert "/api/chat/setup/ollama/select" in js
    assert "/api/chat/setup/ollama/pull" in js
    assert "disclosure_accepted" in js
    assert "study notes" in js
    assert 'cloudKeyInput.value = ""' in js
    # CSP script-src 'self': no inline event handler strings in wizard DOM creation.
    assert "onclick=" not in js.lower()
    assert "onchange=" not in js.lower()

    css_resp = await client.get("/static/chat_widget.css")
    assert css_resp.status == 200
    css = await css_resp.text()
    for selector in (".sh-chat-setup-btn", ".sh-chat-wizard", ".sh-chat-disclosure", ".sh-chat-pull-progress"):
        assert selector in css
