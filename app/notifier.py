from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from app.models import TargetResult


MAX_RESULTS_PER_SECTION = 15
MAX_MARKDOWN_BYTES = 18_000
NOTIFY_TIMEZONE = timezone(timedelta(hours=8), name="Asia/Shanghai")


async def send_dingtalk_notification(
    webhook: str,
    secret: str,
    task_id: str,
    dry_run: bool,
    results: list[TargetResult],
    screenshots: list[Path],
) -> None:
    title, markdown = build_dingtalk_markdown(task_id, dry_run, results, screenshots)
    payload = {
        "msgtype": "markdown",
        "markdown": {"title": title, "text": markdown},
        "at": {"isAtAll": False},
    }
    await asyncio.to_thread(_post_json, _signed_webhook_url(webhook, secret), payload)


def build_dingtalk_markdown(
    task_id: str,
    dry_run: bool,
    results: list[TargetResult],
    screenshots: list[Path],
    finished_at: datetime | None = None,
) -> tuple[str, str]:
    successes = [result for result in results if result.status == "success"]
    failures = [result for result in results if result.status == "failed"]
    status = "全部成功" if not failures else "存在失败"
    mode = "检查模式（未发送消息）" if dry_run else "正式发送"
    finished = (finished_at or datetime.now(timezone.utc)).astimezone(NOTIFY_TIMEZONE).strftime("%Y-%m-%d %H:%M:%S %z")
    title = f"抖音自动发送：{status}"
    lines = [
        f"### {title}",
        "",
        f"> **任务**：{_markdown_text(task_id, limit=100)}  ",
        f"> **模式**：{mode}  ",
        f"> **完成时间**：{finished}  ",
        f"> **结果**：成功 {len(successes)} 人，失败 {len(failures)} 人",
        "",
        f"#### 成功名单（{len(successes)}）",
    ]
    if successes:
        for index, result in enumerate(successes[:MAX_RESULTS_PER_SECTION], 1):
            detail = "验证通过" if dry_run else f"已发送 {result.sent} 条"
            lines.append(f"{index}. **{_markdown_text(result.target, limit=100)}** - {detail}")
        if len(successes) > MAX_RESULTS_PER_SECTION:
            lines.append(f"- 其余 {len(successes) - MAX_RESULTS_PER_SECTION} 人已省略")
    else:
        lines.append("无")

    lines.extend(["", f"#### 失败名单（{len(failures)}）"])
    if failures:
        for index, result in enumerate(failures[:MAX_RESULTS_PER_SECTION], 1):
            error = _markdown_text(result.error or "未知错误", limit=300)
            sent = f"，已发送 {result.sent} 条" if result.sent else ""
            lines.append(f"{index}. **{_markdown_text(result.target, limit=100)}**{sent}")
            lines.append(f"   - 原因：{error}")
        if len(failures) > MAX_RESULTS_PER_SECTION:
            lines.append(f"- 其余 {len(failures) - MAX_RESULTS_PER_SECTION} 人已省略")
    else:
        lines.append("无")

    if screenshots:
        lines.extend(["", "#### 失败截图"])
        lines.extend(f"- `{_markdown_text(path.name, limit=100)}`" for path in screenshots[:MAX_RESULTS_PER_SECTION])
        run_url = _github_run_url()
        if run_url:
            lines.extend(
                [
                    "",
                    f"[打开本次 GitHub Actions 运行并下载截图]({run_url})",
                    "",
                    "> 截图将在任务结束后出现在该次运行底部的 Artifacts 中。",
                ]
            )

    return title, _truncate_utf8("\n".join(lines), MAX_MARKDOWN_BYTES)


def _signed_webhook_url(webhook: str, secret: str, timestamp_ms: int | None = None) -> str:
    timestamp = timestamp_ms if timestamp_ms is not None else int(time.time() * 1000)
    string_to_sign = f"{timestamp}\n{secret}".encode("utf-8")
    signature = base64.b64encode(hmac.new(secret.encode("utf-8"), string_to_sign, hashlib.sha256).digest()).decode()
    parsed = urlsplit(webhook)
    query = parse_qsl(parsed.query, keep_blank_values=True)
    query.extend((('timestamp', str(timestamp)), ('sign', signature)))
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(query), parsed.fragment))


def _post_json(url: str, payload: dict) -> None:
    """发送 JSON POST 请求，兼容 DingTalk 和 Telegram API 响应格式。"""
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = Request(
        url,
        data=data,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    try:
        with urlopen(request, timeout=15) as response:
            body = response.read().decode("utf-8")
    except HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code}: {body[:500]}")
    result = json.loads(body)
    # 兼容 DingTalk (errcode) 和 Telegram (ok) 两种响应格式
    errcode = result.get("errcode", 0)
    if errcode != 0:
        raise RuntimeError(f"钉钉机器人返回错误: {result.get('errmsg', body[:500])}")
    if result.get("ok") is False:
        raise RuntimeError(f"Telegram API 返回错误: {result.get('description', body[:500])}")


def _github_run_url() -> str | None:
    server = os.getenv("GITHUB_SERVER_URL")
    repository = os.getenv("GITHUB_REPOSITORY")
    run_id = os.getenv("GITHUB_RUN_ID")
    if not server or not repository or not run_id:
        return None
    return f"{server.rstrip('/')}/{repository}/actions/runs/{run_id}"


def _markdown_text(value: str, limit: int | None = None) -> str:
    text = " ".join(value.splitlines()).strip()
    if limit is not None and len(text) > limit:
        text = f"{text[:limit - 3]}..."
    for character in ("\\", "`", "*", "_", "[", "]", "#", ">", "|"):
        text = text.replace(character, f"\\{character}")
    return text


def _truncate_utf8(text: str, max_bytes: int) -> str:
    if len(text.encode("utf-8")) <= max_bytes:
        return text
    suffix = "\n\n> 通知内容过长，部分内容已省略。"
    available = max_bytes - len(suffix.encode("utf-8"))
    low, high = 0, len(text)
    while low < high:
        middle = (low + high + 1) // 2
        if len(text[:middle].encode("utf-8")) <= available:
            low = middle
        else:
            high = middle - 1
    return f"{text[:low]}{suffix}"


MAX_TG_MESSAGE_LENGTH = 4096


async def send_test_telegram_notification(bot_token: str, chat_id: str) -> None:
    """发送一条测试消息到 Telegram，验证配置是否正确。"""
    payload = {
        "chat_id": chat_id,
        "text": (
            "<b>✅ Telegram 通知配置测试</b>\n\n"
            "如果你收到这条消息，说明 TG Bot 通知配置正常！\n"
            "<b>抖音自动发送任务</b> 将在执行后发送通知到本会话。"
        ),
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    await asyncio.to_thread(_post_json, url, payload)


async def send_telegram_notification(
    bot_token: str,
    chat_id: str,
    task_id: str,
    dry_run: bool,
    results: list[TargetResult],
    screenshots: list[Path],
) -> None:
    """发送 Telegram Bot 通知，包含执行结果和 Cookie 失效检测。"""
    text = _build_telegram_message(task_id, dry_run, results, screenshots)
    payload = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    await asyncio.to_thread(_post_json, url, payload)


def _build_telegram_message(
    task_id: str,
    dry_run: bool,
    results: list[TargetResult],
    screenshots: list[Path],
    finished_at: datetime | None = None,
) -> str:
    successes = [r for r in results if r.status == "success"]
    failures = [r for r in results if r.status == "failed"]
    has_cookie_error = _detect_cookie_error(failures)

    if has_cookie_error:
        header_icon = "🔴"
        status_label = "Cookie 失效"
    elif failures:
        header_icon = "⚠️"
        status_label = "存在失败"
    else:
        header_icon = "✅"
        status_label = "全部成功"

    mode = "检查模式（未发送消息）" if dry_run else "正式发送"
    finished = (finished_at or datetime.now(timezone.utc)).astimezone(NOTIFY_TIMEZONE).strftime("%Y-%m-%d %H:%M:%S %z")
    lines = [
        f"<b>{header_icon} 抖音自动发送：{status_label}</b>",
        "",
        f"任务：{_tg_escape(task_id, limit=100)}",
        f"模式：{mode}",
        f"完成时间：{finished}",
        f"结果：成功 {len(successes)} 人，失败 {len(failures)} 人",
    ]

    if has_cookie_error:
        lines.extend([
            "",
            "<b>⚠️ Cookie 已失效，请及时更新！</b>",
            "部分账号因登录状态失效无法继续执行，请登录抖音重新导出 Cookie 并更新配置。",
        ])

    lines.extend(["", f"<b>成功名单（{len(successes)}）</b>"])
    if successes:
        for index, r in enumerate(successes[:MAX_RESULTS_PER_SECTION], 1):
            detail = "验证通过" if dry_run else f"已发送 {r.sent} 条"
            lines.append(f"{index}. <b>{_tg_escape(r.target, limit=100)}</b> - {detail}")
        if len(successes) > MAX_RESULTS_PER_SECTION:
            lines.append(f"- 其余 {len(successes) - MAX_RESULTS_PER_SECTION} 人已省略")
    else:
        lines.append("无")

    lines.extend(["", f"<b>失败名单（{len(failures)}）</b>"])
    if failures:
        for index, r in enumerate(failures[:MAX_RESULTS_PER_SECTION], 1):
            error = _tg_escape(r.error or "未知错误", limit=300)
            sent = f"，已发送 {r.sent} 条" if r.sent else ""
            lines.append(f"{index}. <b>{_tg_escape(r.target, limit=100)}</b>{sent}")
            lines.append(f"   └ 原因：{error}")
        if len(failures) > MAX_RESULTS_PER_SECTION:
            lines.append(f"- 其余 {len(failures) - MAX_RESULTS_PER_SECTION} 人已省略")
    else:
        lines.append("无")

    if screenshots:
        lines.extend(["", "<b>失败截图</b>"])
        for path in screenshots[:MAX_RESULTS_PER_SECTION]:
            lines.append(f"- {_tg_escape(path.name, limit=100)}")
        run_url = _github_run_url()
        if run_url:
            lines.extend([
                "",
                f'<a href="{run_url}">打开本次 GitHub Actions 运行并下载截图</a>',
                "",
                "截图将在任务结束后出现在该次运行底部的 Artifacts 中。",
            ])

    return _truncate_utf8("\n".join(lines), MAX_TG_MESSAGE_LENGTH)


def _detect_cookie_error(failures: list[TargetResult]) -> bool:
    """检测失败列表中是否包含 Cookie 失效相关的错误。"""
    cookie_keywords = [
        "登录状态已失效",
        "登录状态失效",
        "安全验证",
        "AuthenticationError",
        "RiskControlError",
        "未检测到抖音私信页面",
    ]
    for result in failures:
        if result.error:
            for keyword in cookie_keywords:
                if keyword in result.error:
                    return True
    return False


def _tg_escape(value: str, limit: int | None = None) -> str:
    """转义 Telegram HTML 保留字符并可选截断。"""
    text = " ".join(value.splitlines()).strip()
    if limit is not None and len(text) > limit:
        text = f"{text[:limit - 3]}..."
    # HTML 实体转义（Telegram 的 HTML 解析模式）
    text = text.replace("&", "&amp;")
    text = text.replace("<", "&lt;")
    text = text.replace(">", "&gt;")
    text = text.replace('"', "&quot;")
    return text
