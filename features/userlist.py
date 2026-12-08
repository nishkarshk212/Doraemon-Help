import asyncio
import html
import io
import logging
import time
from typing import Any, Dict, List, Optional, Tuple

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest, Forbidden, RetryAfter
from telegram.ext import CallbackQueryHandler, CommandHandler, ContextTypes

from core.config import OWNER_ID, colored_button
from core.database import COLLECTIONS, get_all_chats, get_collection

logger = logging.getLogger(__name__)

GROUPS_PER_PAGE = 8
USERS_PER_PAGE = 8
GROUPS_CACHE_TTL = 300  # 5 minutes
MEMBERS_CACHE_TTL = 300  # 5 minutes
MAX_TELETHON_PARTICIPANTS = 2000
MAX_LIVE_ENRICH_LOOKUPS = 25


def _profile_url(user_info: Dict[str, Any]) -> str:
    """Return the best Telegram URL to open a user's profile."""
    username = (user_info.get("username") or "").lstrip("@").strip()
    if username:
        return f"https://t.me/{username}"
    return f"tg://user?id={user_info['user_id']}"


def _full_name(user_info: Dict[str, Any]) -> str:
    """Build a clean display name for a user dict."""
    first = (user_info.get("first_name") or "").strip()
    last = (user_info.get("last_name") or "").strip()
    full = f"{first} {last}".strip()
    if full:
        return full
    username = (user_info.get("username") or "").lstrip("@").strip()
    if username:
        return f"@{username}"
    return f"User {user_info['user_id']}"


def _role_icon(user_info: Dict[str, Any]) -> str:
    role = user_info.get("role", "member")
    if role == "creator":
        return "👑"
    if role == "admin":
        return "🛡️"
    if user_info.get("is_bot"):
        return "🤖"
    return "👤"


def _role_label(user_info: Dict[str, Any]) -> str:
    role = user_info.get("role", "member")
    if role == "creator":
        return "Owner"
    if role == "admin":
        return "Admin"
    if user_info.get("is_bot"):
        return "Bot"
    return "Member"


def _merge_user(
    users_map: Dict[int, Dict[str, Any]],
    user_id: int,
    first_name: str = "",
    last_name: str = "",
    username: Optional[str] = None,
    is_bot: bool = False,
    is_premium: bool = False,
    role: str = "member",
    source: str = "",
):
    """Merge extracted user fields into users_map without losing higher-priority info."""
    if not user_id:
        return
    uid = int(user_id)
    role_rank = {"member": 0, "admin": 1, "creator": 2}
    clean_uname = username.lstrip("@").strip() if username else None

    existing = users_map.get(uid)
    if not existing:
        users_map[uid] = {
            "user_id": uid,
            "first_name": (first_name or "").strip(),
            "last_name": (last_name or "").strip(),
            "username": clean_uname,
            "is_bot": bool(is_bot),
            "is_premium": bool(is_premium),
            "role": role if role in role_rank else "member",
            "sources": {source} if source else set(),
        }
        return

    if first_name and not existing["first_name"]:
        existing["first_name"] = first_name.strip()
    elif first_name and source in ("telethon", "bot_api"):
        existing["first_name"] = first_name.strip()

    if last_name and (not existing["last_name"] or source in ("telethon", "bot_api")):
        existing["last_name"] = last_name.strip()

    if clean_uname and (not existing["username"] or source in ("telethon", "bot_api")):
        existing["username"] = clean_uname

    existing["is_bot"] = existing["is_bot"] or bool(is_bot)
    existing["is_premium"] = existing["is_premium"] or bool(is_premium)

    if role_rank.get(role, 0) > role_rank.get(existing["role"], 0):
        existing["role"] = role

    if source:
        existing["sources"].add(source)


def _collect_candidate_group_ids() -> List[int]:
    """Collect unique negative group/supergroup chat IDs from MongoDB."""
    seen = set()
    ids: List[int] = []

    def _add(raw_cid):
        if raw_cid is None or raw_cid == "":
            return
        try:
            cid = int(raw_cid)
        except (TypeError, ValueError):
            return
        if cid < 0 and cid not in seen:
            seen.add(cid)
            ids.append(cid)

    for doc in get_all_chats():
        _add(doc.get("chat_id"))

    for col_key in (COLLECTIONS.get("group_users", "group_users"), COLLECTIONS.get("rankings", "chat_rankings")):
        try:
            col = get_collection(col_key)
            if col is not None:
                for raw_cid in col.distinct("chat_id"):
                    _add(raw_cid)
        except Exception as e:
            logger.debug(f"[USERLIST] Could not scan {col_key} for chat IDs: {e}")

    return ids


async def _fetch_bot_groups(context: ContextTypes.DEFAULT_TYPE, force_refresh: bool = False) -> List[Dict[str, Any]]:
    """Resolve and cache all active groups/supergroups where the bot is added."""
    cache = context.bot_data.get("userlist_groups_cache")
    if not force_refresh and cache and (time.time() - cache.get("ts", 0)) < GROUPS_CACHE_TTL:
        return cache["groups"]

    candidate_ids = _collect_candidate_group_ids()
    if not candidate_ids:
        context.bot_data["userlist_groups_cache"] = {"ts": time.time(), "groups": []}
        return []

    bot_id = context.bot.id
    if not bot_id:
        me = await context.bot.get_me()
        bot_id = me.id

    sem = asyncio.Semaphore(12)

    async def _probe_group(cid: int) -> Optional[Dict[str, Any]]:
        async with sem:
            for attempt in range(2):
                try:
                    chat = await context.bot.get_chat(cid)
                    if chat.type not in ("group", "supergroup"):
                        return None
                    bot_member = await context.bot.get_chat_member(cid, bot_id)
                    if getattr(bot_member, "status", None) in ("left", "kicked"):
                        return None
                    member_count = None
                    try:
                        member_count = await context.bot.get_chat_member_count(cid)
                    except Exception:
                        pass
                    return {
                        "chat_id": chat.id,
                        "title": chat.title or str(chat.id),
                        "username": chat.username,
                        "type": chat.type,
                        "member_count": member_count,
                    }
                except RetryAfter as e:
                    if attempt == 0:
                        await asyncio.sleep(min(e.retry_after + 0.5, 5))
                        continue
                    return None
                except (Forbidden, BadRequest):
                    return None
                except Exception as e:
                    logger.debug(f"[USERLIST] Failed probing chat {cid}: {e}")
                    return None
            return None

    results = await asyncio.gather(*(_probe_group(cid) for cid in candidate_ids))
    groups = [g for g in results if g is not None]
    groups.sort(key=lambda g: (-(g.get("member_count") or 0), (g.get("title") or "").lower()))

    context.bot_data["userlist_groups_cache"] = {"ts": time.time(), "groups": groups}
    return groups


async def _resolve_telethon_entity(tele, chat_id: int, chat_username: Optional[str] = None):
    """Best-effort Telethon entity resolution for a group/supergroup."""
    candidates = [chat_id]
    s_id = str(chat_id)
    if s_id.startswith("-100") and s_id[4:].isdigit():
        candidates.append(int(s_id[4:]))
    if chat_username:
        candidates.append(chat_username.lstrip("@"))

    for target in candidates:
        try:
            return await tele.get_entity(target)
        except Exception:
            continue

    try:
        await tele.get_dialogs(limit=100)
        for target in candidates:
            try:
                return await tele.get_entity(target)
            except Exception:
                continue
    except Exception:
        pass
    return None


async def _extract_group_users(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    force_refresh: bool = False,
) -> Dict[str, Any]:
    """Extract all user info and IDs for a group via Telethon + Bot API + MongoDB."""
    members_cache = context.bot_data.setdefault("userlist_members_cache", {})
    cached = members_cache.get(chat_id)
    if not force_refresh and cached and (time.time() - cached.get("ts", 0)) < MEMBERS_CACHE_TTL:
        return cached

    chat_title = str(chat_id)
    chat_username = None
    member_count = None
    try:
        chat = await context.bot.get_chat(chat_id)
        chat_title = chat.title or str(chat_id)
        chat_username = chat.username
        try:
            member_count = await context.bot.get_chat_member_count(chat_id)
        except Exception:
            pass
    except Exception as e:
        logger.debug(f"[USERLIST] get_chat({chat_id}) failed: {e}")

    users_map: Dict[int, Dict[str, Any]] = {}
    sources_used: List[str] = []

    # 1. Telethon userbot extraction (gets full member list when assistant is in group)
    try:
        import features.voice_chat as voice_chat

        tele = getattr(voice_chat, "telethon_client", None)
        if tele and tele.is_connected():
            entity = await _resolve_telethon_entity(tele, chat_id, chat_username)
            if entity is not None:
                tele_count = 0
                try:
                    from telethon.tl.types import (
                        ChannelParticipantAdmin,
                        ChannelParticipantCreator,
                        ChatParticipantAdmin,
                        ChatParticipantCreator,
                    )
                except Exception:
                    ChannelParticipantAdmin = ChannelParticipantCreator = ChatParticipantAdmin = ChatParticipantCreator = ()

                try:
                    async for p in tele.iter_participants(entity, limit=MAX_TELETHON_PARTICIPANTS):
                        part = getattr(p, "participant", None)
                        role = "member"
                        if isinstance(part, (ChannelParticipantCreator, ChatParticipantCreator)):
                            role = "creator"
                        elif isinstance(part, (ChannelParticipantAdmin, ChatParticipantAdmin)):
                            role = "admin"
                        _merge_user(
                            users_map,
                            user_id=p.id,
                            first_name=getattr(p, "first_name", "") or "",
                            last_name=getattr(p, "last_name", "") or "",
                            username=getattr(p, "username", None),
                            is_bot=bool(getattr(p, "bot", False)),
                            is_premium=bool(getattr(p, "premium", False)),
                            role=role,
                            source="telethon",
                        )
                        tele_count += 1
                    if tele_count > 0:
                        sources_used.append("Assistant")
                except Exception as e:
                    logger.info(f"[USERLIST] Telethon iter_participants skipped for {chat_id}: {e}")
    except Exception as e:
        logger.debug(f"[USERLIST] Telethon check failed for {chat_id}: {e}")

    # 2. Bot API administrators (always available when bot is in group)
    try:
        admins = await context.bot.get_chat_administrators(chat_id)
        for adm in admins:
            u = adm.user
            role = "creator" if adm.status == "creator" else "admin"
            _merge_user(
                users_map,
                user_id=u.id,
                first_name=u.first_name or "",
                last_name=getattr(u, "last_name", "") or "",
                username=u.username,
                is_bot=bool(u.is_bot),
                is_premium=bool(getattr(u, "is_premium", False)),
                role=role,
                source="bot_api",
            )
        if admins:
            sources_used.append("Admins")
    except Exception as e:
        logger.debug(f"[USERLIST] get_chat_administrators({chat_id}) failed: {e}")

    # 3. MongoDB per-group tracked collections
    db_found = False
    try:
        gu_col = get_collection(COLLECTIONS.get("group_users", "group_users"))
        if gu_col is not None:
            for doc in gu_col.find({"chat_id": {"$in": [int(chat_id), str(chat_id)]}}):
                uid = doc.get("user_id")
                if uid:
                    _merge_user(
                        users_map,
                        user_id=uid,
                        first_name=doc.get("first_name", ""),
                        last_name=doc.get("last_name", ""),
                        username=doc.get("username"),
                        is_bot=bool(doc.get("is_bot", False)),
                        source="db",
                    )
                    db_found = True
    except Exception as e:
        logger.debug(f"[USERLIST] group_users query error: {e}")

    try:
        rank_col = get_collection(COLLECTIONS.get("rankings", "chat_rankings"))
        if rank_col is not None:
            for doc in rank_col.find({"chat_id": {"$in": [int(chat_id), str(chat_id)]}}):
                uid = doc.get("user_id")
                if uid:
                    _merge_user(
                        users_map,
                        user_id=uid,
                        first_name=doc.get("first_name", ""),
                        username=doc.get("username"),
                        source="db",
                    )
                    db_found = True
    except Exception as e:
        logger.debug(f"[USERLIST] chat_rankings query error: {e}")

    try:
        msg_col = get_collection("recent_user_messages")
        if msg_col is not None:
            for doc in msg_col.find({"chat_id": {"$in": [int(chat_id), str(chat_id)]}}, {"user_id": 1}):
                uid = doc.get("user_id")
                if uid:
                    _merge_user(users_map, user_id=uid, source="db")
                    db_found = True
    except Exception as e:
        logger.debug(f"[USERLIST] recent_user_messages query error: {e}")

    # Enrich DB-only IDs from global users collection
    missing_profile_ids = [
        uid for uid, info in users_map.items()
        if not info["first_name"] and not info["username"]
    ]
    if missing_profile_ids:
        try:
            users_col = get_collection(COLLECTIONS["users"])
            if users_col is not None:
                for doc in users_col.find({"id": {"$in": missing_profile_ids}}):
                    uid = doc.get("id")
                    if uid in users_map:
                        _merge_user(
                            users_map,
                            user_id=uid,
                            first_name=doc.get("name", ""),
                            username=doc.get("username"),
                            source="db",
                        )
        except Exception as e:
            logger.debug(f"[USERLIST] global users enrichment failed: {e}")

    # Best-effort live lookup for any still-nameless IDs (capped for speed)
    still_missing = [
        uid for uid, info in users_map.items()
        if not info["first_name"] and not info["username"]
    ][:MAX_LIVE_ENRICH_LOOKUPS]
    if still_missing:
        sem = asyncio.Semaphore(5)

        async def _enrich_member(uid: int):
            async with sem:
                try:
                    cm = await context.bot.get_chat_member(chat_id, uid)
                    if cm and cm.user:
                        u = cm.user
                        role = "creator" if cm.status == "creator" else ("admin" if cm.status == "administrator" else "member")
                        _merge_user(
                            users_map,
                            user_id=u.id,
                            first_name=u.first_name or "",
                            last_name=getattr(u, "last_name", "") or "",
                            username=u.username,
                            is_bot=bool(u.is_bot),
                            is_premium=bool(getattr(u, "is_premium", False)),
                            role=role,
                            source="bot_api",
                        )
                except Exception:
                    pass

        await asyncio.gather(*(_enrich_member(uid) for uid in still_missing))

    if db_found:
        sources_used.append("DB")

    # Sort: creator -> admin -> humans -> bots, then name asc
    tier_order = {"creator": 0, "admin": 1, "member": 2}
    sorted_users = sorted(
        users_map.values(),
        key=lambda u: (
            3 if (u.get("is_bot") and u.get("role") == "member") else tier_order.get(u.get("role", "member"), 2),
            _full_name(u).lower(),
            u["user_id"],
        ),
    )

    payload = {
        "ts": time.time(),
        "chat_id": chat_id,
        "title": chat_title,
        "username": chat_username,
        "member_count": member_count,
        "source": " + ".join(sources_used) if sources_used else "Bot API",
        "users": sorted_users,
    }
    members_cache[chat_id] = payload
    return payload


def _render_groups_view(groups: List[Dict[str, Any]], page: int = 0) -> Tuple[str, InlineKeyboardMarkup]:
    """Build text and inline keyboard listing all bot groups."""
    total = len(groups)
    total_pages = max(1, (total + GROUPS_PER_PAGE - 1) // GROUPS_PER_PAGE)
    page = max(0, min(page, total_pages - 1))

    start = page * GROUPS_PER_PAGE
    end = start + GROUPS_PER_PAGE
    page_groups = groups[start:end]

    if total == 0:
        text = (
            "👥 <b>Bot Groups (User List)</b>\n\n"
            "❌ No active groups found where the bot is currently added.\n\n"
            "<i>Use Refresh after adding the bot to a group.</i>"
        )
        kb = InlineKeyboardMarkup([
            [
                InlineKeyboardButton(colored_button("🔄 Refresh", "blue"), callback_data="ul_ref"),
                InlineKeyboardButton(colored_button("❌ Close", "red"), callback_data="ul_close"),
            ]
        ])
        return text, kb

    text = (
        f"👥 <b><u>BOT GROUPS — USER EXTRACTOR</u></b>\n\n"
        f"📊 <b>Total Active Groups:</b> <code>{total}</code>\n"
        f"📄 <b>Page:</b> <code>{page + 1}/{total_pages}</code>\n\n"
        f"<i>👇 Click any group below to extract all user info &amp; IDs:</i>"
    )

    rows = []
    for g in page_groups:
        title = g.get("title") or str(g["chat_id"])
        short_title = title if len(title) <= 28 else f"{title[:25]}..."
        mc = g.get("member_count")
        count_tag = f" ({mc})" if isinstance(mc, int) else ""
        rows.append([
            InlineKeyboardButton(
                colored_button(f"👥 {short_title}{count_tag}", "blue"),
                callback_data=f"ul_grp:{g['chat_id']}:0",
            )
        ])

    if total_pages > 1:
        nav = []
        if page > 0:
            nav.append(InlineKeyboardButton(colored_button("⬅️ Prev", "default"), callback_data=f"ul_list:{page - 1}"))
        nav.append(InlineKeyboardButton(colored_button(f"📄 {page + 1}/{total_pages}", "default"), callback_data="ul_noop"))
        if page < total_pages - 1:
            nav.append(InlineKeyboardButton(colored_button("Next ➡️", "default"), callback_data=f"ul_list:{page + 1}"))
        rows.append(nav)

    rows.append([
        InlineKeyboardButton(colored_button("🔄 Refresh", "green"), callback_data="ul_ref"),
        InlineKeyboardButton(colored_button("❌ Close", "red"), callback_data="ul_close"),
    ])
    return text, InlineKeyboardMarkup(rows)


def _render_group_users_view(
    group_data: Dict[str, Any],
    page: int = 0,
    safe_fallback_tg_links: bool = False,
) -> Tuple[str, InlineKeyboardMarkup]:
    """Build extracted user info text and profile-link inline buttons for a group."""
    chat_id = group_data["chat_id"]
    title = html.escape(group_data.get("title") or str(chat_id))
    users = group_data.get("users", [])
    total = len(users)
    total_pages = max(1, (total + USERS_PER_PAGE - 1) // USERS_PER_PAGE)
    page = max(0, min(page, total_pages - 1))

    mc = group_data.get("member_count")
    mc_str = f" / <code>{mc}</code> total" if isinstance(mc, int) else ""

    if total == 0:
        text = (
            f"👥 <b>{title}</b>\n"
            f"🆔 <b>Chat ID:</b> <code>{chat_id}</code>\n\n"
            "❌ No user records could be extracted from this group yet."
        )
        kb = InlineKeyboardMarkup([
            [
                InlineKeyboardButton(colored_button("🔄 Refresh", "green"), callback_data=f"ul_gref:{chat_id}"),
                InlineKeyboardButton(colored_button("🔙 Back to Groups", "default"), callback_data="ul_list:0"),
            ],
            [InlineKeyboardButton(colored_button("❌ Close", "red"), callback_data="ul_close")],
        ])
        return text, kb

    start = page * USERS_PER_PAGE
    end = start + USERS_PER_PAGE
    page_users = users[start:end]

    lines = [
        f"👥 <b>{title}</b>",
        f"🆔 <b>Chat ID:</b> <code>{chat_id}</code>",
        f"📊 <b>Extracted Users:</b> <code>{total}</code>{mc_str}",
        f"🔌 <b>Source:</b> <i>{html.escape(group_data.get('source', 'Bot API'))}</i>",
        f"📄 <b>Page:</b> <code>{page + 1}/{total_pages}</code>\n",
    ]

    rows = []
    for idx, u in enumerate(page_users, start=start + 1):
        uid = u["user_id"]
        full_name = _full_name(u)
        escaped_name = html.escape(full_name)
        uname = u.get("username")
        uname_str = f"@{html.escape(uname)}" if uname else "<i>No Username</i>"
        url = _profile_url(u)
        icon = _role_icon(u)
        role_lbl = _role_label(u)

        lines.append(
            f"<b>{idx}.</b> {icon} <a href=\"{url}\"><b>{escaped_name}</b></a> <i>({role_lbl})</i>\n"
            f"    🆔 <code>{uid}</code> • 🏷 {uname_str}"
        )

        short_name = full_name if len(full_name) <= 20 else f"{full_name[:17]}..."
        btn_color = "green" if u.get("role") in ("creator", "admin") else ("default" if u.get("is_bot") else "blue")
        btn_text = colored_button(f"{icon} {short_name} ({uid})", btn_color)

        if safe_fallback_tg_links and not uname:
            rows.append([InlineKeyboardButton(btn_text, callback_data=f"ul_usr:{chat_id}:{uid}:{page}")])
        else:
            rows.append([InlineKeyboardButton(btn_text, url=url)])

    lines.append("\n<i>👇 Tap any user button below to open their profile:</i>")

    if total_pages > 1:
        nav = []
        if page > 0:
            nav.append(InlineKeyboardButton(colored_button("⬅️ Prev", "default"), callback_data=f"ul_grp:{chat_id}:{page - 1}"))
        nav.append(InlineKeyboardButton(colored_button(f"📄 {page + 1}/{total_pages}", "default"), callback_data="ul_noop"))
        if page < total_pages - 1:
            nav.append(InlineKeyboardButton(colored_button("Next ➡️", "default"), callback_data=f"ul_grp:{chat_id}:{page + 1}"))
        rows.append(nav)

    rows.append([
        InlineKeyboardButton(colored_button("📥 Export (.txt)", "green"), callback_data=f"ul_exp:{chat_id}"),
        InlineKeyboardButton(colored_button("🔄 Refresh", "blue"), callback_data=f"ul_gref:{chat_id}"),
    ])
    rows.append([
        InlineKeyboardButton(colored_button("🔙 Back to Groups", "default"), callback_data="ul_list:0"),
        InlineKeyboardButton(colored_button("❌ Close", "red"), callback_data="ul_close"),
    ])

    return "\n".join(lines), InlineKeyboardMarkup(rows)


async def _safe_edit_users_view(
    query,
    group_data: Dict[str, Any],
    page: int = 0,
):
    """Edit message with user list, falling back cleanly if tg://user button is privacy-restricted."""
    text, kb = _render_group_users_view(group_data, page=page, safe_fallback_tg_links=False)
    try:
        await query.edit_message_text(
            text=text,
            parse_mode=ParseMode.HTML,
            reply_markup=kb,
            disable_web_page_preview=True,
        )
    except BadRequest as e:
        err = str(e).lower()
        if "message is not modified" in err:
            return
        if "button_user" in err or "privacy" in err or "wrong url" in err or "url" in err:
            text, kb = _render_group_users_view(group_data, page=page, safe_fallback_tg_links=True)
            await query.edit_message_text(
                text=text,
                parse_mode=ParseMode.HTML,
                reply_markup=kb,
                disable_web_page_preview=True,
            )
        else:
            raise


async def userlist_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Owner-only command: show all groups as buttons to extract user info/IDs and open profiles."""
    if not update.effective_user or update.effective_user.id != OWNER_ID:
        if update.message:
            await update.message.reply_text("❌ This command is only available to the bot owner.")
        return

    loading = await update.message.reply_text(
        "🔍 <b>Scanning groups where the bot is added...</b>",
        parse_mode=ParseMode.HTML,
    )
    try:
        groups = await _fetch_bot_groups(context, force_refresh=False)
        text, kb = _render_groups_view(groups, page=0)
        await loading.edit_text(text=text, parse_mode=ParseMode.HTML, reply_markup=kb)
    except Exception as e:
        logger.error(f"[USERLIST] Command error: {e}", exc_info=True)
        await loading.edit_text(f"❌ Error loading group list: <code>{html.escape(str(e))}</code>", parse_mode=ParseMode.HTML)


async def userlist_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle all inline button callbacks for /userlist (owner only)."""
    query = update.callback_query
    if not query:
        return

    if not query.from_user or query.from_user.id != OWNER_ID:
        await query.answer("❌ Only the bot owner can use this panel.", show_alert=True)
        return

    data = query.data or ""

    if data == "ul_noop":
        await query.answer()
        return

    if data == "ul_close":
        await query.answer()
        try:
            await query.message.delete()
        except Exception:
            pass
        return

    if data == "ul_ref":
        await query.answer("Refreshing group list...")
        try:
            await query.edit_message_text("🔄 <b>Refreshing active groups...</b>", parse_mode=ParseMode.HTML)
        except Exception:
            pass
        groups = await _fetch_bot_groups(context, force_refresh=True)
        text, kb = _render_groups_view(groups, page=0)
        await query.edit_message_text(text=text, parse_mode=ParseMode.HTML, reply_markup=kb)
        return

    if data.startswith("ul_list:"):
        await query.answer()
        try:
            page = int(data.split(":")[1])
        except (IndexError, ValueError):
            page = 0
        groups = await _fetch_bot_groups(context, force_refresh=False)
        text, kb = _render_groups_view(groups, page=page)
        try:
            await query.edit_message_text(text=text, parse_mode=ParseMode.HTML, reply_markup=kb)
        except BadRequest as e:
            if "message is not modified" not in str(e).lower():
                raise
        return

    if data.startswith("ul_grp:") or data.startswith("ul_gref:"):
        parts = data.split(":")
        try:
            chat_id = int(parts[1])
            page = int(parts[2]) if len(parts) > 2 else 0
        except (IndexError, ValueError):
            await query.answer("Invalid group selection.", show_alert=True)
            return

        force_refresh = data.startswith("ul_gref:")
        await query.answer("Extracting users..." if force_refresh else "")

        members_cache = context.bot_data.get("userlist_members_cache", {})
        is_cached = (not force_refresh) and (chat_id in members_cache) and (
            (time.time() - members_cache[chat_id].get("ts", 0)) < MEMBERS_CACHE_TTL
        )
        if not is_cached:
            try:
                await query.edit_message_text(
                    f"🔍 <b>Extracting user info &amp; IDs for chat <code>{chat_id}</code>...</b>\n"
                    f"<i>Scanning live members, admins &amp; database records...</i>",
                    parse_mode=ParseMode.HTML,
                )
            except Exception:
                pass

        group_data = await _extract_group_users(context, chat_id, force_refresh=force_refresh)
        await _safe_edit_users_view(query, group_data, page=page)
        return

    if data.startswith("ul_usr:"):
        # Fallback detail card when tg://user?id= URL button is privacy-restricted by Telegram
        parts = data.split(":")
        try:
            chat_id = int(parts[1])
            uid = int(parts[2])
            back_page = int(parts[3]) if len(parts) > 3 else 0
        except (IndexError, ValueError):
            await query.answer("Invalid user data.", show_alert=True)
            return

        await query.answer()
        group_data = await _extract_group_users(context, chat_id, force_refresh=False)
        user_info = next((u for u in group_data.get("users", []) if u["user_id"] == uid), None)
        if not user_info:
            user_info = {"user_id": uid, "first_name": str(uid), "role": "member", "is_bot": False}

        full_name = html.escape(_full_name(user_info))
        uname = user_info.get("username")
        uname_str = f"@{html.escape(uname)}" if uname else "No Username"
        profile_link = _profile_url(user_info)
        text = (
            f"👤 <b><u>EXTRACTED USER PROFILE</u></b>\n\n"
            f"➣ <b>Name:</b> <a href=\"{profile_link}\">{full_name}</a>\n"
            f"➣ <b>User ID:</b> <code>{uid}</code>\n"
            f"➣ <b>Username:</b> {uname_str}\n"
            f"➣ <b>Role:</b> {_role_icon(user_info)} {_role_label(user_info)}\n"
            f"➣ <b>Bot:</b> {'Yes 🤖' if user_info.get('is_bot') else 'No 👤'}\n\n"
            f"<i>Tap the name above to open their Telegram profile.</i>"
        )
        rows = []
        if uname:
            rows.append([InlineKeyboardButton(colored_button("👤 Open Profile", "green"), url=f"https://t.me/{uname}")])
        rows.append([
            InlineKeyboardButton(colored_button("🔙 Back to Users", "default"), callback_data=f"ul_grp:{chat_id}:{back_page}"),
            InlineKeyboardButton(colored_button("❌ Close", "red"), callback_data="ul_close"),
        ])
        await query.edit_message_text(
            text=text,
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(rows),
            disable_web_page_preview=True,
        )
        return

    if data.startswith("ul_exp:"):
        try:
            chat_id = int(data.split(":")[1])
        except (IndexError, ValueError):
            await query.answer("Invalid group.", show_alert=True)
            return

        group_data = await _extract_group_users(context, chat_id, force_refresh=False)
        users = group_data.get("users", [])
        if not users:
            await query.answer("No users to export.", show_alert=True)
            return

        await query.answer(f"Exporting {len(users)} users...")
        buf = [
            f"Group: {group_data.get('title', chat_id)} ({chat_id})",
            f"Total Extracted Users: {len(users)}",
            f"Source: {group_data.get('source', 'Bot API')}",
            "=" * 70,
        ]
        for idx, u in enumerate(users, 1):
            uname = f"@{u['username']}" if u.get("username") else "N/A"
            buf.append(
                f"{idx}. ID: {u['user_id']} | Name: {_full_name(u)} | "
                f"Username: {uname} | Role: {_role_label(u)} | Profile: {_profile_url(u)}"
            )

        bio = io.BytesIO("\n".join(buf).encode("utf-8"))
        bio.name = f"userlist_{chat_id}.txt"
        await context.bot.send_document(
            chat_id=query.message.chat_id,
            document=bio,
            filename=bio.name,
            caption=f"📥 <b>Extracted {len(users)} users</b> from <b>{html.escape(str(group_data.get('title', chat_id)))}</b>",
            parse_mode=ParseMode.HTML,
        )


def get_userlist_handlers():
    """Return /userlist command and callback handlers."""
    return [
        CommandHandler("userlist", userlist_command),
        CallbackQueryHandler(userlist_callback, pattern="^ul_"),
    ]
