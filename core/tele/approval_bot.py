from __future__ import annotations

import asyncio
import html
import logging
import re
import subprocess
import sys
import uuid
from typing import Any

from telegram import (
    KeyboardButton,
    ReplyKeyboardMarkup,
    Bot,
    BotCommand,
    BotCommandScopeChat,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyKeyboardRemove,
    Update,
)
from telegram.constants import ParseMode
from telegram.error import BadRequest, NetworkError, TimedOut
from telegram.ext import (
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)
from telegram.helpers import escape_markdown

from core import server_control
from core.config import ROOT_DIR, STORAGE_DIR, get_setting
from core.tele import (
    agent_bot,
    flow_settings_bot,
    flowcheck_bot,
    idea_bank_bot,
    import_bot,
    log_bot,
    meme_bot,
    merge_bot,
    post_video_bot,
    schedule_bot,
    showcase_bot,
    skill_bot,
    studio_approve_bot,
    studio_tele_bot,
    system_bot,
    transcribe_bot,
    vibe_bot,
    watermark_bot,
)
from core.gemini.idea_generator import (
    rewrite_idea_twist_or_refine,
    suggest_trending_topics,
)
from core.script_parser import (
    ScriptParseError,
    looks_like_direct_prompt,
    looks_like_script,
    parse_direct_prompt,
    parse_script,
)
from core.storage import (
    APPROVED_QUEUE_FILE,
    DRAFTS_FILE,
    PROCESS_LOCK_FILE,
    append_pending_draft,
    approve_draft,
    enqueue_draft_with_options,
    clear_approved_queue,
    delete_queue_item,
    promote_approved_queue_item,
    read_json,
    save_drafts,
    skip_draft,
)

LOGGER = logging.getLogger("short_video_distributor")

_user_sessions: dict[str, dict[str, Any]] = {}
_trending_topics_cache: dict[str, str] = {}
_queue_run_cache: dict[str, str] = {}
CHOICE_TOPIC_PRESETS: tuple[tuple[str, str], ...] = (
    (
        "📱 Hóng phốt, dính link bẫy",
        "Khỉ chủ tiệm sửa xe và ông chú tò mò hóng một drama đang lan truyền ở bất kỳ đâu (quán cà phê, chợ, đám cưới), "
        "xin link rồi gặp cú lật hài dân gian như bấm nhầm link giả hoặc điện thoại phát loa oang oang khiến ông chú đứng hình chốt 'Đúng là khỉ!'. "
        "Chỉ châm biếm thói hóng hớt; không khai thác clip riêng tư, nội dung nhạy cảm hay khẳng định tin đồn về người thật.",
    ),
    (
        "❓ Hỏi xoáy đáp xoay",
        "Hỏi xoáy đáp xoay hài dân gian ở bối cảnh tự do (bắt chữ nghĩa đen / chơi chữ lươn lẹo): ông chú tra khảo câu đời thường, "
        "khỉ mặt tỉnh queo trả lời bẻ chữ theo nghĩa đen khiến ông chú cạn lời mắng 'Đúng là khỉ!' và khỉ cười vui vẻ hả hê.",
    ),
    (
        "🔥 Khỉ cà khịa ông chú",
        "Ông chú thích sĩ diện, khoe khoang bản lĩnh hoặc chống chế ở bất cứ đâu (đám giỗ, sân bóng, phòng gym); "
        "khỉ bắt bài bằng màn cà khịa lươn lẹo bóc mẽ ngay tại chỗ khiến ông chú quê độ.",
    ),
    (
        "🛠️ Chữa lợn lành thành lợn què",
        "Ông chú nhờ khỉ giúp một việc nhỏ (sửa đồ, nấu ăn, trang trí nhà, chỉ đường); khỉ áp dụng mẹo bá đạo làm một nẻo "
        "khiến kết quả dở khóc dở cười ở bối cảnh tự do.",
    ),
    (
        "💸 Mặc cả & bảng giá bá đạo",
        "Ông chú mặc cả ở chợ, quán nước hoặc dịch vụ gì đó bằng lý lẽ khôn lỏi; khỉ phản đòn bằng "
        "phép tính tiền lươn lẹo khiến chú hết đường cãi.",
    ),
    (
        "🏥 Chuyện công sở, bệnh viện, ngân hàng",
        "Khỉ và ông chú đi làm thủ tục ở công sở, bệnh viện hoặc ngân hàng; chú tự tin làm sai giấy tờ, "
        "khỉ chỉ ra chi tiết ngớ ngẩn ngay trước mắt khiến chú đứng hình.",
    ),
    (
        "📱 Bắt trend mạng xã hội",
        "Đú trend / công nghệ nửa mùa: khỉ và ông chú thử công nghệ mới (livestream bán hàng, AI, định vị, quay tóp tóp) "
        "nhưng thao tác ngược đời dẫn tới cú nổ hài hước; không bịa chuyện về người thật.",
    ),
    (
        "😅 Ông chú sợ nóc nhà",
        "Ông chú vỗ ngực khoe làm chủ gia đình trước mặt khỉ nhưng lập tức đổi giọng ngoan ngoãn khi nóc nhà gọi điện hoặc kiểm tra quỹ đen; "
        "khỉ chớp thời cơ trêu chọc đắc thắng.",
    ),
    (
        "🏘️ Hàng xóm xóm trọ",
        "Khỉ và ông chú bị cuốn vào chuyện hàng xóm như đậu xe chắn cửa, hát karaoke hay mượn đồ không trả; "
        "giải quyết bằng mẹo dân gian lươn lẹo và cú twist bất ngờ.",
    ),
    (
        "🎤 Đấu khẩu bằng thơ",
        "Khỉ và ông chú đấu khẩu bằng câu vần ngắn kiểu ca dao chế dân gian ở bối cảnh tự do; câu đầu nghe đạo lý sâu sắc, "
        "câu sau khỉ bẻ lái châm biếm thói nợ tiền hoặc sợ vợ của chú.",
    ),
    (
        "✈️ Du lịch & đám cưới dở khóc dở cười",
        "Khỉ và ông chú đi du lịch, ăn đám cưới hoặc dự đám giỗ; chú sĩ diện mừng phong bì, đặt phòng hoặc gọi món sai cách, "
        "khỉ bóc mẽ bằng một câu chốt khiến chú há hốc mồm.",
    ),
    (
        "🛒 Chuyện ăn uống đời thường",
        "Khỉ và ông chú tranh luận chuyện chia đồ ăn vặt, bao chầu nhậu hoặc tính tiền quán cóc; "
        "mẹo chia phần khôn lỏi của khỉ ở cảnh cuối khiến chú tức nổ đom đóm mắt.",
    ),
    (
        "🤪 Hỏi ngu hỏi dại",
        "Khỉ hỏi những câu cực ngô nghê nhưng nghe có lý (vì sao gà không biết đi xe máy, trứng có tự đẻ không), "
        "ông chú cố giải thích nghiêm túc rồi tự mắc bẫy logic của chính mình, chốt 'Đúng là khỉ!'.",
    ),
    (
        "🔥 Hót trend hôm nay",
        "Khỉ và ông chú bắt một trend/meme đang hot trên mạng (câu nói viral, thử thách, filter, nhạc trend) ở bối cảnh tự do; "
        "ông chú đú sai cách, khỉ cà khịa. Chỉ dùng trend chung chung, hư cấu, không nhắc người thật hay tin đồn.",
    ),
    (
        "🤖 Hỏi AI, hỏi Google",
        "Ông chú tin sái cổ câu trả lời của AI/chatbot/Google (thực đơn, đường đi, mẹo vặt), khỉ làm theo đúng từng chữ "
        "dẫn tới kết quả dở khóc dở cười.",
    ),
    (
        "💼 Phỏng vấn xin việc",
        "Khỉ làm nhà tuyển dụng, ông chú đi xin việc khoe thành tích 'nổ' tưng bừng; khỉ hỏi một câu xoáy bóc mẽ ngay tại chỗ.",
    ),
    (
        "💘 Tỏ tình & xem mắt",
        "Ông chú nhờ khỉ làm quân sư tỏ tình hoặc đi xem mắt hộ; khỉ chỉ chiêu bá đạo khiến buổi hẹn rẽ sang hướng không ai ngờ.",
    ),
    (
        "🍜 Review quán xá, ăn uống",
        "Khỉ và ông chú đi review quán ăn, cà phê, trà sữa kiểu 'food reviewer'; chú chê bai làm màu, "
        "khỉ phát hiện chú vừa chê vừa vét sạch đĩa.",
    ),
    (
        "⛽ Giá cả, lương thưởng, vé Tết",
        "Chuyện ví tiền thường ngày (giá xăng, giá vàng, vé xe Tết, lì xì, tiền điện) kể bằng giọng hài: ông chú than nghèo kể khổ, "
        "khỉ tính toán lươn lẹo khiến chú tắt đài. Chỉ hài đời thường, không số liệu thật.",
    ),
    (
        "🧙 Thầy bói & mê tín vui",
        "Khỉ làm thầy bói/thầy phong thủy tay ngang, phán một câu mập mờ, ông chú hoảng hồn làm theo rồi nhận ra bị 'dắt mũi'; "
        "giữ tông hài nhẹ nhàng, không đả kích tín ngưỡng.",
    ),
    (
        "⚽ Bóng đá & thi đấu hài hước",
        "Khỉ và ông chú xem bóng đá, chơi cầu lông, đá cờ hoặc thi đấu phong trào; chú tự nhận mình là cao thủ nhưng thua khỉ ở chi tiết nhỏ nhất.",
    ),
)

TELEGRAM_BOT_COMMANDS = [
    BotCommand("gemini", "Đưa ý tưởng → Gemini gợi ý kịch bản → duyệt"),
    BotCommand("choice", "Lấy ý tưởng kịch bản từ Gemini"),
    BotCommand("new", "Dán kịch bản có sẵn để tạo video"),
    BotCommand("direct", "Dán prompt Flow trực tiếp, không dùng Gemini"),
    BotCommand("hang_doi", "Xem các kịch bản đang chờ render"),
    BotCommand("quality", "Chọn chất lượng tải video 720p / 1080p"),
    BotCommand("flow", "Xem / đổi cấu hình Google Flow"),
    BotCommand("flowcheck", "Kiểm tra giao diện Flow (ảnh chụp + nút bot tìm thấy), không tốn credit"),
    BotCommand("thoai", "Bóc lời thoại từ link video TikTok"),
    BotCommand("meme", "Kho meme: thêm video/GIF meme, chọn meme chèn vào đoạn cười nhất"),
    BotCommand("lich", "🗓 Lịch khỉ & người (mỗi giờ: 🗣️ khỉ + người hoặc 🐒 chỉ khỉ)"),
    BotCommand("lich_kids", "🧒 Lịch đăng thiếu nhi @baby (Antigravity tự nghĩ, chỉ Flow)"),
    BotCommand("y", "Kho ý tưởng: /y <ý/link> · /y nguon <yt tên kênh | tt @id | fb trang>"),
    BotCommand("quet", "Menu quét video hay nhất từ Facebook / TikTok / YouTube → tạo prompt"),
    BotCommand("kids", "🧒 Video thiếu nhi @baby (chỉ Flow): /kids · /kids en (tiếng Anh) · /kids <chủ đề>"),
    BotCommand("sanpham", "🛍 Quảng cáo sản phẩm TikTok (@male / @female, gửi ảnh sản phẩm)"),
    BotCommand("phim", "🎬 Làm phim nhiều tập (4 bước): dán link → ghép tập → duyệt đăng FB (nhãn AI)"),
    BotCommand("agent", "Flow Agent: dán lời thoại → 1 prompt tạo N đoạn, tải & ghép"),
    BotCommand("skill", "Skill viết kịch bản: xem phiên bản, import SKILL.md mới"),
    BotCommand("import", "Import video / link Reel FB·TikTok·Shorts → caption, đăng MXH"),
    BotCommand("post_video", "Gửi video → tự che logo + ghép meme → đăng YT (có intro) / FB cá nhân / cả 2"),
    BotCommand("ghep", "Ghép nhiều video → tùy chọn bỏ meme đoạn hay nhất (Antigravity) & intro YouTube"),
    BotCommand("xoalogo", "Xóa logo ✦ Gemini/Veo khỏi video, không cắt khung"),
    BotCommand("chelogo", "Che logo ✦ bằng nhãn dán khỉ & chú (vừa đủ che logo)"),
    BotCommand("chedangky", "Che logo bằng nút ▶ ĐÃ ĐĂNG KÝ 🔔 (đăng YouTube, giữ 1080p)"),
    BotCommand("chuyen916", "Đổi video 16:9 → 9:16 (mờ viền trên dưới, không cắt ảnh, đăng YT Shorts)"),
    BotCommand("chuyen169", "Đổi video 9:16 → 16:9 (mờ viền hai bên, không cắt ảnh, đăng YT ngang)"),
    BotCommand("doikhung", "Tự động đảo khung 16:9 ↔ 9:16 (mờ viền, không cắt ảnh)"),
    BotCommand("log", "Xem log: crawl thoại, lỗi, mới nhất"),
    BotCommand("account", "Tài khoản Flow: tên, kiểm tra phiên đăng nhập"),
    BotCommand("check_api", "Kiểm tra kết nối API Facebook & YouTube trước khi đăng"),
    BotCommand("don_dep", "Dọn dẹp: xóa video trong storage/downloads + Downloads của Windows"),
    BotCommand("code", "Vibe code qua Antigravity: nhắn yêu cầu sửa code ngay từ Telegram"),
    BotCommand("server", "Trạng thái server, dừng worker ngầm, restart"),
]


async def register_bot_commands(bot: Bot) -> None:
    """Replace default and configured-chat menus with supported bot actions."""
    await bot.set_my_commands(TELEGRAM_BOT_COMMANDS)
    chat_id = get_setting("TELEGRAM_CHAT_ID")
    await bot.set_my_commands(
        TELEGRAM_BOT_COMMANDS,
        scope=BotCommandScopeChat(chat_id=chat_id),
    )


def _opt_setting(key: str, default: str) -> str:
    try:
        val = get_setting(key, default)
        return val.strip() if isinstance(val, str) and val.strip() else default
    except (KeyError, ValueError):
        return default


def _character_pairs() -> list[tuple[str, str]]:
    char1_tag = _opt_setting("CHARACTER_1_TAG", "@khi")
    char1_voice = _opt_setting("CHARACTER_1_VOICE", "@Voice_Khi")
    char2_tag = _opt_setting("CHARACTER_2_TAG", "@nguoi")
    char2_voice = _opt_setting("CHARACTER_2_VOICE", "@Voice_Nguoi")
    return [(char1_tag, char1_voice), (char2_tag, char2_voice)]


def _is_authorized_chat(chat_id: str | int | None) -> bool:
    try:
        configured = get_setting("TELEGRAM_CHAT_ID")
        return str(chat_id or "").strip() == str(configured).strip()
    except Exception:
        return False


def _get_session(chat_id: str | int) -> dict[str, Any]:
    cid = str(chat_id)
    if cid not in _user_sessions:
        _user_sessions[cid] = {"state": "idle", "theme": ""}
    return _user_sessions[cid]


def _reset_session(chat_id: str | int) -> None:
    _user_sessions[str(chat_id)] = {"state": "idle", "theme": ""}


def _resolve_scene_speaker(scene: dict[str, Any]) -> str:
    voice = str(scene.get("voice") or "").strip()
    first_frame = str(scene.get("first_frame") or "").strip()
    prompt = str(scene.get("prompt") or "")

    if "Speaker:" in prompt:
        after_spk = prompt.split("Speaker:", 1)[1].strip()
        spk_tag = after_spk.split()[0] if after_spk else ""
        if "@khi" in spk_tag.lower():
            return "🐒 Khỉ chủ tiệm (@khi)"
        if "@nguoi" in spk_tag.lower():
            return "👨 Ông chú (@nguoi)"
        if spk_tag:
            return spk_tag

    if voice:
        if "khi" in voice.lower():
            return "🐒 Khỉ chủ tiệm (@khi)"
        if "nguoi" in voice.lower():
            return "👨 Ông chú (@nguoi)"
        return voice

    if first_frame:
        tags = [t for t in re.findall(r"@[\w.]+", first_frame) if not t.lower().startswith("@voice")]
        if tags:
            first_char = tags[0].lower()
            if "khi" in first_char:
                return "🐒 Khỉ chủ tiệm (@khi)"
            if "nguoi" in first_char:
                return "👨 Ông chú (@nguoi)"
            return tags[0]

    return "Nhân vật"


def _resolve_scene_text(scene: dict[str, Any]) -> tuple[str, str]:
    narration = str(scene.get("narration") or "").strip()
    if narration:  # 🧒 kids scene: storyteller line + @baby's short line
        baby_line = str(scene.get("baby_line") or "").strip()
        return "📖 Người kể", f'"{narration}"' + (f' · 👶 Bé: "{baby_line}"' if baby_line else "")
    speaker = _resolve_scene_speaker(scene)
    dialogue = str(scene.get("dialogue") or "").strip()
    if dialogue:
        return speaker, f'"{dialogue}"'

    prompt_text = str(scene.get("prompt") or "").strip()
    quotes = re.findall(r'"([^"]+)"', prompt_text)
    if quotes:
        return speaker, f'"{quotes[0]}"'

    if scene.get("scene_title"):
        return speaker, str(scene["scene_title"]).strip()

    return speaker, prompt_text


def _format_idea(
    idea: dict[str, Any],
    index: int,
    status_label: str | None = None,
) -> str:
    title = escape_markdown(idea.get("title", f"Kịch bản {index}")[:80], version=2)
    header = f"🎬 *Kịch bản {index}: {title}*"
    if status_label:
        header += f" — *{escape_markdown(status_label, version=2)}*"
    lines = [header]

    from core import kids

    if kids.is_kids_idea(idea):
        fmt = kids.FORMAT_LABELS.get(kids.script_format(idea), "")
        lang = kids.LANGUAGE_LABELS[kids.language_of(idea)]
        lines.append(
            f"\n🧒 *Video thiếu nhi* — {escape_markdown(fmt, version=2)} · {escape_markdown(lang, version=2)}"
            " · YouTube: Made for kids"
        )
    twist = idea.get("twist_highlight") or idea.get("twist_summary")
    if twist:
        lines.append(f"\n💡 *Cốt truyện:* {escape_markdown(str(twist)[:350], version=2)}")
    elif idea.get("setting"):
        lines.append(f"\n📍 *Bối cảnh:* {escape_markdown(str(idea['setting'])[:200], version=2)}")

    scenes = [s for s in idea.get("scenes", []) if isinstance(s, dict)]
    if scenes:
        lines.append("\n🎭 *Nội dung các cảnh:*")
        for scene_index, scene in enumerate(scenes, start=1):
            dur = str(scene.get("duration") or "").strip()
            if dur and dur != "auto":
                raw_label = f"Scene {scene_index} ({dur})"
            else:
                raw_label = f"Scene {scene_index}"
            scene_label = escape_markdown(raw_label, version=2)
            speaker, text = _resolve_scene_text(scene)
            esc_speaker = escape_markdown(speaker, version=2)
            esc_text = escape_markdown(text, version=2)
            lines.append(f"• *{scene_label}:* {esc_speaker}: {esc_text}")

    viral_quote = str(idea.get("viral_quote") or "").strip().strip('"')
    if viral_quote:
        lines.append(f"\n🔥 *Thoại viral:* \"{escape_markdown(viral_quote[:150], version=2)}\"")

    if status_label:
        lines.append(f"\n{escape_markdown(status_label, version=2)}")

    return "\n".join(lines)[:4000]


def _find_draft_and_index(draft_id: str) -> tuple[dict[str, Any] | None, int]:
    drafts = read_json(DRAFTS_FILE, [])
    if not isinstance(drafts, list):
        return None, 1
    for index, item in enumerate(drafts, start=1):
        if isinstance(item, dict) and item.get("id") == draft_id:
            return item, index
    return None, 1


async def send_draft_ideas(
    ideas: list[dict[str, Any]], bot: Bot | None = None, auto_produce: bool = False,
    schedule: dict[str, Any] | None = None, send_prompts: bool = True,
) -> list[dict[str, Any]]:
    """Save the scripts as drafts and send their cards (+ the raw Flow prompts). With auto_produce
    the drafts skip the approve step: they go straight into the video queue — sent to Telegram, and
    with `schedule` (a 🚀 Đăng ngay block) also posted to its targets once rendered."""
    chat_id = get_setting("TELEGRAM_CHAT_ID")
    new_drafts = [
        {"id": uuid.uuid4().hex[:16], "idea": idea, "state": "pending"}
        for idea in ideas
    ]
    existing = read_json(DRAFTS_FILE, [])
    if isinstance(existing, list):
        combined = [
            item
            for item in existing
            if isinstance(item, dict)
            and (
                item.get("state") in {"approved", "processed"}
                # pending /lich ideas must survive: the auto-approve step looks them up later
                or (item.get("schedule") and item.get("state") == "pending")
            )
        ][-30:]
        combined.extend(new_drafts)
    else:
        combined = new_drafts
    save_drafts(combined)
    if auto_produce:
        for draft in new_drafts:
            extra = {"schedule": schedule} if isinstance(schedule, dict) else {}
            if enqueue_draft_with_options(draft["id"], publish=False, notify_progress=True, **extra) > 0:
                draft["state"] = "approved"

    if bot is None:
        async with Bot(get_setting("TELEGRAM_BOT_TOKEN")) as standalone_bot:
            await _send_drafts(standalone_bot, chat_id, new_drafts, send_prompts=send_prompts)
    else:
        await _send_drafts(bot, chat_id, new_drafts, send_prompts=send_prompts)
    if auto_produce and any(d["state"] == "approved" for d in new_drafts):
        _auto_start_video_worker_if_needed(publish=False)
    return new_drafts


async def send_existing_drafts(bot: Bot | None = None) -> int:
    chat_id = get_setting("TELEGRAM_CHAT_ID")
    drafts = read_json(DRAFTS_FILE, [])
    if not isinstance(drafts, list) or not drafts:
        raise ValueError("Chưa có ý tưởng nào được lưu trong storage/drafts.json.")

    reusable = [
        item
        for item in drafts
        if isinstance(item, dict)
        and isinstance(item.get("id"), str)
        and isinstance(item.get("idea"), dict)
    ]
    if not reusable:
        raise ValueError("Không có bản nháp hợp lệ trong storage/drafts.json.")

    for item in reusable:
        if item.get("state") == "skipped":
            item["state"] = "pending"
    save_drafts(reusable)

    if bot is None:
        async with Bot(get_setting("TELEGRAM_BOT_TOKEN")) as standalone_bot:
            await _send_drafts(standalone_bot, chat_id, reusable)
        return len(reusable)
    await _send_drafts(bot, chat_id, reusable)
    return len(reusable)



MADE_FOR_KIDS_BIT = 16
NO_CROP_VEO_BIT = 32  # bit 0 = crop bottom Veo logo ON by default; bit 1 = skip crop


def _default_publish_mask() -> int:
    """🚀 Đăng ngay starts from the 🔍 Quét targets (by default the ones on in 🗓 Lịch đăng)."""
    from core import publish_schedule as ps

    return ps.targets_mask(ps.scan_targets(ps.load_config())) or ps.TARGET_BITS["youtube"]


def _publish_picker_markup(draft_id: str, mask: int) -> InlineKeyboardMarkup:
    """Toggle each platform / Facebook account, YouTube For Kids, and Veo bottom crop, then 🚀 Đăng ngay."""
    from core.facebook import captions as fb_captions
    from core import publish_schedule as ps

    labels = {
        "youtube": "▶️ YouTube",
        "tiktok": "🎵 TikTok",
        "facebook": f"{fb_captions.account_label('personal')} (FB, tự đăng)",
        "facebook_page": f"{fb_captions.account_label('page')} (FB API)",
    }

    def toggle(target: str) -> InlineKeyboardButton:
        on = bool(mask & ps.TARGET_BITS[target])
        return InlineKeyboardButton(
            f"{'✅' if on else '⬜'} {labels[target]}",
            callback_data=f"pubt:{draft_id}:{mask ^ ps.TARGET_BITS[target]}",
        )

    crop_veo = not bool(mask & NO_CROP_VEO_BIT)
    count = len(ps.mask_targets(mask))
    return InlineKeyboardMarkup([
        [toggle("youtube"), toggle("tiktok")],
        [toggle("facebook"), toggle("facebook_page")],
        [
            InlineKeyboardButton(
                f"{'✅' if crop_veo else '⬜'} ✂️ Xóa logo Veo (cắt đáy)",
                callback_data=f"pubt:{draft_id}:{mask ^ NO_CROP_VEO_BIT}",
            ),
        ],
        [InlineKeyboardButton(
            f"🚀 Đăng ngay → {count} nơi" if count else "🚀 Chọn ít nhất 1 nơi",
            callback_data=f"pubgo:{draft_id}:{mask}",
        )],
        [InlineKeyboardButton("↩️ Quay lại", callback_data=f"pubback:{draft_id}")],
    ])


def _draft_slot_picker_markup(draft_id: str, target_lane: str) -> InlineKeyboardMarkup | None:
    """Slot picker for adding a created draft to 🗓 Lịch khỉ & người or 🧒 Lịch thiếu nhi (YouTube only)."""
    from core import publish_schedule as ps

    with ps.lane(target_lane):
        times = ps.slot_times()
        if not times:
            return None
        occupants = ps.slot_occupants()
    lane_code = "k" if target_lane == ps.LANE_KIDS else "c"
    buttons = []
    for when in times:
        occ = occupants.get(when)
        if not occ:
            label = f"🟢 {when:%H:%M %d/%m}"
        elif occ["movable"]:
            label = f"⚠️ {when:%H:%M %d/%m} · có video"
        else:
            label = f"🔒 {when:%H:%M %d/%m} · đã đăng"
        buttons.append(
            InlineKeyboardButton(label, callback_data=f"psat:{lane_code}:{when:%Y%m%d%H%M}:{draft_id}")
        )
    rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
    rows.append([InlineKeyboardButton("↩️ Quay lại", callback_data=f"pubback:{draft_id}")])
    return InlineKeyboardMarkup(rows)


def _draft_action_markup(
    draft_id: str,
    idea: dict[str, Any] | None = None,
    regen_label: str = "🔄 Đổi twist khác",
) -> InlineKeyboardMarkup:
    from core import kids
    from core.antigravity_bridge import is_antigravity_idea

    is_kids = kids.is_kids_idea(idea)
    if is_kids:
        return InlineKeyboardMarkup([
            [
                InlineKeyboardButton("🎬 Duyệt → Gửi Tele", callback_data=f"prod_tele:{draft_id}"),
                InlineKeyboardButton("🧒 Đăng ngay YouTube", callback_data=f"prod_pubk:{draft_id}"),
            ],
            [
                InlineKeyboardButton("🧒 Thêm vào Lịch thiếu nhi (YT)", callback_data=f"prod_schk:{draft_id}"),
            ],
            [InlineKeyboardButton("❌ Bỏ qua", callback_data=f"skip:{draft_id}")],
        ])

    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton("🎬 Duyệt → Gửi Tele", callback_data=f"prod_tele:{draft_id}"),
            InlineKeyboardButton("🚀 Đăng ngay (Khỉ & người)", callback_data=f"prod_pub:{draft_id}"),
        ],
        [
            InlineKeyboardButton("🗓 Lịch khỉ & người", callback_data=f"prod_schc:{draft_id}"),
            InlineKeyboardButton("🧒 Lịch thiếu nhi (YT)", callback_data=f"prod_schk:{draft_id}"),
        ],
    ]
    if isinstance(idea, dict) and (is_antigravity_idea(idea) or idea.get("auto_meme")):
        from core import meme_library

        choice = str(idea.get("meme_choice") or "auto")
        label = meme_library.choice_label(choice)
        if len(label) > 22:
            label = label[:21] + "…"
        rows.append([
            InlineKeyboardButton(
                f"🎭 Meme (sau xóa logo): {label}",
                callback_data=f"meme:a:{draft_id}",
            )
        ])
    rows.append([
        InlineKeyboardButton(regen_label, callback_data=f"regen_twist:{draft_id}"),
        InlineKeyboardButton("❌ Bỏ qua", callback_data=f"skip:{draft_id}"),
    ])
    return InlineKeyboardMarkup(rows)


async def _send_drafts(
    bot: Bot, chat_id: str, drafts: list[dict[str, Any]], send_prompts: bool = True,
) -> None:
    from core.tele.notifier import send_raw_prompts

    for index, draft in enumerate(drafts, start=1):
        is_approved = draft.get("state") == "approved"
        if is_approved:
            keyboard = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            f"✅ Đã Approve kịch bản {index}",
                            callback_data=f"approved_info:{draft['id']}",
                        ),
                    ]
                ]
            )
            status_label = "✅ ĐÃ APPROVE — Đang trong hàng đợi tạo video"
        else:
            keyboard = _draft_action_markup(draft["id"], draft.get("idea"))
            status_label = None
        LOGGER.info("Sending Telegram approval draft %s/%s.", index, len(drafts))
        for attempt in range(1, 4):
            try:
                await bot.send_message(
                    chat_id=chat_id,
                    text=_format_idea(draft["idea"], index, status_label=status_label),
                    parse_mode=ParseMode.MARKDOWN_V2,
                    reply_markup=keyboard,
                )
                if send_prompts:
                    await send_raw_prompts(bot, chat_id, draft["idea"])
                break
            except (TimedOut, NetworkError) as exc:
                if attempt == 3:
                    raise
                LOGGER.warning(
                    "Telegram timeout/network error sending draft %s/%s (attempt %s/3): %s. Retrying...",
                    index,
                    len(drafts),
                    attempt,
                    exc,
                )
                await asyncio.sleep(2.5 * attempt)
        LOGGER.info("Telegram accepted approval draft %s/%s.", index, len(drafts))
        await asyncio.sleep(0.3)


async def send_auth_error_notification(bot: Bot | None = None) -> None:
    chat_id = get_setting("TELEGRAM_CHAT_ID")
    text = (
        "⛔ Phiên đăng nhập Google Flow (auth.json) đã hết hạn hoặc chưa mở được Project.\n"
        "Hệ thống đã DỪNG tạo video (các kịch bản đã Approve vẫn được giữ nguyên trong hàng đợi).\n\n"
        "👉 Bấm nút bên dưới hoặc trên Dashboard để chạy save_flow_auth.py và đăng nhập lại:"
    )
    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "🔑 Chạy save_flow_auth.py (Đăng nhập lại Flow)",
                    callback_data="run_save_flow_auth:now",
                )
            ]
        ]
    )
    if bot is not None:
        await bot.send_message(chat_id=chat_id, text=text, reply_markup=keyboard)
        return
    async with Bot(get_setting("TELEGRAM_BOT_TOKEN")) as standalone_bot:
        await standalone_bot.send_message(
            chat_id=chat_id, text=text, reply_markup=keyboard
        )


def _auto_start_video_worker_if_needed(publish: bool = False) -> None:
    from filelock import FileLock, Timeout

    try:
        lock = FileLock(str(PROCESS_LOCK_FILE), timeout=0)
        with lock:
            pass
    except Timeout:
        LOGGER.info(
            "Tiến trình tạo video đã đang chạy ngầm trên server, không cần khởi động lại."
        )
        return

    executable = ROOT_DIR / ".venv" / "Scripts" / "python.exe"
    if not executable.is_file():
        executable = sys.executable
    cmd_mode = "--process-queue" if publish else "--produce-telegram"
    log_file = STORAGE_DIR / "dashboard.log"
    try:
        with log_file.open("ab", buffering=0) as out:
            subprocess.Popen(
                [str(executable), str(ROOT_DIR / "main.py"), cmd_mode],
                cwd=ROOT_DIR,
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        LOGGER.info(
            "🚀 Tự động khởi chạy worker ngầm %s để tạo video ngay sau khi Approve!",
            cmd_mode,
        )
    except Exception as exc:
        LOGGER.warning("Không thể tự khởi động worker ngầm: %s", exc)


async def _run_background_regen_twist(
    bot: Bot, chat_id: str, message: Any, draft: dict[str, Any], index: int
) -> None:
    draft_id = draft["id"]
    old_idea = draft["idea"]
    try:
        new_idea = await asyncio.to_thread(rewrite_idea_twist_or_refine, old_idea, True)
        draft["idea"] = new_idea
        existing = read_json(DRAFTS_FILE, [])
        if isinstance(existing, list):
            for d in existing:
                if isinstance(d, dict) and d.get("id") == draft_id:
                    d["idea"] = new_idea
                    break
            save_drafts(existing)
        keyboard = _draft_action_markup(draft_id, new_idea, regen_label="🔄 Đổi twist khác nữa")
        if message:
            await message.edit_text(
                text=_format_idea(new_idea, index, status_label="✨ ĐÃ ĐỔI TWIST MỚI"),
                parse_mode=ParseMode.MARKDOWN_V2,
                reply_markup=keyboard,
            )
    except Exception as exc:
        LOGGER.exception("Error rewriting twist: %s", exc)
        if message:
            await message.reply_text(f"⚠️ Không thể đổi twist lúc này: {exc}")


async def _run_background_refine_script(
    bot: Bot, chat_id: str, message: Any, draft: dict[str, Any], index: int
) -> None:
    draft_id = draft["id"]
    old_idea = draft["idea"]
    try:
        new_idea = await asyncio.to_thread(rewrite_idea_twist_or_refine, old_idea, False)
        draft["idea"] = new_idea
        existing = read_json(DRAFTS_FILE, [])
        if isinstance(existing, list):
            for d in existing:
                if isinstance(d, dict) and d.get("id") == draft_id:
                    d["idea"] = new_idea
                    break
            save_drafts(existing)
        keyboard = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "🎬 Tạo video → gửi Tele", callback_data=f"prod_tele:{draft_id}"
                    ),
                    InlineKeyboardButton(
                        "🚀 Đăng ngay (Khỉ & người)", callback_data=f"prod_pub:{draft_id}"
                    ),
                ],
                [
                    InlineKeyboardButton(
                        "🗓 Lịch khỉ & người", callback_data=f"prod_schc:{draft_id}"
                    ),
                    InlineKeyboardButton(
                        "🧒 Lịch thiếu nhi (YT)", callback_data=f"prod_schk:{draft_id}"
                    ),
                ],
                [
                    InlineKeyboardButton(
                        "🔄 Đổi twist khác", callback_data=f"regen_twist:{draft_id}"
                    ),
                    InlineKeyboardButton(
                        "❌ Hủy bỏ", callback_data=f"skip:{draft_id}"
                    ),
                ],
            ]
        )
        if message:
            await message.edit_text(
                text=_format_idea(
                    new_idea, index, status_label="💡 GEMINI ĐÃ TỐI ƯU THOẠI & TWIST"
                ),
                parse_mode=ParseMode.MARKDOWN_V2,
                reply_markup=keyboard,
            )
    except Exception as exc:
        LOGGER.exception("Error refining script: %s", exc)
        if message:
            await message.reply_text(f"⚠️ Không thể tối ưu lúc này: {exc}")


async def handle_approval_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.callback_query
    if query is None or query.data is None:
        return
    if str(query.message.chat_id if query.message else "") != get_setting(
        "TELEGRAM_CHAT_ID"
    ):
        await query.answer("Bạn không có quyền sử dụng nút này.", show_alert=True)
        return

    action, _, draft_id = query.data.partition(":")
    if action in {"direct_toggle", "direct_confirm", "direct_cancel"}:
        message = query.message
        session = _get_session(message.chat_id if message else "")
        parts = query.data.split(":")
        collection_id = parts[1] if len(parts) > 1 else ""
        if (
            message is None
            or session.get("state") != "selecting_direct_scenes"
            or session.get("direct_collection_id") != collection_id
        ):
            await query.answer("Phiên chọn cảnh đã hết hạn.", show_alert=True)
            return

        scenes = session["direct_scenes"]
        selected = session["direct_selected"]
        if action == "direct_toggle":
            try:
                scene_index = int(parts[2])
            except (IndexError, ValueError):
                await query.answer("Cảnh không hợp lệ.", show_alert=True)
                return
            if not 0 <= scene_index < len(scenes):
                await query.answer("Cảnh không hợp lệ.", show_alert=True)
                return
            if scene_index in selected:
                selected.remove(scene_index)
            else:
                selected.add(scene_index)
            await query.edit_message_text(
                text=_direct_scene_selection_text(scenes, selected),
                reply_markup=_direct_scene_selection_markup(
                    collection_id, scenes, selected
                ),
            )
            await query.answer()
            return

        if action == "direct_cancel":
            _reset_session(message.chat_id)
            await query.answer("Đã hủy.")
            await query.edit_message_text("👌 Đã hủy chọn cảnh.")
            await message.reply_text(
                "Bạn có thể bắt đầu lại từ menu bên dưới.",
                reply_markup=main_menu_keyboard(),
            )
            return

        chosen_scenes = [
            scene for index, scene in enumerate(scenes) if index in selected
        ]
        if not chosen_scenes:
            await query.answer("Hãy chọn ít nhất một cảnh.", show_alert=True)
            return

        idea = {
            "title": "Prompt trực tiếp từ Telegram",
            "source": "telegram_direct",
            "scenes": chosen_scenes,
        }
        _reset_session(message.chat_id)
        await query.answer("Đã xác nhận các cảnh.")
        await query.edit_message_text(
            f"✅ Đã xác nhận {len(chosen_scenes)} cảnh. Chọn cách tạo video bên dưới."
        )
        await _send_script_draft_preview(
            message,
            idea,
            source="telegram_direct",
            allow_refine=False,
        )
        await message.reply_text(
            "Menu chính:",
            reply_markup=main_menu_keyboard(),
        )
        return

    if action == "set_quality":
        from core.config import set_runtime_pref

        quality = "1080" if draft_id == "1080" else "720"
        set_runtime_pref("FLOW_DOWNLOAD_QUALITY", quality)
        await query.answer(f"Đã chọn tải video {quality}p")
        try:
            await query.edit_message_text(
                f"✅ Chất lượng tải video Flow: *{quality}p* (áp dụng cho các video tiếp theo).",
                parse_mode=ParseMode.MARKDOWN,
            )
        except Exception:
            pass
        return

    if action == "run_save_flow_auth":
        executable = ROOT_DIR / ".venv" / "Scripts" / "python.exe"
        if not executable.is_file():
            executable = sys.executable
        try:
            subprocess.Popen(
                [
                    str(executable),
                    str(ROOT_DIR / "scripts" / "save_flow_auth.py"),
                    "--auto-save",
                ],
                cwd=ROOT_DIR,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            await query.answer(
                "🔑 Đã mở trình duyệt đăng nhập Flow (save_flow_auth.py) trên máy tính!",
                show_alert=True,
            )
        except Exception as exc:
            LOGGER.exception("Could not launch save_flow_auth.py from Telegram.")
            await query.answer(f"Không mở được trình duyệt: {exc}", show_alert=True)
        return

    if action == "approved_info":
        await query.answer(
            "✅ Kịch bản này đã được Approve và đang trong hàng đợi tạo video!",
            show_alert=False,
        )
        return

    if action == "queue_del":
        item_id = _queue_run_cache.get(draft_id)
        if not item_id:
            await query.answer("Nút đã hết hạn. Mở lại 📋 Hàng đợi.", show_alert=True)
            return
        removed = await asyncio.to_thread(delete_queue_item, item_id)
        busy = await asyncio.to_thread(server_control.worker_lock_busy)
        if not removed:
            await query.answer("Mục này không còn trong hàng đợi.")
        elif busy:
            await query.answer(
                "🗑 Đã xoá khỏi hàng đợi. Nếu worker đang render đúng kịch bản này thì nó vẫn chạy nốt; "
                "dừng hẳn bằng 🗑 Xoá tất cả hoặc /server → ⏹ Dừng worker.",
                show_alert=True,
            )
        else:
            await query.answer("🗑 Đã xoá khỏi hàng đợi.")
        LOGGER.info("🗑 Telegram: xoá kịch bản %s khỏi hàng đợi (removed=%s).", item_id, removed)
        await _edit_queue_status(query)
        return

    if action == "queue_clear":
        if draft_id == "ask":
            count = len(read_json(APPROVED_QUEUE_FILE, []) or [])
            await query.answer()
            await query.edit_message_text(
                f"🗑 <b>Xoá tất cả {count} kịch bản trong hàng đợi?</b>\n"
                "Worker đang render (nếu có) sẽ bị dừng để không tạo tiếp. Kịch bản quay về trạng thái "
                "chờ duyệt, không bị mất.",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton("✅ Xoá hết", callback_data="queue_clear:yes"),
                            InlineKeyboardButton("⬅️ Thôi", callback_data="queue_clear:no"),
                        ]
                    ]
                ),
            )
            return
        if draft_id == "yes":
            if not system_bot.claim_update(update.update_id):
                await query.answer()
                return
            await query.answer("Đang xoá…")
            try:
                # stop first: a running worker holds its own copy of the queue and would keep rendering
                stopped = await asyncio.to_thread(server_control.stop_workers)
            except Exception:
                LOGGER.exception("Không dừng được worker khi xoá hàng đợi.")
                stopped = []
            cleared = await asyncio.to_thread(clear_approved_queue)
            LOGGER.info("🗑 Telegram: xoá %d kịch bản, dừng %d worker.", cleared, len(stopped))
            note = f"🗑 Đã xoá {cleared} kịch bản khỏi hàng đợi"
            note += f" và dừng {len(stopped)} worker." if stopped else "."
            await _edit_queue_status(query, note)
            return
        await query.answer()
        await _edit_queue_status(query)
        return

    if action == "queue_run":
        from filelock import FileLock, Timeout

        item_id = _queue_run_cache.get(draft_id)
        if not item_id:
            await query.answer("Nút chọn hàng đợi đã hết hạn. Mở lại /hang_doi.", show_alert=True)
            return

        try:
            with FileLock(str(PROCESS_LOCK_FILE), timeout=0):
                pass
        except Timeout:
            await query.answer(
                "Hàng đợi đang chạy. Đợi chạy xong rồi chọn mục muốn chạy trước nhé.",
                show_alert=True,
            )
            return

        if promote_approved_queue_item(item_id) == 0:
            await query.answer("Mục này không còn trong hàng đợi.", show_alert=True)
            return
        _queue_run_cache.pop(draft_id, None)
        queue = read_json(APPROVED_QUEUE_FILE, [])
        await query.answer("Đã đưa kịch bản lên đầu hàng đợi và bắt đầu chạy.")
        if query.message:
            await _send_queue_status(query.message)
        _auto_start_video_worker_if_needed(
            publish=any(
                isinstance(item, dict) and bool(item.get("publish"))
                for item in queue
            )
        )
        return

    if action == "menu" and draft_id != "cancel":
        await query.answer(
            "⏳ Đang gọi Gemini lấy gợi ý chủ đề..." if draft_id == "suggest_topics" else None
        )
        if query.message:
            await _run_menu_action(query.message, draft_id)
        return

    if action == "menu":
        chat_id = str(query.message.chat_id if query.message else "")
        if draft_id == "cancel":
            _reset_session(chat_id)
            await query.answer("Đã hủy.")
            if query.message:
                try:
                    await query.edit_message_text("❌ Đã hủy thao tác.")
                except Exception:
                    pass
            return

    if action == "pick_topic":
        topic = _trending_topics_cache.get(draft_id, "")
        if not topic:
            await query.answer("Chủ đề không còn khả dụng.", show_alert=True)
            return
        topic_label, source_separator, source_note = topic.partition(
            "\nNguồn tham khảo: "
        )
        chat_id = str(query.message.chat_id if query.message else "")
        session = _get_session(chat_id)
        session["theme"] = topic
        session.pop("brief_type", None)
        await query.answer(f"Đã chọn: {topic_label[:25]}...")
        if query.message:
            keyboard = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton("⚡ 3 kịch bản", callback_data="gen_count:3"),
                        InlineKeyboardButton("⭐ 5 kịch bản", callback_data="gen_count:5"),
                        InlineKeyboardButton("🔥 10 kịch bản", callback_data="gen_count:10"),
                    ],
                    [
                        InlineKeyboardButton("❌ Hủy", callback_data="menu:cancel"),
                    ],
                ]
            )
            source_details = (
                f"\n\n{escape_markdown('Nguồn tham khảo: ' + source_note, version=2)}"
                if source_separator
                else ""
            )
            await query.message.reply_text(
                f"💡 *Chủ đề đã chọn:*\n_{escape_markdown(topic_label, version=2)}_"
                f"{source_details}\n\n"
                "👉 Hãy chọn số lượng kịch bản bạn muốn Gemini tạo:",
                parse_mode=ParseMode.MARKDOWN_V2,
                reply_markup=keyboard,
            )
        return

    if action == "gen_count":
        count = int(draft_id) if draft_id.isdigit() else 3
        chat_id = str(query.message.chat_id if query.message else "")
        session = _get_session(chat_id)
        theme = session.get("theme", "").strip()
        display_brief = theme
        if session.get("brief_type") == "situation" and theme:
            theme = (
                "TÌNH HUỐNG GỐC CẦN GEMINI CHỈNH SỬA VÀ PHÁT TRIỂN:\n"
                f"{theme}\n"
                "Giữ nguyên mấu chốt gây cười của tình huống gốc, làm rõ logic và "
                "phát triển thành các biến thể kịch bản khác nhau nhưng vẫn bám sát "
                "tình huống này; không đổi sang chủ đề không liên quan."
            )
        _reset_session(chat_id)
        await query.answer(f"⏳ Bắt đầu tạo {count} ý tưởng...")
        if query.message:
            await query.edit_message_text(
                f"🤖 *Đang gọi Gemini tạo {count} kịch bản cho chủ đề:*\n_{display_brief or 'Hài đời thường bắt trend'}_\n\n"
                "⏳ Vui lòng đợi trong giây lát, các kịch bản sẽ được gửi đến bên dưới kèm nút Duyệt...",
                parse_mode=ParseMode.MARKDOWN,
            )
            asyncio.create_task(
                _run_background_ideas_generation(
                    context.bot,
                    chat_id,
                    theme,
                    count,
                )
            )
        return

    if action == "prod_pub":  # 🚀 → comedy target picker (kids drafts always post YouTube-only)
        from core import kids

        draft, _index = _find_draft_and_index(draft_id)
        if draft and kids.is_kids_idea(draft.get("idea")):
            action = "prod_pubk"
        else:
            await query.answer("Chọn nơi đăng rồi bấm 🚀 Đăng ngay.")
            if query.message:
                await query.edit_message_reply_markup(
                    reply_markup=_publish_picker_markup(draft_id, _default_publish_mask())
                )
            return

    if action == "prod_pubk":  # 🧒 Kids immediate publish: YouTube ONLY (Made for kids, no outro, no meme)
        from core import publish_schedule as ps

        with ps.lane(ps.LANE_KIDS):
            schedule = ps.now_schedule(["youtube"])
        schedule["made_for_kids"] = True
        schedule["crop_veo"] = True
        pos = enqueue_draft_with_options(
            draft_id, publish=False, notify_progress=True, schedule=schedule
        )
        label_action = "Tạo video & Đăng ngay → ▶️ YouTube (Made for kids)"
        message = (
            f"✅ Đã đưa vào hàng đợi #{pos} ({label_action})!"
            if pos > 0
            else "Kịch bản không còn khả dụng."
        )
        await query.answer(message)
        if query.message and pos > 0:
            draft, index = _find_draft_and_index(draft_id)
            if draft and isinstance(draft.get("idea"), dict):
                badge = f"🧒 ĐÃ DUYỆT (Hàng đợi #{pos}) — {label_action}"
                updated_keyboard = InlineKeyboardMarkup(
                    [[InlineKeyboardButton(f"🧒 Đang trong hàng đợi #{pos}", callback_data=f"approved_info:{draft_id}")]]
                )
                await query.edit_message_text(
                    text=_format_idea(draft["idea"], index, status_label=badge),
                    parse_mode=ParseMode.MARKDOWN_V2,
                    reply_markup=updated_keyboard,
                )
            _auto_start_video_worker_if_needed(publish=False)
        return

    if action in {"prod_schc", "prod_schk"}:
        from core import publish_schedule as ps

        target_lane = ps.LANE_KIDS if action == "prod_schk" else ps.LANE_COMEDY
        picker = await asyncio.to_thread(_draft_slot_picker_markup, draft_id, target_lane)
        if picker is None:
            cmd = "/lich_kids" if target_lane == ps.LANE_KIDS else "/lich"
            await query.answer(f"Chưa có giờ đăng — vào {cmd} → ➕ Thêm giờ trước.", show_alert=True)
            return
        lane_hint = "🧒 Lịch thiếu nhi (chỉ YouTube)" if target_lane == ps.LANE_KIDS else "🗓 Lịch khỉ & người"
        await query.answer(f"Chọn khung giờ trong {lane_hint}.")
        if query.message:
            await query.edit_message_reply_markup(reply_markup=picker)
        return

    if action in {"psat", "psok"}:
        from datetime import datetime
        from core import publish_schedule as ps

        parts = draft_id.split(":", 2)
        if len(parts) != 3:
            await query.answer()
            return
        lane_code, raw_time, target_draft_id = parts
        target_lane = ps.LANE_KIDS if lane_code == "k" else ps.LANE_COMEDY
        try:
            when = datetime.strptime(raw_time, "%Y%m%d%H%M")
        except ValueError:
            await query.answer()
            return
        if action == "psat":
            def _check_slot() -> Any:
                with ps.lane(target_lane):
                    return ps.slot_occupants().get(when)

            occupant = await asyncio.to_thread(_check_slot)
            if occupant and occupant.get("id") != target_draft_id:
                if not occupant["movable"]:
                    await query.answer(
                        "Giờ đó đã đăng / đang đăng video khác — không đổi được, chọn giờ khác.",
                        show_alert=True,
                    )
                    return
                await query.answer(f"Khung {when:%H:%M} đã có video — bấm xác nhận để đổi.")
                if query.message:
                    confirm_markup = InlineKeyboardMarkup([
                        [InlineKeyboardButton(
                            f"✅ Vẫn xếp {when:%H:%M %d/%m} (đẩy video cũ)",
                            callback_data=f"psok:{lane_code}:{raw_time}:{target_draft_id}",
                        )],
                        [InlineKeyboardButton(
                            "↩️ Chọn giờ khác",
                            callback_data=f"prod_sch{lane_code}:{target_draft_id}",
                        )],
                    ])
                    await query.edit_message_reply_markup(reply_markup=confirm_markup)
                return

        def _assign() -> dict[str, Any]:
            with ps.lane(target_lane):
                return ps.assign_flow_to_slot(target_draft_id, when)

        try:
            result = await asyncio.to_thread(_assign)
        except ps.SlotError as exc:
            await query.answer(str(exc)[:190], show_alert=True)
            return
        for upload in result["manual"]:
            await import_bot.send_upload_pack(query.get_bot(), str(query.message.chat_id), upload)
        pos = result["pos"]
        schedule = result["schedule"]
        when_desc = ps.describe_time(schedule["publish_at"])
        where = "YouTube (Made for kids)" if target_lane == ps.LANE_KIDS else ps.platforms_label(schedule)
        lane_label = ps.LANE_LABELS[target_lane]
        await query.answer(f"✅ Đã xếp vào {lane_label} ({when_desc})")
        if query.message:
            draft, index = _find_draft_and_index(target_draft_id)
            if draft and isinstance(draft.get("idea"), dict):
                badge = f"🗓 ĐÃ XẾP LỊCH ({lane_label} · Hàng đợi #{pos}) — đăng {where} {when_desc}"
                updated_keyboard = InlineKeyboardMarkup(
                    [[InlineKeyboardButton(f"🗓 Đã xếp {when:%H:%M %d/%m} (#{pos})",
                                           callback_data=f"approved_info:{target_draft_id}")]]
                )
                await query.edit_message_text(
                    text=_format_idea(draft["idea"], index, status_label=badge),
                    parse_mode=ParseMode.MARKDOWN_V2,
                    reply_markup=updated_keyboard,
                )
            _auto_start_video_worker_if_needed(publish=False)
        return

    if action in {"pubt", "pubback"}:
        draft_id, _, raw_mask = draft_id.partition(":")
        if action == "pubback":
            draft, _index = _find_draft_and_index(draft_id)
            markup = _draft_action_markup(draft_id, (draft or {}).get("idea"))
        else:
            markup = _publish_picker_markup(draft_id, int(raw_mask) if raw_mask.isdigit() else 0)
        await query.answer()
        if query.message:
            await query.edit_message_reply_markup(reply_markup=markup)
        return

    if action in {"prod_tele", "pubgo"}:
        publish = action == "pubgo"
        if publish:
            from core import publish_schedule as ps

            draft_id, _, raw_mask = draft_id.partition(":")
            mask_val = int(raw_mask) if raw_mask.isdigit() else 0
            targets = ps.mask_targets(mask_val)
            if not targets:
                await query.answer("Chọn ít nhất 1 nơi để đăng.", show_alert=True)
                return
            made_for_kids = bool(mask_val & MADE_FOR_KIDS_BIT)
            crop_veo = not bool(mask_val & NO_CROP_VEO_BIT)
            # Rendered like a 🗓 slot that is due now: logo off (+ optional Veo bottom crop) → meme → outro → targets
            schedule = ps.now_schedule(targets)
            schedule["made_for_kids"] = made_for_kids
            schedule["crop_veo"] = crop_veo
            pos = enqueue_draft_with_options(
                draft_id, publish=False, notify_progress=True, schedule=schedule
            )
            extras = []
            if made_for_kids:
                extras.append("For Kids")
            if crop_veo:
                extras.append("cắt logo Veo")
            suffix = f" ({', '.join(extras)})" if extras else ""
            label_action = "Tạo video & Đăng ngay → " + ", ".join(ps.target_label(t) for t in targets) + suffix
        else:
            pos = enqueue_draft_with_options(draft_id, publish=False, notify_progress=True)
            label_action = "Tạo video & gửi Telegram"
        message = (
            f"✅ Đã đưa vào hàng đợi #{pos} ({label_action})!"
            if pos > 0
            else "Kịch bản không còn khả dụng."
        )
        await query.answer(message)
        if query.message and pos > 0:
            draft, index = _find_draft_and_index(draft_id)
            if draft and isinstance(draft.get("idea"), dict):
                icon = "🚀" if publish else "🎬"
                badge = f"{icon} ĐÃ DUYỆT (Hàng đợi #{pos}) — {label_action}"
                updated_keyboard = InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton(
                                f"{icon} Đang trong hàng đợi #{pos}",
                                callback_data=f"approved_info:{draft_id}",
                            )
                        ]
                    ]
                )
                await query.edit_message_text(
                    text=_format_idea(
                        draft["idea"],
                        index,
                        status_label=badge,
                    ),
                    parse_mode=ParseMode.MARKDOWN_V2,
                    reply_markup=updated_keyboard,
                )
            _auto_start_video_worker_if_needed(publish=False)
        return

    if action == "regen_twist":
        draft, index = _find_draft_and_index(draft_id)
        if not draft or not isinstance(draft.get("idea"), dict):
            await query.answer("Kịch bản không còn khả dụng.", show_alert=True)
            return
        await query.answer("⏳ Đang gọi Gemini đổi cú twist mới...")
        chat_id = str(query.message.chat_id if query.message else "")
        asyncio.create_task(
            _run_background_regen_twist(
                context.bot, chat_id, query.message, draft, index
            )
        )
        return

    if action == "refine_script":
        draft, index = _find_draft_and_index(draft_id)
        if not draft or not isinstance(draft.get("idea"), dict):
            await query.answer("Kịch bản không còn khả dụng.", show_alert=True)
            return
        await query.answer("⏳ Đang gọi Gemini tối ưu thoại & twist...")
        chat_id = str(query.message.chat_id if query.message else "")
        asyncio.create_task(
            _run_background_refine_script(
                context.bot, chat_id, query.message, draft, index
            )
        )
        return

    draft, index = _find_draft_and_index(draft_id)
    if action == "approve":
        approved = approve_draft(draft_id, allow_requeue=True)
        message = (
            "✅ Đã Approve, đang đưa vào hàng đợi sản xuất!"
            if approved
            else "Kịch bản không còn khả dụng."
        )
        await query.answer(message)
        if query.message:
            if approved and draft and isinstance(draft.get("idea"), dict):
                updated_keyboard = InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton(
                                f"✅ Đã Approve kịch bản {index}",
                                callback_data=f"approved_info:{draft_id}",
                            )
                        ]
                    ]
                )
                await query.edit_message_text(
                    text=_format_idea(
                        draft["idea"],
                        index,
                        status_label="✅ ĐÃ APPROVE — Đang trong hàng đợi tạo video",
                    ),
                    parse_mode=ParseMode.MARKDOWN_V2,
                    reply_markup=updated_keyboard,
                )
                _auto_start_video_worker_if_needed(publish=False)
            else:
                original_text = (query.message.text or "").strip()
                combined = (
                    f"{original_text}\n\n{message}" if original_text else message
                )
                await query.edit_message_text(text=combined)
        return

    if action == "skip":
        skipped = skip_draft(draft_id)
        message = (
            "❌ Đã bỏ qua kịch bản."
            if skipped
            else "Kịch bản không còn khả dụng."
        )
        await query.answer(message)
        if query.message:
            if skipped and draft and isinstance(draft.get("idea"), dict):
                updated_keyboard = InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton(
                                f"🔄 Duyệt lại kịch bản {index}",
                                callback_data=f"approve:{draft_id}",
                            )
                        ]
                    ]
                )
                await query.edit_message_text(
                    text=_format_idea(
                        draft["idea"],
                        index,
                        status_label="❌ ĐÃ BỎ QUA",
                    ),
                    parse_mode=ParseMode.MARKDOWN_V2,
                    reply_markup=updated_keyboard,
                )
            else:
                original_text = (query.message.text or "").strip()
                combined = (
                    f"{original_text}\n\n{message}" if original_text else message
                )
                await query.edit_message_text(text=combined)
        return

    await query.answer("Lệnh không hợp lệ.", show_alert=True)


def _queue_status_view(note: str = "") -> tuple[str, InlineKeyboardMarkup | None]:
    """Text + buttons of the approved queue (HTML). `note` is shown on top (e.g. 'Đã xoá …')."""
    queue = read_json(APPROVED_QUEUE_FILE, [])
    _queue_run_cache.clear()
    head = f"{note}\n\n" if note else ""
    if not isinstance(queue, list) or not queue:
        return head + "📋 <b>Hàng đợi duyệt hiện đang trống.</b>\nChưa có video nào chờ sản xuất.", None
    lines = [f"📋 <b>Hàng đợi sản xuất video ({len(queue)} kịch bản):</b>"]
    buttons: list[list[InlineKeyboardButton]] = []
    for idx, item in enumerate(queue, start=1):
        if not isinstance(item, dict):
            continue
        idea = item.get("idea", {}) if isinstance(item.get("idea"), dict) else {}
        title = str(idea.get("title", item.get("id", "Kịch bản")))
        pub_tag = "🚀 Tạo & Đăng MXH" if item.get("publish") else "🎬 Tạo & gửi Tele"
        lines.append(f"{idx}. <b>{html.escape(title)}</b> — <i>{pub_tag}</i>")
        item_id = str(item.get("id") or "")
        if item_id:
            token = uuid.uuid4().hex[:12]
            _queue_run_cache[token] = item_id
            buttons.append(
                [
                    InlineKeyboardButton(f"▶ Chạy trước: {title[:30]}", callback_data=f"queue_run:{token}"),
                    InlineKeyboardButton(f"🗑 Xoá #{idx}", callback_data=f"queue_del:{token}"),
                ]
            )
    buttons.append(
        [InlineKeyboardButton(f"🗑 Xoá tất cả ({len(queue)})", callback_data="queue_clear:ask")]
    )
    lines.append(
        "\n<i>“Chạy trước” đưa một mục lên đầu hàng đợi. “🗑 Xoá” bỏ kịch bản khỏi hàng đợi "
        "(nó quay về trạng thái chờ duyệt, không mất).</i>"
    )
    return head + "\n".join(lines), InlineKeyboardMarkup(buttons)


async def _send_queue_status(message: Any) -> None:
    text, markup = _queue_status_view()
    await message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)


async def _edit_queue_status(query: Any, note: str = "") -> None:
    text, markup = _queue_status_view(note)
    try:
        await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
    except BadRequest as exc:  # "message is not modified"
        if "not modified" not in str(exc).lower():
            raise


async def _run_background_ideas_generation(
    bot: Bot,
    chat_id: str | int,
    prompt: str,
    ideas_count: int,
) -> None:
    from core.gemini.idea_generator import generate_ideas
    try:
        ideas = await asyncio.to_thread(
            generate_ideas,
            prompt=prompt,
            scene_count=3,
            duration_seconds=10,
            ideas_count=ideas_count,
        )
        await send_draft_ideas(ideas, bot=bot)
    except Exception as exc:
        LOGGER.exception("Lỗi khi tạo ý tưởng từ Telegram.")
        try:
            await bot.send_message(
                chat_id=chat_id,
                text=f"⚠️ Không tạo được ý tưởng kịch bản: {exc}\nVui lòng thử lại sau.",
            )
        except Exception:
            pass


async def _send_trending_topic_suggestions(message: Any) -> None:
    status_message = await message.reply_text(
        "⏳ Đang lấy tín hiệu Google Trends Việt Nam rồi nhờ Gemini chuyển thành "
        "tình huống hư cấu phù hợp với khỉ và ông chú..."
    )
    try:
        topics = await asyncio.to_thread(suggest_trending_topics, 5)
    except Exception:
        LOGGER.exception("Could not generate trending topic suggestions for Telegram.")
        await status_message.edit_text(
            "⚠️ Chưa lấy/tạo được gợi ý từ Google Trends Việt Nam. Hãy kiểm tra kết nối "
            "Internet, API key/model Gemini và terminal đang chạy bot, sau đó thử lại."
        )
        return

    buttons = []
    for topic in topics:
        short_label = (topic[:38] + "...") if len(topic) > 38 else topic
        token = uuid.uuid4().hex[:8]
        _trending_topics_cache[token] = topic
        buttons.append(
            [
                InlineKeyboardButton(
                    f"💡 {short_label}", callback_data=f"pick_topic:{token}"
                )
            ]
        )
    buttons.append(
        [
            InlineKeyboardButton(
                "🔄 Đổi 5 chủ đề khác", callback_data="menu:suggest_topics"
            )
        ]
    )
    buttons.append([InlineKeyboardButton("❌ Đóng", callback_data="menu:cancel")])
    await status_message.edit_text(
        "🐒 *GỢI Ý TÌNH HUỐNG TỪ GOOGLE TRENDS VIỆT NAM:*\n\n"
        "Mỗi chủ đề có từ khóa, hạng RSS, traffic ước tính và thời điểm lấy dữ liệu. "
        "Đây là tín hiệu tìm kiếm, không đảm bảo video sẽ viral; chủ đề nhạy cảm đã được lọc. "
        "Bấm chọn để Gemini viết kịch bản hư cấu, hoặc bấm *Đổi 5 chủ đề khác*:",
        parse_mode=ParseMode.MARKDOWN,
        reply_markup=InlineKeyboardMarkup(buttons),
    )


async def _send_choice_menu(message: Any) -> None:
    buttons = []
    for label, topic in CHOICE_TOPIC_PRESETS:
        token = uuid.uuid4().hex[:8]
        _trending_topics_cache[token] = topic
        buttons.append(
            InlineKeyboardButton(label, callback_data=f"pick_topic:{token}")
        )

    rows = [buttons[index : index + 2] for index in range(0, len(buttons), 2)]
    rows.extend(
        [
            [
                InlineKeyboardButton(
                    "🧩 Đưa tình huống để Gemini phát triển",
                    callback_data="menu:custom_situation",
                )
            ],
            [
                InlineKeyboardButton(
                    "🎲 Gemini nghĩ thêm 5 chủ đề",
                    callback_data="menu:suggest_topics",
                )
            ],
            [InlineKeyboardButton("❌ Đóng", callback_data="menu:cancel")],
        ]
    )
    await message.reply_text(
        "🐒 *Chọn kiểu kịch bản cho bộ đôi khỉ chủ tiệm sửa xe và ông chú (bối cảnh tự do, không nhất thiết ở tiệm):*\n\n"
        "Có hóng drama, hỏi ngu hỏi dại, trend hot, hỏi AI, phỏng vấn, tỏ tình, review quán và nhiều chuyện đời thường. "
        "Chọn một mục, nhập tình huống riêng nếu muốn, rồi chọn số lượng kịch bản Gemini tạo.",
        parse_mode=ParseMode.MARKDOWN,
        reply_markup=InlineKeyboardMarkup(rows),
    )


# Persistent bottom keyboard (like other bots). Button text -> menu action.
MENU_BUTTONS: tuple[tuple[tuple[str, str], ...], ...] = (
    (("🎬 Làm Phim (4 bước)", "studio_movie"), ("🛍 Quảng cáo SP", "showcase_menu"), ("🧒 Video thiếu nhi", "kids_menu")),
    (("🎭 Kho meme", "meme_library"), ("⚡ Prompt Flow", "direct_prompt"), ("🤖 Agent", "agent_prompt")),
    (("Quét idea from social", "idea_bank"), ("📋 Hàng đợi", "view_queue"), ("🗓 Lịch khỉ & người", "publish_schedule")),
    (("🧒 Lịch thiếu nhi", "kids_schedule"), ("⚙️ Cấu hình", "flow_settings"), ("👤 Tài khoản Flow", "flow_accounts")),
    (("🧽 Xóa logo ✦", "remove_watermark"), ("🎞 Ghép video", "merge_videos"), ("🔄 Đổi 16:9↔9:16", "flip_aspect")),
    (("🎵 Bóc thoại TikTok", "tiktok_transcribe"), ("🖥 Server", "server_control"), ("❌ Hủy", "cancel")),
)
MENU_BUTTON_ACTIONS: dict[str, str] = {
    # old keyboards still on phones until the new one arrives
    "🧠 Kho ý tưởng": "idea_bank",
    "📥 Import video": "remove_watermark",
    # removed from the keyboard (still reachable with /new, /skill …)
    "✍️ Ý tưởng mới": "prompt_theme",
    "🎬 Dán kịch bản": "paste_script",
    "🧾 Skill": "skill",
    "🗓 Lịch đăng": "publish_schedule",
    **{label: action for row in MENU_BUTTONS for label, action in row},
}


def main_menu_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        [[KeyboardButton(label) for label, _ in row] for row in MENU_BUTTONS],
        resize_keyboard=True,
        is_persistent=True,
        input_field_placeholder="Gõ chủ đề video hoặc chọn chức năng…",
    )


# Bump when MENU_BUTTONS changes so the new bottom keyboard is pushed once automatically.
MENU_KEYBOARD_VERSION = "23"
MENU_VERSION_FILE = STORAGE_DIR / "telegram_menu_version.txt"


async def ensure_menu_keyboard(bot: Bot, force: bool = False) -> bool:
    """Send the bottom keyboard to the configured chat once per MENU_KEYBOARD_VERSION.

    A reply keyboard only appears after the bot sends it, so without this the user would have to
    type /menu after every menu change. Returns True when a message was sent.
    """
    try:
        sent_version = MENU_VERSION_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        sent_version = ""
    if sent_version == MENU_KEYBOARD_VERSION and not force:
        return False
    try:
        await bot.send_message(
            chat_id=get_setting("TELEGRAM_CHAT_ID"),
            text=(
                "🎬 *Menu mới đã sẵn sàng* ở bàn phím bên dưới 👇\n"
                "Gõ chủ đề để Gemini lên kịch bản, hoặc bấm chức năng."
            ),
            parse_mode=ParseMode.MARKDOWN,
            reply_markup=main_menu_keyboard(),
        )
    except Exception:
        LOGGER.exception("Không gửi được bàn phím menu Telegram.")
        return False
    try:
        MENU_VERSION_FILE.write_text(MENU_KEYBOARD_VERSION, encoding="utf-8")
    except OSError:
        pass
    LOGGER.info("Đã gửi bàn phím menu Telegram (phiên bản %s).", MENU_KEYBOARD_VERSION)
    return True


async def _run_menu_action(message: Any, action: str) -> None:
    """Shared by the bottom keyboard, the old inline menu buttons and /commands."""
    chat_id = str(message.chat_id)
    _reset_session(chat_id)  # a menu tap always starts fresh (no stale "waiting_*" state)
    transcribe_bot.cancel(chat_id)
    watermark_bot.cancel(chat_id)
    import_bot.cancel(chat_id)
    schedule_bot.cancel(chat_id)
    idea_bank_bot.cancel(chat_id)
    meme_bot.cancel(chat_id)
    merge_bot.cancel(chat_id)
    post_video_bot.cancel(chat_id)
    agent_bot.cancel(chat_id)
    skill_bot.cancel(chat_id)
    session = _get_session(chat_id)

    if action == "prompt_theme":
        session["state"] = "waiting_theme"
        session.pop("brief_type", None)
        await message.reply_text(
            "✍️ *Gửi chủ đề / ý tưởng video*\n"
            "_Ví dụ: vợ giấu quỹ đen, khỉ bán wifi theo cân, thầy bói vỉa hè…_",
            parse_mode=ParseMode.MARKDOWN,
        )
        return
    if action == "custom_situation":
        session["state"] = "waiting_situation"
        session["brief_type"] = "situation"
        await message.reply_text(
            "🧩 *Gửi tình huống thô* — Gemini giữ mấu chốt gây cười và viết thành kịch bản.\n"
            "_Ví dụ: khỉ bán gà, bán 1 con thì biết giá, khách hỏi 2 con thì không biết._",
            parse_mode=ParseMode.MARKDOWN,
        )
        return
    if action == "paste_script":
        session["state"] = "waiting_script"
        await message.reply_text(
            "🎬 *Dán kịch bản có sẵn*\n"
            "Mỗi cảnh bắt đầu bằng `Scene 1 — Input / First Frame: ...`",
            parse_mode=ParseMode.MARKDOWN,
        )
        return
    if action == "direct_prompt":
        session["state"] = "waiting_direct"
        session["direct_scenes"] = []
        await message.reply_text(
            "⚡ *Gửi prompt Flow trực tiếp* (không qua Gemini), mỗi tin nhắn một cảnh.\n"
            "Có thể gửi kèm `Scene 1 — Input / First Frame: ...` hoặc chỉ gửi nội dung prompt.\n"
            "Sau cảnh cuối, bấm “✅ Xong, chọn cảnh” để chọn các cảnh cần chạy chung.",
            parse_mode=ParseMode.MARKDOWN,
        )
        return
    if action == "view_queue":
        await _send_queue_status(message)
        return
    if action == "suggest_topics":
        await message.reply_text("⏳ Đang nhờ Gemini gợi ý chủ đề…")
        await _send_trending_topic_suggestions(message)
        return
    if action == "tiktok_transcribe":
        await transcribe_bot.start_link_mode(message)
        return
    if action == "publish_schedule":
        await schedule_bot.send_menu(message)
        return
    if action == "kids_menu":
        await idea_bank_bot.send_kids_menu(message)
        return
    if action == "kids_schedule":
        await schedule_bot.send_menu(message, "kids")
        return
    if action == "meme_library":
        await meme_bot.send_menu(message)
        return
    if action == "skill":
        await skill_bot.send_menu(message)
        return
    if action == "agent_prompt":
        await agent_bot.start_mode(message)
        return
    if action == "idea_bank":
        await idea_bank_bot.send_menu(message)
        return
    if action == "import_video":
        await import_bot.start_mode(message)
        return
    if action == "remove_watermark":
        await watermark_bot.start_mode(message)
        return
    if action == "flip_aspect":
        await watermark_bot.start_mode(message, mode="flip_aspect")
        return
    if action == "studio_movie":
        await studio_tele_bot.start_mode(message)
        return
    if action == "merge_videos":
        await merge_bot.start_mode(message)
        return
    if action == "view_logs":
        await log_bot.send_menu(message)
        return
    if action in {"flow_settings", "quality"}:
        await flow_settings_bot.send_menu(message)
        return
    if action == "showcase_menu":
        await showcase_bot.send_menu(message)
        return
    if action == "flow_accounts":
        await system_bot.send_accounts(message)
        return
    if action == "server_control":
        await system_bot.send_server(message)
        return
    if action == "cancel":
        _reset_session(chat_id)
        await message.reply_text("👌 Đã hủy thao tác.", reply_markup=main_menu_keyboard())
        return


async def handle_menu_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    message = update.message
    if message is None or not _is_authorized_chat(message.chat_id):
        return
    _reset_session(message.chat_id)
    await message.reply_text(
        "🎬 *Video hài Khỉ & Người*\n"
        "Gõ chủ đề để Gemini lên kịch bản, hoặc chọn chức năng ở bàn phím bên dưới 👇",
        parse_mode=ParseMode.MARKDOWN,
        reply_markup=main_menu_keyboard(),
    )


async def handle_quality_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    message = update.message
    if message is None or not _is_authorized_chat(message.chat_id):
        return
    from core.config import get_runtime_pref

    current = "1080" if get_runtime_pref("FLOW_DOWNLOAD_QUALITY", "720").strip().lower().rstrip("p") == "1080" else "720"
    mark = lambda q: "✅ " if q == current else ""  # noqa: E731
    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(f"{mark('720')}720p (nhẹ, nhanh)", callback_data="set_quality:720"),
                InlineKeyboardButton(f"{mark('1080')}1080p (nét hơn)", callback_data="set_quality:1080"),
            ]
        ]
    )
    await message.reply_text(
        f"🎞 Chất lượng tải video hiện tại: *{current}p*\nChọn chất lượng tải từ Google Flow:",
        parse_mode=ParseMode.MARKDOWN,
        reply_markup=keyboard,
    )


async def handle_queue_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    message = update.message
    if message is None or not _is_authorized_chat(message.chat_id):
        return
    await _send_queue_status(message)


async def _send_script_draft_preview(
    message: Any,
    idea: dict[str, Any],
    source: str,
    allow_refine: bool = True,
) -> None:
    draft_id = uuid.uuid4().hex[:16]
    append_pending_draft(draft_id, idea, source=source)
    from core import kids

    is_kids = kids.is_kids_idea(idea)
    if is_kids:
        buttons = [
            [
                InlineKeyboardButton(
                    "🎬 Tạo video → gửi Tele",
                    callback_data=f"prod_tele:{draft_id}",
                ),
                InlineKeyboardButton(
                    "🧒 Đăng ngay YouTube",
                    callback_data=f"prod_pubk:{draft_id}",
                ),
            ],
            [
                InlineKeyboardButton(
                    "🧒 Thêm vào Lịch thiếu nhi (YT)",
                    callback_data=f"prod_schk:{draft_id}",
                ),
            ],
        ]
    else:
        buttons = [
            [
                InlineKeyboardButton(
                    "🎬 Tạo video → gửi Tele",
                    callback_data=f"prod_tele:{draft_id}",
                ),
                InlineKeyboardButton(
                    "🚀 Đăng ngay (Khỉ & người)",
                    callback_data=f"prod_pub:{draft_id}",
                ),
            ],
            [
                InlineKeyboardButton(
                    "🗓 Lịch khỉ & người",
                    callback_data=f"prod_schc:{draft_id}",
                ),
                InlineKeyboardButton(
                    "🧒 Lịch thiếu nhi (YT)",
                    callback_data=f"prod_schk:{draft_id}",
                ),
            ],
        ]
    if allow_refine:
        buttons.append(
            [
                InlineKeyboardButton(
                    "💡 Gemini sửa thoại & twist",
                    callback_data=f"refine_script:{draft_id}",
                ),
                InlineKeyboardButton("❌ Hủy bỏ", callback_data=f"skip:{draft_id}"),
            ]
        )
    else:
        buttons.append(
            [InlineKeyboardButton("❌ Hủy bỏ", callback_data=f"skip:{draft_id}")]
        )
    await message.reply_text(
        _format_idea(
            idea, 1, status_label="📝 ĐÃ NHẬN KỊCH BẢN — Chọn cách tạo:"
        ),
        parse_mode=ParseMode.MARKDOWN_V2,
        reply_markup=InlineKeyboardMarkup(buttons),
    )


def _direct_scene_selection_markup(
    collection_id: str,
    scenes: list[dict[str, Any]],
    selected: set[int],
) -> InlineKeyboardMarkup:
    buttons = [
        [
            InlineKeyboardButton(
                f"{'✅' if index in selected else '⬜'} Cảnh {index + 1}",
                callback_data=f"direct_toggle:{collection_id}:{index}",
            )
        ]
        for index in range(len(scenes))
    ]
    buttons.append(
        [
            InlineKeyboardButton(
                "✅ Xác nhận các cảnh đã chọn",
                callback_data=f"direct_confirm:{collection_id}",
            ),
            InlineKeyboardButton("❌ Hủy", callback_data=f"direct_cancel:{collection_id}"),
        ]
    )
    return InlineKeyboardMarkup(buttons)


def _direct_scene_selection_text(
    scenes: list[dict[str, Any]], selected: set[int]
) -> str:
    lines = [
        f"📋 Đã nhận {len(scenes)} cảnh. Chọn các cảnh sẽ chạy chung trong một video:",
    ]
    for index, scene in enumerate(scenes):
        _, description = _resolve_scene_text(scene)
        lines.append(
            f"{'✅' if index in selected else '⬜'} Cảnh {index + 1}: {description[:100]}"
        )
    return "\n".join(lines)


async def _show_direct_scene_selection(message: Any, session: dict[str, Any]) -> None:
    scenes = session["direct_scenes"]
    selected = session["direct_selected"]
    await message.reply_text(
        _direct_scene_selection_text(scenes, selected),
        reply_markup=_direct_scene_selection_markup(
            session["direct_collection_id"], scenes, selected
        ),
    )


async def _collect_direct_prompt(
    message: Any, text: str, session: dict[str, Any]
) -> None:
    scenes = session.setdefault("direct_scenes", [])
    try:
        if looks_like_direct_prompt(text):
            idea = parse_direct_prompt(text)
        else:
            idea = parse_direct_prompt(
                f"Scene {len(scenes) + 1} — Input / First Frame: {text}"
            )
    except ScriptParseError as exc:
        await message.reply_text(
            f"⚠️ Không đọc được cảnh này:\n{exc}\n\n"
            "Hãy gửi mỗi cảnh trong một tin nhắn, có thể kèm tiêu đề "
            "`Scene 1 — Input / First Frame: ...` hoặc chỉ gửi nội dung prompt.",
        )
        return

    incoming_scenes = idea["scenes"]
    if len(scenes) + len(incoming_scenes) > 20:
        await message.reply_text(
            "⚠️ Tối đa 20 cảnh. Bấm “✅ Xong, chọn cảnh” để tiếp tục."
        )
        return
    first_number = len(scenes) + 1
    for scene in incoming_scenes:
        scene["scene_title"] = f"Scene {len(scenes) + 1}"
        scenes.append(scene)
    session["state"] = "waiting_direct"
    accepted_count = len(incoming_scenes)
    range_label = (
        f"Cảnh {first_number}"
        if accepted_count == 1
        else f"{accepted_count} cảnh"
    )
    await message.reply_text(
        f"✅ Đã nhận {range_label}. Gửi prompt tiếp theo hoặc bấm “✅ Xong, chọn cảnh”.",
        reply_markup=ReplyKeyboardMarkup(
            [
                [KeyboardButton("✅ Xong, chọn cảnh")],
                [KeyboardButton("❌ Hủy")],
            ],
            resize_keyboard=True,
            input_field_placeholder="Dán prompt cảnh tiếp theo…",
        ),
    )


async def handle_script_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    message = update.message
    if message is None or not _is_authorized_chat(message.chat_id):
        return
    session = _get_session(message.chat_id)
    session["state"] = "waiting_script"
    session["theme"] = ""
    await message.reply_text(
        "🎬 Hãy dán kịch bản có sẵn gồm các Scene được đánh số "
        "(ví dụ: `Scene 1 — ...`). Bot sẽ xử lý mà không gọi Gemini.\n\n"
        "Gõ /cancel nếu muốn hủy.",
        parse_mode=ParseMode.MARKDOWN,
    )


async def handle_direct_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    message = update.message
    if message is None or not _is_authorized_chat(message.chat_id):
        return
    chat_id = str(message.chat_id)
    session = _get_session(chat_id)
    session["state"] = "waiting_direct"
    session["theme"] = ""
    session["direct_scenes"] = []

    text = re.sub(
        r"^/direct(?:@\w+)?(?:\s+|$)",
        "",
        message.text or "",
        count=1,
        flags=re.IGNORECASE,
    ).strip()
    if text:
        await _collect_direct_prompt(message, text, session)
        return

    await message.reply_text(
        "⚡ Gửi prompt Google Flow từng cảnh, mỗi tin nhắn một cảnh. "
        "Có thể gửi kèm tiêu đề `Scene 1 — Input / First Frame: ...` "
        "hoặc chỉ dán nội dung prompt.\n\n"
        "Sau cảnh cuối, bấm “✅ Xong, chọn cảnh” để chọn các cảnh cần chạy chung. "
        "Bot giữ nguyên prompt và không gọi Gemini. Gõ /cancel để hủy.",
        parse_mode=ParseMode.MARKDOWN,
    )


async def handle_cancel_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    message = update.message
    if message is None or not _is_authorized_chat(message.chat_id):
        return
    _reset_session(message.chat_id)
    transcribe_bot.cancel(message.chat_id)
    watermark_bot.cancel(message.chat_id)
    import_bot.cancel(message.chat_id)
    schedule_bot.cancel(message.chat_id)
    idea_bank_bot.cancel(message.chat_id)
    meme_bot.cancel(message.chat_id)
    merge_bot.cancel(message.chat_id)
    post_video_bot.cancel(message.chat_id)
    agent_bot.cancel(message.chat_id)
    skill_bot.cancel(message.chat_id)
    await message.reply_text(
        "👌 Đã hủy thao tác đang chờ. Gõ /menu để mở lại bảng chọn.",
        parse_mode=ParseMode.MARKDOWN,
    )


async def handle_idea_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    message = update.message
    if message is None or not _is_authorized_chat(message.chat_id):
        return
    args = context.args
    theme = " ".join(args).strip() if args else ""
    if not theme:
        session = _get_session(message.chat_id)
        session["state"] = "waiting_theme"
        await message.reply_text(
            "✍️ Hãy gửi chủ đề bạn muốn tạo (Ví dụ: `/idea nói xấu sếp bị bắt quả tang`) hoặc gõ trực tiếp bên dưới:",
            parse_mode=ParseMode.MARKDOWN,
        )
        return
    session = _get_session(message.chat_id)
    session["theme"] = theme
    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("⚡ 3 ý tưởng", callback_data="gen_count:3"),
                InlineKeyboardButton("⭐ 5 ý tưởng", callback_data="gen_count:5"),
                InlineKeyboardButton("🔥 10 ý tưởng", callback_data="gen_count:10"),
            ],
            [
                InlineKeyboardButton("❌ Hủy", callback_data="menu:cancel"),
            ],
        ]
    )
    await message.reply_text(
        f"🎯 Chủ đề: *\"{theme}\"*\n\n❓ Bạn muốn tạo bao nhiêu kịch bản?",
        parse_mode=ParseMode.MARKDOWN,
        reply_markup=keyboard,
    )


async def handle_choice_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    message = update.message
    if message is None or not _is_authorized_chat(message.chat_id):
        return
    await _send_choice_menu(message)


async def handle_text_message(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    message = update.message
    if message is None or not message.text:
        return
    chat_id = str(message.chat_id)
    if not _is_authorized_chat(chat_id):
        return

    text = message.text.strip()
    session = _get_session(chat_id)

    # Skill import first: in that mode every message is part of the pasted SKILL.md.
    if text not in MENU_BUTTON_ACTIONS and await vibe_bot.handle_text(message, text):
        return
    if text not in MENU_BUTTON_ACTIONS and await skill_bot.handle_text(message, text):
        return
    # Kho ý tưởng first: in its add mode a pasted link is an idea, not a /thoai transcription.
    if text not in MENU_BUTTON_ACTIONS and await meme_bot.handle_text(message, text):
        return
    if text not in MENU_BUTTON_ACTIONS and await merge_bot.handle_text(message, text):
        return
    if text not in MENU_BUTTON_ACTIONS and await post_video_bot.handle_text(message, text):
        return
    if text not in MENU_BUTTON_ACTIONS and await idea_bank_bot.handle_text(message, text):
        return
    if text not in MENU_BUTTON_ACTIONS and await agent_bot.handle_text(message, text):
        return
    # 📥 Import, studio_movie & watermark/aspect modes before /thoai so pasted links stay in active mode.
    if text not in MENU_BUTTON_ACTIONS and await studio_tele_bot.handle_text(message, text):
        return
    if text not in MENU_BUTTON_ACTIONS and await import_bot.handle_text(message, text):
        return
    if text not in MENU_BUTTON_ACTIONS and await watermark_bot.handle_text(message, text):
        return
    if text not in MENU_BUTTON_ACTIONS and await transcribe_bot.handle_text(message, text):
        return
    if text not in MENU_BUTTON_ACTIONS and await schedule_bot.handle_text(message, text):
        return

    if session.get("state") == "waiting_direct":
        if text == "✅ Xong, chọn cảnh":
            scenes = session.get("direct_scenes", [])
            if not scenes:
                await message.reply_text(
                    "⚠️ Chưa có cảnh nào. Hãy gửi ít nhất một prompt trước."
                )
                return
            session["state"] = "selecting_direct_scenes"
            session["direct_collection_id"] = uuid.uuid4().hex[:10]
            session["direct_selected"] = set(range(len(scenes)))
            await message.reply_text(
                f"✅ Đã nhận {len(scenes)} cảnh.",
                reply_markup=ReplyKeyboardRemove(),
            )
            await _show_direct_scene_selection(message, session)
            return
        if text == "❌ Hủy":
            _reset_session(chat_id)
            await message.reply_text(
                "👌 Đã hủy thao tác.",
                reply_markup=main_menu_keyboard(),
            )
            return
        await _collect_direct_prompt(message, text, session)
        return

    if text in MENU_BUTTON_ACTIONS:
        await _run_menu_action(message, MENU_BUTTON_ACTIONS[text])
        return

    # 1. Direct prompt pasted (e.g. Scene 1 (6 giây – Nhắc nhở lùi xe)...)
    if looks_like_direct_prompt(text):
        _reset_session(chat_id)
        session = _get_session(chat_id)
        session["state"] = "waiting_direct"
        await _collect_direct_prompt(message, text, session)
        return

    # 2. Direct script pasted (Scene 1 — Input / First Frame...)
    if looks_like_script(text):
        _reset_session(chat_id)
        try:
            idea = parse_script(text, characters=_character_pairs())
        except ScriptParseError as exc:
            await message.reply_text(
                f"⚠️ *Không thể đọc kịch bản:*\n{exc}\n\n"
                "Hãy kiểm tra lại kịch bản có định dạng `Scene 1 — Input / First Frame: ...` và câu thoại trong ngoặc kép.",
                parse_mode=ParseMode.MARKDOWN,
            )
            return

        await _send_script_draft_preview(
            message, idea, source="telegram_script"
        )
        return

    # 2. Waiting for theme
    if session.get("state") in {"waiting_theme", "waiting_situation"}:
        is_situation = session["state"] == "waiting_situation"
        session["theme"] = text
        session["state"] = "waiting_count"
        keyboard = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "⚡ 3 ý tưởng", callback_data="gen_count:3"
                    ),
                    InlineKeyboardButton(
                        "⭐ 5 ý tưởng", callback_data="gen_count:5"
                    ),
                    InlineKeyboardButton(
                        "🔥 10 ý tưởng", callback_data="gen_count:10"
                    ),
                ],
                [
                    InlineKeyboardButton("❌ Hủy", callback_data="menu:cancel"),
                ],
            ]
        )
        await message.reply_text(
            (
                f"🧩 Tình huống gốc: *\"{text}\"*\n\n"
                "Gemini sẽ giữ mấu chốt rồi phát triển thành các biến thể kịch bản.\n\n"
                "❓ Bạn muốn Gemini tạo bao nhiêu kịch bản?"
                if is_situation
                else f"🎯 Chủ đề: *\"{text}\"*\n\n❓ Bạn muốn Gemini tạo bao nhiêu kịch bản?"
            ),
            parse_mode=ParseMode.MARKDOWN,
            reply_markup=keyboard,
        )
        return

    # 3. Waiting for script but didn't match format
    if session.get("state") == "waiting_script":
        await message.reply_text(
            "⚠️ Nội dung vừa dán chưa có cú pháp `Scene 1 — ...`.\n\n"
            "Hãy đảm bảo kịch bản bắt đầu bằng `Scene 1 — Input / First Frame: ...` hoặc gõ /cancel để hủy.",
            parse_mode=ParseMode.MARKDOWN,
        )
        return

    # 4. Normal text input -> suggest generating ideas with it
    session["theme"] = text
    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "⚡ Tạo 3 ý tưởng", callback_data="gen_count:3"
                ),
                InlineKeyboardButton(
                    "🔥 Tạo 10 ý tưởng", callback_data="gen_count:10"
                ),
            ],
            [
                InlineKeyboardButton("❌ Bỏ qua", callback_data="menu:cancel"),
            ],
        ]
    )
    await message.reply_text(
        f"💡 Bạn có muốn AI tạo kịch bản theo yêu cầu:\n*\"{text[:200]}\"*?",
        parse_mode=ParseMode.MARKDOWN,
        reply_markup=keyboard,
    )


async def handle_flow_settings_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    message = update.message
    if message is None or not _is_authorized_chat(message.chat_id):
        return
    await flow_settings_bot.send_menu(message)


async def handle_flowcheck_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    message = update.message
    if message is None or not _is_authorized_chat(message.chat_id):
        return
    await flowcheck_bot.handle(message, list(context.args or []))


async def handle_flow_settings_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.callback_query
    if query is None or query.message is None:
        return
    if not _is_authorized_chat(query.message.chat_id):
        await query.answer("Bạn không có quyền sử dụng nút này.", show_alert=True)
        return
    await flow_settings_bot.handle_callback(query)


async def handle_showcase_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    message = update.message
    if message is None or not _is_authorized_chat(message.chat_id):
        return
    await showcase_bot.send_menu(message)


async def handle_showcase_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.callback_query
    if query is None or query.message is None:
        return
    if not _is_authorized_chat(query.message.chat_id):
        await query.answer("Bạn không có quyền sử dụng nút này.", show_alert=True)
        return
    await showcase_bot.handle_callback(query)


async def handle_photo_message(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    message = update.effective_message
    if message is None or not _is_authorized_chat(message.chat_id):
        return
    await showcase_bot.handle_photo_upload(update, context)


async def handle_transcribe_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    message = update.message
    if message is None or not _is_authorized_chat(message.chat_id):
        return
    _reset_session(message.chat_id)
    await transcribe_bot.handle_command(message, list(context.args or []))


async def handle_watermark_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.message
    if message is None or not _is_authorized_chat(message.chat_id):
        return
    _reset_session(message.chat_id)
    transcribe_bot.cancel(message.chat_id)
    import_bot.cancel(message.chat_id)
    merge_bot.cancel(message.chat_id)
    post_video_bot.cancel(message.chat_id)
    await watermark_bot.handle_command(message, list(context.args or []))


async def handle_sticker_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.message
    if message is None or not _is_authorized_chat(message.chat_id):
        return
    _reset_session(message.chat_id)
    transcribe_bot.cancel(message.chat_id)
    import_bot.cancel(message.chat_id)
    merge_bot.cancel(message.chat_id)
    post_video_bot.cancel(message.chat_id)
    await watermark_bot.handle_command(message, list(context.args or []), mode="sticker")


async def handle_subscribe_cover_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.message
    if message is None or not _is_authorized_chat(message.chat_id):
        return
    _reset_session(message.chat_id)
    transcribe_bot.cancel(message.chat_id)
    import_bot.cancel(message.chat_id)
    merge_bot.cancel(message.chat_id)
    post_video_bot.cancel(message.chat_id)
    await watermark_bot.handle_command(message, list(context.args or []), mode="subscribe")


async def handle_aspect_916_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.message
    if message is None or not _is_authorized_chat(message.chat_id):
        return
    _reset_session(message.chat_id)
    transcribe_bot.cancel(message.chat_id)
    import_bot.cancel(message.chat_id)
    merge_bot.cancel(message.chat_id)
    post_video_bot.cancel(message.chat_id)
    await watermark_bot.handle_command(message, list(context.args or []), mode="to_916")


async def handle_aspect_169_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.message
    if message is None or not _is_authorized_chat(message.chat_id):
        return
    _reset_session(message.chat_id)
    transcribe_bot.cancel(message.chat_id)
    import_bot.cancel(message.chat_id)
    merge_bot.cancel(message.chat_id)
    post_video_bot.cancel(message.chat_id)
    await watermark_bot.handle_command(message, list(context.args or []), mode="to_169")


async def handle_flip_aspect_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.message
    if message is None or not _is_authorized_chat(message.chat_id):
        return
    _reset_session(message.chat_id)
    transcribe_bot.cancel(message.chat_id)
    import_bot.cancel(message.chat_id)
    merge_bot.cancel(message.chat_id)
    post_video_bot.cancel(message.chat_id)
    studio_tele_bot.cancel(message.chat_id)
    await watermark_bot.handle_command(message, list(context.args or []), mode="flip_aspect")


async def handle_studio_movie_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.message
    if message is None or not _is_authorized_chat(message.chat_id):
        return
    _reset_session(message.chat_id)
    transcribe_bot.cancel(message.chat_id)
    import_bot.cancel(message.chat_id)
    merge_bot.cancel(message.chat_id)
    post_video_bot.cancel(message.chat_id)
    watermark_bot.cancel(message.chat_id)
    await studio_tele_bot.handle_command(message, list(context.args or []))


async def handle_schedule_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.message
    if message is None or not _is_authorized_chat(message.chat_id):
        return
    _reset_session(message.chat_id)
    args = [a.lower() for a in (context.args or [])]
    # /lich → 🗓 Lịch khỉ & người; /lich_kids (or /lich kids) → 🧒 Lịch thiếu nhi
    words = message.text.split() if isinstance(message.text, str) else []
    command = words[0].lstrip("/").split("@")[0].lower() if words else ""
    kids_lane = command in schedule_bot.KIDS_COMMANDS or (args and args[0] in {"kids", "thieunhi"})
    if kids_lane and args and args[0] in {"kids", "thieunhi"}:
        args = args[1:]
    lane = "kids" if kids_lane else "comedy"
    if args and args[0] in {"xem", "plan", "video"}:  # /lich xem → 📅 which video goes out when
        await schedule_bot.send_plan(message, lane)
        return
    await schedule_bot.send_menu(message, lane)


async def handle_skill_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.message
    if message is None or not _is_authorized_chat(message.chat_id):
        return
    _reset_session(message.chat_id)
    await skill_bot.handle_command(message, list(context.args or []))


async def handle_skill_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query is None or query.message is None:
        return
    if not _is_authorized_chat(query.message.chat_id):
        await query.answer("Bạn không có quyền sử dụng nút này.", show_alert=True)
        return
    await skill_bot.handle_callback(query)


async def handle_skill_document(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """A .md / .txt file: a SKILL.md to import (in /skill import mode or captioned /skill)."""
    message = update.message
    if message is None or not _is_authorized_chat(message.chat_id):
        return
    await skill_bot.handle_document(message)


async def handle_agent_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.message
    if message is None or not _is_authorized_chat(message.chat_id):
        return
    _reset_session(message.chat_id)
    transcribe_bot.cancel(message.chat_id)
    idea_bank_bot.cancel(message.chat_id)
    await agent_bot.handle_command(message, list(context.args or []))


async def handle_agent_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query is None or query.message is None:
        return
    if not _is_authorized_chat(query.message.chat_id):
        await query.answer("Bạn không có quyền sử dụng nút này.", show_alert=True)
        return
    await agent_bot.handle_callback(query)


async def handle_idea_bank_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.message
    if message is None or not _is_authorized_chat(message.chat_id):
        return
    _reset_session(message.chat_id)
    await idea_bank_bot.handle_command(message, list(context.args or []))


async def handle_scan_menu_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.message
    if message is None or not _is_authorized_chat(message.chat_id):
        return
    _reset_session(message.chat_id)
    await idea_bank_bot.send_scan_menu(message)


async def handle_kids_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/kids [chủ đề] — Antigravity writes kids scripts with @baby (no topic = it picks one itself)."""
    message = update.message
    if message is None or not _is_authorized_chat(message.chat_id):
        return
    _reset_session(message.chat_id)
    language, topic = idea_bank_bot.parse_kids_args(list(context.args or []))
    await idea_bank_bot.start_kids_ideas(message, topic, language)


async def handle_idea_bank_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query is None or query.message is None:
        return
    if not _is_authorized_chat(query.message.chat_id):
        await query.answer("Bạn không có quyền sử dụng nút này.", show_alert=True)
        return
    await idea_bank_bot.handle_callback(query)


async def handle_meme_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.message
    if message is None or not _is_authorized_chat(message.chat_id):
        return
    _reset_session(message.chat_id)
    await meme_bot.handle_command(message, list(context.args or []))


async def handle_meme_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query is None or query.message is None:
        return
    if not _is_authorized_chat(query.message.chat_id):
        await query.answer("Bạn không có quyền sử dụng nút này.", show_alert=True)
        return
    await meme_bot.handle_callback(query)


async def handle_schedule_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query is None or query.message is None:
        return
    if not _is_authorized_chat(query.message.chat_id):
        await query.answer("Bạn không có quyền sử dụng nút này.", show_alert=True)
        return
    await schedule_bot.handle_callback(query)


async def handle_import_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.message
    if message is None or not _is_authorized_chat(message.chat_id):
        return
    _reset_session(message.chat_id)
    transcribe_bot.cancel(message.chat_id)
    watermark_bot.cancel(message.chat_id)
    merge_bot.cancel(message.chat_id)
    post_video_bot.cancel(message.chat_id)
    await import_bot.handle_command(message, list(context.args or []))


async def handle_merge_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.message
    if message is None or not _is_authorized_chat(message.chat_id):
        return
    _reset_session(message.chat_id)
    transcribe_bot.cancel(message.chat_id)
    watermark_bot.cancel(message.chat_id)
    import_bot.cancel(message.chat_id)
    meme_bot.cancel(message.chat_id)
    post_video_bot.cancel(message.chat_id)
    await merge_bot.handle_command(message, list(context.args or []))


async def handle_post_video_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.message
    if message is None or not _is_authorized_chat(message.chat_id):
        return
    transcribe_bot.cancel(message.chat_id)
    watermark_bot.cancel(message.chat_id)
    import_bot.cancel(message.chat_id)
    meme_bot.cancel(message.chat_id)
    merge_bot.cancel(message.chat_id)
    await post_video_bot.handle_command(message, list(context.args or []))


async def handle_post_video_hyphen_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.message
    if message is None or not _is_authorized_chat(message.chat_id):
        return
    transcribe_bot.cancel(message.chat_id)
    watermark_bot.cancel(message.chat_id)
    import_bot.cancel(message.chat_id)
    meme_bot.cancel(message.chat_id)
    merge_bot.cancel(message.chat_id)
    raw = str(message.text or "").strip()
    parts = raw.split(None, 1)
    args = parts[1].split() if len(parts) > 1 else []
    await post_video_bot.handle_command(message, args)


async def handle_post_video_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query is None or query.data is None:
        return
    if not _is_authorized_chat(query.message.chat_id if query.message else None):
        await query.answer("Bạn không có quyền sử dụng nút này.", show_alert=True)
        return
    await post_video_bot.handle_callback(query)


async def handle_merge_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query is None or query.message is None:
        return
    if not _is_authorized_chat(query.message.chat_id):
        await query.answer("Bạn không có quyền sử dụng nút này.", show_alert=True)
        return
    await merge_bot.handle_callback(query)


async def handle_video_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Video in xóa-logo mode (or captioned /xoalogo) → remove logo; any other video → import."""
    message = update.message
    if message is None or not _is_authorized_chat(message.chat_id):
        return
    if await meme_bot.handle_video(message):  # 🎭 add mode or captioned /meme
        return
    if await merge_bot.handle_video(message):  # 🎞 merge mode
        return
    if await post_video_bot.handle_video(message):  # 🚀 /post-video mode
        return
    if await watermark_bot.handle_video(message):
        return
    await import_bot.handle_video(message)


async def handle_import_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query is None or query.message is None:
        return
    if not _is_authorized_chat(query.message.chat_id):
        await query.answer("Bạn không có quyền sử dụng nút này.", show_alert=True)
        return
    await import_bot.handle_callback(query)


async def handle_watermark_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query is None or query.message is None:
        return
    if not _is_authorized_chat(query.message.chat_id):
        await query.answer("Bạn không có quyền sử dụng nút này.", show_alert=True)
        return
    await watermark_bot.handle_callback(query)


async def handle_log_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.message
    if message is None or not _is_authorized_chat(message.chat_id):
        return
    view = (context.args or ["recent"])[0].lower()
    await log_bot.send_menu(message, view if view in log_bot.VIEWS else "recent")


async def handle_transcribe_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query is None or query.message is None:
        return
    if not _is_authorized_chat(query.message.chat_id):
        await query.answer("Bạn không có quyền sử dụng nút này.", show_alert=True)
        return
    _reset_session(query.message.chat_id)
    await transcribe_bot.handle_callback(query)


async def handle_log_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query is None or query.message is None:
        return
    if not _is_authorized_chat(query.message.chat_id):
        await query.answer("Bạn không có quyền sử dụng nút này.", show_alert=True)
        return
    await log_bot.handle_callback(query)


async def handle_account_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.message
    if message is None or not _is_authorized_chat(message.chat_id):
        return
    await system_bot.send_accounts(message)


async def handle_server_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.message
    if message is None or not _is_authorized_chat(message.chat_id):
        return
    await system_bot.send_server(message)


async def handle_system_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query is None or query.message is None:
        return
    if not _is_authorized_chat(query.message.chat_id):
        await query.answer("Bạn không có quyền sử dụng nút này.", show_alert=True)
        return
    await system_bot.handle_callback(query, update.update_id)


async def handle_social_api_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.message
    if message is None or not _is_authorized_chat(message.chat_id):
        return
    _reset_session(message.chat_id)
    await system_bot.send_social_api_check(message)


async def handle_cleanup_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.message
    if message is None or not _is_authorized_chat(message.chat_id):
        return
    _reset_session(message.chat_id)
    await system_bot.send_cleanup(message)


async def handle_vibe_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.message
    if message is None or not _is_authorized_chat(message.chat_id):
        return
    _reset_session(message.chat_id)
    await vibe_bot.handle_command(message, list(context.args or []))


async def handle_vibe_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query is None or query.message is None:
        return
    if not _is_authorized_chat(query.message.chat_id):
        await query.answer("Bạn không có quyền sử dụng nút này.", show_alert=True)
        return
    await vibe_bot.handle_callback(query)


def register_approval_handler(application: Any) -> None:
    application.add_handler(CommandHandler(system_bot.ACCOUNT_COMMANDS, handle_account_command))
    application.add_handler(CommandHandler(system_bot.SERVER_COMMANDS, handle_server_command))
    application.add_handler(CommandHandler(system_bot.SOCIAL_API_COMMANDS, handle_social_api_command))
    application.add_handler(CommandHandler(system_bot.CLEANUP_COMMANDS, handle_cleanup_command))
    application.add_handler(CommandHandler(vibe_bot.COMMANDS, handle_vibe_command))
    application.add_handler(
        CallbackQueryHandler(handle_vibe_callback, pattern=rf"^{vibe_bot.CALLBACK_PREFIX}")
    )
    application.add_handler(
        CallbackQueryHandler(handle_system_callback, pattern=rf"^{system_bot.CALLBACK_PREFIX}")
    )
    application.add_handler(CommandHandler(transcribe_bot.COMMANDS, handle_transcribe_command))
    application.add_handler(CommandHandler(log_bot.COMMANDS, handle_log_command))
    application.add_handler(CommandHandler(flowcheck_bot.COMMANDS, handle_flowcheck_command))
    application.add_handler(CommandHandler(watermark_bot.COMMANDS, handle_watermark_command))
    application.add_handler(CommandHandler(watermark_bot.STICKER_COMMANDS, handle_sticker_command))
    application.add_handler(CommandHandler(watermark_bot.SUBSCRIBE_COMMANDS, handle_subscribe_cover_command))
    application.add_handler(CommandHandler(watermark_bot.TO_916_COMMANDS, handle_aspect_916_command))
    application.add_handler(CommandHandler(watermark_bot.TO_169_COMMANDS, handle_aspect_169_command))
    application.add_handler(CommandHandler(watermark_bot.FLIP_ASPECT_COMMANDS, handle_flip_aspect_command))
    application.add_handler(CommandHandler(studio_tele_bot.COMMANDS, handle_studio_movie_command))
    application.add_handler(CommandHandler(import_bot.COMMANDS, handle_import_command))
    application.add_handler(CommandHandler(post_video_bot.COMMANDS, handle_post_video_command))
    application.add_handler(
        MessageHandler(filters.Regex(r"(?i)^/post-video(?:@\w+)?(?:\s|$)"), handle_post_video_hyphen_command)
    )
    application.add_handler(CommandHandler(merge_bot.COMMANDS, handle_merge_command))
    application.add_handler(CommandHandler(schedule_bot.COMMANDS, handle_schedule_command))
    application.add_handler(CommandHandler(schedule_bot.KIDS_COMMANDS, handle_schedule_command))
    application.add_handler(CommandHandler(meme_bot.COMMANDS, handle_meme_command))
    application.add_handler(CommandHandler(idea_bank_bot.COMMANDS, handle_idea_bank_command))
    application.add_handler(CommandHandler(idea_bank_bot.SCAN_COMMANDS, handle_scan_menu_command))
    application.add_handler(CommandHandler(idea_bank_bot.KIDS_COMMANDS, handle_kids_command))
    application.add_handler(CommandHandler(agent_bot.COMMANDS, handle_agent_command))
    application.add_handler(CommandHandler(skill_bot.COMMANDS, handle_skill_command))
    application.add_handler(
        CallbackQueryHandler(handle_skill_callback, pattern=rf"^{skill_bot.CALLBACK_PREFIX}")
    )
    application.add_handler(
        MessageHandler(
            filters.Document.FileExtension("md") | filters.Document.FileExtension("txt"),
            handle_skill_document,
        )
    )
    application.add_handler(
        CallbackQueryHandler(handle_agent_callback, pattern=rf"^{agent_bot.CALLBACK_PREFIX}")
    )
    application.add_handler(
        CallbackQueryHandler(handle_idea_bank_callback, pattern=rf"^{idea_bank_bot.CALLBACK_PREFIX}")
    )
    application.add_handler(
        CallbackQueryHandler(handle_schedule_callback,
                             pattern=rf"^({schedule_bot.CALLBACK_PREFIX}|{schedule_bot.KIDS_PREFIX})")
    )
    application.add_handler(
        CallbackQueryHandler(handle_meme_callback, pattern=rf"^{meme_bot.CALLBACK_PREFIX}")
    )
    application.add_handler(
        CallbackQueryHandler(handle_import_callback, pattern=rf"^{import_bot.CALLBACK_PREFIX}")
    )
    application.add_handler(
        CallbackQueryHandler(handle_merge_callback, pattern=rf"^{merge_bot.CALLBACK_PREFIX}")
    )
    application.add_handler(
        CallbackQueryHandler(handle_post_video_callback, pattern=rf"^{post_video_bot.CALLBACK_PREFIX}")
    )
    application.add_handler(
        CallbackQueryHandler(handle_watermark_callback, pattern=rf"^{watermark_bot.CALLBACK_PREFIX}")
    )
    application.add_handler(
        CallbackQueryHandler(
            lambda update, context: studio_approve_bot.handle_callback(update.callback_query),
            pattern=rf"^{studio_approve_bot.CALLBACK_PREFIX}",
        )
    )
    application.add_handler(
        CallbackQueryHandler(
            lambda update, context: studio_tele_bot.handle_callback(update.callback_query),
            pattern=rf"^{studio_tele_bot.CALLBACK_PREFIX}",
        )
    )
    application.add_handler(
        MessageHandler(filters.VIDEO | filters.ANIMATION | filters.Document.VIDEO, handle_video_message)
    )
    application.add_handler(
        CallbackQueryHandler(handle_transcribe_callback, pattern=rf"^{transcribe_bot.CALLBACK_PREFIX}")
    )
    application.add_handler(
        CallbackQueryHandler(handle_log_callback, pattern=rf"^{log_bot.CALLBACK_PREFIX}")
    )
    application.add_handler(
        CommandHandler(["start", "menu", "help"], handle_menu_command)
    )
    application.add_handler(
        CommandHandler(["hang_doi", "queue"], handle_queue_command)
    )
    application.add_handler(
        CommandHandler(["new", "dan_kich_ban"], handle_script_command)
    )
    application.add_handler(CommandHandler(["quality", "chat_luong"], handle_quality_command))
    application.add_handler(CommandHandler("direct", handle_direct_command))
    application.add_handler(CommandHandler("cancel", handle_cancel_command))
    application.add_handler(CommandHandler("choice", handle_choice_command))
    application.add_handler(
        CommandHandler(["tao_y_tuong", "idea", "gemini", "genimi"], handle_idea_command)
    )
    application.add_handler(
        CommandHandler(["flow", "cau_hinh", "cauhinh"], handle_flow_settings_command)
    )
    application.add_handler(
        CommandHandler(showcase_bot.COMMANDS, handle_showcase_command)
    )
    application.add_handler(
        CallbackQueryHandler(
            handle_showcase_callback, pattern=rf"^{showcase_bot.CALLBACK_PREFIX}"
        )
    )
    application.add_handler(
        MessageHandler(filters.PHOTO | filters.Document.IMAGE, handle_photo_message)
    )
    application.add_handler(
        CallbackQueryHandler(
            handle_flow_settings_callback, pattern=rf"^{flow_settings_bot.CALLBACK_PREFIX}"
        )
    )
    application.add_handler(CallbackQueryHandler(handle_approval_callback))
    application.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text_message)
    )
