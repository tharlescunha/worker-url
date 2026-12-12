"""
Print por execução em container (fatia 3g do plano).

Em container não há tela do host para capturar. O robô grava o ÚLTIMO quadro dele em ``out/screen.(png|jpg|jpeg|webp)``
(por exemplo, a captura da página do navegador) e o worker o reduz e o envia:

- só o último quadro: o arquivo é sobrescrito pelo robô e nada se acumula;
- o worker nunca abre caminho informado pelo robô: só os nomes fixos acima, dentro de ``out/``, sem symlink;
- limites de bytes e de pixels conferidos ANTES de decodificar a imagem;
- reduzido para JPEG pequeno (meta: 80 KB) e enviado só se mudou (hash do arquivo, no worker).
"""

from __future__ import annotations

import base64
import hashlib
import os
import stat
import threading
from io import BytesIO
from pathlib import Path

from PIL import Image

FRAME_NAMES = ("screen.png", "screen.jpg", "screen.jpeg", "screen.webp")
MAX_FILE_BYTES = 8 * 1024 * 1024
MAX_PIXELS = 20_000_000
MAX_WIDTH = 1280
TARGET_BYTES = 80 * 1024
ALLOWED_FORMATS = {"PNG", "JPEG", "WEBP"}
SEND_INTERVAL_SECONDS = 10


def _find_frame(out_dir: Path) -> Path | None:
    """O arquivo de quadro mais recente entre os nomes permitidos; recusa symlink e o que não for arquivo comum."""
    best: tuple[float, Path] | None = None
    for name in FRAME_NAMES:
        candidate = out_dir / name  # nome fixo: nada que o robô informe vira caminho
        try:
            info = os.lstat(candidate)
        except OSError:
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_size <= 0 or info.st_size > MAX_FILE_BYTES:
            continue  # symlink, pasta, vazio ou grande demais
        if best is None or info.st_mtime > best[0]:
            best = (info.st_mtime, candidate)
    return best[1] if best else None


def read_frame(out_dir: Path) -> tuple[bytes, str] | None:
    """Devolve (jpeg reduzido, hash do arquivo original) ou None se não há quadro válido. Nunca levanta."""
    try:
        path = _find_frame(out_dir)
        if path is None:
            return None
        raw = path.read_bytes()
        if len(raw) > MAX_FILE_BYTES:
            return None
        digest = hashlib.sha256(raw).hexdigest()
        with Image.open(BytesIO(raw)) as image:
            if image.format not in ALLOWED_FORMATS:
                return None
            width, height = image.size
            if width <= 0 or height <= 0 or width * height > MAX_PIXELS:
                return None  # conferido antes de decodificar os pixels
            image = image.convert("RGB")
            if width > MAX_WIDTH:
                image = image.resize((MAX_WIDTH, max(1, int(height * MAX_WIDTH / width))))
            data = b""
            for quality in (70, 55, 40, 30):
                buffer = BytesIO()
                image.save(buffer, format="JPEG", quality=quality, optimize=True)
                data = buffer.getvalue()
                if len(data) <= TARGET_BYTES:
                    break
            return data, digest
    except Exception:  # noqa: BLE001
        return None


class FrameReporter:
    """Envia o último quadro do robô a cada intervalo (só se mudou) e uma última vez ao terminar.

    O quadro vai para o container (``send_container_frame``); a máquina Linux não recebe print por causa disso."""

    def __init__(
        self,
        api,
        out_dir: Path,
        logger=None,
        interval_seconds: float = SEND_INTERVAL_SECONDS,
        container_name: str | None = None,
    ) -> None:
        self.api = api
        self.out_dir = out_dir
        self.logger = logger
        # Com o nome do container o quadro vai para o PRÓPRIO container (vários containers na mesma máquina não se
        # sobrescrevem). Sem nome, segue como print da máquina (comportamento antigo).
        self.container_name = container_name
        self.interval_seconds = interval_seconds
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_hash: str | None = None
        self.sent = 0

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, daemon=True, name="frame-reporter")
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.wait(self.interval_seconds):
            self.send_if_changed()

    def send_if_changed(self) -> bool:
        frame = read_frame(self.out_dir)
        if frame is None:
            return False
        data, digest = frame
        if digest == self._last_hash:
            return False
        try:
            encoded = base64.b64encode(data).decode("ascii")
            if self.container_name:
                self.api.send_container_frame(name=self.container_name, image_base64=encoded, content_type="image/jpeg")
            else:
                self.api.send_screenshot(image_base64=encoded, content_type="image/jpeg")
        except Exception as exc:  # noqa: BLE001
            if self.logger:
                self.logger.warning("Erro ao enviar o quadro do robô: %s", exc)
            return False
        self._last_hash = digest
        self.sent += 1
        return True

    def stop(self, send_final: bool = True) -> None:
        self._stop.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=3)
        if send_final:
            self.send_if_changed()
