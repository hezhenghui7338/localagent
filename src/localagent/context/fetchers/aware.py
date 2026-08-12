"""Aware episode prefetch for local activity questions."""

from __future__ import annotations

from localagent.context.router import PrefetchRoute, is_listen_query, prefetch_header


def prefetch_aware_context(
    user_message: str,
    *,
    route: PrefetchRoute | None = None,
) -> str:
    """Inject recent Aware episodes (+ listen notes) for local activity questions."""
    parts: list[str] = []
    try:
        from localagent.aware.episode import retrieve_aware_context
    except Exception:
        retrieve_aware_context = None  # type: ignore[assignment]
    if retrieve_aware_context is not None:
        try:
            card = retrieve_aware_context(user_message, limit=10)
        except Exception:
            card = ""
        if (card or "").strip():
            cap = 1600 if "日摘要" in card else 1200
            clipped = card if len(card) <= cap else card[:cap] + "\n…"
            parts.append(clipped)

    # Always try listen notes for listen-shaped questions; also attach lightly otherwise.
    try:
        from localagent.listen.context import format_listen_prefetch

        listen_card = format_listen_prefetch(
            limit=60 if is_listen_query(user_message) else 25
        )
    except Exception:
        listen_card = ""
    if (listen_card or "").strip():
        if is_listen_query(user_message) or not parts:
            parts.insert(0, listen_card.strip())
        else:
            parts.append(listen_card.strip()[:1200])

    if not parts:
        return ""
    body = "\n\n".join(parts)
    cap = 2200 if is_listen_query(user_message) else 1600
    if len(body) > cap:
        body = body[:cap] + "\n…"
    return (
        prefetch_header(
            route,
            "aware",
            strong="[本机感知/语音日记上下文（已预加载；敏感类仅聚合；用户追问听到内容时据笔记回答；无证据勿编造）]",
            soft="[本机感知/语音日记上下文（已预加载，可优先据此回答；不足时可再检索；无证据勿编造）]",
        )
        + "\n"
        + body
    )
