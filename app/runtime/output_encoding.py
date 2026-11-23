"""Leitura da saída do robô sem estragar os acentos (nov/2026).

O robô Python escreve o ``logging`` no console do Windows com 1 byte por acento (cp1252), enquanto o worker lê o pipe
como UTF-8. Com ``errors="replace"`` cada acento virava "�" na tela de logs. Agora o pipe é aberto com
``errors="surrogateescape"`` (os bytes inválidos ficam guardados em vez de perdidos) e esta função devolve a linha certa:

- linha UTF-8 válida (por exemplo as do Maestro): volta exatamente igual;
- linha com bytes que não são UTF-8: é lida como cp1252, que é o que o Windows em português usa.

Não mexe no robô nem no ambiente dele: só muda como o worker interpreta os bytes que já recebia.
"""
from __future__ import annotations

# `errors` do Popen do robô: preserva os bytes inválidos para decode_robot_line recuperar.
ROBOT_OUTPUT_ERRORS = "surrogateescape"
FALLBACK_ENCODING = "cp1252"


def decode_robot_line(line: str) -> str:
    """Linha lida do pipe do robô (aberto com ``surrogateescape``) já com os acentos certos. Nunca levanta exceção."""
    try:
        line.encode("utf-8")  # levanta se houver byte inválido guardado
        return line
    except UnicodeEncodeError:
        pass
    try:
        raw = line.encode("utf-8", "surrogateescape")
        return raw.decode(FALLBACK_ENCODING, "replace")
    except Exception:  # noqa: BLE001 (última rede de segurança: nunca derrubar a leitura do robô)
        return line.encode("utf-8", "replace").decode("utf-8", "replace")
