# minerva-os-mcp

Servidor MCP (stdio, só biblioteca padrão) com as ferramentas locais do Modo Voz:
`media_control` (playerctl/Spotify), `ui_switch_view` (HUD), `system_telemetry` (/proc)
e as ações do computador de `minerva_voice/actions.py` (`open_url`, `open_web_search`, `volume`, `lock_screen`).
Não há fila de aprovação: a Minerva age na hora (`[security] enforce_tool_confirmation = false`).

## Registro no OpenJarvis (`~/.openjarvis/config.toml`)

```toml
[tools]
enabled = [..., "media_control", "ui_switch_view", "system_telemetry", "volume", "open_url", "open_web_search", "lock_screen"]

[tools.mcp]
enabled = true
servers = '[{"name": "minerva-os", "command": "<venv do Minerva-Assistente>/bin/python", "args": ["<repo>/tools/minerva-os-mcp/minerva_os_mcp.py"]}]'
```

Rode com o Python do venv do OpenJarvis.
Depois de mudar a config: `systemctl --user restart minerva-voz`.

## Teste rápido

```bash
printf '%s\n' '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' | python3 tools/minerva-os-mcp/minerva_os_mcp.py
```
