import asyncio
import random
import re
import time
import uuid
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Poll
from telegram.ext import ContextTypes

from bot_core.storage import BotStorage


IST = ZoneInfo("Asia/Kolkata")
MAX_POLL_REGISTRY = 2000


def parse_duration_flexible(raw_str: str, min_sec: float = 0.0, max_sec: float = 600.0) -> Optional[float]:
    """
    Supports formats like: 1m, 30s, 12s, 2m, 1.5m, or plain numbers like 12 (seconds).
    """
    s = (raw_str or "").strip().lower().replace(" ", "")
    if not s:
        return None
    m = re.match(r"^(\d+(?:\.\d+)?)(m|s|min|sec|m?)$", s)
    if not m:
        return None
    val = float(m.group(1))
    unit = m.group(2) or "s"
    sec = val * 60.0 if unit in {"m", "min"} else val
    if sec < min_sec or sec > max_sec:
        return None
    return sec


def parse_ist_time_str(time_str: str) -> Optional[datetime]:
    raw = (time_str or "").strip().lower().replace(" ", "")
    formats = [
        "%I:%M%p",
        "%I:%M:%S%p",
        "%I%p",
        "%H:%M",
        "%H:%M:%S",
    ]
    now = datetime.now(IST)
    for fmt in formats:
        try:
            parsed = datetime.strptime(raw, fmt)
            candidate = now.replace(
                hour=parsed.hour,
                minute=parsed.minute,
                second=parsed.second,
                microsecond=0,
            )
            if candidate <= now:
                candidate = candidate + timedelta(days=1)
            return candidate
        except ValueError:
            continue
    return None


class QuizEngine:
    def __init__(self, storage: BotStorage):
        self.storage = storage
        self.active_sessions: Dict[str, Dict[str, Any]] = {}
        self.poll_registry: Dict[str, Dict[str, Any]] = {}
        self.next_button_tokens: Dict[str, str] = {}
        self.scheduled_tasks: Dict[str, asyncio.Task] = {}
        self.deep_link_bundles: Dict[str, Dict[str, Any]] = {}
        self.wrong_only_confirmations: Dict[str, Dict[str, Any]] = {}

    def purge_expired_entries(self) -> None:
        now_m = time.monotonic()
        expired_b = [
            k for k, v in self.deep_link_bundles.items()
            if now_m - float(v.get("created_at", 0.0)) > 86400
        ]
        for k in expired_b:
            self.deep_link_bundles.pop(k, None)

        expired_w = [
            k for k, v in self.wrong_only_confirmations.items()
            if now_m - float(v.get("created_at", 0.0)) > 3600
        ]
        for k in expired_w:
            self.wrong_only_confirmations.pop(k, None)

        if len(self.poll_registry) > MAX_POLL_REGISTRY:
            for k in list(self.poll_registry.keys())[:-MAX_POLL_REGISTRY]:
                self.poll_registry.pop(k, None)

    def register_bundle(
        self,
        mode: str,
        title: str,
        questions: List[Dict[str, Any]],
        source_chat_id: Optional[int] = None,
        only_q_style: bool = False,
        blind_mode: bool = False,
        timer_sec: Optional[int] = None,
        delay_sec: Optional[float] = None,
        result_time_str: Optional[str] = None,
    ) -> str:
        self.purge_expired_entries()
        if len(self.deep_link_bundles) > 100:
            for k in list(self.deep_link_bundles.keys())[:-100]:
                self.deep_link_bundles.pop(k, None)
        bundle_id = uuid.uuid4().hex[:12]
        self.deep_link_bundles[bundle_id] = {
            "mode": mode,
            "title": title,
            "questions": questions,
            "source_chat_id": source_chat_id,
            "only_q_style": only_q_style,
            "blind_mode": blind_mode,
            "timer_sec": timer_sec,
            "delay_sec": delay_sec,
            "result_time_str": result_time_str,
            "created_at": time.monotonic(),
        }
        return bundle_id

    def get_bundle(self, bundle_id: str) -> Optional[Dict[str, Any]]:
        self.purge_expired_entries()
        b = self.deep_link_bundles.get(bundle_id)
        if not b:
            return None
        if time.monotonic() - float(b.get("created_at", 0.0)) > 86400:
            self.deep_link_bundles.pop(bundle_id, None)
            return None
        return b

    def _register_poll(self, poll_id: str, meta: Dict[str, Any]) -> None:
        if len(self.poll_registry) >= MAX_POLL_REGISTRY:
            drop_keys = list(self.poll_registry.keys())[:400]
            for k in drop_keys:
                self.poll_registry.pop(k, None)
        self.poll_registry[poll_id] = meta

    def _prepare_questions(self, questions: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        prepared = [dict(q, options=list(q["options"])) for q in questions]
        if self.storage.state.get("shuffle", False):
            random.shuffle(prepared)
        return prepared

    def get_delay_for_mode(self, mode: str) -> float:
        st = self.storage.state
        if mode == "livequiz":
            return float(st.get("livequiz_delay", st.get("default_delay", 3.0)))
        if mode == "test":
            return float(st.get("test_delay", st.get("default_delay", 2.0)))
        return float(st.get("quiz_delay", st.get("default_delay", 3.0)))

    def _format_medal_leaderboard(
        self,
        title: str,
        ranked_entries: List[Dict[str, Any]],
        unit_label: str,
        total_questions: int,
        is_live: bool = False,
    ) -> str:
        medals = ["🥇", "🥈", "🥉"]
        lines = [f"🏆 *{title}*"]
        if not ranked_entries:
            lines.append("अभी तक किसी प्रतिभागी का स्कोर दर्ज नहीं हुआ है।")
        else:
            for rank, info in enumerate(ranked_entries[:25], start=1):
                prefix = medals[rank - 1] if rank <= 3 else f"{rank}."
                correct_cnt = int(info.get("correct", 0))
                wrong_cnt = int(info.get("wrong", 0))
                diamond_badge = " 💎" if (total_questions > 0 and correct_cnt == total_questions and wrong_cnt == 0) else ""
                extra = ""
                if info.get("avg_time") is not None and not is_live:
                    extra = f" | ⚡ {info.get('avg_time', 0.0)}s"
                lines.append(
                    f"{prefix}{diamond_badge} *{info['name']}* — `{info['score']}` {unit_label} "
                    f"(✅ {correct_cnt} | ❌ {wrong_cnt}{extra})"
                )

        lines.append("")
        lines.append("🥇 1st: Gold | 🥈 2nd: Silver | 🥉 3rd: Bronze | 💎 सभी सही: Diamond")
        lines.append("📌 अपने सभी ग़लत प्रश्नों की प्रैक्टिस के लिए `/wrongonly` कमांड भेजें।")
        return "\n".join(lines)

    async def start_group_quiz(
        self,
        context: ContextTypes.DEFAULT_TYPE,
        chat_id: int,
        questions: List[Dict[str, Any]],
        mode: str = "quiz",
        title: str = "Sanskari MCQ Quiz",
        result_chat_id: Optional[int] = None,
        only_q_style: bool = False,
        blind_mode: bool = False,
        timer_override: Optional[int] = None,
        delay_override: Optional[float] = None,
        result_time_str: Optional[str] = None,
    ) -> str:
        session_key = f"group:{chat_id}"
        await self.stop_session(session_key)

        q_list = self._prepare_questions(questions)
        session = {
            "key": session_key,
            "mode": mode,
            "title": title,
            "chat_id": chat_id,
            "user_id": None,
            "result_chat_id": result_chat_id or chat_id,
            "only_q_style": only_q_style,
            "blind_mode": blind_mode or (mode == "livequiz"),
            "timer_override": timer_override,
            "delay_override": delay_override,
            "result_time_str": result_time_str,
            "questions": q_list,
            "index": 0,
            "paused": False,
            "skip_event": asyncio.Event(),
            "sent_message_ids": [],
            "scores": {},
            "finished": False,
            "task": None,
        }
        self.active_sessions[session_key] = session
        session["task"] = asyncio.create_task(self._run_group_loop(context, session))
        return session_key

    async def _run_group_loop(
        self, context: ContextTypes.DEFAULT_TYPE, session: Dict[str, Any]
    ) -> None:
        key = session["key"]
        chat_id = session["chat_id"]
        questions = session["questions"]
        total = len(questions)
        raw_timer = session.get("timer_override")
        timer_sec = max(5, min(600, int(raw_timer if raw_timer is not None else self.storage.state.get("timer_seconds", 15))))
        raw_delay = session.get("delay_override")
        delay_sec = max(0.5, float(raw_delay if raw_delay is not None else self.get_delay_for_mode(session["mode"])))
        only_q = bool(session.get("only_q_style", False))
        blind = bool(session.get("blind_mode", False))

        try:
            for idx, q in enumerate(questions):
                if key not in self.active_sessions or session.get("finished"):
                    return
                session["index"] = idx
                while session.get("paused"):
                    await asyncio.sleep(0.5)
                    if key not in self.active_sessions or session.get("finished"):
                        return

                q_num = idx + 1
                labels = ["A", "B", "C", "D"]
                mode_tag = {
                    "livequiz": "🔴 LIVE",
                    "points": "⭐ POINTS",
                    "speedquiz": "⚡ SPEED",
                }.get(session["mode"], "📝 QUIZ")

                if only_q:
                    o0 = str(q["options"][0]) if len(q["options"]) > 0 else ""
                    o1 = str(q["options"][1]) if len(q["options"]) > 1 else ""
                    o2 = str(q["options"][2]) if len(q["options"]) > 2 else ""
                    o3 = str(q["options"][3]) if len(q["options"]) > 3 else ""
                    card_text = (
                        f"{mode_tag} [{q_num}/{total}]\n"
                        f"❓ *Q{q_num}. {q['question']}*\n\n"
                        f"A) {o0}    |    B) {o1}\n"
                        f"C) {o2}    |    D) {o3}"
                    )
                    try:
                        card_msg = await context.bot.send_message(
                            chat_id=chat_id,
                            text=card_text,
                            parse_mode="Markdown",
                        )
                    except Exception:
                        card_msg = await context.bot.send_message(
                            chat_id=chat_id,
                            text=card_text.replace("*", ""),
                        )
                    session["sent_message_ids"].append(card_msg.message_id)
                    poll_q = f"Question Number {q_num}"
                    poll_opts = ["A", "B", "C", "D"]
                else:
                    poll_q = f"{mode_tag} [{q_num}/{total}] Q{q_num}. {q['question']}"[:300]
                    poll_opts = [
                        f"{labels[i]}) {str(o)}"[:100]
                        for i, o in enumerate(q["options"][:4])
                    ]

                sent_at = time.monotonic()
                if blind:
                    # Regular poll avoids instant party popper / green-red reveal / score leak before result time
                    sent_msg = await context.bot.send_poll(
                        chat_id=chat_id,
                        question=poll_q,
                        options=poll_opts,
                        type=Poll.REGULAR,
                        open_period=timer_sec,
                        is_anonymous=False,
                        allows_multiple_answers=False,
                    )
                else:
                    expl = str(q.get("explanation", ""))[:200] or None
                    sent_msg = await context.bot.send_poll(
                        chat_id=chat_id,
                        question=poll_q,
                        options=poll_opts,
                        type=Poll.QUIZ,
                        correct_option_id=int(q["correct_index"]),
                        explanation=expl,
                        open_period=timer_sec,
                        is_anonymous=False,
                    )

                session["sent_message_ids"].append(sent_msg.message_id)
                if sent_msg.poll:
                    self._register_poll(
                        sent_msg.poll.id,
                        {
                            "session_key": key,
                            "q_index": idx,
                            "question": q,
                            "sent_at": sent_at,
                            "timer_sec": timer_sec,
                        },
                    )

                session["skip_event"].clear()
                wait_until = time.monotonic() + delay_sec
                while time.monotonic() < wait_until:
                    if key not in self.active_sessions or session.get("finished"):
                        return
                    if session["skip_event"].is_set():
                        session["skip_event"].clear()
                        break
                    remaining = min(0.25, max(0.0, wait_until - time.monotonic()))
                    await asyncio.sleep(remaining)

            await self._finish_group_session(context, session)
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            try:
                await context.bot.send_message(
                    chat_id=chat_id,
                    text=f"⚠️ क्विज़ चलाते समय त्रुटि आई: {exc}",
                )
            except Exception:
                pass
        finally:
            if self.active_sessions.get(key) is session:
                self.active_sessions.pop(key, None)
            session["questions"] = []
            session["sent_message_ids"] = []
            self.storage.cleanup_temp_files(max_age_seconds=60)

    async def _finish_group_session(
        self, context: ContextTypes.DEFAULT_TYPE, session: Dict[str, Any]
    ) -> None:
        if session.get("finished"):
            return
        session["finished"] = True
        dest_id = session.get("result_chat_id") or session["chat_id"]
        scores = session.get("scores", {})
        mode = session.get("mode", "quiz")
        total_q = len(session.get("questions", []))
        is_live = bool(session.get("blind_mode", False) or mode == "livequiz")

        sched_dt = self._find_next_result_time(dest_id, dest_id, session.get("result_time_str"))
        if sched_dt is not None and not session.get("_forced_now"):
            formatted_time = sched_dt.strftime("%I:%M %p IST")
            snapshot_entries = sorted(
                scores.values(),
                key=lambda x: (float(x.get("score", 0)), int(x.get("correct", 0)), -float(x.get("avg_time", 999.0))),
                reverse=True,
            )
            snapshot_title = session.get("title", "Quiz")
            unit_lbl = "पॉइंट्स" if mode in {"points", "speedquiz"} else "अंक"
            try:
                await context.bot.send_message(
                    chat_id=dest_id,
                    text=f"🕒 सभी प्रश्न पूरे हो गए। निर्धारित समय (*{formatted_time}*) पर लीडरबोर्ड रिज़ल्ट घोषित किया जाएगा।",
                    parse_mode="Markdown",
                )
            except Exception:
                pass

            async def _delayed_lb() -> None:
                try:
                    w = max(0.0, (sched_dt - datetime.now(IST)).total_seconds())
                    await asyncio.sleep(w)
                    txt = self._format_medal_leaderboard(
                        title=snapshot_title,
                        ranked_entries=snapshot_entries,
                        unit_label=unit_lbl,
                        total_questions=total_q,
                        is_live=is_live,
                    )
                    try:
                        await context.bot.send_message(chat_id=dest_id, text=txt, parse_mode="Markdown")
                    except Exception:
                        await context.bot.send_message(chat_id=dest_id, text=txt.replace("*", "").replace("`", ""))
                except asyncio.CancelledError:
                    pass
                except Exception:
                    pass

            self.scheduled_tasks[f"lb_res_{uuid.uuid4().hex[:8]}"] = asyncio.create_task(_delayed_lb())
            return

        unit_label = "पॉइंट्स" if mode in {"points", "speedquiz"} else "अंक"
        ranked_list = sorted(
            scores.values(),
            key=lambda x: (float(x.get("score", 0)), int(x.get("correct", 0)), -float(x.get("avg_time", 999.0))),
            reverse=True,
        )
        text_out = self._format_medal_leaderboard(
            title=session.get("title", "Quiz"),
            ranked_entries=ranked_list,
            unit_label=unit_label,
            total_questions=total_q,
            is_live=is_live,
        )
        try:
            await context.bot.send_message(
                chat_id=dest_id,
                text=text_out,
                parse_mode="Markdown",
            )
        except Exception:
            await context.bot.send_message(
                chat_id=dest_id,
                text=text_out.replace("*", "").replace("`", ""),
            )

    async def start_dm_test(
        self,
        context: ContextTypes.DEFAULT_TYPE,
        dm_chat_id: int,
        user_id: int,
        user_name: str,
        questions: List[Dict[str, Any]],
        title: str = "Sanskari MCQ Test",
        result_group_id: Optional[int] = None,
        only_q_style: bool = False,
        blind_mode: bool = False,
        timer_override: Optional[int] = None,
        delay_override: Optional[float] = None,
        result_time_str: Optional[str] = None,
    ) -> str:
        session_key = f"dm:{dm_chat_id}:{user_id}"
        await self.stop_session(session_key)

        q_list = self._prepare_questions(questions)
        session = {
            "key": session_key,
            "mode": "test",
            "title": title,
            "chat_id": dm_chat_id,
            "user_id": user_id,
            "user_name": user_name,
            "result_group_id": result_group_id,
            "only_q_style": only_q_style,
            "blind_mode": blind_mode,
            "timer_override": timer_override,
            "delay_override": delay_override,
            "result_time_str": result_time_str,
            "questions": q_list,
            "index": 0,
            "paused": False,
            "skip_event": asyncio.Event(),
            "sent_message_ids": [],
            "answers": {},
            "score": 0.0,
            "correct": 0,
            "wrong": 0,
            "finished": False,
            "task": None,
        }
        self.active_sessions[session_key] = session
        await self._send_dm_question(context, session, 0)
        return session_key

    def _build_dm_keyboard(self, session_key: str, is_last: bool) -> InlineKeyboardMarkup:
        token = uuid.uuid4().hex[:12]
        self.next_button_tokens[token] = session_key
        label = "Submit Test ✅" if is_last else "Next ➡️"
        return InlineKeyboardMarkup(
            [[InlineKeyboardButton(text=label, callback_data=f"dm_next:{token}")]]
        )

    async def _send_dm_question(
        self,
        context: ContextTypes.DEFAULT_TYPE,
        session: Dict[str, Any],
        q_idx: int,
    ) -> None:
        questions = session["questions"]
        if q_idx >= len(questions):
            await self.submit_dm_test(context, session)
            return

        session["index"] = q_idx
        q = questions[q_idx]
        total = len(questions)
        q_num = q_idx + 1
        is_last = q_num >= total
        raw_t = session.get("timer_override")
        timer_sec = max(5, min(600, int(raw_t if raw_t is not None else self.storage.state.get("timer_seconds", 15))))
        only_q = bool(session.get("only_q_style", False))
        blind = bool(session.get("blind_mode", False))

        markup = self._build_dm_keyboard(session["key"], is_last=is_last)

        if only_q:
            o0 = str(q["options"][0]) if len(q["options"]) > 0 else ""
            o1 = str(q["options"][1]) if len(q["options"]) > 1 else ""
            o2 = str(q["options"][2]) if len(q["options"]) > 2 else ""
            o3 = str(q["options"][3]) if len(q["options"]) > 3 else ""
            prefix_lbl = "🔴 LIVE" if blind else "🧪 TEST"
            card_text = (
                f"{prefix_lbl} [{q_num}/{total}]\n"
                f"❓ *Q{q_num}. {q['question']}*\n\n"
                f"A) {o0}    |    B) {o1}\n"
                f"C) {o2}    |    D) {o3}"
            )
            try:
                card_msg = await context.bot.send_message(
                    chat_id=session["chat_id"],
                    text=card_text,
                    parse_mode="Markdown",
                )
            except Exception:
                card_msg = await context.bot.send_message(
                    chat_id=session["chat_id"],
                    text=card_text.replace("*", ""),
                )
            session["sent_message_ids"].append(card_msg.message_id)
            q_text = f"Question Number {q_num}"
            poll_opts = ["A", "B", "C", "D"]
        else:
            q_text = f"🧪 TEST [{q_num}/{total}] Q{q_num}. {q['question']}"[:300]
            poll_opts = [str(o)[:100] for o in q["options"][:4]]

        sent_at = time.monotonic()
        if blind:
            sent_msg = await context.bot.send_poll(
                chat_id=session["chat_id"],
                question=q_text,
                options=poll_opts,
                type=Poll.REGULAR,
                open_period=timer_sec,
                is_anonymous=False,
                allows_multiple_answers=False,
                reply_markup=markup,
            )
        else:
            expl = str(q.get("explanation", ""))[:200] or None
            sent_msg = await context.bot.send_poll(
                chat_id=session["chat_id"],
                question=q_text,
                options=poll_opts,
                type=Poll.QUIZ,
                correct_option_id=int(q["correct_index"]),
                explanation=expl,
                open_period=timer_sec,
                is_anonymous=False,
                reply_markup=markup,
            )

        session["sent_message_ids"].append(sent_msg.message_id)
        if sent_msg.poll:
            self._register_poll(
                sent_msg.poll.id,
                {
                    "session_key": session["key"],
                    "q_index": q_idx,
                    "question": q,
                    "poll_message_id": sent_msg.message_id,
                    "sent_at": sent_at,
                    "timer_sec": timer_sec,
                },
            )

    async def handle_dm_next_click(
        self, context: ContextTypes.DEFAULT_TYPE, token: str, query_message: Any
    ) -> Tuple[bool, str]:
        session_key = self.next_button_tokens.pop(token, None)
        if not session_key or session_key not in self.active_sessions:
            try:
                if query_message:
                    await query_message.edit_reply_markup(reply_markup=None)
            except Exception:
                pass
            return False, "यह सत्र समाप्त या अपडेट हो चुका है।"

        session = self.active_sessions[session_key]
        if session.get("finished"):
            return False, "आपका टेस्ट पहले ही सबमिट हो चुका है।"

        try:
            if query_message:
                await query_message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass

        next_idx = int(session["index"]) + 1
        if next_idx >= len(session["questions"]):
            await self.submit_dm_test(context, session)
            return True, "सबमिट हो गया!"

        raw_d = session.get("delay_override")
        delay_sec = max(0.0, float(raw_d if raw_d is not None else self.get_delay_for_mode("test")))
        if delay_sec > 0:
            await asyncio.sleep(delay_sec)

        if session.get("finished") or session_key not in self.active_sessions:
            return True, "सबमिट हो गया!"

        await self._send_dm_question(context, session, next_idx)
        return True, "अगला प्रश्न आ गया।"

    async def submit_dm_test(
        self, context: ContextTypes.DEFAULT_TYPE, session: Dict[str, Any]
    ) -> None:
        if session.get("finished"):
            return
        session["finished"] = True
        key = session["key"]
        self.active_sessions.pop(key, None)

        dm_chat_id = session["chat_id"]
        user_id = session["user_id"]
        user_name = session.get("user_name", f"User {user_id}")
        score = session.get("score", 0.0)
        correct = session.get("correct", 0)
        wrong = session.get("wrong", 0)
        total = len(session.get("questions", []))
        is_blind = bool(session.get("blind_mode", False))

        sched_dt = self._find_next_result_time(
            dm_chat_id,
            session.get("result_group_id"),
            session.get("result_time_str"),
        )
        result_group_id = session.get("result_group_id") or self._default_result_target()

        if sched_dt is not None:
            formatted_time = sched_dt.strftime("%I:%M %p IST")
            summary_lines = [
                "आपका टेस्ट/क्विज़ सबमिट हो गया है।",
                f"आपका रिज़ल्ट निर्धारित समय ({formatted_time}) पर ग्रुप में आएगा।",
            ]
            if not is_blind:
                summary_lines.append(f"अंक: {score} | सही: {correct}/{total} | ग़लत: {wrong}")
            if result_group_id:
                self.scheduled_tasks[f"dm_res_{uuid.uuid4().hex[:8]}"] = asyncio.create_task(
                    self._deliver_scheduled_dm_result(
                        context=context,
                        target_dt=sched_dt,
                        dest_chat_id=result_group_id,
                        user_name=user_name,
                        title=session.get("title", "DM Test"),
                        score=score,
                        correct=correct,
                        wrong=wrong,
                        total=total,
                    )
                )
        else:
            summary_lines = [
                "आपका टेस्ट/क्विज़ सबमिट हो गया है।",
                "अपना रिज़ल्ट देखने के लिए कृपया ग्रुप में जाएँ।",
            ]
            if result_group_id:
                try:
                    await context.bot.send_message(
                        chat_id=result_group_id,
                        text=(
                            f"📊 रिज़ल्ट — {session.get('title', 'Test')}\n"
                            f"प्रतिभागी: {user_name}\n"
                            f"अंक: {score} | सही: {correct}/{total} | ग़लत: {wrong}"
                        ),
                    )
                except Exception:
                    pass

        summary_lines.append("📌 ग़लत प्रश्नों की प्रैक्टिस के लिए `/wrongonly` भेजें।")
        await context.bot.send_message(chat_id=dm_chat_id, text="\n".join(summary_lines), parse_mode="Markdown")
        session["questions"] = []
        session["sent_message_ids"] = []
        self.storage.cleanup_temp_files(max_age_seconds=60)

    def _default_result_target(self) -> Optional[int]:
        targets = self.storage.state.get("target_chats", {})
        for _, cid in targets.items():
            try:
                return int(cid)
            except Exception:
                continue
        return None

    def _find_next_result_time(
        self,
        dm_chat_id: int,
        result_group_id: Optional[int],
        explicit_str: Optional[str] = None,
    ) -> Optional[datetime]:
        if explicit_str:
            dt_exp = parse_ist_time_str(str(explicit_str))
            if dt_exp is not None:
                return dt_exp
        rt_map = self.storage.state.get("result_times", {})
        candidates: List[str] = []
        for k in [str(result_group_id or ""), str(dm_chat_id), "global"]:
            if k and k in rt_map and rt_map[k]:
                candidates.append(str(rt_map[k]))
        for t_str in candidates:
            dt = parse_ist_time_str(t_str)
            if dt is not None:
                return dt
        return None

    async def _deliver_scheduled_dm_result(
        self,
        context: ContextTypes.DEFAULT_TYPE,
        target_dt: datetime,
        dest_chat_id: Optional[int],
        user_name: str,
        title: str,
        score: float,
        correct: int,
        wrong: int,
        total: int,
    ) -> None:
        try:
            wait_sec = max(0.0, (target_dt - datetime.now(IST)).total_seconds())
            await asyncio.sleep(wait_sec)
            if dest_chat_id:
                await context.bot.send_message(
                    chat_id=dest_chat_id,
                    text=(
                        f"🕒 निर्धारित रिज़ल्ट — {title}\n"
                        f"प्रतिभागी: {user_name}\n"
                        f"अंक: {score} | सही: {correct}/{total} | ग़लत: {wrong}"
                    ),
                )
        except asyncio.CancelledError:
            pass
        except Exception:
            pass

    async def handle_poll_answer(
        self, context: ContextTypes.DEFAULT_TYPE, poll_id: str, user: Any, option_ids: List[int]
    ) -> None:
        meta = self.poll_registry.get(poll_id)
        if not meta:
            return
        session_key = meta["session_key"]
        session = self.active_sessions.get(session_key)
        if not session or session.get("finished"):
            return

        q = meta["question"]
        chosen = option_ids[0] if option_ids else -1
        is_correct = (chosen == int(q["correct_index"]))
        neg = float(self.storage.state.get("neg_marking", 0.0))
        uid = int(user.id)
        uname = user.full_name or user.username or f"User {uid}"
        mode = session.get("mode", "quiz")

        pts_correct = float(self.storage.state.get("points_per_correct", 10.0))
        speed_max = float(self.storage.state.get("speed_bonus_max", 5.0))
        elapsed = max(0.0, time.monotonic() - float(meta.get("sent_at", time.monotonic())))
        timer_sec = max(1.0, float(meta.get("timer_sec", 15.0)))

        if mode == "points":
            delta = pts_correct if is_correct else -neg
        elif mode == "speedquiz":
            if is_correct:
                ratio = max(0.0, min(1.0, 1.0 - (elapsed / timer_sec)))
                delta = pts_correct + round(speed_max * ratio, 2)
            else:
                delta = -neg
        else:
            delta = 1.0 if is_correct else -neg

        self.storage.record_answer(
            user_id=uid,
            user_name=uname,
            question_item=q,
            is_correct=is_correct,
            neg_marking=neg,
        )

        st_map = self.storage.state.setdefault("user_streaks", {})
        cur_streak = int(st_map.get(str(uid), 0))
        st_map[str(uid)] = (cur_streak + 1) if is_correct else 0
        self.storage.save()

        if mode == "test":
            q_num = meta["q_index"]
            if q_num not in session.get("answers", {}):
                session["answers"][q_num] = is_correct
                if is_correct:
                    session["correct"] = int(session.get("correct", 0)) + 1
                    session["score"] = round(float(session.get("score", 0.0)) + 1.0, 2)
                else:
                    session["wrong"] = int(session.get("wrong", 0)) + 1
                    session["score"] = round(float(session.get("score", 0.0)) - neg, 2)
        else:
            scores = session.setdefault("scores", {})
            entry = scores.setdefault(
                str(uid),
                {
                    "name": uname,
                    "score": 0.0,
                    "correct": 0,
                    "wrong": 0,
                    "time_sum": 0.0,
                    "ans_count": 0,
                    "avg_time": 0.0,
                },
            )
            entry["name"] = uname
            entry["ans_count"] = int(entry.get("ans_count", 0)) + 1
            entry["time_sum"] = round(float(entry.get("time_sum", 0.0)) + elapsed, 2)
            entry["avg_time"] = round(entry["time_sum"] / max(1, entry["ans_count"]), 2)
            if is_correct:
                entry["correct"] += 1
            else:
                entry["wrong"] += 1
            entry["score"] = round(float(entry.get("score", 0.0)) + delta, 2)

    async def pause_session(self, chat_id: int) -> bool:
        s = self.active_sessions.get(f"group:{chat_id}")
        if s:
            s["paused"] = True
            return True
        return False

    async def resume_session(self, chat_id: int) -> bool:
        s = self.active_sessions.get(f"group:{chat_id}")
        if s:
            s["paused"] = False
            return True
        return False

    async def skip_question(self, chat_id: int) -> bool:
        s = self.active_sessions.get(f"group:{chat_id}")
        if s and s.get("skip_event"):
            s["skip_event"].set()
            return True
        return False

    async def stop_session(self, session_key: str) -> bool:
        s = self.active_sessions.pop(session_key, None)
        if not s:
            return False
        s["finished"] = True
        s["questions"] = []
        s["sent_message_ids"] = []
        task = s.get("task")
        if task and not task.done():
            task.cancel()
        return True

    async def stop_group_and_result(
        self, context: ContextTypes.DEFAULT_TYPE, chat_id: int
    ) -> bool:
        key = f"group:{chat_id}"
        s = self.active_sessions.get(key)
        if not s:
            return False
        s["finished"] = True
        s["_forced_now"] = True
        task = s.get("task")
        if task and not task.done():
            task.cancel()
        await self._finish_group_session(context, s)
        s["questions"] = []
        s["sent_message_ids"] = []
        self.active_sessions.pop(key, None)
        return True

    def schedule_job(
        self,
        context: ContextTypes.DEFAULT_TYPE,
        job_type: str,
        chat_id: int,
        target_dt: datetime,
        questions: Optional[List[Dict[str, Any]]] = None,
        title: str = "Sanskari MCQ Scheduled Quiz",
        only_q_style: bool = False,
        blind_mode: bool = False,
        timer_override: Optional[int] = None,
        delay_override: Optional[float] = None,
        result_time_str: Optional[str] = None,
    ) -> str:
        job_id = f"{job_type}_{chat_id}_{uuid.uuid4().hex[:6]}"
        record = {
            "id": job_id,
            "type": job_type,
            "chat_id": chat_id,
            "time_str": target_dt.strftime("%I:%M %p IST"),
            "timestamp": target_dt.timestamp(),
            "title": title,
        }
        sched_list = self.storage.state.setdefault("schedules", [])
        sched_list.append(record)
        self.storage.save()

        async def _worker() -> None:
            try:
                wait_sec = max(0.0, (target_dt - datetime.now(IST)).total_seconds())
                await asyncio.sleep(wait_sec)
                current_list = self.storage.state.get("schedules", [])
                self.storage.state["schedules"] = [
                    x for x in current_list if x.get("id") != job_id
                ]
                self.storage.save()

                if job_type in {"timequiz", "timelivequiz", "timetest"}:
                    mode = (
                        "livequiz"
                        if job_type == "timelivequiz"
                        else "test"
                        if job_type == "timetest"
                        else "quiz"
                    )
                    if questions:
                        await self.start_group_quiz(
                            context=context,
                            chat_id=chat_id,
                            questions=questions,
                            mode=mode,
                            title=title,
                            only_q_style=only_q_style,
                            blind_mode=blind_mode or (mode == "livequiz"),
                            timer_override=timer_override,
                            delay_override=delay_override,
                            result_time_str=result_time_str,
                        )
                    else:
                        await context.bot.send_message(
                            chat_id=chat_id,
                            text=f"⏰ निर्धारित समय ({record['time_str']}) हो गया! कृपया प्रश्न फ़ाइल के रिप्लाई में /{mode} भेजें।",
                        )
            except asyncio.CancelledError:
                pass
            finally:
                self.scheduled_tasks.pop(job_id, None)

        self.scheduled_tasks[job_id] = asyncio.create_task(_worker())
        return job_id

    def cancel_schedules_for_chat(self, chat_id: int) -> int:
        sched_list = self.storage.state.get("schedules", [])
        remaining = []
        cancelled = 0
        for item in sched_list:
            if int(item.get("chat_id", 0)) == int(chat_id):
                cancelled += 1
                t = self.scheduled_tasks.pop(item.get("id", ""), None)
                if t and not t.done():
                    t.cancel()
            else:
                remaining.append(item)
        self.storage.state["schedules"] = remaining
        self.storage.save()
        return cancelled
