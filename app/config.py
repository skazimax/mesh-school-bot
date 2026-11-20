"""Explicit environment settings. Secrets are never represented as plain text."""

import os
import ssl
from dataclasses import dataclass
from datetime import time
from decimal import Decimal, InvalidOperation
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
from dotenv import load_dotenv
from pydantic import SecretStr

from app.mesh.auth import USER_AGENT
from app.mesh.exceptions import MeshConfigError


@dataclass(frozen=True)
class Settings:
    auth_file: Path
    database: Path
    timezone: ZoneInfo
    report_time: time
    worker_only: bool
    telegram_token: SecretStr
    allowed_chats: frozenset[int]
    profile_id: str | None = None
    timeout: float = 20
    proxy: str | None = None
    ca_bundle: str | None = None
    telegram_proxy: SecretStr | None = None
    report_chat_id: int | None = None
    five_threshold: Decimal = Decimal("4.50")
    five_weight: int = 1
    report_format: str = "text"
    report_font_path: Path | None = None
    child_chats: frozenset[int] = frozenset()
    parent_ctl_url: str | None = None
    parent_ctl_token: SecretStr | None = None
    parent_ctl_app_url: str | None = None
    parent_ctl_app_parents: frozenset[int] = frozenset()  # empty: TELEGRAM_ALLOWED_CHAT_IDS

    @classmethod
    def load(cls) -> "Settings":
        load_dotenv(".env", override=False)
        token = SecretStr(os.getenv("TELEGRAM_BOT_TOKEN") or "")
        chats = frozenset(
            int(part)
            for part in (os.getenv("TELEGRAM_ALLOWED_CHAT_IDS") or "").replace(",", " ").split()
        )
        worker = (os.getenv("WORKER_ONLY") or "false").lower() == "true"
        report_chat_id = (
            int(os.environ["TELEGRAM_REPORT_CHAT_ID"])
            if os.getenv("TELEGRAM_REPORT_CHAT_ID")
            else None
        )
        if report_chat_id is not None and report_chat_id >= 0:
            raise MeshConfigError("TELEGRAM_REPORT_CHAT_ID должен быть отрицательным ID канала.")
        report_time = time.fromisoformat(os.getenv("DAILY_REPORT_TIME") or "19:00")
        timeout = float(os.getenv("MESH_HTTP_TIMEOUT") or "20")
        report_format = (os.getenv("REPORT_FORMAT") or "text").strip().lower()
        if report_format not in {"text", "image"}:
            raise MeshConfigError("REPORT_FORMAT должен быть text или image.")
        try:
            five_threshold = Decimal(os.getenv("FINAL_FIVE_THRESHOLD") or "4.50")
            five_weight = int(os.getenv("FINAL_FIVE_WEIGHT") or "1")
        except (InvalidOperation, ValueError) as exc:
            raise MeshConfigError(
                "Некорректные FINAL_FIVE_THRESHOLD или FINAL_FIVE_WEIGHT."
            ) from exc
        if not five_threshold.is_finite() or not 1 <= five_threshold < 5 or five_weight <= 0:
            raise MeshConfigError("Порог итоговой 5: от 1 до <5; вес новой оценки: >0.")
        if not 0 < timeout <= 120 or report_time.tzinfo or report_time.second:
            raise MeshConfigError("Некорректные timeout или DAILY_REPORT_TIME (HH:MM).")
        if not worker and (not token.get_secret_value() or not chats):
            raise MeshConfigError(
                "Нужны TELEGRAM_BOT_TOKEN и TELEGRAM_ALLOWED_CHAT_IDS; "
                "либо WORKER_ONLY=true для синхронизации без Telegram."
            )
        if any(chat <= 0 for chat in chats):
            raise MeshConfigError("Первая версия поддерживает только личные Telegram chat ID.")
        child_chats = frozenset(
            int(part)
            for part in (os.getenv("TELEGRAM_CHILD_CHAT_IDS") or "").replace(",", " ").split()
        )
        if any(chat <= 0 for chat in child_chats) or child_chats & chats:
            raise MeshConfigError(
                "TELEGRAM_CHILD_CHAT_IDS: только личные ID, не входящие в TELEGRAM_ALLOWED_CHAT_IDS."
            )
        parent_ctl_url = os.getenv("PARENT_CTL_URL") or None
        parent_ctl_token = os.getenv("PARENT_CTL_TOKEN") or None
        if bool(parent_ctl_url) != bool(parent_ctl_token):
            raise MeshConfigError("Задайте и PARENT_CTL_URL, и PARENT_CTL_TOKEN, либо ни одного.")
        parent_ctl_app_url = os.getenv("PARENT_CTL_APP_URL") or None
        if parent_ctl_app_url and not parent_ctl_app_url.startswith("https://"):
            raise MeshConfigError("PARENT_CTL_APP_URL: Telegram открывает Mini App только по https://.")
        try:
            app_parents = frozenset(
                int(item) for item in (os.getenv("PARENT_CTL_APP_PARENTS") or "").replace(" ", "").split(",") if item
            )
        except ValueError as exc:
            raise MeshConfigError("PARENT_CTL_APP_PARENTS: личные Telegram ID через запятую.") from exc
        if any(chat <= 0 for chat in app_parents):
            raise MeshConfigError("PARENT_CTL_APP_PARENTS: только личные Telegram ID.")
        return cls(
            auth_file=Path(os.getenv("MESH_AUTH_FILE") or ".secrets/auth.json"),
            database=Path(os.getenv("DATABASE_PATH") or "data/bot.db"),
            timezone=ZoneInfo(os.getenv("TZ") or "Europe/Moscow"),
            report_time=report_time,
            worker_only=worker,
            telegram_token=token,
            allowed_chats=chats,
            profile_id=os.getenv("MESH_PROFILE_ID") or None,
            timeout=timeout,
            proxy=os.getenv("MESH_PROXY") or None,
            ca_bundle=os.getenv("MESH_CA_BUNDLE") or None,
            telegram_proxy=SecretStr(os.environ["TELEGRAM_PROXY"])
            if os.getenv("TELEGRAM_PROXY")
            else None,
            report_chat_id=report_chat_id,
            five_threshold=five_threshold,
            five_weight=five_weight,
            report_format=report_format,
            report_font_path=Path(os.environ["REPORT_FONT_PATH"])
            if os.getenv("REPORT_FONT_PATH")
            else None,
            child_chats=child_chats,
            parent_ctl_url=parent_ctl_url,
            parent_ctl_token=SecretStr(parent_ctl_token) if parent_ctl_token else None,
            parent_ctl_app_url=parent_ctl_app_url,
            parent_ctl_app_parents=app_parents,
        )


def http_client(settings: Settings) -> httpx.AsyncClient:
    tls = ssl.create_default_context(cafile=settings.ca_bundle) if settings.ca_bundle else True
    return httpx.AsyncClient(
        timeout=settings.timeout,
        verify=tls,
        proxy=settings.proxy,
        trust_env=False,
        follow_redirects=False,
        headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
    )
