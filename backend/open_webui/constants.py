from __future__ import annotations

import errno
from enum import Enum

_ERRNO_MESSAGES = {
    errno.ENAMETOOLONG: 'O nome do arquivo é muito longo.',
    errno.ENOSPC: 'O servidor está sem espaço de armazenamento.',
    errno.EDQUOT: 'A cota de armazenamento do servidor foi excedida.',
    errno.EACCES: 'O armazenamento do servidor não permite gravação.',
    errno.EPERM: 'O armazenamento do servidor não permite gravação.',
    errno.EROFS: 'O armazenamento do servidor não permite gravação.',
}


def _error_message(err='', fallback='') -> str:
    if not err:
        return 'Algo deu errado :/'
    if isinstance(err, OSError) and err.errno in _ERRNO_MESSAGES:
        return f'[ERROR: {_ERRNO_MESSAGES[err.errno]}]'
    if isinstance(err, Exception):
        return f'[ERROR: {fallback}]' if fallback else 'Something went wrong :/'
    return f'[ERROR: {err}]'


class MESSAGES(str, Enum):
    DEFAULT = lambda msg='': f'{msg if msg else ""}'
    MODEL_ADDED = lambda model='': f"O modelo '{model}' foi adicionado com sucesso."
    MODEL_DELETED = lambda model='': f"O modelo '{model}' foi excluído com sucesso."


class WEBHOOK_MESSAGES(str, Enum):
    DEFAULT = lambda msg='': f'{msg if msg else ""}'
    USER_SIGNUP = lambda username='': f'Novo usuário cadastrado: {username}' if username else 'Novo usuário cadastrado'


class ERROR_MESSAGES(str, Enum):
    def __str__(self) -> str:
        return super().__str__()

    DEFAULT = _error_message
    ENV_VAR_NOT_FOUND = 'Variável de ambiente obrigatória não encontrada. Encerrando agora.'
    CREATE_USER_ERROR = 'Ops! Algo deu errado ao criar sua conta. Tente novamente mais tarde. Se o problema continuar, entre em contato com o suporte.'
    DELETE_USER_ERROR = 'Ops! Algo deu errado ao tentar excluir o usuário. Tente novamente.'
    EMAIL_MISMATCH = 'Ops! Este e-mail não corresponde ao e-mail cadastrado no seu provedor. Verifique o e-mail e tente novamente.'
    EMAIL_TAKEN = 'Ops! Este e-mail já está cadastrado. Entre com a sua conta existente ou escolha outro e-mail.'
    USERNAME_TAKEN = 'Ops! Este nome de usuário já está em uso. Escolha outro nome de usuário.'
    PASSWORD_TOO_LONG = (
        'Ops! A senha digitada é muito longa. Use uma senha com menos de 72 bytes.'
    )
    COMMAND_TAKEN = 'Ops! Este comando já está cadastrado. Escolha outro texto de comando.'
    FILE_EXISTS = 'Ops! Este arquivo já está cadastrado. Escolha outro arquivo.'

    ID_TAKEN = 'Ops! Este ID já está cadastrado. Escolha outro ID.'
    MODEL_ID_TAKEN = 'Ops! Este ID de modelo já está cadastrado. Escolha outro ID de modelo.'
    NAME_TAG_TAKEN = 'Ops! Esta etiqueta já está cadastrada. Escolha outro nome de etiqueta.'
    MODEL_ID_TOO_LONG = 'O ID do modelo é muito longo. Use um ID com menos de 256 caracteres.'

    INVALID_TOKEN = 'Sua sessão expirou ou o token é inválido. Entre novamente.'
    INVALID_CRED = 'O e-mail ou a senha informados estão incorretos. Verifique se há erros de digitação e tente entrar novamente.'
    OAUTH_LOGIN_FAILED = 'A entrada com o seu provedor de identidade falhou. Entre em contato com o administrador.'
    INVALID_EMAIL_FORMAT = "O formato do e-mail digitado é inválido. Confira e use um endereço válido (por exemplo, seunome@exemplo.com)."
    INCORRECT_PASSWORD = 'A senha informada está incorreta. Verifique se há erros de digitação e tente novamente.'
    INVALID_TRUSTED_HEADER = (
        'Seu provedor não enviou um cabeçalho confiável. Entre em contato com o administrador.'
    )

    EXISTING_USERS = "Não é possível desativar a autenticação porque já existem usuários. Para desativar WEBUI_AUTH, a interface não pode ter nenhum usuário e deve ser uma instalação nova."

    UNAUTHORIZED = '401 Não autorizado'
    ACCESS_PROHIBITED = (
        'Você não tem permissão para acessar este recurso. Entre em contato com o administrador.'
    )
    ACTION_PROHIBITED = 'A ação solicitada foi restringida como medida de segurança.'

    FILE_NOT_SENT = 'FILE_NOT_SENT'
    FILE_NOT_SUPPORTED = "Ops! O formato do arquivo que você está tentando enviar não é compatível. Envie um arquivo em um formato compatível e tente novamente."

    NOT_FOUND = "Não encontramos o que você procura :/"
    USER_NOT_FOUND = "Não encontramos o que você procura :/"
    API_KEY_NOT_FOUND = "Ops! A chave de API está ausente. Informe uma chave de API válida para usar este recurso."
    API_KEY_NOT_ALLOWED = 'O uso de chave de API não está ativado neste ambiente.'

    MALICIOUS = 'Atividade incomum detectada. Tente novamente em alguns minutos.'

    PANDOC_NOT_INSTALLED = 'O Pandoc não está instalado no servidor. Entre em contato com o administrador.'
    INCORRECT_FORMAT = lambda err='': f'Formato inválido. Use o formato correto{err}'
    RATE_LIMIT_EXCEEDED = 'Limite de requisições da API excedido'

    MODEL_NOT_FOUND = lambda name='': f"O modelo '{name}' não foi encontrado"
    OPENAI_NOT_FOUND = lambda name='': 'A API da OpenAI não foi encontrada'
    OLLAMA_NOT_FOUND = 'A interface não conseguiu se conectar ao Ollama'
    CREATE_API_KEY_ERROR = 'Ops! Algo deu errado ao criar sua chave de API. Tente novamente mais tarde. Se o problema continuar, entre em contato com o suporte.'
    API_KEY_CREATION_NOT_ALLOWED = 'A criação de chave de API não é permitida neste ambiente.'

    EMPTY_CONTENT = 'O conteúdo informado está vazio. Certifique-se de que há texto ou dados antes de continuar.'

    DB_NOT_SQLITE = 'Este recurso só está disponível em bancos de dados SQLite.'

    INVALID_URL = 'A URL informada é inválida. Confira e tente novamente.'

    COMPRESSED_RESPONSE = 'O servidor respondeu com uma resposta compactada, que não é aceita.'

    WEB_SEARCH_ERROR = 'Algo deu errado durante a pesquisa na web.'

    OLLAMA_API_DISABLED = 'A API do Ollama está desativada. Ative-a para usar este recurso.'

    FILE_TOO_LARGE = lambda size='': (
        f"Ops! O arquivo que você está tentando enviar é grande demais. Envie um arquivo menor que {size}."
    )

    DUPLICATE_CONTENT = 'Conteúdo duplicado detectado. Informe um conteúdo único para continuar.'
    FILE_NOT_PROCESSED = (
        'O conteúdo extraído não está disponível para este arquivo. Certifique-se de que o arquivo foi processado antes de continuar.'
    )

    INVALID_PASSWORD = lambda err='': err if err else 'A senha não atende aos critérios de validação exigidos.'

    AUTOMATION_LIMIT_EXCEEDED = lambda size='': f'Limite de automações atingido ({size})'
    AUTOMATION_TOO_FREQUENT = lambda interval='': f'Agendamento frequente demais. O intervalo mínimo é de {interval} segundos.'
    AUTOMATION_INVALID_RRULE = lambda err='': f'RRULE inválida: {err}'
    AUTOMATION_NO_FUTURE_RUNS = 'A RRULE não tem ocorrências futuras'
    AUTOMATION_COUNT_REQUIRES_DTSTART = (
        'Uma RRULE com COUNT exige uma linha DTSTART explícita para ancorar a janela de ocorrências'
    )
    CALENDAR_RRULE_TOO_FREQUENT = 'Eventos recorrentes não podem se repetir com mais frequência que diariamente'

    FEATURE_DISABLED = lambda name='': f'{name} está desativado'
    INPUT_TOO_LONG = lambda size='': f'O texto enviado excede o tamanho máximo de {size}'
    # LICENSE covers this Open WebUI error identifier.
    # Do not alter, remove, obscure, or replace it except as LICENSE permits:
    # https://docs.openwebui.com/license.
    SERVER_CONNECTION_ERROR = 'Open WebUI: Server Connection Error'
    REQUIRED_FIELD_EMPTY = lambda name='': f'O campo obrigatório {name} está vazio'
    OAUTH_NOT_CONFIGURED = lambda name='': f"O provedor '{name}' não está configurado"


class TASKS(str, Enum):
    def __str__(self) -> str:
        return super().__str__()

    DEFAULT = lambda task='': f'{task if task else "generation"}'
    TITLE_GENERATION = 'title_generation'
    FOLLOW_UP_GENERATION = 'follow_up_generation'
    TAGS_GENERATION = 'tags_generation'
    EMOJI_GENERATION = 'emoji_generation'
    QUERY_GENERATION = 'query_generation'
    IMAGE_PROMPT_GENERATION = 'image_prompt_generation'
    AUTOCOMPLETE_GENERATION = 'autocomplete_generation'
    FUNCTION_CALLING = 'function_calling'
    MOA_RESPONSE_GENERATION = 'moa_response_generation'
