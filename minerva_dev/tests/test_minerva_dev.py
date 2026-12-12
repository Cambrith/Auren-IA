"""Testes unitários da Minerva Dev CLI."""

from __future__ import annotations

import json

from minerva_dev.claude_harness import build_claude_command, parse_stream_event
from minerva_dev.cli import ReplState, build_parser, handle_slash_command
from minerva_dev.fcc_bridge import build_claude_env
from minerva_dev.theme import format_tool_summary, translate_tool_name


def test_build_claude_env_names_agent_minerva_for_computer_use():
    env = build_claude_env(base_env={"PATH": "/usr/bin", "COMPUTER_USE_LINUX_AGENT_NAME": "Claude"})
    assert env["COMPUTER_USE_LINUX_AGENT_NAME"] == "Minerva"


def test_dev_prompt_documents_computer_use_rules():
    from minerva_dev.persona import build_minerva_dev_system_prompt

    prompt = build_minerva_dev_system_prompt()
    assert "Computer Use" in prompt
    assert "background" in prompt and "list_windows" in prompt


def test_build_claude_env_overrides_anthropic_vars():
    env = build_claude_env(
        base_env={
            "PATH": "/usr/bin",
            "ANTHROPIC_API_KEY": "old-secret",
            "ANTHROPIC_MODEL": "old-model",
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        },
        proxy_url="http://127.0.0.1:8082/",
        auth_token="fcc-proxy",
    )
    assert env["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:8082"
    assert env["ANTHROPIC_AUTH_TOKEN"] == "fcc-proxy"
    assert "ANTHROPIC_API_KEY" not in env
    assert "ANTHROPIC_MODEL" not in env
    assert "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC" not in env
    assert env["CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY"] == "1"


def test_parse_stream_event_init_delta_tool_result():
    init_events = parse_stream_event(
        json.dumps({"type": "system", "subtype": "init", "session_id": "sess-123"})
    )
    assert len(init_events) == 1
    assert init_events[0].kind == "init"
    assert init_events[0].session_id == "sess-123"

    delta_events = parse_stream_event(
        json.dumps(
            {
                "type": "stream_event",
                "event": {
                    "type": "content_block_delta",
                    "delta": {"type": "text_delta", "text": "Olá!"},
                },
            }
        )
    )
    assert len(delta_events) == 1
    assert delta_events[0].kind == "text_delta"
    assert delta_events[0].text == "Olá!"

    tool_events = parse_stream_event(
        json.dumps(
            {
                "type": "assistant",
                "message": {
                    "content": [
                        {
                            "type": "tool_use",
                            "name": "Read",
                            "input": {"file_path": "app.py"},
                        }
                    ]
                },
            }
        )
    )
    assert len(tool_events) == 1
    assert tool_events[0].kind == "tool_use"
    assert tool_events[0].tool_name == "Read"
    assert tool_events[0].tool_input == {"file_path": "app.py"}

    res_events = parse_stream_event(
        json.dumps(
            {
                "type": "result",
                "subtype": "success",
                "session_id": "sess-123",
                "result": "Pronto.",
                "duration_ms": 1450,
            }
        )
    )
    assert len(res_events) == 1
    assert res_events[0].kind == "result"
    assert res_events[0].duration_ms == 1450


def test_parse_stream_event_ignores_invalid_json():
    assert parse_stream_event("not-json") == []
    assert parse_stream_event("   ") == []


def test_ptbr_tool_translations_and_summaries():
    from minerva_dev.theme import render_minerva_animation_frame

    label, icon = translate_tool_name("Edit")
    assert label == "Editar"
    assert icon == "✏️"
    assert format_tool_summary("Bash", {"command": "pytest -q"}) == "pytest -q"
    assert format_tool_summary("Grep", {"pattern": "TODO", "path": "src"}) == "TODO em src"

    f0 = render_minerva_animation_frame(0, "Minerva está pensando…", 0)
    f3 = render_minerva_animation_frame(3, "Minerva está pensando…", 2)
    assert f0 != f3
    assert "0s" in f0 and "2s" in f3
    assert "Esc interrompe" in f3


def test_minerva_mascot_frames_and_states():
    from minerva_dev.mascot import MinervaMascot, get_mascot_frame

    idle_open = get_mascot_frame("idle", 0)
    idle_blink = get_mascot_frame("blink", 0)
    think_a = get_mascot_frame("thinking", 0)
    think_b = get_mascot_frame("thinking", 1)
    happy = get_mascot_frame("happy", 0)
    assert len(idle_open.splitlines()) == 5
    assert "#fbbf24" in idle_open and "#d97706" in idle_open  # Bico em dois tons
    assert idle_open != idle_blink
    assert think_a != think_b
    assert happy != idle_open

    mascot = MinervaMascot()
    assert mascot._active_seq == ()
    mascot.on_enter()
    assert len(mascot._active_seq) > 0
    for _ in range(10):
        mascot._tick()
    assert mascot._active_seq == ()


def test_slash_commands_ptbr():
    state = ReplState(cwd="/tmp", session_id="abc-123")
    assert handle_slash_command("/modo livre", state) == "handled"
    assert state.permission_mode == "bypassPermissions"

    assert handle_slash_command("/nova", state) == "handled"
    assert state.session_id is None

    assert handle_slash_command("/sair", state) == "exit"
    assert handle_slash_command("corrija o bug", state) == "prompt"


def test_build_claude_command_flags():
    from minerva_dev.commands import find_command_spec, match_slash_commands

    cmd = build_claude_command(
        "olá",
        session_id="s1",
        permission_mode="bypassPermissions",
        model="nvidia_nim/nvidia/nemotron-3-ultra-550b-a55b",
        extra_dirs=["/tmp"],
        effort="high",
    )
    assert "--resume" in cmd and "s1" in cmd
    assert "--dangerously-skip-permissions" in cmd
    assert "--model" in cmd
    assert "--add-dir" in cmd and "/tmp" in cmd
    assert "--effort" in cmd and "high" in cmd
    assert "--output-format" in cmd and "stream-json" in cmd

    assert len(match_slash_commands("/")) >= 20
    assert any(s.name == "/modelo" for s in match_slash_commands("/mod"))
    assert find_command_spec("/btw").name == "/paralela"
    assert find_command_spec("/plan").name == "/planejar"


def test_cli_parser_defaults():
    from minerva_dev.fcc_bridge import (
        MINERVA_DEV_MODES,
        detect_minerva_mode,
        format_model_name,
        format_provider_name,
        is_dev_chat_model,
        is_free_model,
    )

    args = build_parser().parse_args(["--continuar", "--modo", "livre", "--perfil", "sabia", "analise", "isso"])
    assert args.continuar is True
    assert args.modo == "livre"
    assert args.perfil == "sabia"
    assert args.prompt == ["analise", "isso"]

    assert set(MINERVA_DEV_MODES.keys()) == {"harmonia", "sabia", "impeto"}
    for cfg in MINERVA_DEV_MODES.values():
        assert len(cfg["fallbacks"]) >= 3
    assert detect_minerva_mode(MINERVA_DEV_MODES["harmonia"]["model"]) == "harmonia"
    assert detect_minerva_mode("cohere/command-a-plus-05-2026") is None

    cmd_folderless = build_claude_command("verifique o sistema", folderless=True)
    assert "--add-dir" in cmd_folderless and "/" in cmd_folderless
    assert "PC inteiro (sem pasta fixa)" in " ".join(cmd_folderless)

    assert format_provider_name("nvidia_nim") == "NVIDIA"
    assert format_provider_name("open_router") == "OpenRouter"
    assert format_provider_name("gemini") == "Google Gemini"
    assert "_" not in format_provider_name("meu_provedor_custom")
    assert format_model_name("nvidia_nim/mistralai/mistral-large-4-1t-a52b") == "Mistral Large 4 1T A52B"
    assert format_model_name("gemini/models/gemini-4-hydrogen") == "Gemini 4 Hydrogen"
    assert format_model_name("nvidia_nim/minimaxai/minimax-m3.1-flash") == "MiniMax M3.1 Flash"
    assert format_model_name("nvidia_nim/poolside/laguna-xs-2.1") == "Laguna XS 2.1"
    assert format_model_name("open_router/particle-ai/particle-1:free") == "Particle 1"
    assert is_free_model("huggingface/meta-llama/Llama-3.1-8B-Instruct", "huggingface") is False
    assert is_free_model("nvidia_nim/poolside/laguna-xs-2.1", "nvidia_nim") is True
    assert is_dev_chat_model("cloudflare/@cf/nvidia/nemotron-3-120b-a12b") is False
    assert is_dev_chat_model("nvidia_nim/poolside/laguna-xs-2.1") is True


def test_tui_interactive_layout_and_modals():
    import asyncio
    from minerva_dev.tui import MinervaApp, ModelPickerModal, ProviderConfigModal

    async def _exercise():
        app = MinervaApp(cwd="/tmp")
        assert app.permission_mode == "bypassPermissions"
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            assert app.query_one("#header-bar") is not None
            assert app.query_one("#minerva-mascot") is not None
            assert app.query_one("#chat-scroll") is not None
            assert app.query_one("#prompt-input") is not None
            assert app.query_one("#status-footer") is not None

            # Testa abertura do menu interativo de slash commands ao digitar "/"
            from textual.widgets import OptionList

            inp = app.query_one("#prompt-input")
            menu = app.query_one("#slash-menu", OptionList)
            inp.value = "/mod"
            await pilot.pause()
            assert menu.display is True
            assert menu.option_count >= 2
            await pilot.press("escape")
            await pilot.pause()
            assert menu.display is False

            # Testa comandos adaptados do Claude Code dentro da TUI
            for cmd_str in ("/ajuda", "/contexto", "/memoria", "/esforco alto", "/foco", "/foco"):
                inp.value = cmd_str
                await pilot.press("enter")
                await pilot.pause()
            assert app.effort == "high"
            assert app.focus_mode is False

            # Testa alternância de modo via /modo livre
            inp.value = "/modo livre"
            await pilot.press("enter")
            await pilot.pause()
            assert app.permission_mode == "bypassPermissions"

            # Testa abertura e fechamento do modal de Provedor (Ctrl+P -> Esc)
            await pilot.press("ctrl+p")
            await pilot.pause()
            assert isinstance(app.screen, ProviderConfigModal)
            await pilot.press("escape")
            await pilot.pause()

            # Testa abertura e fechamento do modal de Modelo (Ctrl+M -> Esc)
            await pilot.press("ctrl+m")
            await pilot.pause()
            assert isinstance(app.screen, ModelPickerModal)
            await pilot.press("escape")
            await pilot.pause()

            # Testa que respostas longas em Markdown expandem corretamente (sem corte de altura)
            from rich.markdown import Markdown as RichMarkdown
            from textual.containers import Vertical, VerticalScroll
            from textual.widgets import Static

            scroll = app.query_one("#chat-scroll", VerticalScroll)
            long_card = Vertical(classes="assistant-card")
            long_body = Static("", classes="assistant-body")
            await scroll.mount(long_card)
            await long_card.mount(long_body)
            long_md = "\n".join(f"- Item {i}: linha longa de resposta da Minerva Dev" for i in range(1, 36))
            long_body.update(RichMarkdown(long_md))
            await pilot.pause()
            assert long_body.region.height >= 30
            assert long_card.region.height >= 30

    asyncio.run(_exercise())


def test_filter_claude_stderr_and_corrupted_session_detection():
    from minerva_dev.claude_harness import (
        filter_claude_stderr,
        is_corrupted_session_error,
    )

    raw = (
        "⚠ claude.ai connectors are disabled because ANTHROPIC_API_KEY or another auth source is set\n"
        '[claude-code:unrecognized_model] {"model":"groq/qwen/qwen3.8-27b","query_source":"sdk"}\n'
    )
    assert filter_claude_stderr(raw) == ""
    assert filter_claude_stderr(raw + "Falha real de rede") == "Falha real de rede"

    assert is_corrupted_session_error(
        'API Error: 400 {"message":"invalid request: invalid message provided at index 269: must have non-empty content or tool calls."}'
    ) is True
    assert is_corrupted_session_error("Conexão recusada") is False


def test_default_sabia_mode_and_modalities():
    from minerva_dev.fcc_bridge import (
        DEFAULT_MINERVA_MODE,
        FREE_PROVIDER_PRESETS,
        MINERVA_DEV_MODES,
        detect_model_modalities,
    )

    assert DEFAULT_MINERVA_MODE == "sabia"
    assert next(iter(MINERVA_DEV_MODES.keys())) == "sabia"
    assert MINERVA_DEV_MODES["sabia"]["model"] == "nvidia_nim/nvidia/nemotron-3-ultra-550b-a55b"
    assert FREE_PROVIDER_PRESETS["nvidia_nim"]["default_model"] == MINERVA_DEV_MODES["sabia"]["model"]

    assert detect_model_modalities("nvidia_nim/nvidia/nemotron-3-ultra-550b-a55b") == {
        "text": True,
        "image": False,
        "audio": False,
        "video": False,
    }
    assert detect_model_modalities("nvidia_nim/nvidia/nemotron-3.5-super-vl-120b-a12b") == {
        "text": True,
        "image": True,
        "audio": False,
        "video": False,
    }
    assert detect_model_modalities("cerebras/qwen-3.8-27b") == {
        "text": True,
        "image": True,
        "audio": False,
        "video": False,
    }
    assert detect_model_modalities("gemini/models/gemini-3.6-flash") == {
        "text": True,
        "image": True,
        "audio": True,
        "video": True,
    }
    assert detect_model_modalities("nvidia_nim/google/gemma-4-31b-it") == {
        "text": True,
        "image": True,
        "audio": True,
        "video": True,
    }


def test_parse_stream_event_tool_result_images_and_stream_input_cmd():
    tool_res_events = parse_stream_event(
        json.dumps(
            {
                "type": "user",
                "message": {
                    "content": [
                        {
                            "type": "tool_result",
                            "is_error": False,
                            "content": [
                                {"type": "text", "text": '{"ok": true}'},
                                {
                                    "type": "image",
                                    "source": {
                                        "type": "base64",
                                        "media_type": "image/png",
                                        "data": "AQID",
                                    },
                                },
                            ],
                        }
                    ]
                },
            }
        )
    )
    assert len(tool_res_events) == 1
    assert tool_res_events[0].kind == "tool_result"
    assert tool_res_events[0].text == '{"ok": true}'
    assert tool_res_events[0].images == [{"media_type": "image/png", "data": "AQID"}]

    cmd = build_claude_command("", use_stream_json_input=True, permission_mode="plan")
    assert "--input-format" in cmd
    idx = cmd.index("--input-format")
    assert cmd[idx + 1] == "stream-json"
    assert "" not in cmd


def test_pick_multimodal_override_and_cli_model_format():
    from minerva_dev.fcc_bridge import (
        format_fcc_cli_model,
        pick_multimodal_override,
    )

    assert (
        pick_multimodal_override(
            "nvidia_nim/nvidia/nemotron-3-ultra-550b-a55b",
            ["image"],
            ["nvidia_nim", "gemini"],
        )
        == "nvidia_nim/nvidia/nemotron-3.5-super-vl-120b-a12b"
    )
    assert (
        pick_multimodal_override(
            "nvidia_nim/nvidia/nemotron-3-ultra-550b-a55b",
            ["audio"],
            ["nvidia_nim", "gemini"],
        )
        == "gemini/models/gemini-4-hydrogen"
    )
    assert (
        pick_multimodal_override(
            "nvidia_nim/nvidia/nemotron-3-ultra-550b-a55b",
            ["video"],
            ["nvidia_nim", "gemini"],
        )
        == "gemini/models/gemini-4-hydrogen"
    )
    assert (
        pick_multimodal_override(
            "gemini/models/gemini-4-hydrogen",
            ["image", "video"],
            ["nvidia_nim", "gemini"],
        )
        is None
    )
    assert (
        pick_multimodal_override(
            "nvidia_nim/nvidia/nemotron-3.5-super-vl-120b-a12b",
            ["image"],
            ["nvidia_nim", "gemini"],
        )
        is None
    )
    assert (
        pick_multimodal_override(
            "nvidia_nim/nvidia/nemotron-3.5-super-vl-120b-a12b",
            ["audio"],
            ["nvidia_nim", "gemini"],
        )
        == "gemini/models/gemini-4-hydrogen"
    )
    assert (
        pick_multimodal_override(
            "nvidia_nim/nvidia/nemotron-3-ultra-550b-a55b",
            ["image"],
            ["gemini"],
        )
        == "gemini/models/gemini-4-hydrogen"
    )

    assert (
        format_fcc_cli_model("nvidia_nim/nvidia/nemotron-3.5-super-vl-120b-a12b")
        == "anthropic/nvidia_nim/nvidia/nemotron-3.5-super-vl-120b-a12b"
    )
    assert (
        format_fcc_cli_model("anthropic/nvidia_nim/nvidia/nemotron-3.5-super-vl-120b-a12b")
        == "anthropic/nvidia_nim/nvidia/nemotron-3.5-super-vl-120b-a12b"
    )
    assert format_fcc_cli_model("claude-sonnet-5-5") == "claude-sonnet-5-5"


def test_computer_use_routing_and_vision_subagent():
    from minerva_dev.claude_harness import build_vision_subagent_config
    from minerva_dev.fcc_bridge import (
        is_computer_use_prompt,
        resolve_turn_model_override,
        supports_tool_result_vision,
    )
    from minerva_dev.persona import build_minerva_dev_system_prompt

    # tool_result vision support (Gemini omitted via FCC; Nemotron Super VL / OpenRouter / Cloudflare OK)
    assert supports_tool_result_vision("nvidia_nim/nvidia/nemotron-3-ultra-550b-a55b") is False
    assert supports_tool_result_vision("gemini/models/gemini-4-hydrogen") is False
    assert supports_tool_result_vision("nvidia_nim/nvidia/nemotron-3.5-super-vl-120b-a12b") is True
    assert supports_tool_result_vision("open_router/nvidia/nemotron-3.5-super-vl:free") is True
    assert supports_tool_result_vision("cloudflare/@cf/qwen/qwen3.8-27b") is True

    # Computer use prompt detection (positives)
    assert is_computer_use_prompt("Tira um print da minha tela") is True
    assert is_computer_use_prompt("Use o computer use para abrir o Firefox e clicar em entrar") is True
    assert is_computer_use_prompt("Olha a tela e fecha a janela do Spotify") is True
    assert is_computer_use_prompt("Clica no botão salvar da janela aberta") is True

    # Computer use prompt detection (negatives: pure code)
    assert is_computer_use_prompt("Corrija o bug na função de soma em Python") is False
    assert is_computer_use_prompt("Explique como funciona asyncio.gather") is False
    assert is_computer_use_prompt("Refatore o componente Button em Svelte com on:click") is False

    # Turn routing resolution
    assert resolve_turn_model_override(
        "nvidia_nim/nvidia/nemotron-3-ultra-550b-a55b",
        prompt="Olha a tela e fecha a janela do Spotify",
        configured_providers=["nvidia_nim", "gemini"],
    ) == ("nvidia_nim/nvidia/nemotron-3.5-super-vl-120b-a12b", "computer_use")

    assert resolve_turn_model_override(
        "gemini/models/gemini-4-hydrogen",
        prompt="Tira um print da minha tela",
        configured_providers=["nvidia_nim", "gemini"],
    ) == ("nvidia_nim/nvidia/nemotron-3.5-super-vl-120b-a12b", "computer_use")

    assert resolve_turn_model_override(
        "nvidia_nim/nvidia/nemotron-3-ultra-550b-a55b",
        prompt="Corrija o bug na função de soma em Python",
        configured_providers=["nvidia_nim", "gemini"],
    ) == (None, None)

    assert resolve_turn_model_override(
        "nvidia_nim/nvidia/nemotron-3-ultra-550b-a55b",
        prompt="",
        media_kinds=["audio"],
        configured_providers=["nvidia_nim", "gemini"],
    ) == ("gemini/models/gemini-4-hydrogen", "media")

    assert resolve_turn_model_override(
        "nvidia_nim/nvidia/nemotron-3-ultra-550b-a55b",
        prompt="Tira um print da minha tela",
        configured_providers=["cloudflare"],
    ) == ("cloudflare/@cf/qwen/qwen3.8-27b", "computer_use")

    # Vision subagent config + --agents flag
    agents_cfg = build_vision_subagent_config(["nvidia_nim", "gemini"])
    assert "minerva-visao" in agents_cfg
    assert agents_cfg["minerva-visao"]["model"] == "anthropic/nvidia_nim/nvidia/nemotron-3.5-super-vl-120b-a12b"
    cmd = build_claude_command("teste", agents=agents_cfg)
    assert "--agents" in cmd
    parsed_agents = json.loads(cmd[cmd.index("--agents") + 1])
    assert parsed_agents["minerva-visao"]["model"].startswith("anthropic/")

    # System prompt rule
    assert "minerva-visao" in build_minerva_dev_system_prompt()
