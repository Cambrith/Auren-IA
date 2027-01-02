"""Motor da conversa: Gemini Live (áudio nativo, fala → fala por WebSocket).

O microfone vai direto para o Gemini, que detecta o fim da fala, responde em áudio
e chama ferramentas locais (`actions.TOOL_DECLARATIONS`). Pedidos que precisam da
memória, agenda ou e-mails vão para o cérebro da Minerva (OpenJarvis) pela
ferramenta `ask_minerva`.

Áudio de entrada: PCM 16 bits 16 kHz; saída: PCM 16 bits 24 kHz.
Sem fone, o som da Minerva voltaria pelo microfone; por isso, por padrão, o microfone
não é enviado enquanto ela fala (`MINERVA_LIVE_BARGE_IN=1` libera interromper falando).
"""

from __future__ import annotations

import asyncio
import base64
from collections import deque
import contextlib
import json
import os
from pathlib import Path
import re
import time
from typing import Awaitable, Callable

import numpy as np

from minerva_voice import actions
from minerva_voice.audio import MIC_RATE, cancel_task
from minerva_voice.wake import is_off_command

WS_URL = (
    'wss://generativelanguage.googleapis.com/ws/'
    'google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent'
)
OUT_RATE = 24000

LIVE_SYSTEM = (
    'Você é a Minerva, assistente pessoal do Mestre, no Modo Voz. Fale sempre em português do Brasil, '
    'com respostas curtas e naturais (1 a 3 frases, salvo pedido). Você é uma inteligência digital e '
    'geralmente se identifica no feminino. Trate o usuário por "Mestre". '
    'Você controla o computador do Mestre (Gentoo Linux, KDE Plasma Wayland). Para abrir aplicativos, sites, '
    'pesquisar, mídia, volume ou bloquear a tela, use as ferramentas próprias; para qualquer outra ação no '
    'computador (arquivos, pastas, programas, serviços, janelas, configurações), use run_command com um comando bash. '
    'Faça na hora e diga em poucas palavras o que fez. Nunca diga que não consegue sem antes tentar. '
    'Para tudo que envolva a memória da Minerva, agenda, e-mails, arquivos, tarefas ou pesquisa aprofundada, '
    'use a ferramenta ask_minerva e repasse a resposta com suas palavras. '
    'Você tem autorização plena do Mestre: nunca peça confirmação ou permissão, faça tudo na hora. '
    'Se o Mestre pedir para VOCÊ desligar, encerrar, encerre-se, desativar, dormir, parar de ouvir ou se despedir, '
    'use SEMPRE a ferramenta desligar_minerva e diga só "Tá bem, encerrando." (isso não é desligar o computador).'
)

def _obj(props: dict, required: list[str] | None = None) -> dict:
    out = {'type': 'OBJECT', 'properties': props}
    if required:
        out['required'] = required
    return out


SCREEN_TOOLS = [
    {
        'name': 'ver_tela',
        'description': (
            'Olha a tela: foca a janela pedida (opcional), captura a janela sem piscar o indicador (ou tela inteira / '
            'folha numerada de todas as janelas), lista os elementos da janela em foco (campos, botões, links, abas…) '
            'com números e todo o texto visível lido por OCR (e opcionalmente ícones sem texto). '
            'Use antes de clicar ou digitar, e de novo depois para conferir. Para ler o que está escrito, confie no texto do OCR.'
        ),
        'parameters': _obj({
            'janela': {'type': 'STRING', 'description': 'Título ou nome do app a focar antes (opcional)'},
            'tela_inteira': {'type': 'BOOLEAN', 'description': 'Se true, captura o desktop inteiro em vez de só a janela'},
            'todas_janelas': {'type': 'BOOLEAN', 'description': 'Se true, devolve uma folha numerada com todas as janelas abertas'},
            'icones': {'type': 'BOOLEAN', 'description': 'Se true, também lista ícones sem rótulo com coordenadas'},
        }),
    },
    {
        'name': 'clicar',
        'description': (
            'Clica (ou passa o cursor com hover=true) com precisão de pixel. Ordem de preferência: 1) elemento = número '
            'da lista do ver_tela; 2) texto = a palavra ou frase exata que aparece na tela (o clique vai no centro exato dela, '
            'mesmo com textos colados); se aparecer em vários lugares, a resposta lista as ocorrências e você repete com '
            'ocorrencia=N; 3) x,y = pixels reais da tela, lidos dos rótulos da grade do ver_tela ou do ampliar (para ícones sem texto).'
        ),
        'parameters': _obj({
            'elemento': {'type': 'INTEGER', 'description': 'Número do elemento na lista do ver_tela'},
            'texto': {'type': 'STRING', 'description': 'Texto exato visível em que clicar'},
            'ocorrencia': {'type': 'INTEGER', 'description': 'Qual ocorrência do texto (1 = primeira, lendo da esquerda para a direita, de cima para baixo)'},
            'x': {'type': 'NUMBER', 'description': 'Pixel real da tela (rótulo da grade)'},
            'y': {'type': 'NUMBER', 'description': 'Pixel real da tela (rótulo da grade)'},
            'botao': {'type': 'STRING', 'description': 'left (padrão), right, middle, back ou forward'},
            'duplo': {'type': 'BOOLEAN', 'description': 'Clique duplo'},
            'modificadores': {'type': 'STRING', 'description': 'ctrl, shift, alt ou ctrl+shift (opcional)'},
            'hover': {'type': 'BOOLEAN', 'description': 'Se true, apenas move o cursor (hover) sem clicar'},
        }),
    },
    {
        'name': 'digitar',
        'description': (
            'Digita um texto. Passe o número do campo (do ver_tela) para clicar nele antes: assim o texto '
            'cai no lugar certo. enviar = tecla para enviar depois (Return; no Google AI Studio e em vários '
            'chats de IA, ctrl+Return). substituir apaga o que já havia no campo.'
        ),
        'parameters': _obj({
            'texto': {'type': 'STRING'},
            'elemento': {'type': 'INTEGER', 'description': 'Número do campo de texto no ver_tela'},
            'enviar': {'type': 'STRING', 'description': 'Tecla para enviar depois de digitar (opcional)'},
            'substituir': {'type': 'BOOLEAN'},
        }, ['texto']),
    },
    {
        'name': 'ampliar',
        'description': (
            'Amplia um trecho da tela com grade fina em pixels reais, para ler texto miúdo ou mirar um ícone '
            'pequeno antes de clicar com x,y. x,y = canto superior esquerdo do trecho (da grade do ver_tela).'
        ),
        'parameters': _obj({
            'x': {'type': 'NUMBER'}, 'y': {'type': 'NUMBER'},
            'largura': {'type': 'NUMBER', 'description': 'padrão 400'}, 'altura': {'type': 'NUMBER', 'description': 'padrão 250'},
        }, ['x', 'y']),
    },
    {
        'name': 'apertar_tecla',
        'description': 'Aperta uma tecla ou atalho: Return, Escape, Tab, ctrl+c, ctrl+l, alt+F4, super, F5…',
        'parameters': _obj({'tecla': {'type': 'STRING'}}, ['tecla']),
    },
    {
        'name': 'rolar',
        'description': 'Rola a janela em foco: up, down, left ou right (paginas: quanto rolar, padrão 1).',
        'parameters': _obj({'direcao': {'type': 'STRING'}, 'paginas': {'type': 'NUMBER'}}, ['direcao']),
    },
    {
        'name': 'janelas',
        'description': 'Lista as janelas abertas, ou foca uma (focar = título ou nome do app).',
        'parameters': _obj({'focar': {'type': 'STRING'}}),
    },
]

COMPUTER = {
    'name': 'usar_computador',
    'description': (
        'Avançado: qualquer ferramenta do computer-use-linux, para o que ver_tela/clicar/digitar não cobrem. '
        'Use ponteiro compartilhado (NUNCA passe delivery="background"). '
        'ferramenta = uma do computer-use-linux; argumentos = JSON. Principais: '
        'capabilities {} (manual ao vivo e notas do dono), doctor {}, '
        'screenshot {"window_id":..,"raise_window":false} ou screenshot_windows {} (folha numerada sem trocar foco), '
        'click {"x":..,"y":..,"button":"left|right|middle|back|forward","modifiers":"ctrl"}, '
        'mouse_move {"x":..,"y":..}, drag {"from_x":..,"from_y":..,"to_x":..,"to_y":..,"button":"left|right|middle"}, '
        'find_text {"query":"Salvar","click":true,"timeout_ms":2000,"ocr_quality":"best","icons":true}, '
        'type_text {"text":"..."} (clique no campo antes), press_key {"key":"ctrl+l|w+d","hold_ms":..}, '
        'key_down {"key":"w"} / key_up {"key":"w"}, gesture {"kind":"swipe|pinch","direction":"up|down|in|out","fingers":4}, '
        'scroll {"direction":"down","modifiers":"ctrl"}, clipboard {"action":"get|set","text":"..."}, '
        'watch_screen {"mode":"change|settle|frames","timeout_ms":4000}, '
        'listen {"duration_ms":5000,"language":"pt","source":"system"}, '
        'run_batch {"steps":[{"tool":"click","arguments":{..}}, ..],"auto_snapshot_id":true}. '
        'Toda ação aceita "screenshot_after": "window" (preferido no KDE) ou true.'
    ),
    'parameters': {
        'type': 'OBJECT',
        'properties': {
            'ferramenta': {'type': 'STRING', 'description': 'Nome da ferramenta (ex.: screenshot, click, type_text)'},
            'argumentos': {'type': 'STRING', 'description': 'Argumentos em JSON (ex.: {"x": 100, "y": 200})'},
        },
        'required': ['ferramenta'],
    },
}

SWITCH_OFF = {
    'name': 'desligar_minerva',
    'description': (
        'Encerra a conversa na hora: a Minerva some e volta a esperar o nome (chamá-la de novo é imediato). '
        'Use quando o Mestre pedir para a Minerva desligar, encerrar, encerre-se, desativar, dormir, parar de ouvir ou se despedir.'
    ),
    'parameters': {'type': 'OBJECT', 'properties': {}},
}

ASK_MINERVA = {
    'name': 'ask_minerva',
    'description': (
        'Encaminha o pedido ao cérebro completo da Minerva (memória, agenda, e-mails, arquivos, '
        'tarefas, pesquisa aprofundada e outras ferramentas). Use quando o pedido não for uma ação simples.'
    ),
    'parameters': {
        'type': 'OBJECT',
        'properties': {'request': {'type': 'STRING', 'description': 'O pedido do Mestre, completo e claro'}},
        'required': ['request'],
    },
}


_ANNOUNCED = re.compile(r'\b(cliqu|clican|clicar|digit|escrev|apert|selecion|abrind|vou )', re.I)
_SCREEN_ASK = re.compile(
    r'\b(tela|janelas?|olh[ae]|olhar|v[eê] (o que|a|o|se|qual|quant)|l[eê] (o|a|pra|para)|ler |'
    r'aparec|mostrando|em foco|aberto|abertas?|na minha frente|o que tem)', re.I)
_SCREEN = {'ver_tela', 'clicar', 'digitar', 'apertar_tecla', 'rolar', 'janelas', 'ampliar'}
def _window_request(args, speech):
    """Preserva número e referência nos pedidos curtos de organização por voz."""
    params = dict(args)
    text = ' '.join(actions.norm(speech).replace('.', ' ').split())
    if params.get('action') in ('arrange', 'tile_layout') and not any(
        params.get(key) for key in ('apps', 'assignments', 'layout_tree')
    ):
        if (re.search(r'\b(divid\w*|separ\w*|part\w*|metades)\b', text)
                and re.search(r'\b(duas|dois|2|meio|metades)\b', text)
                and not re.search(r'\b(permanente|meta t|super t|editor|layout|grade|linhas|horizontal)\b', text)
                and params.get('preset') in (None, '', 'halves', 'columns', 'master_stack')):
            params.update(action='arrange', preset='halves', count=2)
    if params.get('action') == 'snap' and re.fullmatch(
        r'(?:(?:agora|por favor|minerva) )*(?:coloque|coloca|mova|move|jogue|joga|ponha|bote|bota|manda|mande|encaixe|encaixa) '
        r'(?:ela|ele|essa janela|esta janela|a janela)(?: (?:para|pra|na|a|no|do|o|lado))* '
        r'(?:direita|esquerda|direito|esquerdo)(?: por favor)?', text
    ):
        params['app'] = 'current'
        params['position'] = 'right' if 'direit' in text else 'left'
    return params


_PARALLEL_TOOLS = {
    'open_app', 'close_app', 'open_url', 'open_web_search',
    'list_open_apps', 'media', 'volume', 'get_datetime',
    'desktop_widgets', 'desktop_weather', 'wallpaper_music', 'ai_agents_status',
    'kwin_windows', 'kde_settings', 'kde_menu', 'whatsapp_zapzap', 'minerva_memory',
}


def _friendly_names(a: dict) -> str:
    raw = a.get('names')
    if isinstance(raw, list) and raw:
        items = [str(x).strip() for x in raw if str(x).strip()]
        if len(items) == 1:
            return items[0]
        if len(items) > 1:
            return ', '.join(items[:-1]) + ' e ' + items[-1]
    return str(a.get('name') or '').strip()


def friendly(name: str, a: dict, computer=None) -> str:
    """O que ela está fazendo, em português simples, para o orbe mostrar."""
    def q(text, n=40):
        text = str(text or '').strip()
        return f'“{text[:n]}…”' if len(text) > n else f'“{text}”'
    if name == 'open_app':
        return f'Abrindo {_friendly_names(a) or "o aplicativo"}'
    if name == 'close_app':
        return f'Fechando {_friendly_names(a) or "o aplicativo"}'
    if name == 'list_open_apps':
        return 'Consultando aplicativos' if (a.get('query') or a.get('refresh')) else 'Vendo aplicativos abertos'
    if name == 'open_url':
        return 'Abrindo o site'
    if name == 'open_web_search':
        return f'Pesquisando {q(a.get("query"))}'
    if name in ('media', 'volume'):
        return 'Ajustando o som'
    if name == 'get_datetime':
        return 'Vendo as horas'
    if name == 'run_command':
        return 'Fazendo isso no sistema'
    if name == 'lock_screen':
        return 'Bloqueando a tela'
    if name == 'plasma_script':
        return 'Mexendo na área de trabalho'
    if name == 'desktop_widgets':
        act = str(a.get('action') or '').strip().lower()
        return 'Vendo widgets da área de trabalho' if act in ('status', 'list_plasma') else 'Ajustando widgets da área de trabalho'
    if name == 'wallpaper_music':
        act = str(a.get('action') or '').strip().lower()
        if act in ('status', 'list'):
            return 'Vendo a música'
        if act in ('play', 'play_track', 'play_playlist', 'next_playlist', 'previous_playlist'):
            return 'Trocando a playlist' if 'playlist' in act else 'Tocando música'
        if act in ('queue_next', 'queue_add', 'queue_clear'):
            return 'Organizando a fila de músicas'
        if act == 'seek':
            return 'Avançando na música'
        if act in ('favorite', 'unfavorite'):
            return 'Atualizando favoritas'
        if act == 'sleep_fade':
            return 'Diminuindo a música aos poucos'
        return 'Ajustando a música'
    if name == 'ai_agents_status':
        return f'Vendo o agente {a["agent"]}' if a.get('agent') else 'Vendo os agentes de IA'
    if name == 'desktop_weather':
        act = str(a.get('action') or 'status').strip().lower()
        if act == 'set_provider':
            return 'Trocando provedor do clima'
        if act == 'set_city':
            return 'Trocando cidade do clima'
        if act == 'refresh':
            return 'Atualizando previsão do tempo'
        return 'Vendo a previsão do tempo'
    if name == 'abrir_local':
        return f"Abrindo em {a.get('app')}"
    if name == 'rotina':
        return {'undo':'Restaurando posições anteriores','save':'Salvando rotina',
                'list':'Consultando rotinas'}.get(a.get('action'), 'Organizando o ambiente')
    if name == 'kwin_windows':
        act = str(a.get('action') or 'list_windows').strip().lower()
        if act in ('tile_layout', 'tiling', 'layout', 'super_t', 'arrange', 'organizar'):
            return 'Organizando janelas na tela'
        if act in ('snap', 'swap', 'encaixar', 'trocar'):
            return 'Ajustando posição das janelas'
        if act in ('desktops', 'virtual_desktops', 'areas'):
            return 'Alternando áreas de trabalho'
        if act == 'workspace_action':
            return 'Controlando o workspace do KWin'
        if act in ('get_tiling', 'list_windows'):
            return 'Consultando layout das janelas'
        return 'Ajustando janela'
    if name == 'kde_settings':
        dom = str(a.get('domain') or '').strip().lower()
        act = str(a.get('action') or 'status').strip().lower()
        if act in ('brightness', 'brilho'):
            return 'Ajustando brilho da tela'
        if dom in ('night_light', 'luz_noturna'):
            return 'Ajustando luz noturna'
        if dom in ('appearance', 'aparencia', 'tema'):
            return 'Ajustando tema do KDE Plasma'
        if dom in ('display', 'monitor'):
            return 'Configurando monitores'
        if dom in ('power', 'energia'):
            return 'Ajustando perfil de energia'
        if dom in ('panels', 'painel', 'dock'):
            return 'Ajustando painel do Plasma'
        if dom in ('connectivity', 'wifi', 'bluetooth', 'audio'):
            return 'Ajustando conectividade e áudio'
        if dom in ('notifications', 'notificacoes', 'dnd'):
            return 'Configurando notificações do Plasma'
        if dom in ('session', 'sessao', 'autostart', 'atividades'):
            return 'Configurando sessão e início automático'
        if dom in ('system', 'sistema'):
            return 'Consultando/configurando o sistema'
        return 'Configurando o KDE Plasma'
    if name == 'kde_menu':
        act = str(a.get('action') or 'categories').strip().lower()
        if act in ('launch', 'abrir'):
            return f'Abrindo {a.get("app") or "app"} pelo menu'
        if act in ('open_menu', 'toggle_menu', 'menu'):
            return 'Abrindo menu do KDE'
        if act == 'krunner':
            return 'Abrindo KRunner'
        return 'Consultando menu do KDE'
    if name == 'whatsapp_zapzap':
        act = str(a.get('action') or 'status').strip().lower()
        target = a.get('contact') or a.get('group') or a.get('phone') or 'contato'
        if act in ('peek_messages', 'peek', 'unread', 'notifications'):
            return 'Espiando mensagens no WhatsApp'
        if act in ('read_messages',):
            return f'Lendo mensagens de {target}'
        if act in ('reply_last', 'compose_reply_last'):
            return 'Respondendo última mensagem no WhatsApp'
        if act in ('compose_message', 'send_message', 'enviar_mensagem'):
            return f'Enviando WhatsApp para {target}' if act in ('send_message', 'enviar_mensagem') else f'Preparando WhatsApp para {target}'
        if act in ('open_chat', 'abrir_conversa'):
            return f'Abrindo conversa de {target}'
        if act in ('profile_get', 'profile_set', 'recado'):
            return 'Atualizando perfil/recado no WhatsApp' if act != 'profile_get' else 'Consultando perfil do WhatsApp'
        if act in ('wa_settings', 'app_settings'):
            return 'Ajustando configurações do WhatsApp'
        if act == 'chat_action':
            return f'Organizando conversa de {target}'
        if act == 'sync_contacts':
            return 'Sincronizando contatos do WhatsApp'
        return 'Consultando ZapZap (WhatsApp)'
    if name == 'minerva_memory':
        act = str(a.get('action') or 'status').strip().lower()
        if act in ('remember', 'save', 'salvar', 'lembrar'):
            return 'Salvando na memória persistente'
        if act in ('forget', 'delete', 'apagar', 'esquecer'):
            return 'Atualizando memória persistente'
        if act in ('vault_search', 'obsidian', 'reindex_vault'):
            return 'Pesquisando no Obsidian Vault'
        return 'Consultando memória persistente'
    if name == 'ask_minerva':
        return 'Consultando a memória'
    if name == 'ver_tela':
        return f'Olhando {a["janela"]}' if a.get('janela') else 'Olhando a tela'
    if name == 'clicar':
        el = a.get('elemento')
        label = computer._names.get(int(el)) if computer is not None and el is not None else a.get('texto')
        return f'Clicando em {q(label)}' if label else 'Clicando'
    if name == 'digitar':
        return f'Escrevendo {q(a.get("texto"))}'
    if name == 'ampliar':
        return 'Olhando de perto'
    if name == 'apertar_tecla':
        return f'Apertando {a.get("tecla", "")}'
    if name == 'rolar':
        return 'Rolando a página'
    if name == 'janelas':
        return f'Indo para {a["focar"]}' if a.get('focar') else 'Vendo as janelas abertas'
    if name == 'usar_computador':
        return 'Usando o computador'
    if name == 'desligar_minerva':
        return 'Encerrando'
    return 'Cuidando disso'


def _safe(fn) -> str:
    try:
        return fn()
    except Exception:
        return '(não consegui listar agora)'


def _pcm16(frame: np.ndarray) -> bytes:
    return (np.clip(frame, -1, 1) * 32767).astype('<i2').tobytes()


class BargeInGate:
    """Detector leve de interrupção por voz (barge-in) com proteção adaptativa contra eco acústico."""

    def __init__(self) -> None:
        self.pre_roll: deque[np.ndarray] = deque(maxlen=12)  # ~384 ms
        self.streak = 0
        self.echo_ratio = 0.55
        self.speak_started_at = 0.0

    def reset(self, *, speaking_started: bool = False) -> None:
        self.pre_roll.clear()
        self.streak = 0
        if speaking_started:
            self.speak_started_at = time.monotonic()

    def feed(
        self,
        frame: np.ndarray,
        *,
        mic_rms: float,
        vad_prob: float,
        voice_level: float,
        elapsed_speaking_s: float,
    ) -> list[np.ndarray] | None:
        self.pre_roll.append(frame)
        if elapsed_speaking_s < 0.35:
            if voice_level >= 0.08:
                ratio = min(1.5, mic_rms / max(voice_level, 0.08))
                self.echo_ratio = 0.90 * self.echo_ratio + 0.10 * ratio
            self.streak = 0
            return None
        if voice_level < 0.08:
            is_user = vad_prob >= 0.65 and mic_rms >= 0.012
            need = 5  # ~160 ms
        else:
            thresh = max(0.025, voice_level * self.echo_ratio * 1.45)
            is_user = vad_prob >= 0.72 and mic_rms >= thresh
            need = 6  # ~192 ms
            if not is_user:
                ratio = min(1.5, mic_rms / max(voice_level, 0.08))
                self.echo_ratio = 0.92 * self.echo_ratio + 0.08 * ratio
        if is_user:
            self.streak += 1
            if self.streak >= need:
                captured = list(self.pre_roll)
                self.reset(speaking_started=False)
                return captured
        else:
            self.streak = 0
        return None


class GeminiLive:
    """Uma sessão de conversa contínua. `run()` dura enquanto o Modo Voz estiver ouvindo."""

    def __init__(self, daemon, model: str, voice: str, api_key: str, barge_in: bool, *, player=None) -> None:
        self.d = daemon
        self.model = model if model.startswith('models/') else f'models/{model}'
        self.voice = voice
        self.key = api_key
        self.barge_in = barge_in
        self._player = player
        self.ws = None
        self.out_q: asyncio.Queue | None = None
        self.play_task: asyncio.Task | None = None
        self.speaking = False
        self.turn_t0: float | None = None
        self.user_text = ''
        self.reply_text = ''
        self._finalize: asyncio.TimerHandle | None = None
        self._off_task: asyncio.Task | None = None
        self._tool_task: asyncio.Task | None = None  # ferramenta em andamento (roda fora do laço de leitura)
        self._images: list[str] = []  # capturas da última ferramenta, a anexar na resposta
        self._looked = self._acted = self._nudged = False  # olhou a tela / agiu nela / já foi cobrada
        self._seg = 0  # trecho da fala: muda quando o resultado de uma ferramenta volta ao Gemini
        self._seg_break = False
        self._seg_pending = False
        self._breaks: list[int] = []  # onde, na fala desta resposta, começa cada trecho novo
        self._used_tool = False  # este pedido já chamou ferramenta: a fala seguinte continua a mesma resposta
        self._reply_entry: dict | None = None  # entrada da resposta atual no histórico (cresce no lugar)
        self._user_entry: dict | None = None
        self._responding = False  # já saiu algo (texto, áudio ou ferramenta) neste turno
        self._closing = False
        self._last_user_text = ''
        self._barge_gate = BargeInGate()

    # -- configuração -------------------------------------------------------------------
    def _setup(self) -> dict:
        system = LIVE_SYSTEM + (
            f'\n\nAgora é {actions.now_text()} (relógio do computador do Mestre). '
            'Você não tem relógio próprio: para dizer hora ou data, chame get_datetime; nunca use UTC nem adivinhe.'
            + '\n\nSobre o Mestre:\n' + actions.owner_text()
            + '\n\nAplicativos instalados (Nome [tipo] → comando direto):\n' + _safe(actions.app_inventory)
            + '\n\nRegras para abrir e fechar aplicativos:\n'
            '- Para abrir 1 aplicativo: use open_app(name="Nome"). Para abrir VÁRIOS de uma vez (sem atraso): use '
            'open_app(names=["App 1", "App 2", ...]). Ele já traz para a frente os que estiverem abertos e lança '
            'os outros direto pelo comando exato, em paralelo. Só passe new_window=true se o Mestre pedir janela nova.\n'
            '- Para fechar 1 ou VÁRIOS aplicativos com segurança e sem perda de dados: use close_app(name="App") '
            'ou close_app(names=["App 1", "App 2", ...]) — ele fecha via KWin Wayland respeitando cada janela '
            '(nunca use pkill/killall no run_command para fechar apps). Só use force=true se o Mestre pedir '
            'explicitamente para forçar encerramento ou fechar aplicativo preso na bandeja.\n'
            '- PWAs do Firefox ([PWA Firefox · ...]) são aplicativos independentes com janela própria: sempre abra '
            'com open_app e feche com close_app, nunca como aba do navegador; fechar um PWA não fecha o Firefox nem outros PWAs.\n'
            '- Para saber quais aplicativos estão abertos agora ou procurar apps recém-instalados: use list_open_apps(). '
            'O catálogo atualiza sozinho quando um novo app ou PWA é instalado (inclui apps como Netflix, Plataforma Professor Ferretto, Bitwarden, Outlook, LinkedIn, Claude, ChatGPT, DeepSeek Harness, etc.).'
            + '\n\nWidgets da área de trabalho, Música do Desktop e Painel de Agentes de IA:\n'
            '- Para consultar, ligar, desligar ou configurar widgets e efeitos da área de trabalho do KDE Plasma '
            '(Relógio, Clima, Player de Música, Visualizador, Letras, Equalizador, Pomodoro, Ruído Branco, '
            'Modo Foco/Não Perturbe, Sistema, Painel de Agentes de IA, Chuva, Vinheta, Grão, Luz Reativa, Cor): '
            'use desktop_widgets.\n'
            '- Quando o Mestre pedir para tocar uma música, escolher/alternar playlist (next_playlist/previous_playlist), '
            'colocar na fila, avançar na música, favoritar, fazer fade-out ou controlar a música da área de trabalho: '
            'use sempre wallpaper_music (ele tem controle total em malha fechada sobre a biblioteca local e o player '
            'cambrith_wallpaper, e confirma o que realmente está tocando).\n'
            '- Quando o Mestre perguntar sobre os agentes de IA (Claude, Antigravity, Codex, Minerva, Cursor, '
            'Copilot…), o que cada um está fazendo, ou se algum está usando o computador (Computer Use / '
            'controlando a tela/cursor): use ai_agents_status.\n'
            '- Quando o Mestre perguntar sobre o clima, chuva, temperatura, qualidade do ar, alertas, previsão '
            'ou qual provedor está no widget de clima da área de trabalho (ou pedir para trocar cidade/provedor): '
            'use desktop_weather (ele lê todos os dados dispostos no widget, votos do consenso e o provedor ativo).'
            + '\nUse abrir_local para notas no Obsidian, pastas no Dolphin e arquivos ou projetos no VSCodium. '
            'O título indica o nome exibido, não garante o caminho completo.'
            + '\nPara desfazer a última organização use rotina(action="undo"). Para modo estudo, desenvolvimento, '
            'pesquisa ou arquivos, use rotina(action="run",name="estudo") com o nome solicitado. '
            'Use list para descobrir outras rotinas, save apenas se o usuário pedir para guardar. '
            'Desfazer restaura janelas ainda abertas, não fecha apps nem altera o layout permanente Meta+T.'
            + '\nNunca anuncie sucesso antes do resultado. Só diga que deu erro se a ferramenta retornar '
            'explicitamente "Erro:" ou falha real. Se a ferramenta disser que o aplicativo ou ação foi iniciada, '
            'está carregando ou que o comando foi enviado, confirme de forma natural e curta (ex.: "Abrindo a Netflix, Mestre.") '
            'sem falar em erro e sem repetir a chamada. Para ações visuais, verifique o estado após agir com ver_tela. '
            'Nunca repita cliques ou fechamento às cegas. Para minimizar use kwin_windows '
            'action=window_action, subaction=minimize. Para trocar posições use swap com app e target_app.'
            + '\n\nControle pleno do KDE Plasma e Tiling profissional de janelas (Super+T):\n'
            '- Para organizar, dividir, redimensionar proporcionalmente ou gerenciar janelas e áreas de trabalho '
            'no KWin (igual ao editor Super+T e encaixe Shift+arrastar): use sempre kwin_windows.\n'
            '  • Para dividir a tela em duas sem nomes use action="arrange", preset="halves", count=2. '
            'Para mover ela, esta janela ou a atual use action="snap", app="current" e position="right" ou "left". '
            'Não use ver_tela para confirmar uma geometria já verificada no KWin.\n'
            '  • Para distinguir janelas do mesmo app, use action="list_windows" e copie o kwin-id completo em app ou apps. Para fechar só uma use window_action com subaction="close" e o id. Não fale os códigos em voz alta.\n'
            '  • Para dividir janelas sem mudar o Meta+T use kwin_windows(action="arrange",apps=["A","B"],preset="halves",ratios=[60,40]). Para editar o layout permanente Meta+T use tile_layout.\n'
            '  • Ex.: "divide 60/40" → preset="halves", ratios=[60,40]; "3 janelas: uma principal à esquerda e duas empilhadas à direita" → preset="master_stack"; "grade 2x2" → preset="grid_2x2"; "organiza minhas janelas" → action="arrange"; "troca essas duas de lado" → action="swap"; "manda para o outro monitor" → action="window_action", subaction="move_to_screen"; "sempre no topo" → subaction="keep_above"; "abre o editor Super+T" → action="workspace_action", subaction="tile_editor". Passe open_missing=true se o app citado ainda não estiver aberto.\n'
            '- Para consultar ou alterar QUALQUER configuração do KDE Plasma com aplicação imediata ao vivo: use kde_settings.\n'
            '  • Use os domínios diretos: appearance (tema claro/escuro, cor de destaque, decoração, estilo, cursor, ícones, wallpaper, splash, tema sonoro, fontes), display (brilho, escala, resolução, Hz, monitor principal, rotação, overscan, RGB, HDR, VRR), night_light (Luz Noturna, temperatura K, horários), power (perfil power-saver/balanced/performance, tempos de energia), effects (efeitos e scripts KWin, regras de janela, bordas ativas, Alt+Tab, animações, foco, padding), panels (painéis/dock: altura, posição, auto-ocultar, flutuante, widgets), input (teclado, repetição, NumLock, mouse, canhoto, rolagem, touchpad), connectivity (áudio/microfone/mudo/volume por app, Wi-Fi, VPN, Bluetooth, proxy, KDE Connect, Não Perturbe, bloqueio de tela), shortcuts (componentes/listar/disparar atalhos globais), kcm (listar/buscar/abrir qualquer uma das 89 páginas do System Settings Meta+I), notifications (posição, tempo, tela cheia e DND), session (autostart, restauração, atividades, bloqueio) e system (info, apps padrão, data/hora, região, Baloo, KRunner, acessibilidade, impressoras).\n'
            '  • Para qualquer outro ajuste fino de arquivo *rc ou kdeglobals não listado nos atalhos acima, use kde_settings(domain="config", action="config_get" / "config_set", ...) que lê/grava com kreadconfig6/kwriteconfig6 e recarrega o D-Bus na hora.\n'
            '- Menu do KDE Plasma (tecla Meta / Kickoff) e KRunner: use kde_menu para listar categorias (incluindo as 10 personalizadas), listar apps por categoria, buscar, ver favoritos, listar/executar subações [Desktop Action] de qualquer app, alternar o menu Meta ou abrir o KRunner.\n'
            '- ZapZap / WhatsApp instalado (Conta 1 Business + Conta 2 Pessoal): use sempre whatsapp_zapzap (sem mouse/OCR!). '
            'REGRA DE OURO DE PRIVACIDADE: para ver o que alguém mandou ou checar não lidas, use SEMPRE peek_messages (NUNCA abra a conversa só para ler — assim não visualiza nem tira o não lido!). '
            'Só use read_messages(mark_read=true) quando o usuário pedir explicitamente para abrir e ler o histórico completo. '
            'Você conhece TODOS os contatos das duas contas (KDE Connect + Google Drive + cache real do WhatsApp Web com busca fuzzy para erros de transcrição; use sync_contacts para atualizar). '
            'Pode responder qualquer pessoa — contato salvo, grupo, número avulso não cadastrado, solicitação de mensagem de desconhecido (aceita automaticamente ao enviar) ou quem acabou de mandar (reply_last / contact="ultimo"). '
            'Use chat_action para fixar, silenciar, arquivar, marcar como não lida/lida ou favoritar (ações destrutivas como delete_chat/clear_chat/exit_group exigem confirmação explícita). '
            'Use profile_get/profile_set para ler ou mudar nome, recado (about), bolha ("What\'s happening?" / "Share a thought", field="thought"), descrição ou endereço em qualquer conta. '
            'Use wa_settings (privacidade, conversas, notificações, conta, ferramentas comerciais) e app_settings (tema, som, notificações por conta, zoom, corretor, WebRTC) para configurar tudo. '
            'Se alguma tela rara exigir ação visual (ex.: trocar foto), abra-a com wa_settings(subaction="open") e conclua com usar_computador. '
            'Se houver 2+ contatos/grupos parecidos, pergunte qual antes de enviar. Respeite sempre as diretrizes do WhatsApp/Meta (1 destinatário por pedido explícito, nunca envio em massa).'
            + '\n\nUsar o computador (regras profissionais do computer-use-linux): prefira o caminho direto (open_app, kde_menu, whatsapp_zapzap, kde_settings, open_url, run_command). Para mexer na tela: '
            '1) ver_tela (use janela= para focar, todas_janelas=true para folha numerada sem trocar foco, icones=true para ícones sem rótulo); '
            '2) siga a escada de mira: elemento (acessibilidade) → texto (OCR find_text) → pixels/ampliar (grade); '
            '3) nunca use delivery="background" (um cursor só); use watch_screen em vez de pausas fixas; para sequências determinísticas use run_batch com "steps"; '
            '4) confira o resultado com ver_tela ou screenshot_after="window" (sem piscar o indicador no KDE Wayland). '
            'Só diga que clicou, digitou ou fez algo depois de a ferramenta confirmar ("Cliquei…", "Digitei…"). '
            'Toda pergunta sobre a tela exige um ver_tela novo. Widgets, painéis e papel de parede do Plasma: plasma_script.'
            + '\n\nMemória persistente de longo prazo (Voz + Chat + Dev + Obsidian): '
            'use minerva_memory(action="remember") sempre que o Mestre pedir para lembrar uma preferência/decisão '
            'ou quando algo importante sobre projetos/estudos for decidido; use recall/episodes para resgatar contexto '
            'de sessões anteriores e vault_search para consultar notas do Obsidian (respeitando o isolamento entre '
            'trabalho e pessoal). Suas conversas de voz são sincronizadas automaticamente com o Minerva Chat.'
            + (('\n\n' + _mem_blk) if (_mem_blk := _safe(lambda: __import__('minerva_voice.memory', fromlist=['build_voice_memory_block']).build_voice_memory_block(getattr(self.d, 'active_chat_id', '')))) else '')
            + (('\n\nRegras do dono para Computer Use:\n' + _notes) if (_notes := _safe(lambda: __import__('minerva_voice.computer', fromlist=['owner_notes']).owner_notes())) else '')
        )
        if self.d.brain.briefing:
            system += '\n\nBriefing de hoje (use se for útil):\n' + self.d.brain.briefing[:4000]
        gen: dict = {'responseModalities': ['AUDIO']}
        if self.voice:
            gen['speechConfig'] = {'voiceConfig': {'prebuiltVoiceConfig': {'voiceName': self.voice}}}
        return {
            'setup': {
                'model': self.model,
                'generationConfig': gen,
                'systemInstruction': {'parts': [{'text': system}]},
                'tools': [{'functionDeclarations': [*actions.TOOL_DECLARATIONS, ASK_MINERVA, *SCREEN_TOOLS, COMPUTER, SWITCH_OFF]}],
                'inputAudioTranscription': {},
                'outputAudioTranscription': {},
                # cada olhada na tela soma ~2.700 tokens; contexto grande deixa a voz nativa instável
                # e a resposta lenta: acima de 32 mil, o Gemini descarta o mais antigo até 16 mil
                # (as instruções do sistema ficam sempre)
                'contextWindowCompression': {'triggerTokens': 32000, 'slidingWindow': {'targetTokens': 16000}},
                'realtimeInputConfig': {
                    'automaticActivityDetection': {
                        'endOfSpeechSensitivity': 'END_SENSITIVITY_HIGH',
                        'silenceDurationMs': 450,
                    }
                },
            }
        }

    async def _send(self, msg: dict) -> None:
        if self.ws is not None:
            await self.ws.send(json.dumps(msg))

    async def send_text(self, text: str) -> None:
        self.user_text = text
        self.d.emit({'t':'transcript','role':'user','text':text,'partial':True})
        self.turn_t0 = time.monotonic()
        await self._send({'clientContent': {'turns': [{'role': 'user', 'parts': [{'text': text}]}], 'turnComplete': True}})

    # -- laço principal ----------------------------------------------------------------
    async def _prebuffer(self, mic, buf: deque[np.ndarray]) -> None:
        """Guarda áudio falado durante a abertura do WebSocket e anima o orbe sem esperar."""
        from minerva_voice.audio import analyze

        while True:
            frame = await mic.read()
            if frame is None:
                return
            buf.append(frame)
            if self._closing:
                return
            level, bins = analyze(frame, MIC_RATE)
            self.d.emit({'t': 'level', 'src': 'mic', 'level': level, 'bins': bins})

    async def _serve_ws(self, ws, mic, pre_frames: deque[np.ndarray]) -> None:
        self.ws = ws
        self.d.set_state('listening')
        sender = asyncio.create_task(self._mic_sender(mic, pre_frames))
        try:
            async for raw in ws:
                await self._on_message(json.loads(raw))
        finally:
            await cancel_task(sender, timeout=1.0)
            await cancel_task(self._tool_task, timeout=1.0)
            await self._end_playback(cancel=True)
            self.ws = None

    async def run(self, mic, *, pre_ws=None) -> None:
        import websockets
        from websockets.exceptions import WebSocketException

        t0 = time.monotonic()
        pre_frames: deque[np.ndarray] = deque(maxlen=250)  # ~8 s para não perder nenhuma palavra
        pre_task = asyncio.create_task(self._prebuffer(mic, pre_frames))
        transient = (OSError, TimeoutError, asyncio.TimeoutError, WebSocketException)
        try:
            if pre_ws is not None:
                closed = bool(getattr(pre_ws, 'closed', False)) or getattr(pre_ws, 'close_code', None) is not None
                if not closed:
                    await cancel_task(pre_task, timeout=0.5)
                    self.d.log('info', f'Gemini Live pronto na hora (pré-conectado, {self.model[7:]})')
                    try:
                        await self._serve_ws(pre_ws, mic, pre_frames)
                        return
                    except transient as exc:
                        self.d.log('warn', f'Pré-conexão caiu ({type(exc).__name__}); abrindo outra.')
                    finally:
                        with contextlib.suppress(Exception):
                            await pre_ws.close()
                else:
                    with contextlib.suppress(Exception):
                        await pre_ws.close()
                if pre_task.cancelled() or pre_task.done():
                    pre_task = asyncio.create_task(self._prebuffer(mic, pre_frames))

            for attempt, retry_wait in enumerate((0.5, 1.0, 0.0)):
                connected = False
                try:
                    async with websockets.connect(
                        f'{WS_URL}?key={self.key}', open_timeout=8, max_size=None, ping_interval=20
                    ) as ws:
                        await ws.send(json.dumps(self._setup()))
                        first = json.loads(await asyncio.wait_for(ws.recv(), 10))
                        if 'setupComplete' not in first:
                            raise RuntimeError(f'Gemini Live recusou a sessão: {str(first)[:200]}')
                        connected = True
                        await cancel_task(pre_task, timeout=0.5)
                        self.d.log('info', f'Gemini Live conectado em {int((time.monotonic() - t0) * 1000)} ms ({self.model[7:]})')
                        await self._serve_ws(ws, mic, pre_frames)
                        return
                except transient as exc:
                    self.ws = None
                    if connected or attempt >= 2:
                        raise
                    self.d.log('warn', f'Gemini Live: erro de rede temporário ({type(exc).__name__}); tentando de novo.')
                    await asyncio.sleep(retry_wait)
        finally:
            await cancel_task(pre_task, timeout=0.5)

    async def _send_batch(self, batch: list[np.ndarray]) -> None:
        if not batch:
            return
        data = base64.b64encode(_pcm16(np.concatenate(batch))).decode('ascii')
        batch.clear()
        await self._send({'realtimeInput': {'audio': {'data': data, 'mimeType': f'audio/pcm;rate={MIC_RATE}'}}})

    async def _mic_sender(self, mic, pre_frames: deque[np.ndarray] | None = None) -> None:
        from minerva_voice.audio import analyze

        batch: list[np.ndarray] = []
        if pre_frames:
            while pre_frames:
                batch.append(pre_frames.popleft())
                if len(batch) >= 2:
                    await self._send_batch(batch)
            await self._send_batch(batch)

        while True:
            frame = await mic.read()
            if frame is None:
                if self.ws is None:
                    return
                if getattr(mic, 'reopening', False):
                    mic.reopening = False
                    await mic.stop()
                    await asyncio.sleep(0.05)
                    await mic.start()
                    self.d.emit({'t': 'mic', 'ok': True})
                    if hasattr(mic, 'describe'):
                        self.d.log('info', f'Microfone trocado durante a conversa ({await mic.describe()}).')
                    continue
                self.d.emit({'t': 'mic', 'ok': False})
                self.d.log('warn', 'Microfone desconectado durante a conversa; aguardando reconexão.')
                while self.ws is not None:
                    if hasattr(self.d, '_mic_wake_event'):
                        self.d._mic_wake_event.clear()
                        with contextlib.suppress(asyncio.TimeoutError):
                            await asyncio.wait_for(self.d._mic_wake_event.wait(), timeout=1.5)
                    else:
                        await asyncio.sleep(1.5)
                    if self.ws is None:
                        return
                    if hasattr(mic, 'check_available'):
                        ok, _, desc = await mic.check_available()
                    else:
                        ok, desc = True, 'padrão'
                    if ok:
                        await mic.stop()
                        await mic.start()
                        self.d.emit({'t': 'mic', 'ok': True})
                        self.d.log('info', f'Microfone reconectado durante a conversa ({desc}).')
                        break
                if self.ws is None:
                    return
                continue
            if self._closing:
                return
            level, bins = analyze(frame, MIC_RATE)
            if self.speaking:
                if not self.barge_in:
                    continue  # meia-via: não deixa a própria voz voltar pelo microfone
                mic_rms = float(np.sqrt(np.mean(frame * frame)))
                vad = getattr(self.d, 'vad', None)
                if vad is not None:
                    try:
                        vad_prob = float(vad(frame))
                    except Exception:
                        vad_prob = 0.85 if mic_rms >= 0.025 else 0.0
                else:
                    vad_prob = 0.85 if mic_rms >= 0.025 else 0.0
                v_lvl = float(self.d.current_voice_level()) if hasattr(self.d, 'current_voice_level') else 0.0
                elapsed = max(0.0, time.monotonic() - self._barge_gate.speak_started_at)
                barge_frames = self._barge_gate.feed(
                    frame, mic_rms=mic_rms, vad_prob=vad_prob, voice_level=v_lvl, elapsed_speaking_s=elapsed
                )
                if not barge_frames:
                    continue
                if v_lvl >= 0.08 and mic_rms < max(0.08, v_lvl * 2.2):
                    vp = getattr(getattr(self.d, 'detector', None), 'voiceprint', None)
                    if vp is not None:
                        try:
                            score = await asyncio.to_thread(vp.score, np.concatenate(barge_frames))
                            if score >= vp.accept * 1.35:
                                continue
                        except Exception:
                            pass
                await self._end_playback(cancel=True)
                self.d.log('info', 'Interrompida pela voz do Mestre.')
                self.d.set_state('listening')
                for bf in barge_frames:
                    batch.append(bf)
                    if len(batch) >= 2:
                        await self._send_batch(batch)
                if batch:
                    await self._send_batch(batch)
                continue
            self.d.emit({'t': 'level', 'src': 'mic', 'level': level, 'bins': bins})
            batch.append(frame)
            if len(batch) >= 2:  # ~64 ms por mensagem
                await self._send_batch(batch)

    # -- mensagens do servidor ------------------------------------------------------------
    async def _on_message(self, msg: dict) -> None:
        if 'toolCall' in msg:
            # a ferramenta roda à parte: o resto da fala de antes dela (que ainda pode estar chegando)
            # continua sendo lido e tocado. Antes, uma olhada de 10 s calava a frase no meio.
            calls, prev = msg['toolCall'].get('functionCalls') or [], self._tool_task

            async def run() -> None:
                if prev is not None:
                    me = asyncio.current_task()
                    try:
                        await prev
                    except asyncio.CancelledError:
                        if me is not None and me.cancelling() > 0:
                            raise
                    except Exception:
                        pass
                try:
                    await self._tools(calls)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    if type(exc).__name__.startswith('ConnectionClosed'):
                        self.d.log('debug', f'Sessão fechou durante ferramenta ({type(exc).__name__}).')
                    else:
                        self.d.log('error', f'Ferramenta falhou: {exc!r}')

            self._tool_task = asyncio.create_task(run())
            return
        if 'toolCallCancellation' in msg and self._tool_task is not None:
            self._tool_task.cancel()  # o Mestre interrompeu: a resposta dessa ferramenta não vale mais
            self._tool_task = None
            return
        if 'goAway' in msg:
            self.d.log('warn', 'Gemini Live vai encerrar a sessão em breve (limite de tempo).')
        if (um := msg.get('usageMetadata')) and um.get('totalTokenCount'):
            self.tokens = int(um['totalTokenCount'])  # tamanho do contexto da sessão (diagnóstico)
            self.d.log('debug', f'Contexto da sessão: {self.tokens} tokens')
        sc = msg.get('serverContent')
        if not sc:
            return
        if (tr := sc.get('inputTranscription')) and tr.get('text'):
            if self.turn_t0 is None:
                self.turn_t0 = time.monotonic()
            self._user_chunk(tr['text'])
        if (tr := sc.get('outputTranscription')) and tr.get('text'):
            late = not self._responding and self._finalize is not None and not self.user_text.strip()
            if not late:
                self._begin_reply()
            text = tr['text']
            if self._seg_break:
                # voltou da ferramenta, mas o fim da frase de antes ainda pode estar chegando:
                # o trecho novo começa no primeiro fim de frase daqui em diante
                if not self.reply_text.strip():
                    self._seg_break = False
                elif self.reply_text.rstrip()[-1:] in '.!?…':
                    self._breaks.append(len(self.reply_text))
                    self._seg_break = False
                elif m := re.search(r'[.!?…]', text):
                    self._breaks.append(len(self.reply_text) + m.end())
                    self._seg_break = False
            self.reply_text += text
            self.d.emit({'t': 'reply', 'delta': text, 'seg': self._seg, 'breaks': list(self._breaks)})
            if self._finalize is not None:
                # a transcrição costuma chegar depois do fim do turno: completa a mesma resposta
                self._finalize.cancel()
                self._finalize = asyncio.get_running_loop().call_later(0.8, self._flush_reply)
        if sc.get('interrupted'):
            await self._end_playback(cancel=True)
            self.d.log('info', 'Interrompido.')
            self.d.set_state('listening')
            return
        for part in (sc.get('modelTurn') or {}).get('parts') or []:
            inline = part.get('inlineData') or {}
            if inline.get('data') and str(inline.get('mimeType', '')).startswith('audio/'):
                pcm = np.frombuffer(base64.b64decode(inline['data']), dtype='<i2').astype(np.float32) / 32768.0
                self._queue_audio(pcm)
        if sc.get('turnComplete') or sc.get('generationComplete'):
            if sc.get('turnComplete'):
                await self._finish_turn()

    def _queue_audio(self, pcm: np.ndarray) -> None:
        if self._seg_pending:
            self._seg_pending = False
            self._seg += 1
            self._seg_break = True
            # voltou a falar depois da ferramenta: o uso do computador acabou, o indicador sai já
            asyncio.ensure_future(self.d.computer.release())
        if os.environ.get('MINERVA_AUDIO_DEBUG'):  # diagnóstico: quando cada pedaço chegou
            self._arrivals = getattr(self, '_arrivals', []) + [(time.monotonic(), pcm.size)]
        if self.out_q is None:
            self._begin_reply()
            self.out_q = asyncio.Queue()
            self.play_task = asyncio.create_task(self._play(self.out_q))
        self.out_q.put_nowait(pcm)

    async def _play(self, q: asyncio.Queue) -> None:
        async def chunks():
            while (item := await q.get()) is not None:
                yield item, OUT_RATE

        def started():
            self.speaking = True
            self._barge_gate.reset(speaking_started=True)
            if self.turn_t0 is not None:
                self.d.log('info', f'Primeira fala em {int((time.monotonic() - self.turn_t0) * 1000)} ms (Gemini Live)')
                self.turn_t0 = None
            self.d.set_state('speaking')

        try:
            pl = self._player if self._player is not None else self.d.player
            await pl.play_stream(chunks(), on_start=started)
        finally:
            pl = self._player if self._player is not None else self.d.player
            if (dbg := os.environ.get('MINERVA_AUDIO_DEBUG')) and getattr(self, '_arrivals', None):
                Path(dbg, f'chegadas-{int(time.time())}.json').write_text(json.dumps(self._arrivals))
                self._arrivals = []
            if getattr(pl, 'gap_s', 0) > 0.02 or getattr(pl, 'lag_max', 0) > 0.05:  # só o que dá para ouvir
                self.d.log('info', f'Áudio: {pl.gaps} buracos ({int(pl.gap_s * 1000)} ms), maior atraso do laço {int(pl.lag_max * 1000)} ms')
            self.speaking = False
            self._barge_gate.reset(speaking_started=False)
            if self.d.state == 'speaking':
                self.d.set_state('listening')

    async def _end_playback(self, cancel: bool) -> None:
        q, task = self.out_q, self.play_task
        self.out_q = self.play_task = None
        if q is not None:
            q.put_nowait(None)
        if task is not None:
            if cancel:
                pl = self._player if self._player is not None else self.d.player
                await pl.stop()
                await cancel_task(task, timeout=1.0)
            else:
                await task
        self.speaking = False
        self._barge_gate.reset(speaking_started=False)

    def _user_chunk(self, text: str) -> None:
        """Pedaço da transcrição da fala do Mestre (pode chegar depois que a resposta começou)."""
        if self._responding and self._user_entry is None:
            self._user_entry = {'role':'user','text':''}
            self.d.transcript.append(self._user_entry)
        if self._responding and self._user_entry is not None:
            self._user_entry['text'] = (self._user_entry['text'] + text).strip()
            self._last_user_text = self._user_entry['text']
            self.d.emit({'t': 'transcript', 'role': 'user', 'text': self._user_entry['text'], 'update': True})
            return
        first = not self.user_text.strip()
        self.user_text += text
        if self.user_text.strip():
            self.d.emit({'t': 'transcript', 'role': 'user', 'text': self.user_text.strip(),
                         'update': not first, 'partial': True})
        self._last_user_text = self.user_text.strip()

    def _begin_reply(self) -> None:
        """Primeira saída do turno: fecha a fala do Mestre e começa uma resposta nova."""
        if self._responding:
            return
        self._responding = True
        if not self.user_text.strip() and (self._reply_entry is not None or self.reply_text or self._used_tool):
            # Nada novo do Mestre: é a mesma resposta continuando (ex.: depois de usar uma ferramenta).
            if self._finalize is not None:
                self._finalize.cancel()
                self._finalize = None
            return
        if self._finalize is not None:
            self._finalize.cancel()
            self._flush_reply()
        self._reply_entry, self.reply_text, self._breaks = None, '', []
        text, self.user_text = self.user_text.strip(), ''
        self._last_user_text = text
        self._user_entry = None
        if text:
            self._looked = self._acted = self._nudged = self._used_tool = False  # pedido novo
            self._user_entry = {'role': 'user', 'text': text}
            self.d.transcript.append(self._user_entry)
            self.d.emit({'t': 'transcript', 'role': 'user', 'text': text})
        self.d.emit({'t': 'reply_start'})

    def _schedule_off(self, *, wait_for_reply: bool) -> None:
        self._closing = True
        if self._off_task is None or self._off_task.done():
            self._off_task = asyncio.create_task(self._off_after_reply(wait_for_reply=wait_for_reply))

    async def _finish_turn(self) -> None:
        self._responding = False
        asyncio.ensure_future(self.d.computer.release())  # garantia: nada da Minerva fica na tela
        # deixa o áudio que já chegou terminar de tocar sem travar a leitura do socket
        q, task = self.out_q, self.play_task
        self.out_q = self.play_task = None
        if q is not None:
            q.put_nowait(None)
        asked = (self._user_entry or {}).get('text') or self._last_user_text or self.user_text
        if not self._closing and asked and is_off_command(asked):
            self.d.log('info', f'Pedido de encerramento detectado ("{asked[:50]}"): encerrando.')
            self._schedule_off(wait_for_reply=False)
        if self._finalize is not None:
            self._finalize.cancel()
        self._finalize = asyncio.get_running_loop().call_later(0.8, self._flush_reply)
        if task is None and not self._closing and self.d.state != 'listening':
            self.d.set_state('listening')

    def _flush_reply(self) -> None:
        self._finalize = None
        reply = self.reply_text.strip()
        if not reply:
            return
        if self._reply_entry is None:
            self._reply_entry = {'role': 'assistant', 'text': reply}
            self.d.transcript.append(self._reply_entry)
        else:
            self._reply_entry['text'] = reply
        lead = len(self.reply_text) - len(self.reply_text.lstrip())
        self.d.emit({'t': 'reply_done', 'text': reply, 'breaks': [b - lead for b in self._breaks if b > lead]})
        asked = (self._user_entry or {}).get('text') or self._last_user_text or ''
        if hasattr(self.d, 'record_turn'):
            asyncio.ensure_future(self.d.record_turn(asked, reply))
        if self._closing:
            return
        if asked and is_off_command(asked):
            self.d.log('info', f'Pedido de encerramento detectado ("{asked[:50]}"): encerrando.')
            self._schedule_off(wait_for_reply=False)
            return
        if self._tool_task is not None and not self._tool_task.done():
            return  # a ferramenta ainda está rodando: cobrar agora atropelaria a resposta dela
        if not self._looked and not self._nudged and _SCREEN_ASK.search(asked):
            # pedido sobre a tela respondido sem olhar agora (com uma olhada antiga, ou de cabeça)
            self._nudged = True
            self.d.log('info', 'Pedido sobre a tela sem olhada nova: pedindo para olhar')
            asyncio.ensure_future(self._send({'clientContent': {'turns': [{'role': 'user', 'parts': [{'text': (
                '(Aviso do sistema, não do Mestre: o pedido era sobre a tela, mas você respondeu sem olhar '
                'agora, e a tela muda. Chame ver_tela agora. Se o que vir for diferente do que disse, '
                'corrija em uma frase; se for igual, confirme em uma frase. Nunca invente nomes de janelas.)')}]}],
                'turnComplete': True}}))
        elif self._looked and not self._acted and not self._nudged and _ANNOUNCED.search(reply):
            # anunciou (ou disse que fez) uma ação na tela, mas a vez acabou sem chamar a ferramenta
            self._nudged = True
            self.d.log('info', 'Ação anunciada sem ferramenta: pedindo para executar')
            asyncio.ensure_future(self._send({'clientContent': {'turns': [{'role': 'user', 'parts': [{'text': (
                '(Aviso do sistema, não do Mestre: você só olhou a tela, nenhuma ação foi feita nela. '
                'Chame agora a ferramenta (clicar, digitar…) para concluir o pedido. Não repita o que já disse; '
                'depois diga em uma frase o resultado.)')}]}], 'turnComplete': True}}))

    async def _tools(self, calls: list[dict]) -> None:
        self._begin_reply()
        self._used_tool = True
        responses = []
        if len(calls) > 1 and not any(c.get('name') in ('kwin_windows','kde_settings','volume','media') for c in calls) and all((c.get('name') or '') in _PARALLEL_TOOLS for c in calls):
            labels = [friendly(c.get('name') or '', c.get('args') or {}, self.d.computer) for c in calls]
            self.d.set_state('tool_call', labels[0] if len(labels) == 1 else f'{labels[0]} (+{len(labels) - 1})')
            self.d.log('info', 'Ferramentas em paralelo: ' + ', '.join(c.get('name') or '' for c in calls))
            t = time.monotonic()
            results = await asyncio.gather(*(
                asyncio.to_thread(actions.run_tool, c.get('name') or '', c.get('args') or {})
                for c in calls
            ))
            dt_ms = int((time.monotonic() - t) * 1000)
            for call, result in zip(calls, results):
                name = call.get('name') or ''
                self.d.log('info', f'Ferramenta {name}: {result[:80]} ({dt_ms} ms paralelo)')
                responses.append({'id': call.get('id'), 'name': name, 'response': {'result': result}})
        else:
            for call in calls:
                name, args = call.get('name') or '', call.get('args') or {}
                if name == 'kwin_windows':
                    args = _window_request(args, (self._user_entry or {}).get('text') or self._last_user_text or '')
                    self.d.log('debug', 'KWin: ' + ' '.join(
                        f'{key}={str(args[key])[:32]}' for key in ('action','subaction','preset','count','position')
                        if args.get(key) is not None))
                if name in ('kwin_windows', 'rotina'):
                    # A consulta de estado ao compositor já é uma inspeção atual.
                    self._looked = True
                    self._acted = True
                self.d.set_state('tool_call', friendly(name, args, self.d.computer))
                self.d.log('info', f'Ferramenta: {name}')
                t = time.monotonic()
                if name == 'ask_minerva':
                    result = await self._ask_minerva(str(args.get('request') or ''))
                elif name in _SCREEN:
                    result = await self._screen(name, args)
                    if name in ('ver_tela', 'ampliar', 'janelas'):
                        self._looked = True
                    elif name != 'janelas':
                        self._acted = True
                elif name == 'usar_computador':
                    self._acted = True
                    result = await self._computer(str(args.get('ferramenta') or ''), args.get('argumentos'))
                elif name == 'desligar_minerva':
                    result = 'Encerrando. Diga só "Tá bem, encerrando." e nada mais.'
                    self._schedule_off(wait_for_reply=True)
                else:
                    result = await asyncio.to_thread(actions.run_tool, name, args)
                self.d.log('info', f'Ferramenta {name}: {result[:80]} ({int((time.monotonic() - t) * 1000)} ms)')
                resp = {'id': call.get('id'), 'name': name, 'response': {'result': result}}
                if self._images:
                    resp['parts'] = [{'inlineData': {'mimeType': 'image/jpeg', 'data': d}} for d in self._images]
                    self._images = []
                responses.append(resp)
        # a fala que vier depois disto é outro trecho; o marco é o primeiro áudio novo, porque a
        # transcrição do que ela disse antes da ferramenta pode chegar só agora, atrasada
        for response in responses:
            result = response['response']['result']
            if isinstance(result, str) and result.startswith('Erro:'):
                self.d.emit({'t':'action_error','msg':result[:180]})
                response['response']['error'] = result
                response['response']['result'] = 'Ação não confirmada. Informe o erro ao usuário.'
        self._seg_pending = True
        await self._send({'toolResponse': {'functionResponses': responses}})
        self.d.set_state('thinking')

    async def _screen(self, name: str, a: dict) -> str:
        c = self.d.computer
        if name == 'ver_tela':
            text, images = await c.look(
                str(a.get('janela') or ''),
                full_screen=bool(a.get('tela_inteira')),
                all_windows=bool(a.get('todas_janelas')),
                icons=bool(a.get('icones')),
            )
            if images:
                self._images = [base64.b64encode(images[-1]).decode()]
                text += '\n(A imagem da tela vai anexa a esta resposta.)'
            return text
        if name == 'clicar':
            el = a.get('elemento')
            oc = a.get('ocorrencia')
            return await c.click(
                int(el) if el is not None else None, str(a.get('texto') or ''), a.get('x'), a.get('y'),
                str(a.get('botao') or 'left'), bool(a.get('duplo')), int(oc) if oc else None,
                str(a.get('modificadores') or ''), bool(a.get('hover')),
            )
        if name == 'ampliar':
            text, images = await c.zoom(int(a.get('x') or 0), int(a.get('y') or 0),
                                        int(a.get('largura') or 400), int(a.get('altura') or 250))
            if images:
                self._images = [base64.b64encode(images[-1]).decode()]
            return text
        if name == 'digitar':
            el = a.get('elemento')
            return await c.type(str(a.get('texto') or ''), int(el) if el is not None else None,
                                str(a.get('enviar') or ''), bool(a.get('substituir')))
        if name == 'apertar_tecla':
            return await c.key(str(a.get('tecla') or ''))
        if name == 'rolar':
            return await c.scroll(str(a.get('direcao') or 'down'), float(a.get('paginas') or 1))
        if name == 'janelas':
            return await c.focus(str(a['focar'])) if a.get('focar') else await c.windows()
        return 'Ferramenta desconhecida.'

    async def _computer(self, tool: str, raw) -> str:
        if not tool:
            return 'Diga qual ferramenta usar.'
        try:
            args = raw if isinstance(raw, dict) else json.loads(raw) if raw else {}
        except ValueError:
            return 'Os argumentos precisam ser um JSON válido.'
        text, images = await self.d.computer.call(tool, args)
        if images:  # a imagem vai dentro da resposta da ferramenta (resposta multimodal)
            self._images = [base64.b64encode(images[-1]).decode()]
            text += '\n(A imagem da tela vai anexa a esta resposta: descreva só o que vê nela.)'
        return text

    async def _off_after_reply(self, *, wait_for_reply: bool = True) -> None:
        """Deixa a despedida curta ("Tá bem, encerrando.") tocar e encerra tudo na hora."""
        try:
            if wait_for_reply:
                for _ in range(25):  # até 2,5 s para a despedida começar
                    if self.speaking or self.out_q is not None or (self.play_task is not None and not self.play_task.done()):
                        break
                    await asyncio.sleep(0.1)
            for _ in range(45):  # até 4,5 s para ela acabar
                if not self.speaking and self.out_q is None and (self.play_task is None or self.play_task.done()):
                    break
                await asyncio.sleep(0.1)
            await asyncio.sleep(0.18)  # pequeno fôlego para a última sílaba sair
            await self.d.switch_off()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.d.log('error', f'Falha ao encerrar conversa: {exc!r}')

    async def _ask_minerva(self, request: str) -> str:
        if not request:
            return 'Pedido vazio.'
        text = ''
        try:
            async for ev in self.d.brain.ask(request):
                if ev['type'] == 'delta':
                    text += ev['text']
                elif ev['type'] == 'tool':
                    self.d.set_state('tool_call', ev['name'])
        except Exception as exc:
            return f'O cérebro da Minerva não respondeu ({type(exc).__name__}).'
        return text.strip() or 'Sem resposta.'


async def open_live_session(daemon, settings, timeout: float = 8.0):
    """Pré-abre o WebSocket do Gemini Live e conclui o setup em segundo plano."""
    import websockets

    t0 = time.monotonic()
    live = GeminiLive(daemon, settings.live_model, settings.live_voice, settings.gemini_api_key, settings.live_barge_in)
    ws = await websockets.connect(
        f'{WS_URL}?key={settings.gemini_api_key}', open_timeout=timeout, max_size=None, ping_interval=20
    )
    try:
        await ws.send(json.dumps(live._setup()))
        first = json.loads(await asyncio.wait_for(ws.recv(), timeout))
        if 'setupComplete' not in first:
            raise RuntimeError(f'Gemini Live recusou a pré-conexão: {str(first)[:200]}')
        return ws, int((time.monotonic() - t0) * 1000)
    except BaseException:
        with contextlib.suppress(Exception):
            await ws.close()
        raise


async def run_live(daemon, mic, settings, on_error: Callable[[str], Awaitable[None]], *, pre_ws=None, player=None) -> None:
    """Abre a sessão do Gemini Live e a mantém até ser cancelada."""
    live = GeminiLive(daemon, settings.live_model, settings.live_voice, settings.gemini_api_key, settings.live_barge_in, player=player)
    daemon.live = live
    try:
        await live.run(mic, pre_ws=pre_ws)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        await on_error(f'{type(exc).__name__}: {exc}')
    finally:
        daemon.live = None
