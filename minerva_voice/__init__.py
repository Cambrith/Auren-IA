"""Pipeline de voz sob demanda da Minerva (Modo Voz).

Só existe enquanto a rota /voice está aberta: captura no PipeWire (parecord),
silero-vad, STT (Groq ou faster-whisper local), OpenJarvis e TTS (Kokoro local
ou HTTP). Fala com o backend por um socket Unix (linhas JSON).
"""
