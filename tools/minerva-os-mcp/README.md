# minerva-os-mcp

Servidor MCP (stdio, só biblioteca padrão) com as ferramentas locais do Modo Voz:
`media_control` (playerctl/Spotify), `ui_switch_view` (HUD), `system_telemetry` (/proc)
e `approval_queue` (pede aprovação na fila nativa do OpenJarvis; **não aprova nada** —
aprovar é exclusivo de um clique no HUD, em Modo Voz → Aprovações).

## Registro no OpenJarvis (`~/.openjarvis/config.toml`)

```toml
[tools]
enabled = [..., "media_control", "ui_switch_view", "system_telemetry", "approval_queue"]

[tools.mcp]
enabled = true
servers = '[{"name": "minerva-os", "command": "<venv do Minerva-Assistente>/bin/python", "args": ["<repo>/tools/minerva-os-mcp/minerva_os_mcp.py"]}]'
```

Rode com o Python do venv do OpenJarvis (a fila de aprovações usa `openjarvis.tools.approval_store`).
Depois de mudar a config: `systemctl --user restart minerva-voz`.

## Teste rápido

```bash
printf '%s\n' '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' | python3 tools/minerva-os-mcp/minerva_os_mcp.py
```
