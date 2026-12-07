import asyncio
import io
import os
import re
import time
import uuid
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from telegram import ChatPermissions, InlineKeyboardButton, InlineKeyboardMarkup, InputFile, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    ChatMemberHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    PollAnswerHandler,
    filters,
)

from bot_core.engine import IST, QuizEngine, parse_duration_flexible, parse_ist_time_str
from bot_core.html_builder import build_quiz_html
from bot_core.parser import parse_json_content, parse_quiz_bytes, parse_txt_content, questions_to_json_str, questions_to_txt_str
from bot_core.storage import BotStorage


BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BOSS_PHOTO_PATH = os.path.join(BASE_DIR, "assets", "boss.png")
WELCOME_PHOTO_PATH = os.path.join(BASE_DIR, "assets", "welcome.png")


def _format_duration_human(seconds: Optional[int]) -> str:
    if not seconds or seconds <= 0:
        return "स्थायी (Permanent)"
    if seconds < 60:
        return f"{seconds} सेकंड"
    if seconds < 3600:
        mins = seconds // 60
        rem = seconds % 60
        return f"{mins} मिनट {rem} सेकंड" if rem else f"{mins} मिनट"
    hrs = seconds // 3600
    rem_m = (seconds % 3600) // 60
    return f"{hrs} घंटे {rem_m} मिनट" if rem_m else f"{hrs} घंटे"


def _parse_duration_seconds(arg_str: str) -> Optional[int]:
    s = (arg_str or "").strip().lower()
    if not s:
        return None
    m = re.match(r"^(\d+)\s*([smhd])?$", s)
    if not m:
        return None
    val = int(m.group(1))
    unit = m.group(2) or "m"
    mult = {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit]
    return val * mult


class QuizBotHandlers:
    def __init__(self, storage: BotStorage, engine: QuizEngine):
        self.storage = storage
        self.engine = engine
        self.member_info_tokens: Dict[str, Dict[str, Any]] = {}
        # wiz_id -> wizard state dict (Owner-only)
        self.create_wizards: Dict[str, Dict[str, Any]] = {}
        # owner_id -> active wiz_id awaiting input
        self.owner_active_wiz: Dict[int, str] = {}
        # owner_id -> active /htmlfile session dict (personal DM only)
        self.owner_html_session: Dict[int, Dict[str, Any]] = {}

    def _record_update_user(self, update: Update) -> None:
        chat = update.effective_chat
        user = update.effective_user
        if chat and user and not user.is_bot:
            self.storage.track_member(
                chat_id=chat.id,
                user_id=user.id,
                full_name=user.full_name or f"User {user.id}",
                username=user.username,
            )

    def _has_access(self, update: Update, allow_deep_link: bool = False) -> bool:
        user = update.effective_user
        if not user or user.is_bot:
            return False
        return self.storage.is_admin(user.id)

    async def _is_group_admin_or_bot_admin(self, update: Update) -> bool:
        user = update.effective_user
        chat = update.effective_chat
        if not user or not chat:
            return False
        if self.storage.is_admin(user.id):
            return True
        if chat.type in {"group", "supergroup"}:
            try:
                member = await chat.get_member(user.id)
                return member.status in {"administrator", "creator"}
            except Exception:
                return False
        return False

    async def _resolve_target_user(
        self, update: Update, args: List[str]
    ) -> Optional[Any]:
        msg = update.effective_message
        if msg and msg.reply_to_message and msg.reply_to_message.from_user:
            return msg.reply_to_message.from_user
        if args:
            raw = args[0].strip()
            if raw.isdigit():
                try:
                    m = await update.effective_chat.get_member(int(raw))
                    if m and m.user:
                        return m.user
                except Exception:
                    pass
                return type("SimpleUser", (), {"id": int(raw), "full_name": f"User {raw}", "username": None})()
        return None

    async def _extract_questions_from_reply(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> List[Dict[str, Any]]:
        msg = update.effective_message
        reply = msg.reply_to_message if msg else None
        if not reply or not reply.document:
            return []
        doc = reply.document
        temp_path = os.path.join(self.storage.data_dir, f"tmp_{doc.file_unique_id}_{doc.file_name or 'quiz.txt'}")
        try:
            tg_file = await context.bot.get_file(doc.file_id)
            await tg_file.download_to_drive(custom_path=temp_path)
            with open(temp_path, "rb") as f:
                data = f.read()
            return parse_quiz_bytes(doc.file_name or "quiz.txt", data)
        except Exception:
            return []
        finally:
            try:
                if os.path.exists(temp_path):
                    os.remove(temp_path)
            except Exception:
                pass

    async def cmd_start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._has_access(update, allow_deep_link=True):
            return
        self._record_update_user(update)
        self.storage.cleanup_temp_files(max_age_seconds=60)
        user = update.effective_user
        chat = update.effective_chat
        if context.args and chat and chat.type == "private":
            arg_val = context.args[0].strip()
            parts = arg_val.split("_", 1)
            if len(parts) == 2 and parts[0] in {"onlyq", "test", "quiz", "live", "liveblind"}:
                kind, b_id = parts[0], parts[1]
                bundle = self.engine.get_bundle(b_id)
                if bundle and bundle.get("questions"):
                    qs = bundle["questions"]
                    title = bundle.get("title", "Sanskari MCQ Quiz")
                    src_gid = bundle.get("source_chat_id")
                    b_only_q = bool(bundle.get("only_q_style", kind == "onlyq"))
                    b_blind = bool(bundle.get("blind_mode", kind == "liveblind"))
                    b_timer = bundle.get("timer_sec")
                    b_delay = bundle.get("delay_sec")
                    b_res_t = bundle.get("result_time_str")
                    await self.engine.start_dm_test(
                        context=context,
                        dm_chat_id=chat.id,
                        user_id=user.id if user else 0,
                        user_name=(user.full_name if user else "User"),
                        questions=qs,
                        title=title,
                        result_group_id=src_gid,
                        only_q_style=b_only_q,
                        blind_mode=b_blind,
                        timer_override=b_timer,
                        delay_override=b_delay,
                        result_time_str=b_res_t,
                    )
                    return

        display_name = (user.full_name if user and user.full_name else "सदस्य").strip()
        msg = (
            f"नमस्ते *{display_name}*!\n"
            "Sanskari MCQ Bot है। सभी कमांड्स देखने के लिए /help भेजें।"
        )
        await update.effective_message.reply_text(msg, parse_mode="Markdown")

    async def cmd_create(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        user = update.effective_user
        chat = update.effective_chat
        if not user or not chat or not self.storage.is_owner(user.id):
            return
        self._record_update_user(update)

        wiz_id = uuid.uuid4().hex[:10]
        self.create_wizards[wiz_id] = {
            "owner_id": user.id,
            "source_chat_id": chat.id,
            "step": "await_input_choice",
            "input_type": None,
            "style": "direct",
            "questions": [],
            "delay_sec": float(self.storage.state.get("default_delay", 3.0)),
            "timer_sec": int(self.storage.state.get("timer_seconds", 15)),
            "mode": None,
            "start_when": None,
            "start_dt": None,
            "result_time_str": None,
            "prompt_chat_id": chat.id,
            "prompt_message_id": None,
            "created_at": time.monotonic(),
        }
        self.owner_active_wiz[user.id] = wiz_id

        kb = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("📄 TXT files", callback_data=f"cr_in:txt_file:{wiz_id}"),
                    InlineKeyboardButton("🧾 JSON file", callback_data=f"cr_in:json_file:{wiz_id}"),
                    InlineKeyboardButton("📕 PDF", callback_data=f"cr_in:pdf_file:{wiz_id}"),
                ],
                [
                    InlineKeyboardButton("✍️ txt", callback_data=f"cr_in:txt_raw:{wiz_id}"),
                    InlineKeyboardButton("{ } json", callback_data=f"cr_in:json_raw:{wiz_id}"),
                ],
            ]
        )
        sent = await update.effective_message.reply_text(
            "🛠️ *Sanskari MCQ Bot — नया क्विज़/टेस्ट बिल्डर (/create)*\n"
            "कृपया प्रश्न स्रोत चुनें (बटन केवल Owner के लिए):",
            parse_mode="Markdown",
            reply_markup=kb,
        )
        self.create_wizards[wiz_id]["prompt_message_id"] = sent.message_id

    async def cmd_htmlfile(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        user = update.effective_user
        chat = update.effective_chat
        # Strictly Owner-only and strictly in personal DM (private chat)
        if not user or not chat or not self.storage.is_owner(user.id) or chat.type != "private":
            return
        self._record_update_user(update)

        qs = await self._extract_any_questions(update, context)
        if not qs:
            self.owner_html_session[user.id] = {
                "step": "await_material",
                "questions": [],
                "password_mode": None,
                "password": None,
                "created_at": time.monotonic(),
            }
            await update.effective_message.reply_text(
                "📄 *HTML Quiz Builder (केवल पर्सनल DM)*\n"
                "कृपया अपनी TXT, JSON, PDF फ़ाइल या प्रश्न टेक्स्ट भेजें (या किसी मटेरियल के Reply में `/htmlfile` भेजें):",
                parse_mode="Markdown",
            )
            return

        sess_id = uuid.uuid4().hex[:10]
        self.owner_html_session[user.id] = {
            "sess_id": sess_id,
            "step": "await_pw_choice",
            "questions": qs,
            "password_mode": None,
            "password": None,
            "created_at": time.monotonic(),
        }
        kb = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("🔓 Without Password", callback_data=f"hf_pw:none:{sess_id}"),
                    InlineKeyboardButton("🔐 With Password", callback_data=f"hf_pw:pass:{sess_id}"),
                ]
            ]
        )
        await update.effective_message.reply_text(
            f"✅ `{len(qs)}` प्रश्न तैयार! HTML फ़ाइल किस तरह बनानी है?",
            parse_mode="Markdown",
            reply_markup=kb,
        )

    async def cmd_broadcast(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        user = update.effective_user
        chat = update.effective_chat
        # Strictly Owner-only in personal DM
        if not user or not chat or not self.storage.is_owner(user.id) or chat.type != "private":
            return
        self._record_update_user(update)
        text = " ".join(context.args or []).strip()
        if not text and update.effective_message and update.effective_message.reply_to_message:
            rt = update.effective_message.reply_to_message
            text = (rt.text or rt.caption or "").strip()
        if not text:
            await update.effective_message.reply_text(
                "📢 कृपया ब्रॉडकास्ट संदेश लिखें, जैसे:\n`/broadcast आपका संदेश यहाँ`",
                parse_mode="Markdown",
            )
            return

        targets = self.storage.get_known_chats()
        sent_ok = 0
        failed = 0
        for cid in targets:
            try:
                await context.bot.send_message(chat_id=cid, text=text)
                sent_ok += 1
            except Exception:
                failed += 1
            await asyncio.sleep(0.05)

        await update.effective_message.reply_text(
            f"📣 ब्रॉडकास्ट पूरा हुआ!\n• सफल: `{sent_ok}`\n• असफल: `{failed}`",
            parse_mode="Markdown",
        )

    async def _run_html_generation_with_progress(
        self, context: ContextTypes.DEFAULT_TYPE, chat_id: int, owner_id: int, sess: Dict[str, Any]
    ) -> None:
        qs = sess.get("questions") or []
        pw = sess.get("password")
        status_msg = await context.bot.send_message(
            chat_id=chat_id,
            text="⚙️ HTML फ़ाइल बनाई जा रही है...\n• पूरा: `0%` | बाक़ी: `100%` | अनुमानित समय: `3s`",
            parse_mode="Markdown",
        )
        stages = [
            (25, 75, "2s"),
            (60, 40, "1s"),
            (90, 10, "<1s"),
        ]
        for done_p, rem_p, eta_s in stages:
            await asyncio.sleep(0.5)
            try:
                await status_msg.edit_text(
                    f"⚙️ HTML फ़ाइल बनाई जा रही है...\n• पूरा: `{done_p}%` | बाक़ी: `{rem_p}%` | अनुमानित समय: `{eta_s}`",
                    parse_mode="Markdown",
                )
            except Exception:
                pass

        html_str = build_quiz_html(
            questions=qs,
            title="Mr. Sanskari Quiz Test",
            duration_seconds=max(60, len(qs) * 20),
            password=pw,
        )
        raw_bytes = html_str.encode("utf-8")
        temp_html = os.path.join(self.storage.data_dir, f"quiz_{uuid.uuid4().hex[:10]}.html")
        try:
            with open(temp_html, "wb") as f:
                f.write(raw_bytes)
            bio = io.BytesIO(raw_bytes)
            bio.name = "sanskari_quiz_test.html"
            cap = (
                f"✅ *HTML Quiz फ़ाइल तैयार ({len(qs)} प्रश्न)*\n"
                + (f"🔐 पासवर्ड: `{pw}` (खोलते समय डालना होगा)" if pw else "🔓 बिना पासवर्ड (सीधे खुलेगा)")
            )
            await context.bot.send_document(
                chat_id=chat_id,
                document=InputFile(bio),
                caption=cap,
                parse_mode="Markdown",
            )
        finally:
            try:
                if os.path.exists(temp_html):
                    os.remove(temp_html)
            except Exception:
                pass
            try:
                await status_msg.delete()
            except Exception:
                pass
            self.owner_html_session.pop(owner_id, None)
            self.storage.cleanup_temp_files(max_age_seconds=30)

    async def cmd_help(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._has_access(update):
            return
        self._record_update_user(update)
        user = update.effective_user
        uid = user.id if user else 0
        is_owner = self.storage.is_owner(uid)
        is_admin = self.storage.is_admin(uid)
        role_label = "ओनर (Owner)" if is_owner else ("एडमिन (Admin)" if is_admin else "सदस्य (Member)")

        common_cmds = (
            "📌 *सामान्य कमांड्स:*\n"
            "/start - बॉट शुरू करें\n"
            "/help - अपनी भूमिका के अनुसार कमांड्स देखें\n"
            "/boss - Boss और सहायता DM संपर्क देखें\n"
            "/members - सदस्यों की क्लिक करने योग्य सूची देखें\n"
            "/myscore - अपना स्कोर और ग़लत प्रश्न देखें\n"
            "/wrongonly - ग़लत प्रश्नों का अभ्यास देखें\n"
            "/id - अपनी या रिप्लाई यूज़र की ID देखें\n"
            "/leaderboard - लीडरबोर्ड देखें\n"
            "/test - पर्सनल DM में टेस्ट शुरू करें (फ़ाइल के Reply में)"
        )

        admin_cmds = (
            "\n\n⚙️ *क्विज़ और शेड्यूल कमांड्स:*\n"
            "/quiz - सामान्य क्विज़ तुरंत शुरू करें (फ़ाइल के Reply में)\n"
            "/livequiz - लाइव क्विज़ तुरंत शुरू करें (फ़ाइल के Reply में)\n"
            "/onlyquestion - प्रश्न + 2×2 ग्रिड या डायरेक्ट पोल क्विज़ चुनें\n"
            "/timequiz - /quiz का स्टार्ट टाइम सेट करें\n"
            "/timelivequiz - /livequiz का स्टार्ट टाइम सेट करें\n"
            "/timetest - /test का स्टार्ट टाइम सेट करें\n"
            "/result - रिज़ल्ट का समय सेट करें (जैसे 3:15pm या 1:12am)\n"
            "/schedules - सक्रिय शेड्यूल देखें\n"
            "/canceltime - शेड्यूल रद्द करें\n"
            "/delay - सामान्य डिले सेट करें (जैसे 12 या 30s या 1m)\n"
            "/quizdelay - /quiz के लिए डिले सेट करें\n"
            "/livequizdelay - /livequiz के लिए डिले सेट करें\n"
            "/testdelay - /test के लिए डिले सेट करें\n"
            "/timer - टाइमर सेट करें (जैसे 15 या 30s या 1m)\n"
            "/shuffle - प्रश्न शफ़ल ऑन/ऑफ़ करें\n"
            "/target - टारगेट चैट सेट करें\n"
            "/neg - नेगेटिव मार्किंग सेट करें\n"
            "/pause - क्विज़/टेस्ट रोकें\n"
            "/resume - रुका क्विज़/टेस्ट चलाएँ\n"
            "/skip - अगला प्रश्न तुरंत लाएँ\n"
            "/stop - क्विज़/टेस्ट रोककर रिज़ल्ट निकालें\n"
            "/delquiz - क्विज़ मैसेज हटाएँ\n"
            "/status - बॉट की स्थिति देखें\n"
            "/restart - सेशन रिफ़्रेश करें\n"
            "/setsavechannel - प्राइवेट चैनल ID सेट करें\n"
            "/save - फ़ाइल प्राइवेट चैनल में सेव करें व चैट से हटाएँ\n"
            "/qzplay - सेव क्विज़ नंबर चलाएँ\n"
            "/folderdelete - सेव क्विज़ हटाएँ\n"
            "/subfolder - सेव क्विज़ सूची देखें\n"
            "\n🛡️ *ग्रुप मॉडरेशन कमांड्स:*\n"
            "/mute - यूज़र को तय समय के लिए म्यूट करें\n"
            "/unmute - यूज़र को अनम्यूट करें\n"
            "/ban - यूज़र को बैन करें\n"
            "/kick - यूज़र को ग्रुप से निकालें\n"
            "/lockall - ग्रुप में मैसेज भेजना बंद करें\n"
            "/unlockall - ग्रुप में मैसेज भेजना चालू करें\n"
            "/welcome - ग्रुप का वेलकम मैसेज सेट करें\n"
            "/chat - बॉट से मैसेज भेजें (कमांड डिलीट)\n"
            "/reply - बॉट से रिप्लाई भेजें (कमांड डिलीट)"
        )

        owner_cmds = (
            "\n\n👑 *ओनर कमांड्स:*\n"
            "/create - इंटरैक्टिव क्विज़/लाइव/टेस्ट बिल्डर\n"
            "/admin - किसी के Reply में एडमिन बनाएँ\n"
            "/removeadmin - किसी के Reply में एडमिन हटाएँ"
        )

        text = f"🛡️ *भूमिका:* {role_label}\n\n{common_cmds}"
        if is_admin:
            text += admin_cmds
        if is_owner:
            text += owner_cmds

        await update.effective_message.reply_text(text, parse_mode="Markdown")

    async def cmd_boss(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._has_access(update):
            return
        self._record_update_user(update)
        caption = (
            "Boss :- Sanskari Suraj\n"
            "Insta username :- @isurajsethh\n"
            "Telegram username :- @isurajsethh\n\n"
            "किसी भी प्रकार की समस्या, शिकायत या मदद के लिए यहाँ DM करें @Sanskari_DM_Bot"
        )
        if os.path.exists(BOSS_PHOTO_PATH) and os.path.getsize(BOSS_PHOTO_PATH) > 0:
            with open(BOSS_PHOTO_PATH, "rb") as photo:
                await update.effective_message.reply_photo(photo=photo, caption=caption)
        else:
            await update.effective_message.reply_text(caption)

    def _render_members_page(
        self, chat_id: int, page: int = 0
    ) -> tuple[str, Optional[InlineKeyboardMarkup]]:
        members = self.storage.get_chat_members(chat_id)
        if not members:
            return "इस चैट में अभी किसी सदस्य का रिकॉर्ड नहीं मिला है।", None

        page_size = 5
        total_pages = max(1, (len(members) + page_size - 1) // page_size)
        page = max(0, min(page, total_pages - 1))
        start = page * page_size
        chunk = members[start : start + page_size]

        if len(self.member_info_tokens) > 500:
            self.member_info_tokens.clear()

        lines: List[str] = [
            f"👥 *सदस्यों की सूची (पेज {page + 1}/{total_pages}) — किसी नाम पर क्लिक करें:*"
        ]
        rows: List[List[InlineKeyboardButton]] = []
        for offset, m in enumerate(chunk, start=start + 1):
            m_id = int(m.get("id", 0))
            m_name = str(m.get("name") or f"User {m_id}").strip()
            m_uname = m.get("username")
            token = uuid.uuid4().hex[:10]
            self.member_info_tokens[token] = {
                "name": m_name,
                "username": f"@{m_uname}" if m_uname else "कोई username नहीं",
                "id": str(m_id),
            }
            lines.append(f"{offset}. [{m_name}](tg://user?id={m_id})")
            rows.append([InlineKeyboardButton(text=f"👤 {m_name}", callback_data=f"m_info:{token}")])

        nav_row: List[InlineKeyboardButton] = []
        if page > 0:
            nav_row.append(
                InlineKeyboardButton(text="⬅️ पिछला 5", callback_data=f"m_page:{chat_id}:{page - 1}")
            )
        if page + 1 < total_pages:
            nav_row.append(
                InlineKeyboardButton(text="अगला 5 ➡️", callback_data=f"m_page:{chat_id}:{page + 1}")
            )
        if nav_row:
            rows.append(nav_row)

        return "\n".join(lines), InlineKeyboardMarkup(rows)

    async def cmd_members(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        user = update.effective_user
        chat = update.effective_chat
        if not user or not chat or not self.storage.is_owner(user.id):
            return
        self._record_update_user(update)

        if not self.storage.get_chat_members(chat.id):
            self.storage.track_member(
                chat_id=chat.id,
                user_id=user.id,
                full_name=user.full_name or f"User {user.id}",
                username=user.username,
            )

        text_out, markup = self._render_members_page(chat.id, page=0)
        await update.effective_message.reply_text(
            text_out,
            parse_mode="Markdown",
            reply_markup=markup,
        )

    async def _extract_any_questions(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> List[Dict[str, Any]]:
        msg = update.effective_message
        if not msg:
            return []
        qs = await self._extract_questions_from_reply(update, context)
        if qs:
            return qs
        if msg.reply_to_message and msg.reply_to_message.text:
            qs2 = parse_txt_content(msg.reply_to_message.text)
            if qs2:
                return qs2
        if context.args:
            joined = " ".join(context.args)
            qs3 = parse_txt_content(joined)
            if qs3:
                return qs3
        return []

    async def cmd_tojson(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._has_access(update):
            return
        self._record_update_user(update)
        qs = await self._extract_any_questions(update, context)
        if not qs:
            await update.effective_message.reply_text(
                "कृपया किसी PDF, TXT या प्रश्न टेक्स्ट के Reply में `/tojson` भेजें।",
                parse_mode="Markdown",
            )
            return
        payload = questions_to_json_str(qs).encode("utf-8")
        bio = io.BytesIO(payload)
        bio.name = "converted_quiz.json"
        await update.effective_message.reply_document(
            document=InputFile(bio),
            caption=f"✅ `{len(qs)}` प्रश्न JSON फ़ाइल में बदल दिए गए हैं।",
            parse_mode="Markdown",
        )

    async def cmd_totxt(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._has_access(update):
            return
        self._record_update_user(update)
        qs = await self._extract_any_questions(update, context)
        if not qs:
            await update.effective_message.reply_text(
                "कृपया किसी PDF, JSON या प्रश्न टेक्स्ट के Reply में `/totxt` भेजें।",
                parse_mode="Markdown",
            )
            return
        payload = questions_to_txt_str(qs).encode("utf-8")
        bio = io.BytesIO(payload)
        bio.name = "converted_quiz.txt"
        await update.effective_message.reply_document(
            document=InputFile(bio),
            caption=f"✅ `{len(qs)}` प्रश्न TXT फ़ाइल में बदल दिए गए हैं।",
            parse_mode="Markdown",
        )

    async def cmd_texttoquiz(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._has_access(update):
            return
        self._record_update_user(update)
        qs = await self._extract_any_questions(update, context)
        if not qs:
            await update.effective_message.reply_text(
                "कृपया किसी प्रश्न टेक्स्ट या फ़ाइल के Reply में `/texttoquiz` भेजें।"
            )
            return
        if update.effective_chat.type == "private":
            u = update.effective_user
            await self.engine.start_dm_test(
                context=context,
                dm_chat_id=update.effective_chat.id,
                user_id=u.id if u else 0,
                user_name=(u.full_name if u else "User"),
                questions=qs,
                title="Sanskari MCQ Text To Quiz",
            )
        else:
            await self.engine.start_group_quiz(
                context=context,
                chat_id=update.effective_chat.id,
                questions=qs,
                mode="quiz",
                title="Sanskari MCQ Text To Quiz",
            )

    async def cmd_pointquiz(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._has_access(update):
            return
        self._record_update_user(update)
        if not await self._is_group_admin_or_bot_admin(update):
            await update.effective_message.reply_text("यह कमांड केवल एडमिन या ओनर के लिए है।")
            return
        qs = await self._extract_any_questions(update, context)
        if not qs:
            await update.effective_message.reply_text("कृपया किसी प्रश्न फ़ाइल या टेक्स्ट के Reply में `/pointquiz` भेजें।")
            return
        pts = self.storage.state.get("points_per_correct", 10.0)
        await self.engine.start_group_quiz(
            context=context,
            chat_id=update.effective_chat.id,
            questions=qs,
            mode="points",
            title=f"Sanskari MCQ Point Quiz (+{pts} pts)",
        )

    async def cmd_speedquiz(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._has_access(update):
            return
        self._record_update_user(update)
        if not await self._is_group_admin_or_bot_admin(update):
            await update.effective_message.reply_text("यह कमांड केवल एडमिन या ओनर के लिए है।")
            return
        qs = await self._extract_any_questions(update, context)
        if not qs:
            await update.effective_message.reply_text("कृपया किसी प्रश्न फ़ाइल या टेक्स्ट के Reply में `/speedquiz` भेजें।")
            return
        await self.engine.start_group_quiz(
            context=context,
            chat_id=update.effective_chat.id,
            questions=qs,
            mode="speedquiz",
            title="Sanskari MCQ Speed Quiz",
        )

    async def cmd_setpoints(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self._set_float_setting(update, context, "points_per_correct", "प्रति सही उत्तर पॉइंट्स", 1.0, 1000.0)

    async def cmd_setbonus(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self._set_float_setting(update, context, "speed_bonus_max", "स्पीड बोनस पॉइंट्स", 0.0, 500.0)

    async def cmd_streak(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._has_access(update):
            return
        self._record_update_user(update)
        uid = str(update.effective_user.id)
        streak = int(self.storage.state.get("user_streaks", {}).get(uid, 0))
        await update.effective_message.reply_text(
            f"🔥 आपकी वर्तमान लगातार सही उत्तर स्ट्रीक: *{streak}* प्रश्न",
            parse_mode="Markdown",
        )

    async def cmd_bookmark(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._has_access(update):
            return
        self._record_update_user(update)
        uid = str(update.effective_user.id)
        note = " ".join(context.args or []).strip()
        if not note and update.effective_message.reply_to_message:
            rt = update.effective_message.reply_to_message
            note = rt.text or rt.caption or "सहेजा गया प्रश्न"
        if not note:
            await update.effective_message.reply_text("किसी प्रश्न/संदेश के Reply में `/bookmark` भेजें या `/bookmark नोट` लिखें।", parse_mode="Markdown")
            return
        bm = self.storage.state.setdefault("bookmarks", {}).setdefault(uid, [])
        bm.append(note[:240])
        if len(bm) > 80:
            self.storage.state["bookmarks"][uid] = bm[-80:]
        self.storage.save()
        await update.effective_message.reply_text("🔖 बुकमार्क सेव हो गया है। `/bookmarks` से देखें।", parse_mode="Markdown")

    async def cmd_bookmarks(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._has_access(update):
            return
        self._record_update_user(update)
        uid = str(update.effective_user.id)
        bm = self.storage.state.get("bookmarks", {}).get(uid, [])
        if not bm:
            await update.effective_message.reply_text("आपके कोई बुकमार्क सेव नहीं हैं।")
            return
        lines = ["🔖 *आपके सेव बुकमार्क:*"]
        for i, item in enumerate(bm[-20:], start=1):
            lines.append(f"{i}. {item}")
        await update.effective_message.reply_text("\n".join(lines), parse_mode="Markdown")

    async def cmd_clearbookmarks(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._has_access(update):
            return
        self._record_update_user(update)
        uid = str(update.effective_user.id)
        self.storage.state.setdefault("bookmarks", {}).pop(uid, None)
        self.storage.save()
        await update.effective_message.reply_text("🧹 आपके सभी बुकमार्क हटा दिए गए हैं।")

    async def cmd_resetscore(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._has_access(update):
            return
        self._record_update_user(update)
        uid = str(update.effective_user.id)
        self.storage.state.get("user_scores", {}).pop(uid, None)
        self.storage.state.get("wrong_questions", {}).pop(uid, None)
        self.storage.state.get("leaderboard", {}).pop(uid, None)
        self.storage.save()
        await update.effective_message.reply_text("♻️ आपका स्कोर और ग़लत प्रश्न रिकॉर्ड रीसेट कर दिया गया है।")

    async def cmd_resetlb(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._has_access(update):
            return
        self._record_update_user(update)
        if not await self._is_group_admin_or_bot_admin(update):
            await update.effective_message.reply_text("यह कमांड केवल एडमिन या ओनर के लिए है।")
            return
        self.storage.state["leaderboard"] = {}
        self.storage.save()
        await update.effective_message.reply_text("🏆 लीडरबोर्ड साफ़ कर दिया गया है।")

    async def cmd_top(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._has_access(update):
            return
        self._record_update_user(update)
        lb = self.storage.state.get("leaderboard", {})
        if not lb:
            await update.effective_message.reply_text("अभी कोई स्कोर उपलब्ध नहीं है।")
            return
        ranked = sorted(
            lb.values(),
            key=lambda x: (float(x.get("score", 0)), int(x.get("correct", 0))),
            reverse=True,
        )[:5]
        medals = ["🥇", "🥈", "🥉", "4️⃣", "5️⃣"]
        lines = ["👑 *टॉप 5 खिलाड़ी*"]
        for i, item in enumerate(ranked):
            lines.append(f"{medals[i]} *{item.get('name', 'User')}* — `{item.get('score', 0)}`")
        await update.effective_message.reply_text("\n".join(lines), parse_mode="Markdown")

    async def cmd_accuracy(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._has_access(update):
            return
        self._record_update_user(update)
        uid = str(update.effective_user.id)
        us = self.storage.state.get("user_scores", {}).get(uid)
        if not us or int(us.get("total", 0)) == 0:
            await update.effective_message.reply_text("अभी एक्यूरेसी निकालने के लिए कोई उत्तर दर्ज नहीं है।")
            return
        total = int(us.get("total", 0))
        correct = int(us.get("correct", 0))
        acc = round((correct / total) * 100.0, 2)
        await update.effective_message.reply_text(
            f"🎯 *आपकी एक्यूरेसी रिपोर्ट*\n• कुल प्रयास: `{total}`\n• सही उत्तर: `{correct}`\n• सटीकता: `{acc}%`",
            parse_mode="Markdown",
        )

    async def cmd_exportscore(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._has_access(update):
            return
        self._record_update_user(update)
        u = update.effective_user
        uid = str(u.id)
        us = self.storage.state.get("user_scores", {}).get(uid, {"name": u.full_name, "score": 0, "correct": 0, "wrong": 0, "total": 0})
        streak = self.storage.state.get("user_streaks", {}).get(uid, 0)
        report = (
            f"Sanskari MCQ Bot - Score Report\n"
            f"Name: {us.get('name', u.full_name)}\n"
            f"User ID: {uid}\n"
            f"Score: {us.get('score', 0)}\n"
            f"Correct: {us.get('correct', 0)}\n"
            f"Wrong: {us.get('wrong', 0)}\n"
            f"Total Attempted: {us.get('total', 0)}\n"
            f"Current Streak: {streak}\n"
        ).encode("utf-8")
        bio = io.BytesIO(report)
        bio.name = f"score_{uid}.txt"
        await update.effective_message.reply_document(document=InputFile(bio), caption="📄 आपकी स्कोर रिपोर्ट फ़ाइल तैयार है।")

    async def cmd_ping(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._has_access(update):
            return
        self._record_update_user(update)
        await update.effective_message.reply_text("⚡ Pong! Sanskari MCQ Bot तेज़ व सक्रिय है।")

    async def cmd_id(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._has_access(update):
            return
        self._record_update_user(update)
        msg = update.effective_message
        target_user = (
            msg.reply_to_message.from_user
            if (msg and msg.reply_to_message and msg.reply_to_message.from_user)
            else update.effective_user
        )
        chat = update.effective_chat
        lines = [
            f"👤 उपयोगकर्ता का नाम: {target_user.full_name}",
            f"🆔 उपयोगकर्ता ID: `{target_user.id}`",
            f"💬 चैट ID: `{chat.id}`",
        ]
        if msg and msg.message_thread_id:
            lines.append(f"🧵 टॉपिक ID: `{msg.message_thread_id}`")
        await msg.reply_text("\n".join(lines), parse_mode="Markdown")

    async def cmd_myscore(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._has_access(update):
            return
        self._record_update_user(update)
        uid = str(update.effective_user.id)
        us = self.storage.state.get("user_scores", {}).get(uid)
        wrong_list = self.storage.state.get("wrong_questions", {}).get(uid, [])
        if not us:
            await update.effective_message.reply_text("आपका अभी तक कोई स्कोर दर्ज नहीं है।")
            return
        lines = [
            f"📊 *आपका स्कोर — {us.get('name', 'User')}*",
            f"• कुल अंक: `{us.get('score', 0)}`",
            f"• सही उत्तर: `{us.get('correct', 0)}`",
            f"• ग़लत उत्तर: `{us.get('wrong', 0)}`",
            f"• सहेजे गए ग़लत प्रश्न: `{len(wrong_list)}` (अभ्यास के लिए /wrongonly भेजें)",
        ]
        await update.effective_message.reply_text("\n".join(lines), parse_mode="Markdown")

    async def cmd_wrongonly(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._has_access(update):
            return
        self._record_update_user(update)
        user = update.effective_user
        if not user:
            return
        uid = str(user.id)
        wrong_list = list(self.storage.state.get("wrong_questions", {}).get(uid, []))
        if not wrong_list:
            await update.effective_message.reply_text("आपके पास अभ्यास के लिए कोई ग़लत प्रश्न नहीं बचा है।")
            return

        tok = uuid.uuid4().hex[:10]
        self.engine.wrong_only_confirmations[tok] = {
            "user_id": user.id,
            "user_name": user.full_name or "User",
            "questions": wrong_list[-25:],
            "created_at": time.monotonic(),
        }
        kb = InlineKeyboardMarkup(
            [[InlineKeyboardButton(text="✅ Yes", callback_data=f"wo_yes:{tok}")]]
        )
        dm_prompt = (
            f"📝 *Wrong Only अभ्यास*\n"
            f"आपके `{len(wrong_list[-25:])}` ग़लत प्रश्न तैयार हैं। पर्सनल DM में पोल शुरू करने के लिए *Yes* बटन दबाएँ:"
        )
        try:
            await context.bot.send_message(
                chat_id=user.id,
                text=dm_prompt,
                parse_mode="Markdown",
                reply_markup=kb,
            )
            if update.effective_chat and update.effective_chat.id != user.id:
                await update.effective_message.reply_text(
                    "📩 आपके पर्सनल DM में `Wrong Only` के लिए *Yes* बटन भेज दिया गया है।",
                    parse_mode="Markdown",
                )
        except Exception:
            await update.effective_message.reply_text(
                dm_prompt,
                parse_mode="Markdown",
                reply_markup=kb,
            )

    async def cmd_leaderboard(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._has_access(update):
            return
        self._record_update_user(update)
        lb = self.storage.state.get("leaderboard", {})
        if not lb:
            await update.effective_message.reply_text("लीडरबोर्ड अभी खाली है।")
            return
        ranked = sorted(
            lb.values(),
            key=lambda x: (float(x.get("score", 0)), int(x.get("correct", 0))),
            reverse=True,
        )
        text_out = self.engine._format_medal_leaderboard(
            title="Sanskari MCQ टॉप लीडरबोर्ड",
            ranked_entries=ranked[:15],
            unit_label="अंक",
            total_questions=0,
            is_live=False,
        )
        await update.effective_message.reply_text(text_out, parse_mode="Markdown")

    async def cmd_quiz(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._has_access(update):
            return
        self._record_update_user(update)
        if not await self._is_group_admin_or_bot_admin(update):
            await update.effective_message.reply_text("यह कमांड केवल एडमिन या ओनर के लिए है।")
            return
        questions = await self._extract_questions_from_reply(update, context)
        if not questions:
            await update.effective_message.reply_text("कृपया किसी क्विज़ फ़ाइल (.txt, .json या .pdf) के Reply में /quiz भेजें।")
            return
        target_id = self.storage.state.get("target_chats", {}).get(str(update.effective_chat.id))
        chat_id = int(target_id) if target_id else update.effective_chat.id
        await self.engine.start_group_quiz(
            context=context,
            chat_id=chat_id,
            questions=questions,
            mode="quiz",
            title="Sanskari MCQ Quiz",
        )
        if chat_id != update.effective_chat.id:
            await update.effective_message.reply_text(f"क्विज़ टारगेट चैट (`{chat_id}`) में शुरू हो गया है।", parse_mode="Markdown")

    async def cmd_livequiz(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._has_access(update):
            return
        self._record_update_user(update)
        if not await self._is_group_admin_or_bot_admin(update):
            await update.effective_message.reply_text("यह कमांड केवल एडमिन या ओनर के लिए है।")
            return
        questions = await self._extract_questions_from_reply(update, context)
        if not questions:
            await update.effective_message.reply_text("कृपया किसी क्विज़ फ़ाइल (.txt, .json या .pdf) के Reply में /livequiz भेजें।")
            return
        target_id = self.storage.state.get("target_chats", {}).get(str(update.effective_chat.id))
        chat_id = int(target_id) if target_id else update.effective_chat.id
        await self.engine.start_group_quiz(
            context=context,
            chat_id=chat_id,
            questions=questions,
            mode="livequiz",
            title="Sanskari MCQ Live Quiz",
            blind_mode=True,
        )

    async def cmd_onlyquestion(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._has_access(update):
            return
        self._record_update_user(update)
        user = update.effective_user
        chat = update.effective_chat
        if not user or not chat or not self.storage.is_owner(user.id):
            await update.effective_message.reply_text("यह कमांड और इसके बटन केवल Owner के लिए हैं।")
            return

        qs = await self._extract_any_questions(update, context)
        if not qs:
            await update.effective_message.reply_text(
                "कृपया किसी TXT, JSON या PDF प्रश्न फ़ाइल के Reply में `/onlyquestion` भेजें।",
                parse_mode="Markdown",
            )
            return

        bot_user = await context.bot.get_me()
        bot_uname = bot_user.username or ""
        b_id = self.engine.register_bundle(
            mode="onlyquestion",
            title="Sanskari MCQ Only Question",
            questions=qs,
            source_chat_id=chat.id,
            only_q_style=True,
        )
        dm_url = f"https://t.me/{bot_uname}?start=onlyq_{b_id}" if bot_uname else ""

        lines = [
            f"📌 *Only Question मोड तैयार ({len(qs)} प्रश्न)*",
            "प्रश्न + 2×2 ग्रिड में विकल्प और नीचे `Question Number` पोल के साथ मोड चुनें (केवल Owner के लिए):",
        ]
        if dm_url:
            lines.append(f"🔗 पर्सनल DM लिंक: {dm_url}")

        kb_rows: List[List[InlineKeyboardButton]] = [
            [
                InlineKeyboardButton(text="📝 Quiz", callback_data=f"oq_mode:quiz:{b_id}"),
                InlineKeyboardButton(text="🔴 Live Quiz", callback_data=f"oq_mode:live:{b_id}"),
            ],
            [
                InlineKeyboardButton(text="⭐ Point Quiz", callback_data=f"oq_mode:points:{b_id}"),
                InlineKeyboardButton(text="⚡ Speed Quiz", callback_data=f"oq_mode:speedquiz:{b_id}"),
            ],
            [
                InlineKeyboardButton(text="🧪 DM Test", callback_data=f"oq_mode:test:{b_id}"),
            ],
        ]
        if dm_url:
            kb_rows.append([InlineKeyboardButton(text="📩 पर्सनल DM में खोलें", url=dm_url)])

        await update.effective_message.reply_text(
            "\n".join(lines),
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(kb_rows),
        )

    async def cmd_test(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._has_access(update):
            return
        self._record_update_user(update)
        user = update.effective_user
        chat = update.effective_chat
        if not user or not chat:
            return
        questions = await self._extract_any_questions(update, context)
        if not questions:
            await update.effective_message.reply_text(
                "कृपया किसी प्रश्न फ़ाइल (.txt, .json या .pdf) के Reply में /test भेजें।"
            )
            return

        if chat.type == "private":
            await self.engine.start_dm_test(
                context=context,
                dm_chat_id=chat.id,
                user_id=user.id,
                user_name=user.full_name or user.username or f"User {user.id}",
                questions=questions,
                title="Sanskari MCQ DM Test",
                result_group_id=None,
            )
            return

        bot_user = await context.bot.get_me()
        bot_uname = bot_user.username or ""
        b_id = self.engine.register_bundle(
            mode="test",
            title="Sanskari MCQ DM Test",
            questions=questions,
            source_chat_id=chat.id,
        )
        dm_link = f"https://t.me/{bot_uname}?start=test_{b_id}" if bot_uname else ""
        msg_txt = (
            f"🧪 *DM टेस्ट लिंक तैयार ({len(questions)} प्रश्न)*\n"
            "नीचे दिए लिंक पर क्लिक करके अपने पर्सनल DM में टेस्ट शुरू करें:"
        )
        if dm_link:
            msg_txt += f"\n{dm_link}"
            kb = InlineKeyboardMarkup(
                [[InlineKeyboardButton(text="📩 पर्सनल DM में टेस्ट शुरू करें", url=dm_link)]]
            )
        else:
            kb = None
        await update.effective_message.reply_text(msg_txt, parse_mode="Markdown", reply_markup=kb)

    async def _set_time_job(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE, job_type: str
    ) -> None:
        if not self._has_access(update):
            return
        self._record_update_user(update)
        if not await self._is_group_admin_or_bot_admin(update):
            await update.effective_message.reply_text("यह कमांड केवल एडमिन के लिए है।")
            return
        if not context.args:
            await update.effective_message.reply_text(
                f"कृपया समय दें, जैसे: `/{job_type} 3:15pm` या `/{job_type} 21:30`",
                parse_mode="Markdown",
            )
            return
        dt = parse_ist_time_str(" ".join(context.args))
        if not dt:
            await update.effective_message.reply_text("अमान्य समय फ़ॉर्मेट। उदाहरण: `3:15pm`, `1:12am`, या `18:45`", parse_mode="Markdown")
            return
        questions = await self._extract_questions_from_reply(update, context)
        job_id = self.engine.schedule_job(
            context=context,
            job_type=job_type,
            chat_id=update.effective_chat.id,
            target_dt=dt,
            questions=questions if questions else None,
            blind_mode=(job_type == "timelivequiz"),
        )
        await update.effective_message.reply_text(
            f"✅ शेड्यूल सेट हो गया (`{job_id}`): *{dt.strftime('%I:%M %p IST')}*",
            parse_mode="Markdown",
        )

    async def cmd_timequiz(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self._set_time_job(update, context, "timequiz")

    async def cmd_timelivequiz(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self._set_time_job(update, context, "timelivequiz")

    async def cmd_timetest(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self._set_time_job(update, context, "timetest")

    async def cmd_result(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._has_access(update):
            return
        self._record_update_user(update)
        if not await self._is_group_admin_or_bot_admin(update):
            await update.effective_message.reply_text("यह कमांड केवल एडमिन के लिए है।")
            return
        if not context.args:
            await update.effective_message.reply_text("कृपया रिज़ल्ट का समय दें, जैसे: `/result 3:15pm` या `/result 1:12am`", parse_mode="Markdown")
            return
        raw_t = " ".join(context.args).strip()
        dt = parse_ist_time_str(raw_t)
        if not dt:
            await update.effective_message.reply_text("अमान्य समय। उदाहरण: `3:15pm` या `1:12am`।", parse_mode="Markdown")
            return
        self.storage.state.setdefault("result_times", {})[str(update.effective_chat.id)] = raw_t
        self.storage.save()
        await update.effective_message.reply_text(
            f"✅ इस चैट के लिए रिज़ल्ट का समय *{dt.strftime('%I:%M %p IST')}* सेट कर दिया गया है।",
            parse_mode="Markdown",
        )

    async def cmd_schedules(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._has_access(update):
            return
        self._record_update_user(update)
        scheds = self.storage.state.get("schedules", [])
        if not scheds:
            await update.effective_message.reply_text("कोई सक्रिय शेड्यूल नहीं है।")
            return
        lines = ["🗓️ *सक्रिय शेड्यूल:*"]
        for s in scheds:
            lines.append(f"• `{s.get('id')}` — *{s.get('type')}* | समय: `{s.get('time_str')}` | चैट: `{s.get('chat_id')}`")
        await update.effective_message.reply_text("\n".join(lines), parse_mode="Markdown")

    async def cmd_canceltime(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._has_access(update):
            return
        self._record_update_user(update)
        if not await self._is_group_admin_or_bot_admin(update):
            await update.effective_message.reply_text("यह कमांड केवल एडमिन के लिए है।")
            return
        count = self.engine.cancel_schedules_for_chat(update.effective_chat.id)
        await update.effective_message.reply_text(f"🗑️ इस चैट के `{count}` शेड्यूल रद्द कर दिए गए।", parse_mode="Markdown")

    async def _set_float_setting(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        key: str,
        label: str,
        min_val: float,
        max_val: float,
    ) -> None:
        if not self._has_access(update):
            return
        self._record_update_user(update)
        if not await self._is_group_admin_or_bot_admin(update):
            await update.effective_message.reply_text("यह कमांड केवल एडमिन के लिए है।")
            return
        if not context.args:
            await update.effective_message.reply_text(f"कृपया {label} का मान दें (उदाहरण: `3`)।")
            return
        try:
            val = float(context.args[0])
            if not (min_val <= val <= max_val):
                raise ValueError()
        except ValueError:
            await update.effective_message.reply_text(f"कृपया {min_val} से {max_val} के बीच सही संख्या दें।")
            return
        self.storage.state[key] = val
        self.storage.save()
        await update.effective_message.reply_text(f"✅ {label} `{val}` सेट कर दिया गया है।", parse_mode="Markdown")

    async def cmd_delay(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._has_access(update):
            return
        self._record_update_user(update)
        if not await self._is_group_admin_or_bot_admin(update):
            await update.effective_message.reply_text("यह कमांड केवल एडमिन के लिए है।")
            return
        if not context.args:
            await update.effective_message.reply_text("कृपया डिले दें, जैसे: `/delay 12`, `/delay 30s`, या `/delay 1m`", parse_mode="Markdown")
            return
        val = parse_duration_flexible(" ".join(context.args), min_sec=0.5, max_sec=600.0)
        if val is None:
            await update.effective_message.reply_text("कृपया मान्य समय दें (जैसे `12`, `30s`, `1m`, `2m`)।")
            return
        self.storage.state["default_delay"] = val
        self.storage.state["quiz_delay"] = val
        self.storage.state["livequiz_delay"] = val
        self.storage.save()
        await update.effective_message.reply_text(f"✅ सामान्य डिले `{val}` सेकंड सेट हो गया है।", parse_mode="Markdown")

    async def cmd_quizdelay(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._has_access(update):
            return
        self._record_update_user(update)
        if not await self._is_group_admin_or_bot_admin(update):
            await update.effective_message.reply_text("यह कमांड केवल एडमिन के लिए है।")
            return
        val = parse_duration_flexible(" ".join(context.args or []), min_sec=0.5, max_sec=600.0)
        if val is None:
            await update.effective_message.reply_text("कृपया मान्य समय दें (जैसे `12`, `30s`, `1m`)।")
            return
        self.storage.state["quiz_delay"] = val
        self.storage.save()
        await update.effective_message.reply_text(f"✅ /quiz डिले `{val}` सेकंड सेट हो गया है।", parse_mode="Markdown")

    async def cmd_livequizdelay(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._has_access(update):
            return
        self._record_update_user(update)
        if not await self._is_group_admin_or_bot_admin(update):
            await update.effective_message.reply_text("यह कमांड केवल एडमिन के लिए है।")
            return
        val = parse_duration_flexible(" ".join(context.args or []), min_sec=0.5, max_sec=600.0)
        if val is None:
            await update.effective_message.reply_text("कृपया मान्य समय दें (जैसे `12`, `30s`, `1m`)।")
            return
        self.storage.state["livequiz_delay"] = val
        self.storage.save()
        await update.effective_message.reply_text(f"✅ /livequiz डिले `{val}` सेकंड सेट हो गया है।", parse_mode="Markdown")

    async def cmd_testdelay(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._has_access(update):
            return
        self._record_update_user(update)
        if not await self._is_group_admin_or_bot_admin(update):
            await update.effective_message.reply_text("यह कमांड केवल एडमिन के लिए है।")
            return
        val = parse_duration_flexible(" ".join(context.args or []), min_sec=0.0, max_sec=600.0)
        if val is None:
            await update.effective_message.reply_text("कृपया मान्य समय दें (जैसे `0`, `12`, `30s`, `1m`)।")
            return
        self.storage.state["test_delay"] = val
        self.storage.save()
        await update.effective_message.reply_text(f"✅ /test डिले `{val}` सेकंड सेट हो गया है।", parse_mode="Markdown")

    async def cmd_timer(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._has_access(update):
            return
        self._record_update_user(update)
        if not await self._is_group_admin_or_bot_admin(update):
            await update.effective_message.reply_text("यह कमांड केवल एडमिन के लिए है।")
            return
        val = parse_duration_flexible(" ".join(context.args or []), min_sec=5.0, max_sec=600.0)
        if val is None:
            await update.effective_message.reply_text("कृपया टाइमर दें (जैसे `15`, `30s`, `1m`, `2m`)।")
            return
        sec = int(round(val))
        self.storage.state["timer_seconds"] = sec
        self.storage.save()
        await update.effective_message.reply_text(f"⏱️ प्रश्न टाइमर `{sec}` सेकंड सेट कर दिया गया है।", parse_mode="Markdown")

    async def cmd_shuffle(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._has_access(update):
            return
        self._record_update_user(update)
        if not await self._is_group_admin_or_bot_admin(update):
            await update.effective_message.reply_text("यह कमांड केवल एडमिन के लिए है।")
            return
        cur = bool(self.storage.state.get("shuffle", False))
        if context.args:
            arg = context.args[0].lower()
            if arg in {"on", "true", "1", "yes"}:
                cur = True
            elif arg in {"off", "false", "0", "no"}:
                cur = False
            else:
                cur = not cur
        else:
            cur = not cur
        self.storage.state["shuffle"] = cur
        self.storage.save()
        await update.effective_message.reply_text(
            f"🔀 प्रश्न शफ़ल अब *{'चालू (ON)' if cur else 'बंद (OFF)'}* है।",
            parse_mode="Markdown",
        )

    async def cmd_target(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._has_access(update):
            return
        self._record_update_user(update)
        if not await self._is_group_admin_or_bot_admin(update):
            await update.effective_message.reply_text("यह कमांड केवल एडमिन के लिए है।")
            return
        if not context.args:
            self.storage.state.setdefault("target_chats", {}).pop(str(update.effective_chat.id), None)
            self.storage.save()
            await update.effective_message.reply_text("🎯 टारगेट चैट रीसेट करके वर्तमान चैट कर दिया गया है।")
            return
        try:
            t_id = int(context.args[0].strip())
        except ValueError:
            await update.effective_message.reply_text("कृपया वैध चैट ID दें (जैसे `-1001234567890`)।", parse_mode="Markdown")
            return
        self.storage.state.setdefault("target_chats", {})[str(update.effective_chat.id)] = t_id
        self.storage.save()
        await update.effective_message.reply_text(f"🎯 टारगेट चैट ID `{t_id}` सेट हो गई है।", parse_mode="Markdown")

    async def cmd_neg(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self._set_float_setting(update, context, "neg_marking", "नेगेटिव मार्किंग", 0.0, 10.0)

    async def cmd_pause(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._has_access(update):
            return
        self._record_update_user(update)
        if not await self._is_group_admin_or_bot_admin(update):
            await update.effective_message.reply_text("यह कमांड केवल एडमिन के लिए है।")
            return
        ok = await self.engine.pause_session(update.effective_chat.id)
        await update.effective_message.reply_text("⏸️ क्विज़ रोक दिया गया है।" if ok else "कोई सक्रिय क्विज़ नहीं चल रहा है।")

    async def cmd_resume(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._has_access(update):
            return
        self._record_update_user(update)
        if not await self._is_group_admin_or_bot_admin(update):
            await update.effective_message.reply_text("यह कमांड केवल एडमिन के लिए है।")
            return
        ok = await self.engine.resume_session(update.effective_chat.id)
        await update.effective_message.reply_text("▶️ क्विज़ फिर से शुरू कर दिया गया है।" if ok else "कोई रुका हुआ क्विज़ नहीं मिला।")

    async def cmd_skip(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._has_access(update):
            return
        self._record_update_user(update)
        if not await self._is_group_admin_or_bot_admin(update):
            await update.effective_message.reply_text("यह कमांड केवल एडमिन के लिए है।")
            return
        ok = await self.engine.skip_question(update.effective_chat.id)
        await update.effective_message.reply_text("⏭️ अगले प्रश्न पर जा रहे हैं..." if ok else "कोई सक्रिय क्विज़ नहीं चल रहा है।")

    async def cmd_stop(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._has_access(update):
            return
        self._record_update_user(update)
        if not await self._is_group_admin_or_bot_admin(update):
            await update.effective_message.reply_text("यह कमांड केवल एडमिन के लिए है।")
            return
        ok = await self.engine.stop_group_and_result(context, update.effective_chat.id)
        await update.effective_message.reply_text(
            "🛑 क्विज़ रोककर रिज़ल्ट भेज दिया गया है।" if ok else "कोई सक्रिय क्विज़ नहीं चल रहा है।"
        )

    async def cmd_delquiz(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._has_access(update):
            return
        self._record_update_user(update)
        if not await self._is_group_admin_or_bot_admin(update):
            await update.effective_message.reply_text("यह कमांड केवल एडमिन के लिए है।")
            return
        s = self.engine.active_sessions.get(f"group:{update.effective_chat.id}")
        deleted = 0
        if s:
            for mid in list(s.get("sent_message_ids", [])):
                try:
                    await context.bot.delete_message(chat_id=update.effective_chat.id, message_id=mid)
                    deleted += 1
                except Exception:
                    pass
        await update.effective_message.reply_text(f"🧹 `{deleted}` क्विज़ मैसेज हटा दिए गए।", parse_mode="Markdown")

    async def cmd_status(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._has_access(update):
            return
        self._record_update_user(update)
        st = self.storage.state
        cleaned = self.storage.cleanup_temp_files(max_age_seconds=90)
        self.engine.purge_expired_entries()
        msg = (
            "📡 *Sanskari MCQ Bot स्थिति*\n"
            f"• सक्रिय सत्र: `{len(self.engine.active_sessions)}`\n"
            f"• सक्रिय शेड्यूल: `{len(st.get('schedules', []))}`\n"
            f"• टाइमर: `{st.get('timer_seconds', 15)}` सेकंड\n"
            f"• डिले (Quiz / Live / Test): `{st.get('quiz_delay', 3)}`s / `{st.get('livequiz_delay', 3)}`s / `{st.get('test_delay', 2)}`s\n"
            f"• शफ़ल: `{'ON' if st.get('shuffle') else 'OFF'}` | नेगेटिव मार्किंग: `{st.get('neg_marking', 0)}`\n"
            f"• सख्त एक्सेस लॉक: `{'ON' if st.get('strict_access_lock', True) else 'OFF'}`\n"
            f"• अस्थायी फ़ाइल सफ़ाई: `{cleaned}` फ़ाइलें हटाई गईं"
        )
        await update.effective_message.reply_text(msg, parse_mode="Markdown")

    async def cmd_restart(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._has_access(update):
            return
        self._record_update_user(update)
        if not await self._is_group_admin_or_bot_admin(update):
            await update.effective_message.reply_text("यह कमांड केवल एडमिन के लिए है।")
            return
        for k in list(self.engine.active_sessions.keys()):
            await self.engine.stop_session(k)
        self.engine.poll_registry.clear()
        self.engine.next_button_tokens.clear()
        self.create_wizards.clear()
        self.owner_active_wiz.clear()
        cleaned = self.storage.cleanup_temp_files(max_age_seconds=0)
        await update.effective_message.reply_text(
            f"🔄 सभी सक्रिय सेशन रीफ़्रेश हो गए और `{cleaned}` अस्थायी फ़ाइलें साफ़ कर दी गईं।",
            parse_mode="Markdown",
        )

    async def cmd_setsavechannel(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._has_access(update):
            return
        self._record_update_user(update)
        if not await self._is_group_admin_or_bot_admin(update):
            await update.effective_message.reply_text("यह कमांड केवल एडमिन के लिए है।")
            return
        if not context.args:
            await update.effective_message.reply_text("कृपया प्राइवेट चैनल ID दें, जैसे: `/setsavechannel -1001234567890`", parse_mode="Markdown")
            return
        try:
            ch_id = int(context.args[0])
        except ValueError:
            await update.effective_message.reply_text("कृपया वैध चैनल ID दें।")
            return
        self.storage.state.setdefault("save_channels", {})[str(update.effective_chat.id)] = ch_id
        self.storage.save()
        await update.effective_message.reply_text(f"💾 प्राइवेट सेव चैनल ID `{ch_id}` सेट हो गई है।", parse_mode="Markdown")

    async def cmd_save(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._has_access(update):
            return
        self._record_update_user(update)
        if not await self._is_group_admin_or_bot_admin(update):
            await update.effective_message.reply_text("यह कमांड केवल एडमिन के लिए है।")
            return
        msg = update.effective_message
        reply = msg.reply_to_message if msg else None
        if not reply or not reply.document:
            await update.effective_message.reply_text("कृपया किसी क्विज़ फ़ाइल के Reply में `/save [नाम]` भेजें।", parse_mode="Markdown")
            return
        doc = reply.document
        temp_path = os.path.join(self.storage.data_dir, f"save_{doc.file_unique_id}_{doc.file_name or 'quiz.txt'}")
        try:
            tg_file = await context.bot.get_file(doc.file_id)
            await tg_file.download_to_drive(custom_path=temp_path)
            with open(temp_path, "rb") as f:
                raw_bytes = f.read()
            questions = parse_quiz_bytes(doc.file_name or "quiz.txt", raw_bytes)
            if not questions:
                await update.effective_message.reply_text("फ़ाइल से प्रश्न नहीं पढ़े जा सके।")
                return
            folders = self.storage.state.setdefault("saved_folders", {})
            next_num = str(len(folders) + 1)
            custom_title = " ".join(context.args).strip() if context.args else (doc.file_name or f"Quiz {next_num}")
            folders[next_num] = {"title": custom_title, "questions": questions}
            self.storage.save()
            save_ch = self.storage.state.get("save_channels", {}).get(str(update.effective_chat.id))
            if save_ch:
                try:
                    await context.bot.forward_message(
                        chat_id=int(save_ch),
                        from_chat_id=update.effective_chat.id,
                        message_id=reply.message_id,
                    )
                except Exception:
                    pass
            try:
                await reply.delete()
            except Exception:
                pass
            try:
                await msg.delete()
            except Exception:
                pass
            await context.bot.send_message(
                chat_id=update.effective_chat.id,
                text=f"✅ क्विज़ #{next_num} (*{custom_title}*, `{len(questions)}` प्रश्न) सेव हो गया और चैट फ़ाइल हटा दी गई।",
                parse_mode="Markdown",
            )
        finally:
            try:
                if os.path.exists(temp_path):
                    os.remove(temp_path)
            except Exception:
                pass

    async def cmd_qzplay(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._has_access(update):
            return
        self._record_update_user(update)
        if not await self._is_group_admin_or_bot_admin(update):
            await update.effective_message.reply_text("यह कमांड केवल एडमिन के लिए है।")
            return
        if not context.args:
            await update.effective_message.reply_text("कृपया सेव क्विज़ नंबर दें, जैसे: `/qzplay 1`", parse_mode="Markdown")
            return
        num_key = context.args[0].strip()
        folder = self.storage.state.get("saved_folders", {}).get(num_key)
        if not folder:
            await update.effective_message.reply_text(f"क्विज़ नंबर `{num_key}` नहीं मिला। `/subfolder` से सूची देखें।", parse_mode="Markdown")
            return
        await self.engine.start_group_quiz(
            context=context,
            chat_id=update.effective_chat.id,
            questions=folder["questions"],
            mode="quiz",
            title=folder.get("title", f"Saved Quiz #{num_key}"),
        )

    async def cmd_subfolder(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._has_access(update):
            return
        self._record_update_user(update)
        folders = self.storage.state.get("saved_folders", {})
        if not folders:
            await update.effective_message.reply_text("अभी कोई सेव क्विज़ मौजूद नहीं है।")
            return
        lines = ["📂 *सेव क्विज़ सूची:*"]
        for k, v in folders.items():
            lines.append(f"• `#{k}` — *{v.get('title', 'Quiz')}* (`{len(v.get('questions', []))}` प्रश्न)")
        await update.effective_message.reply_text("\n".join(lines), parse_mode="Markdown")

    async def cmd_folderdelete(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._has_access(update):
            return
        self._record_update_user(update)
        if not await self._is_group_admin_or_bot_admin(update):
            await update.effective_message.reply_text("यह कमांड केवल एडमिन के लिए है।")
            return
        if not context.args:
            await update.effective_message.reply_text("कृपया हटाने के लिए क्विज़ नंबर दें, जैसे: `/folderdelete 1`", parse_mode="Markdown")
            return
        num_key = context.args[0].strip()
        folders = self.storage.state.setdefault("saved_folders", {})
        if num_key not in folders:
            await update.effective_message.reply_text(f"क्विज़ नंबर `{num_key}` नहीं मिला।", parse_mode="Markdown")
            return
        removed = folders.pop(num_key)
        self.storage.save()
        await update.effective_message.reply_text(f"🗑️ क्विज़ `#{num_key}` (*{removed.get('title')}*) हटा दिया गया।", parse_mode="Markdown")

    async def cmd_mute(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._has_access(update):
            return
        self._record_update_user(update)
        if not await self._is_group_admin_or_bot_admin(update):
            await update.effective_message.reply_text("यह कमांड केवल ग्रुप/बॉट एडमिन के लिए है।")
            return
        target = await self._resolve_target_user(update, context.args or [])
        if not target:
            await update.effective_message.reply_text("कृपया जिस यूज़र को म्यूट करना है उसके मैसेज के Reply में `/mute [समय जैसे 10m]` भेजें।", parse_mode="Markdown")
            return
        dur_sec: Optional[int] = None
        if context.args:
            for a in context.args:
                parsed = _parse_duration_seconds(a)
                if parsed is not None:
                    dur_sec = parsed
                    break
        if dur_sec is None and update.effective_message.reply_to_message:
            dur_sec = 600
        until_dt = datetime.now(IST) + timedelta(seconds=dur_sec) if dur_sec else None
        perms = ChatPermissions(can_send_messages=False)
        try:
            await context.bot.restrict_chat_member(
                chat_id=update.effective_chat.id,
                user_id=int(target.id),
                permissions=perms,
                until_date=until_dt,
            )
            await update.effective_message.reply_text(
                f"🔇 *{target.full_name}* को म्यूट कर दिया गया है (अवधि: `{_format_duration_human(dur_sec)}`)।",
                parse_mode="Markdown",
            )
        except Exception as exc:
            await update.effective_message.reply_text(f"म्यूट करने में त्रुटि: {exc}")

    async def cmd_unmute(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._has_access(update):
            return
        self._record_update_user(update)
        if not await self._is_group_admin_or_bot_admin(update):
            await update.effective_message.reply_text("यह कमांड केवल ग्रुप/बॉट एडमिन के लिए है।")
            return
        target = await self._resolve_target_user(update, context.args or [])
        if not target:
            await update.effective_message.reply_text("कृपया जिस यूज़र को अनम्यूट करना है उसके मैसेज के Reply में `/unmute` भेजें।", parse_mode="Markdown")
            return
        perms = ChatPermissions(
            can_send_messages=True,
            can_send_audios=True,
            can_send_documents=True,
            can_send_photos=True,
            can_send_videos=True,
            can_send_video_notes=True,
            can_send_voice_notes=True,
            can_send_polls=True,
            can_send_other_messages=True,
            can_add_web_page_previews=True,
        )
        try:
            await context.bot.restrict_chat_member(
                chat_id=update.effective_chat.id,
                user_id=int(target.id),
                permissions=perms,
            )
            await update.effective_message.reply_text(
                f"🔊 *{target.full_name}* को अनम्यूट कर दिया गया है।",
                parse_mode="Markdown",
            )
        except Exception as exc:
            await update.effective_message.reply_text(f"अनम्यूट करने में त्रुटि: {exc}")

    async def cmd_ban(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._has_access(update):
            return
        self._record_update_user(update)
        if not await self._is_group_admin_or_bot_admin(update):
            await update.effective_message.reply_text("यह कमांड केवल ग्रुप/बॉट एडमिन के लिए है।")
            return
        target = await self._resolve_target_user(update, context.args or [])
        if not target:
            await update.effective_message.reply_text("कृपया जिस यूज़र को बैन करना है उसके मैसेज के Reply में `/ban` भेजें।", parse_mode="Markdown")
            return
        try:
            await context.bot.ban_chat_member(chat_id=update.effective_chat.id, user_id=int(target.id))
            await update.effective_message.reply_text(
                f"⛔ *{target.full_name}* को ग्रुप से बैन कर दिया गया है।",
                parse_mode="Markdown",
            )
        except Exception as exc:
            await update.effective_message.reply_text(f"बैन करने में त्रुटि: {exc}")

    async def cmd_kick(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._has_access(update):
            return
        self._record_update_user(update)
        if not await self._is_group_admin_or_bot_admin(update):
            await update.effective_message.reply_text("यह कमांड केवल ग्रुप/बॉट एडमिन के लिए है।")
            return
        target = await self._resolve_target_user(update, context.args or [])
        if not target:
            await update.effective_message.reply_text("कृपया जिस यूज़र को बाहर निकालना है उसके मैसेज के Reply में `/kick` भेजें।", parse_mode="Markdown")
            return
        try:
            await context.bot.ban_chat_member(chat_id=update.effective_chat.id, user_id=int(target.id))
            await context.bot.unban_chat_member(chat_id=update.effective_chat.id, user_id=int(target.id))
            await update.effective_message.reply_text(
                f"👢 *{target.full_name}* को ग्रुप से बाहर निकाल दिया गया है।",
                parse_mode="Markdown",
            )
        except Exception as exc:
            await update.effective_message.reply_text(f"किक करने में त्रुटि: {exc}")

    async def cmd_lockall(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._has_access(update):
            return
        self._record_update_user(update)
        if not await self._is_group_admin_or_bot_admin(update):
            await update.effective_message.reply_text("यह कमांड केवल ग्रुप/बॉट एडमिन के लिए है।")
            return
        try:
            await context.bot.set_chat_permissions(
                chat_id=update.effective_chat.id,
                permissions=ChatPermissions(can_send_messages=False),
            )
            await update.effective_message.reply_text("🔒 ग्रुप में सभी सदस्यों के लिए मैसेज भेजना बंद कर दिया गया है।")
        except Exception as exc:
            await update.effective_message.reply_text(f"लॉक करने में त्रुटि: {exc}")

    async def cmd_unlockall(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._has_access(update):
            return
        self._record_update_user(update)
        if not await self._is_group_admin_or_bot_admin(update):
            await update.effective_message.reply_text("यह कमांड केवल ग्रुप/बॉट एडमिन के लिए है।")
            return
        try:
            await context.bot.set_chat_permissions(
                chat_id=update.effective_chat.id,
                permissions=ChatPermissions(
                    can_send_messages=True,
                    can_send_audios=True,
                    can_send_documents=True,
                    can_send_photos=True,
                    can_send_videos=True,
                    can_send_video_notes=True,
                    can_send_voice_notes=True,
                    can_send_polls=True,
                    can_send_other_messages=True,
                    can_add_web_page_previews=True,
                ),
            )
            await update.effective_message.reply_text("🔓 ग्रुप में मैसेज भेजना फिर से चालू कर दिया गया है।")
        except Exception as exc:
            await update.effective_message.reply_text(f"अनलॉक करने में त्रुटि: {exc}")

    async def cmd_welcome(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._has_access(update):
            return
        self._record_update_user(update)
        if not await self._is_group_admin_or_bot_admin(update):
            await update.effective_message.reply_text("यह कमांड केवल एडमिन के लिए है।")
            return
        text = " ".join(context.args or []).strip()
        if not text:
            await update.effective_message.reply_text(
                "कृपया वेलकम मैसेज लिखें, जैसे:\n`/welcome ग्रुप में आपका स्वागत है!`\n\n"
                "जब कोई नया यूज़र जुड़ेगा तो वेलकम फ़ोटो के नीचे उसका Name, Username, ID और आपका यह संदेश एक साथ आएगा।",
                parse_mode="Markdown",
            )
            return
        self.storage.state.setdefault("welcome_msgs", {})[str(update.effective_chat.id)] = text
        self.storage.save()
        await update.effective_message.reply_text("✅ वेलकम मैसेज सेव कर दिया गया है। नए सदस्य के जुड़ने पर फ़ोटो और विवरण के साथ यही संदेश आएगा।")

    async def greet_new_member(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        cm = update.chat_member
        if not cm:
            return
        old_status = cm.old_chat_member.status if cm.old_chat_member else ""
        new_status = cm.new_chat_member.status if cm.new_chat_member else ""
        if old_status in {"left", "kicked"} and new_status in {"member", "restricted"}:
            u = cm.new_chat_member.user
            if u and not u.is_bot:
                self.storage.track_member(
                    chat_id=cm.chat.id,
                    user_id=u.id,
                    full_name=u.full_name or f"User {u.id}",
                    username=u.username,
                )
            name_str = u.full_name or "सदस्य"
            username_str = f"@{u.username}" if u.username else "कोई username नहीं"
            uid_str = str(u.id)

            w_text = self.storage.state.get("welcome_msgs", {}).get(str(cm.chat.id), "").strip()
            custom_msg = (
                w_text.replace("{name}", name_str)
                .replace("{username}", username_str)
                .replace("{id}", uid_str)
                if w_text
                else ""
            )

            parts = [
                f"Name: {name_str}",
                f"Username: {username_str}",
                f"ID: {uid_str}",
            ]
            if custom_msg:
                parts.append("")
                parts.append(custom_msg)
            caption = "\n".join(parts)

            try:
                if os.path.exists(WELCOME_PHOTO_PATH) and os.path.getsize(WELCOME_PHOTO_PATH) > 0:
                    with open(WELCOME_PHOTO_PATH, "rb") as photo:
                        await context.bot.send_photo(chat_id=cm.chat.id, photo=photo, caption=caption)
                else:
                    await context.bot.send_message(chat_id=cm.chat.id, text=caption)
            except Exception:
                pass

    async def cmd_chat(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._has_access(update):
            return
        self._record_update_user(update)
        if not await self._is_group_admin_or_bot_admin(update):
            await update.effective_message.reply_text("यह कमांड केवल एडमिन के लिए है।")
            return
        text = " ".join(context.args or []).strip()
        if not text:
            await update.effective_message.reply_text("कृपया संदेश लिखें, जैसे: `/chat नमस्ते साथियों!`", parse_mode="Markdown")
            return
        msg = update.effective_message
        try:
            await msg.delete()
        except Exception:
            pass
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=text,
            message_thread_id=msg.message_thread_id if msg else None,
        )

    async def cmd_reply(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._has_access(update):
            return
        self._record_update_user(update)
        if not await self._is_group_admin_or_bot_admin(update):
            await update.effective_message.reply_text("यह कमांड केवल एडमिन के लिए है।")
            return
        msg = update.effective_message
        reply_target = msg.reply_to_message if msg else None
        text = " ".join(context.args or []).strip()
        if not reply_target or not text:
            await update.effective_message.reply_text("कृपया किसी मैसेज के Reply में `/reply आपका संदेश` भेजें।", parse_mode="Markdown")
            return
        try:
            await msg.delete()
        except Exception:
            pass
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=text,
            reply_to_message_id=reply_target.message_id,
            message_thread_id=msg.message_thread_id if msg else None,
        )

    async def cmd_admin(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        user = update.effective_user
        if not user or not self.storage.is_owner(user.id):
            return
        self._record_update_user(update)
        target = await self._resolve_target_user(update, context.args or [])
        if not target:
            await update.effective_message.reply_text("कृपया जिसे एडमिन बनाना है उसके मैसेज के Reply में `/admin` भेजें।", parse_mode="Markdown")
            return
        self.storage.add_admin(int(target.id))
        await update.effective_message.reply_text(
            f"👑 *{target.full_name}* (`{target.id}`) को बॉट एडमिन बना दिया गया है।",
            parse_mode="Markdown",
        )

    async def cmd_removeadmin(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        user = update.effective_user
        if not user or not self.storage.is_owner(user.id):
            return
        self._record_update_user(update)
        target = await self._resolve_target_user(update, context.args or [])
        if not target:
            await update.effective_message.reply_text("कृपया जिसे एडमिन से हटाना है उसके मैसेज के Reply में `/removeadmin` भेजें।", parse_mode="Markdown")
            return
        removed = self.storage.remove_admin(int(target.id))
        if removed:
            await update.effective_message.reply_text(
                f"❎ *{target.full_name}* (`{target.id}`) को एडमिन सूची से हटा दिया गया है।",
                parse_mode="Markdown",
            )
        else:
            await update.effective_message.reply_text("यह उपयोगकर्ता बॉट एडमिन सूची में नहीं है।")

    async def _delete_wizard_prompt(self, context: ContextTypes.DEFAULT_TYPE, wiz: Dict[str, Any]) -> None:
        p_chat = wiz.get("prompt_chat_id")
        p_mid = wiz.get("prompt_message_id")
        if p_chat and p_mid:
            try:
                await context.bot.delete_message(chat_id=p_chat, message_id=p_mid)
            except Exception:
                pass
            wiz["prompt_message_id"] = None

    async def _ask_wizard_delay(self, context: ContextTypes.DEFAULT_TYPE, wiz: Dict[str, Any], wiz_id: str) -> None:
        await self._delete_wizard_prompt(context, wiz)
        wiz["step"] = "await_delay"
        sent = await context.bot.send_message(
            chat_id=wiz["prompt_chat_id"],
            text=(
                f"⏱️ *डिले सेट करें* (वर्तमान: `{wiz.get('delay_sec', 3.0)}`s)\n"
                "उदाहरण: `1m`, `30s`, `12s`, `2m` या सिर्फ़ नंबर जैसे `12` (12 सेकंड):"
            ),
            parse_mode="Markdown",
        )
        wiz["prompt_message_id"] = sent.message_id

    async def _ask_wizard_timer(self, context: ContextTypes.DEFAULT_TYPE, wiz: Dict[str, Any], wiz_id: str) -> None:
        await self._delete_wizard_prompt(context, wiz)
        wiz["step"] = "await_timer"
        sent = await context.bot.send_message(
            chat_id=wiz["prompt_chat_id"],
            text=(
                f"⏲️ *टाइमर सेट करें* (वर्तमान: `{wiz.get('timer_sec', 15)}`s)\n"
                "उदाहरण: `1m`, `30s`, `12s`, `2m` या सिर्फ़ नंबर जैसे `15` (15 सेकंड):"
            ),
            parse_mode="Markdown",
        )
        wiz["prompt_message_id"] = sent.message_id

    async def _ask_wizard_mode(self, context: ContextTypes.DEFAULT_TYPE, wiz: Dict[str, Any], wiz_id: str) -> None:
        await self._delete_wizard_prompt(context, wiz)
        wiz["step"] = "await_mode"
        kb = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("📝 Quiz", callback_data=f"cr_mode:quiz:{wiz_id}"),
                    InlineKeyboardButton("🔴 Live Quiz", callback_data=f"cr_mode:livequiz:{wiz_id}"),
                    InlineKeyboardButton("🧪 Test", callback_data=f"cr_mode:test:{wiz_id}"),
                ]
            ]
        )
        sent = await context.bot.send_message(
            chat_id=wiz["prompt_chat_id"],
            text="🎯 *क्विज़ मोड चुनें* (केवल Owner के लिए):",
            parse_mode="Markdown",
            reply_markup=kb,
        )
        wiz["prompt_message_id"] = sent.message_id

    async def _ask_wizard_start_when(self, context: ContextTypes.DEFAULT_TYPE, wiz: Dict[str, Any], wiz_id: str) -> None:
        await self._delete_wizard_prompt(context, wiz)
        wiz["step"] = "await_start_when"
        kb = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("⚡ अभी", callback_data=f"cr_when:now:{wiz_id}"),
                    InlineKeyboardButton("🕒 टाइम सेट करें", callback_data=f"cr_when:later:{wiz_id}"),
                ]
            ]
        )
        sent = await context.bot.send_message(
            chat_id=wiz["prompt_chat_id"],
            text="🚀 *क्विज़ कब शुरू करना है?* (केवल Owner के लिए):",
            parse_mode="Markdown",
            reply_markup=kb,
        )
        wiz["prompt_message_id"] = sent.message_id

    async def _ask_wizard_result_time(self, context: ContextTypes.DEFAULT_TYPE, wiz: Dict[str, Any], wiz_id: str) -> None:
        await self._delete_wizard_prompt(context, wiz)
        wiz["step"] = "await_result_time"
        sent = await context.bot.send_message(
            chat_id=wiz["prompt_chat_id"],
            text=(
                "🏁 *Result Time सेट करें*\n"
                "रिज़ल्ट का समय लिखें (जैसे `3:15pm` या `1:12am`):"
            ),
            parse_mode="Markdown",
        )
        wiz["prompt_message_id"] = sent.message_id

    async def _ask_wizard_live_scope(self, context: ContextTypes.DEFAULT_TYPE, wiz: Dict[str, Any], wiz_id: str) -> None:
        await self._delete_wizard_prompt(context, wiz)
        wiz["step"] = "await_live_scope"
        kb = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("👥 On Group", callback_data=f"cr_lscope:group:{wiz_id}"),
                    InlineKeyboardButton("🔗 From Link", callback_data=f"cr_lscope:link:{wiz_id}"),
                ]
            ]
        )
        sent = await context.bot.send_message(
            chat_id=wiz["prompt_chat_id"],
            text="🔴 *Live Quiz कहाँ चलाना है?* (केवल Owner के लिए):",
            parse_mode="Markdown",
            reply_markup=kb,
        )
        wiz["prompt_message_id"] = sent.message_id

    async def _finalize_wizard_execution(self, context: ContextTypes.DEFAULT_TYPE, wiz: Dict[str, Any], wiz_id: str) -> None:
        await self._delete_wizard_prompt(context, wiz)
        self.create_wizards.pop(wiz_id, None)
        owner_id = wiz.get("owner_id")
        if owner_id and self.owner_active_wiz.get(owner_id) == wiz_id:
            self.owner_active_wiz.pop(owner_id, None)

        qs = wiz.get("questions") or []
        if not qs:
            await context.bot.send_message(chat_id=wiz["source_chat_id"], text="⚠️ कोई वैध प्रश्न नहीं मिला।")
            return

        mode = wiz.get("mode", "quiz")
        only_q = bool(wiz.get("style") == "onlyq")
        timer_sec = int(wiz.get("timer_sec", 15))
        delay_sec = float(wiz.get("delay_sec", 3.0))
        res_time_str = wiz.get("result_time_str")
        start_dt: Optional[datetime] = wiz.get("start_dt")
        src_chat = int(wiz["source_chat_id"])

        self.storage.state["timer_seconds"] = timer_sec
        self.storage.state["default_delay"] = delay_sec
        if mode == "livequiz":
            self.storage.state["livequiz_delay"] = delay_sec
        elif mode == "test":
            self.storage.state["test_delay"] = delay_sec
        else:
            self.storage.state["quiz_delay"] = delay_sec
        if res_time_str:
            self.storage.state.setdefault("result_times", {})[str(src_chat)] = res_time_str
        self.storage.save()

        bot_user = await context.bot.get_me()
        bot_uname = bot_user.username or ""

        if mode == "test":
            b_id = self.engine.register_bundle(
                mode="test",
                title="Sanskari MCQ DM Test",
                questions=qs,
                source_chat_id=src_chat,
                only_q_style=only_q,
                blind_mode=False,
                timer_sec=timer_sec,
                delay_sec=delay_sec,
                result_time_str=res_time_str,
            )
            link = f"https://t.me/{bot_uname}?start=test_{b_id}" if bot_uname else ""
            txt = (
                f"🧪 *DM टेस्ट लिंक तैयार ({len(qs)} प्रश्न)*\n"
                f"{link}\n"
                + (f"🕒 रिज़ल्ट समय: *{res_time_str}* (ग्रुप में आएगा)" if res_time_str else "📊 रिज़ल्ट देखने के लिए ग्रुप में जाएँ।")
            )
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("📩 पर्सनल DM में टेस्ट दें", url=link)]]) if link else None
            await context.bot.send_message(chat_id=src_chat, text=txt, parse_mode="Markdown", reply_markup=kb)
            return

        if mode == "livequiz" and wiz.get("live_scope") == "link":
            b_id = self.engine.register_bundle(
                mode="liveblind",
                title="Sanskari MCQ Live Quiz",
                questions=qs,
                source_chat_id=src_chat,
                only_q_style=only_q,
                blind_mode=True,
                timer_sec=timer_sec,
                delay_sec=delay_sec,
                result_time_str=res_time_str,
            )
            link = f"https://t.me/{bot_uname}?start=liveblind_{b_id}" if bot_uname else ""
            txt = (
                f"🔗 *Live Quiz पर्सनल DM लिंक तैयार ({len(qs)} प्रश्न)*\n"
                f"{link}\n"
                "इस लिंक पर क्लिक करते ही आपके पर्सनल DM में Live Quiz शुरू हो जाएगा।"
            )
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("🔴 DM में Live Quiz शुरू करें", url=link)]]) if link else None
            await context.bot.send_message(chat_id=src_chat, text=txt, parse_mode="Markdown", reply_markup=kb)
            return

        is_blind = (mode == "livequiz")
        if start_dt is not None:
            job_type = "timelivequiz" if mode == "livequiz" else "timequiz"
            job_id = self.engine.schedule_job(
                context=context,
                job_type=job_type,
                chat_id=src_chat,
                target_dt=start_dt,
                questions=qs,
                title="Sanskari MCQ Live Quiz" if is_blind else "Sanskari MCQ Quiz",
                only_q_style=only_q,
                blind_mode=is_blind,
                timer_override=timer_sec,
                delay_override=delay_sec,
                result_time_str=res_time_str,
            )
            await context.bot.send_message(
                chat_id=src_chat,
                text=(
                    f"✅ शेड्यूल सेट हो गया (`{job_id}`)!\n"
                    f"• स्टार्ट समय: *{start_dt.strftime('%I:%M %p IST')}*\n"
                    f"• रिज़ल्ट समय: *{res_time_str or 'अंत में'}*"
                ),
                parse_mode="Markdown",
            )
            return

        await self.engine.start_group_quiz(
            context=context,
            chat_id=src_chat,
            questions=qs,
            mode=mode,
            title="Sanskari MCQ Live Quiz" if is_blind else "Sanskari MCQ Quiz",
            only_q_style=only_q,
            blind_mode=is_blind,
            timer_override=timer_sec,
            delay_override=delay_sec,
            result_time_str=res_time_str,
        )

    async def _handle_wizard_parsed_questions(
        self,
        context: ContextTypes.DEFAULT_TYPE,
        wiz: Dict[str, Any],
        wiz_id: str,
        qs: List[Dict[str, Any]],
        user_msg: Any,
    ) -> None:
        # Delete user's raw file/text message so chat stays clean and storage stays free
        try:
            if user_msg:
                await user_msg.delete()
        except Exception:
            pass
        await self._delete_wizard_prompt(context, wiz)

        if not qs:
            retry_m = await context.bot.send_message(
                chat_id=wiz["prompt_chat_id"],
                text="⚠️ प्रश्नों को पार्स नहीं किया जा सका। कृपया सही फ़ॉर्मेट में फ़ाइल या टेक्स्ट भेजें।",
            )
            wiz["prompt_message_id"] = retry_m.message_id
            return

        analyzing_m = await context.bot.send_message(
            chat_id=wiz["prompt_chat_id"],
            text=f"⚙️ `{len(qs)}` प्रश्न एनालाइज़ किए जा रहे हैं...",
            parse_mode="Markdown",
        )
        await asyncio.sleep(1.0)
        try:
            await analyzing_m.delete()
        except Exception:
            pass

        wiz["questions"] = qs
        in_type = wiz.get("input_type")
        if in_type in {"txt_file", "json_file", "pdf_file"}:
            wiz["step"] = "await_file_style"
            kb = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton("🧩 Only Question mode", callback_data=f"cr_sty:onlyq:{wiz_id}"),
                        InlineKeyboardButton("⚡ Direct", callback_data=f"cr_sty:direct:{wiz_id}"),
                    ]
                ]
            )
            sent = await context.bot.send_message(
                chat_id=wiz["prompt_chat_id"],
                text=f"✅ `{len(qs)}` प्रश्न तैयार! फ़ाइल किस स्टाइल में चलानी है? (केवल Owner के लिए):",
                parse_mode="Markdown",
                reply_markup=kb,
            )
            wiz["prompt_message_id"] = sent.message_id
        else:
            wiz["style"] = "onlyq"
            await self._ask_wizard_delay(context, wiz, wiz_id)

    async def on_any_message(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        user = update.effective_user
        msg = update.effective_message
        if not user or not msg:
            return

        # Check active /htmlfile session for Owner in personal DM
        if (
            self.storage.is_owner(user.id)
            and update.effective_chat
            and update.effective_chat.type == "private"
            and user.id in self.owner_html_session
        ):
            hs = self.owner_html_session[user.id]
            h_step = hs.get("step")
            if h_step == "await_material":
                qs: List[Dict[str, Any]] = []
                if msg.document:
                    doc = msg.document
                    temp_p = os.path.join(self.storage.data_dir, f"hf_{doc.file_unique_id}_{doc.file_name or 'quiz.txt'}")
                    try:
                        tg_f = await context.bot.get_file(doc.file_id)
                        await tg_f.download_to_drive(custom_path=temp_p)
                        with open(temp_p, "rb") as f:
                            qs = parse_quiz_bytes(doc.file_name or "quiz.txt", f.read())
                    finally:
                        try:
                            if os.path.exists(temp_p):
                                os.remove(temp_p)
                        except Exception:
                            pass
                elif msg.text:
                    txt = msg.text.strip()
                    try:
                        qs = parse_json_content(txt)
                    except Exception:
                        qs = parse_txt_content(txt)
                try:
                    await msg.delete()
                except Exception:
                    pass
                if not qs:
                    await msg.reply_text("⚠️ प्रश्नों को नहीं पढ़ा जा सका। कृपया वैध TXT/JSON/PDF फ़ाइल या टेक्स्ट भेजें।")
                    return
                hs["questions"] = qs
                hs["step"] = "await_pw_choice"
                sess_id = hs.get("sess_id") or uuid.uuid4().hex[:10]
                hs["sess_id"] = sess_id
                kb = InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton("🔓 Without Password", callback_data=f"hf_pw:none:{sess_id}"),
                            InlineKeyboardButton("🔐 With Password", callback_data=f"hf_pw:pass:{sess_id}"),
                        ]
                    ]
                )
                await context.bot.send_message(
                    chat_id=update.effective_chat.id,
                    text=f"✅ `{len(qs)}` प्रश्न मिल गए! HTML फ़ाइल में पासवर्ड विकल्प चुनें:",
                    parse_mode="Markdown",
                    reply_markup=kb,
                )
                return

            if h_step == "await_password" and msg.text:
                pw_val = msg.text.strip()
                try:
                    await msg.delete()
                except Exception:
                    pass
                if len(pw_val) != 5:
                    await context.bot.send_message(
                        chat_id=update.effective_chat.id,
                        text="⚠️ कृपया ठीक **5 अक्षरों (5 letters)** का पासवर्ड लिखें:",
                        parse_mode="Markdown",
                    )
                    return
                hs["password"] = pw_val
                hs["step"] = "generating"
                await self._run_html_generation_with_progress(context, update.effective_chat.id, user.id, hs)
                return

        # Check active /create wizard for Owner first
        if self.storage.is_owner(user.id) and user.id in self.owner_active_wiz:
            wiz_id = self.owner_active_wiz[user.id]
            wiz = self.create_wizards.get(wiz_id)
            if wiz and wiz.get("step") in {"await_raw_input", "await_delay", "await_timer", "await_start_time", "await_result_time"}:
                step = wiz["step"]
                if step == "await_raw_input":
                    in_type = wiz.get("input_type")
                    qs: List[Dict[str, Any]] = []
                    if msg.document:
                        doc = msg.document
                        temp_path = os.path.join(self.storage.data_dir, f"wiz_{doc.file_unique_id}_{doc.file_name or 'quiz.txt'}")
                        try:
                            tg_file = await context.bot.get_file(doc.file_id)
                            await tg_file.download_to_drive(custom_path=temp_path)
                            with open(temp_path, "rb") as f:
                                raw_b = f.read()
                            qs = parse_quiz_bytes(doc.file_name or "quiz.txt", raw_b)
                        finally:
                            try:
                                if os.path.exists(temp_path):
                                    os.remove(temp_path)
                            except Exception:
                                pass
                    elif msg.text:
                        txt = msg.text.strip()
                        if in_type == "json_raw":
                            try:
                                qs = parse_json_content(txt)
                            except Exception:
                                qs = parse_txt_content(txt)
                        else:
                            qs = parse_txt_content(txt)
                    await self._handle_wizard_parsed_questions(context, wiz, wiz_id, qs, msg)
                    return

                if step == "await_delay" and msg.text:
                    d_val = parse_duration_flexible(msg.text, min_sec=0.5, max_sec=600.0)
                    try:
                        await msg.delete()
                    except Exception:
                        pass
                    if d_val is None:
                        await self._delete_wizard_prompt(context, wiz)
                        err_m = await context.bot.send_message(
                            chat_id=wiz["prompt_chat_id"],
                            text="⚠️ अमान्य डिले! उदाहरण: `1m`, `30s`, `12s`, `2m` या सिर्फ़ `12` लिखें:",
                        )
                        wiz["prompt_message_id"] = err_m.message_id
                        return
                    wiz["delay_sec"] = d_val
                    await self._ask_wizard_timer(context, wiz, wiz_id)
                    return

                if step == "await_timer" and msg.text:
                    t_val = parse_duration_flexible(msg.text, min_sec=5.0, max_sec=600.0)
                    try:
                        await msg.delete()
                    except Exception:
                        pass
                    if t_val is None:
                        await self._delete_wizard_prompt(context, wiz)
                        err_m = await context.bot.send_message(
                            chat_id=wiz["prompt_chat_id"],
                            text="⚠️ अमान्य टाइमर! उदाहरण: `1m`, `30s`, `12s`, `2m` या सिर्फ़ `15` लिखें:",
                        )
                        wiz["prompt_message_id"] = err_m.message_id
                        return
                    wiz["timer_sec"] = int(round(t_val))
                    await self._ask_wizard_mode(context, wiz, wiz_id)
                    return

                if step == "await_start_time" and msg.text:
                    dt = parse_ist_time_str(msg.text.strip())
                    try:
                        await msg.delete()
                    except Exception:
                        pass
                    if dt is None:
                        await self._delete_wizard_prompt(context, wiz)
                        err_m = await context.bot.send_message(
                            chat_id=wiz["prompt_chat_id"],
                            text="⚠️ अमान्य समय! उदाहरण: `3:15pm`, `1:12am`, या `18:45` लिखें:",
                        )
                        wiz["prompt_message_id"] = err_m.message_id
                        return
                    wiz["start_dt"] = dt
                    await self._ask_wizard_result_time(context, wiz, wiz_id)
                    return

                if step == "await_result_time" and msg.text:
                    raw_rt = msg.text.strip()
                    dt_rt = parse_ist_time_str(raw_rt)
                    try:
                        await msg.delete()
                    except Exception:
                        pass
                    if dt_rt is None:
                        await self._delete_wizard_prompt(context, wiz)
                        err_m = await context.bot.send_message(
                            chat_id=wiz["prompt_chat_id"],
                            text="⚠️ अमान्य रिज़ल्ट समय! उदाहरण: `3:15pm` या `1:12am` लिखें:",
                        )
                        wiz["prompt_message_id"] = err_m.message_id
                        return
                    wiz["result_time_str"] = raw_rt
                    await self._finalize_wizard_execution(context, wiz, wiz_id)
                    return

        if not self._has_access(update):
            return
        self._record_update_user(update)

    async def on_callback_query(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        q = update.callback_query
        if not q:
            return
        data = q.data or ""

        if data.startswith("hf_pw:"):
            if (
                not q.from_user
                or not self.storage.is_owner(q.from_user.id)
                or not q.message
                or q.message.chat.type != "private"
            ):
                return
            parts = data.split(":", 2)
            if len(parts) != 3:
                return
            choice, sess_id = parts[1], parts[2]
            hs = self.owner_html_session.get(q.from_user.id)
            if not hs or hs.get("sess_id") != sess_id:
                try:
                    await q.answer(text="यह सत्र समाप्त हो गया है, /htmlfile दोबारा चलाएँ।", show_alert=True)
                except Exception:
                    pass
                return
            try:
                await q.answer()
            except Exception:
                pass
            try:
                await q.message.delete()
            except Exception:
                pass
            if choice == "none":
                hs["password"] = None
                hs["step"] = "generating"
                await self._run_html_generation_with_progress(context, q.message.chat.id, q.from_user.id, hs)
            else:
                hs["password_mode"] = "pass"
                hs["step"] = "await_password"
                await context.bot.send_message(
                    chat_id=q.message.chat.id,
                    text="🔐 पासवर्ड डालें (कृपया **5 letters** का पासवर्ड लिखें):",
                    parse_mode="Markdown",
                )
            return

        if data.startswith("wo_yes:"):
            if not q.from_user or not self.storage.is_admin(q.from_user.id):
                try:
                    await q.answer(text="यह बॉट केवल Owner और Admin के लिए है।", show_alert=True)
                except Exception:
                    pass
                return
            tok = data.split(":", 1)[1]
            entry = self.engine.wrong_only_confirmations.pop(tok, None)
            if not entry or not q.from_user or int(entry.get("user_id", 0)) != int(q.from_user.id):
                try:
                    await q.answer(text="यह बटन आपके लिए मान्य नहीं है या समाप्त हो चुका है।", show_alert=True)
                except Exception:
                    pass
                return
            try:
                if q.message:
                    await q.message.edit_reply_markup(reply_markup=None)
            except Exception:
                pass
            await self.engine.start_dm_test(
                context=context,
                dm_chat_id=q.from_user.id,
                user_id=q.from_user.id,
                user_name=entry.get("user_name") or q.from_user.full_name or "User",
                questions=entry.get("questions") or [],
                title="ग़लत प्रश्नों का अभ्यास",
            )
            try:
                await q.answer(text="DM में ग़लत प्रश्नों का अभ्यास शुरू हो गया है!", show_alert=False)
            except Exception:
                pass
            return

        # Wizard callbacks: strictly Owner-only
        if data.startswith(("cr_in:", "cr_sty:", "cr_mode:", "cr_when:", "cr_lscope:")):
            if not q.from_user or not self.storage.is_owner(q.from_user.id):
                try:
                    await q.answer(text="यह बटन केवल Owner के लिए है।", show_alert=True)
                except Exception:
                    pass
                return

            parts = data.split(":", 2)
            if len(parts) != 3:
                return
            prefix, choice, wiz_id = parts[0], parts[1], parts[2]
            wiz = self.create_wizards.get(wiz_id)
            if not wiz:
                try:
                    await q.answer(text="यह बिल्डर सत्र समाप्त हो गया है, /create दोबारा चलाएँ।", show_alert=True)
                except Exception:
                    pass
                return

            try:
                await q.answer()
            except Exception:
                pass

            if prefix == "cr_in":
                wiz["input_type"] = choice
                wiz["step"] = "await_raw_input"
                self.owner_active_wiz[q.from_user.id] = wiz_id
                prompts = {
                    "txt_file": "📄 कृपया `.txt` फ़ाइल भेजें:",
                    "json_file": "🧾 कृपया `.json` फ़ाइल भेजें:",
                    "pdf_file": "📕 कृपया `.pdf` फ़ाइल भेजें:",
                    "txt_raw": "✍️ कृपया प्रश्न और विकल्प वाला `.txt` टेक्स्ट पेस्ट करके भेजें:",
                    "json_raw": "{ } कृपया JSON प्रश्न डेटा पेस्ट करके भेजें:",
                }
                await self._delete_wizard_prompt(context, wiz)
                m = await context.bot.send_message(
                    chat_id=wiz["prompt_chat_id"],
                    text=prompts.get(choice, "कृपया प्रश्न भेजें:"),
                )
                wiz["prompt_message_id"] = m.message_id
                return

            if prefix == "cr_sty":
                wiz["style"] = choice
                await self._ask_wizard_delay(context, wiz, wiz_id)
                return

            if prefix == "cr_mode":
                wiz["mode"] = choice
                if choice == "test":
                    await self._ask_wizard_result_time(context, wiz, wiz_id)
                else:
                    await self._ask_wizard_start_when(context, wiz, wiz_id)
                return

            if prefix == "cr_when":
                wiz["start_when"] = choice
                if wiz.get("mode") == "livequiz":
                    await self._ask_wizard_live_scope(context, wiz, wiz_id)
                elif choice == "now":
                    await self._ask_wizard_result_time(context, wiz, wiz_id)
                else:
                    await self._delete_wizard_prompt(context, wiz)
                    wiz["step"] = "await_start_time"
                    m = await context.bot.send_message(
                        chat_id=wiz["prompt_chat_id"],
                        text="🕒 *क्विज़ का स्टार्ट टाइम लिखें* (जैसे `3:15pm` या `21:30`):",
                        parse_mode="Markdown",
                    )
                    wiz["prompt_message_id"] = m.message_id
                return

            if prefix == "cr_lscope":
                wiz["live_scope"] = choice
                if choice == "link":
                    await self._finalize_wizard_execution(context, wiz, wiz_id)
                elif wiz.get("start_when") == "now":
                    await self._ask_wizard_result_time(context, wiz, wiz_id)
                else:
                    await self._delete_wizard_prompt(context, wiz)
                    wiz["step"] = "await_start_time"
                    m = await context.bot.send_message(
                        chat_id=wiz["prompt_chat_id"],
                        text="🕒 *Live Quiz का स्टार्ट टाइम लिखें* (जैसे `3:15pm` या `21:30`):",
                        parse_mode="Markdown",
                    )
                    wiz["prompt_message_id"] = m.message_id
                return

        if not self._has_access(update):
            return
        self._record_update_user(update)

        if data.startswith("m_page:"):
            if not q.from_user or not self.storage.is_owner(q.from_user.id):
                try:
                    await q.answer(text="यह सूची केवल Owner के लिए है।", show_alert=True)
                except Exception:
                    pass
                return
            parts = data.split(":")
            if len(parts) == 3:
                try:
                    target_cid = int(parts[1])
                    pg = int(parts[2])
                    txt_p, mk_p = self._render_members_page(target_cid, page=pg)
                    if q.message:
                        await q.message.edit_text(txt_p, parse_mode="Markdown", reply_markup=mk_p)
                except Exception:
                    pass
            try:
                await q.answer()
            except Exception:
                pass
            return

        if data.startswith("oq_mode:"):
            if not q.from_user or not self.storage.is_owner(q.from_user.id):
                try:
                    await q.answer(text="यह बटन केवल Owner के लिए है।", show_alert=True)
                except Exception:
                    pass
                return
            parts = data.split(":", 2)
            if len(parts) == 3:
                m_choice, b_id = parts[1], parts[2]
                bundle = self.engine.get_bundle(b_id)
                if not bundle or not bundle.get("questions"):
                    try:
                        await q.answer(text="प्रश्न सत्र समाप्त हो गया है, /onlyquestion दोबारा चलाएँ।", show_alert=True)
                    except Exception:
                        pass
                    return
                qs = bundle["questions"]
                chat_id = bundle.get("source_chat_id") or (q.message.chat.id if q.message else 0)
                if m_choice == "test":
                    await self.engine.start_dm_test(
                        context=context,
                        dm_chat_id=q.from_user.id,
                        user_id=q.from_user.id,
                        user_name=q.from_user.full_name or f"User {q.from_user.id}",
                        questions=qs,
                        title="Sanskari MCQ Test",
                        result_group_id=chat_id,
                        only_q_style=True,
                    )
                    try:
                        await q.answer(text="पर्सनल DM में टेस्ट शुरू हो गया है!", show_alert=False)
                    except Exception:
                        pass
                else:
                    is_live_choice = (m_choice == "live")
                    mode_map = {
                        "live": ("livequiz", "Sanskari MCQ Live Quiz"),
                        "points": ("points", f"Sanskari MCQ Point Quiz (+{self.storage.state.get('points_per_correct', 10.0)} pts)"),
                        "speedquiz": ("speedquiz", "Sanskari MCQ Speed Quiz"),
                        "quiz": ("quiz", "Sanskari MCQ Quiz"),
                    }
                    g_mode, g_title = mode_map.get(m_choice, ("quiz", "Sanskari MCQ Quiz"))
                    await self.engine.start_group_quiz(
                        context=context,
                        chat_id=chat_id,
                        questions=qs,
                        mode=g_mode,
                        title=g_title,
                        only_q_style=True,
                        blind_mode=is_live_choice,
                    )
                    try:
                        await q.answer(text=f"{g_title} शुरू हो गया!", show_alert=False)
                    except Exception:
                        pass
            return

        if data.startswith("m_info:"):
            token = data.split(":", 1)[1]
            info = self.member_info_tokens.get(token)
            if info:
                detail_text = (
                    f"Name: {info['name']}\n"
                    f"Username: {info['username']}\n"
                    f"ID: {info['id']}"
                )
                try:
                    await q.answer(text=detail_text, show_alert=True)
                except Exception:
                    pass
                try:
                    if q.message:
                        await q.message.reply_text(detail_text)
                except Exception:
                    pass
            else:
                try:
                    await q.answer(text="यह सूची पुरानी हो गई है, कृपया /members दोबारा चलाएँ।", show_alert=True)
                except Exception:
                    pass
            return

        if data.startswith("dm_next:"):
            token = data.split(":", 1)[1]
            _, note = await self.engine.handle_dm_next_click(context, token, q.message)
            try:
                await q.answer(text=note, show_alert=False)
            except Exception:
                pass
            return
        try:
            await q.answer()
        except Exception:
            pass

    async def on_poll_answer(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        pa = update.poll_answer
        if pa and pa.user and not pa.user.is_bot:
            for c_id, s_obj in list(self.engine.active_sessions.items()):
                if c_id.startswith("group:"):
                    try:
                        g_cid = int(c_id.split(":", 1)[1])
                        self.storage.track_member(
                            chat_id=g_cid,
                            user_id=pa.user.id,
                            full_name=pa.user.full_name or f"User {pa.user.id}",
                            username=pa.user.username,
                        )
                    except Exception:
                        pass
        if not pa or not pa.user:
            return
        await self.engine.handle_poll_answer(
            context=context,
            poll_id=pa.poll_id,
            user=pa.user,
            option_ids=list(pa.option_ids or []),
        )

    async def on_error(self, update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
        try:
            self.storage.cleanup_temp_files(max_age_seconds=60)
            self.engine.purge_expired_entries()
        except Exception:
            pass


def register_all_handlers(app: Application, handlers: QuizBotHandlers) -> None:
    cmd_map = {
        "start": handlers.cmd_start,
        "create": handlers.cmd_create,
        "htmlfile": handlers.cmd_htmlfile,
        "broadcast": handlers.cmd_broadcast,
        "help": handlers.cmd_help,
        "boss": handlers.cmd_boss,
        "members": handlers.cmd_members,
        "id": handlers.cmd_id,
        "tojson": handlers.cmd_tojson,
        "totxt": handlers.cmd_totxt,
        "texttoquiz": handlers.cmd_texttoquiz,
        "pointquiz": handlers.cmd_pointquiz,
        "speedquiz": handlers.cmd_speedquiz,
        "setpoints": handlers.cmd_setpoints,
        "setbonus": handlers.cmd_setbonus,
        "streak": handlers.cmd_streak,
        "bookmark": handlers.cmd_bookmark,
        "bookmarks": handlers.cmd_bookmarks,
        "clearbookmarks": handlers.cmd_clearbookmarks,
        "resetscore": handlers.cmd_resetscore,
        "resetlb": handlers.cmd_resetlb,
        "top": handlers.cmd_top,
        "accuracy": handlers.cmd_accuracy,
        "exportscore": handlers.cmd_exportscore,
        "ping": handlers.cmd_ping,
        "myscore": handlers.cmd_myscore,
        "wrongonly": handlers.cmd_wrongonly,
        "leaderboard": handlers.cmd_leaderboard,
        "onlyquestion": handlers.cmd_onlyquestion,
        "quiz": handlers.cmd_quiz,
        "livequiz": handlers.cmd_livequiz,
        "test": handlers.cmd_test,
        "timequiz": handlers.cmd_timequiz,
        "timelivequiz": handlers.cmd_timelivequiz,
        "timetest": handlers.cmd_timetest,
        "result": handlers.cmd_result,
        "schedules": handlers.cmd_schedules,
        "canceltime": handlers.cmd_canceltime,
        "delay": handlers.cmd_delay,
        "quizdelay": handlers.cmd_quizdelay,
        "livequizdelay": handlers.cmd_livequizdelay,
        "testdelay": handlers.cmd_testdelay,
        "timer": handlers.cmd_timer,
        "shuffle": handlers.cmd_shuffle,
        "target": handlers.cmd_target,
        "neg": handlers.cmd_neg,
        "pause": handlers.cmd_pause,
        "resume": handlers.cmd_resume,
        "skip": handlers.cmd_skip,
        "stop": handlers.cmd_stop,
        "delquiz": handlers.cmd_delquiz,
        "status": handlers.cmd_status,
        "restart": handlers.cmd_restart,
        "setsavechannel": handlers.cmd_setsavechannel,
        "save": handlers.cmd_save,
        "qzplay": handlers.cmd_qzplay,
        "subfolder": handlers.cmd_subfolder,
        "folderdelete": handlers.cmd_folderdelete,
        "mute": handlers.cmd_mute,
        "unmute": handlers.cmd_unmute,
        "ban": handlers.cmd_ban,
        "kick": handlers.cmd_kick,
        "lockall": handlers.cmd_lockall,
        "unlockall": handlers.cmd_unlockall,
        "welcome": handlers.cmd_welcome,
        "chat": handlers.cmd_chat,
        "reply": handlers.cmd_reply,
        "admin": handlers.cmd_admin,
        "removeadmin": handlers.cmd_removeadmin,
    }
    for name, fn in cmd_map.items():
        app.add_handler(CommandHandler(name, fn))

    app.add_handler(CallbackQueryHandler(handlers.on_callback_query))
    app.add_handler(PollAnswerHandler(handlers.on_poll_answer))
    app.add_handler(ChatMemberHandler(handlers.greet_new_member, ChatMemberHandler.CHAT_MEMBER))
    app.add_handler(MessageHandler(filters.ALL & ~filters.COMMAND, handlers.on_any_message))
    app.add_error_handler(handlers.on_error)
