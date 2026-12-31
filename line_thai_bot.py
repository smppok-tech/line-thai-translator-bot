"""
LINE 中泰翻譯機器人

行為:
  - 群組裡:只有 @機器人 才會翻譯,其他訊息完全不理。例如:
        @機器人 我需要請你幫我搬東西
    機器人回覆(原文 + 翻譯文兩行,並附上翻譯文的語音檔):
        我需要請你幫我搬東西
        ฉันต้องขอให้คุณช่วยฉันย้ายของ
        [語音訊息]
  - 一對一聊天:不需要 @,每一句話都直接翻譯
  - 自動判斷語言:中文 -> 泰文、泰文 -> 繁體中文、其他語言 -> 繁體中文

安裝:
    pip install flask line-bot-sdk deep-translator python-dotenv gTTS mutagen imageio-ffmpeg

環境變數:
    LINE_CHANNEL_SECRET
    LINE_CHANNEL_ACCESS_TOKEN
    PUBLIC_BASE_URL   # 目前對外公開的網址(例如 cloudflared 隧道網址),LINE 要用這個網址下載語音檔。
                      # 注意:免費的 cloudflared quick tunnel 每次重啟網址都會變,要跟著更新這個值。

執行:
    python line_thai_bot.py
    ngrok http 5000   # 把 https://xxx.ngrok.app/callback 填到 LINE Webhook URL
"""
import os
import re
import subprocess
import time
import uuid

import imageio_ffmpeg
from deep_translator import GoogleTranslator, MyMemoryTranslator
from dotenv import load_dotenv
from flask import Flask, abort, request, send_from_directory
from gtts import gTTS
from linebot.v3 import WebhookHandler
from linebot.v3.exceptions import InvalidSignatureError
from linebot.v3.messaging import (
    ApiClient,
    AudioMessage,
    Configuration,
    MessagingApi,
    ReplyMessageRequest,
    TextMessage,
)
from linebot.v3.webhooks import MessageEvent, TextMessageContent
from mutagen.mp3 import MP3

load_dotenv()  # 讀取同目錄下的 .env(本機開發用,正式部署請改用主機的環境變數設定)

app = Flask(__name__)

handler = WebhookHandler(os.environ["LINE_CHANNEL_SECRET"])
line_config = Configuration(access_token=os.environ["LINE_CHANNEL_ACCESS_TOKEN"])
PUBLIC_BASE_URL = (
    os.environ.get("PUBLIC_BASE_URL") or os.environ.get("RENDER_EXTERNAL_URL", "")
).rstrip("/")

AUDIO_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tts_cache")
os.makedirs(AUDIO_DIR, exist_ok=True)
FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()

THAI_RE = re.compile("[฀-๿]")  # 用泰文字母範圍判斷語言,免費翻譯引擎不支援自動偵測

NEED_TEXT_HINT = (
    "請在 @我 之後接著打要翻譯的文字,例如:@機器人 你好\n"
    "กรุณาพิมพ์ข้อความที่ต้องการแปลต่อจาก @ ฉัน"
)
ERROR_HINT = (
    "抱歉,翻譯系統暫時忙碌,請稍後再試。\n"
    "ขออภัย ระบบแปลภาษาไม่ว่างชั่วคราว กรุณาลองใหม่อีกครั้ง"
)
TOO_LONG_HINT = (
    "這句話太長了,免費翻譯引擎單次最多只能處理 500 個字,請分段傳送。\n"
    "ข้อความยาวเกินไป ระบบแปลฟรีรับได้สูงสุด 500 ตัวอักษรต่อครั้ง กรุณาแบ่งส่งเป็นช่วงสั้นลง"
)
MAX_TRANSLATE_LENGTH = 500


def translate(text: str):
    """回傳 (翻譯文, 翻譯文的語言代碼) ,語言代碼給 TTS 用。
    免費翻譯引擎在雲端主機的共用 IP 上常被限流,所以在 MyMemory / Google 之間
    輪流重試幾次(中間留點間隔),盡量避開短暫的限流,而不是失敗一次就放棄。
    """
    target_lang = "zh-TW" if THAI_RE.search(text) else "th"
    source_lang = "th-TH" if target_lang == "zh-TW" else "zh-TW"
    mymemory_target = "zh-TW" if target_lang == "zh-TW" else "th-TH"

    attempts = [
        lambda: MyMemoryTranslator(source=source_lang, target=mymemory_target).translate(text),
        lambda: GoogleTranslator(source="auto", target=target_lang).translate(text),
        lambda: MyMemoryTranslator(source=source_lang, target=mymemory_target).translate(text),
        lambda: GoogleTranslator(source="auto", target=target_lang).translate(text),
    ]

    last_error = None
    for i, attempt in enumerate(attempts):
        try:
            return attempt(), target_lang
        except Exception as e:
            last_error = e
            print(f"Translate attempt {i + 1}/{len(attempts)} failed:", e)
            if i < len(attempts) - 1:
                time.sleep(1.5)

    raise last_error


def text_to_speech(text: str, lang: str):
    """把文字合成語音,轉成 LINE 要求的 m4a 格式,回傳 (公開網址, 時長毫秒)。"""
    name = uuid.uuid4().hex
    mp3_path = os.path.join(AUDIO_DIR, f"{name}.mp3")
    m4a_path = os.path.join(AUDIO_DIR, f"{name}.m4a")

    gTTS(text=text, lang=lang).save(mp3_path)
    duration_ms = int(MP3(mp3_path).info.length * 1000)
    subprocess.run(
        [FFMPEG, "-y", "-i", mp3_path, "-c:a", "aac", "-b:a", "64k", m4a_path],
        check=True,
        capture_output=True,
    )
    os.remove(mp3_path)

    return f"{PUBLIC_BASE_URL}/audio/{name}.m4a", duration_ms


def is_bot_mentioned(event: MessageEvent) -> bool:
    mention = getattr(event.message, "mention", None)
    if not mention:
        return False
    return any(getattr(m, "is_self", False) for m in mention.mentionees)


def strip_bot_mention(event: MessageEvent) -> str:
    text = event.message.text
    mention = getattr(event.message, "mention", None)
    if not mention:
        return text
    for m in sorted(mention.mentionees, key=lambda m: m.index, reverse=True):
        if getattr(m, "is_self", False):
            text = text[: m.index] + text[m.index + m.length :]
    return text.strip()


@app.route("/audio/<path:filename>")
def serve_audio(filename):
    return send_from_directory(AUDIO_DIR, filename, mimetype="audio/mp4")


@app.route("/callback", methods=["POST"])
def callback():
    signature = request.headers.get("X-Line-Signature", "")
    body = request.get_data(as_text=True)
    try:
        handler.handle(body, signature)
    except InvalidSignatureError:
        abort(400)
    return "OK"


@handler.add(MessageEvent, message=TextMessageContent)
def on_text(event: MessageEvent):
    in_group = event.source.type in ("group", "room")
    mentioned = is_bot_mentioned(event)

    if in_group and not mentioned:
        # 群組裡沒 @機器人 的訊息完全不理
        return

    user_text = strip_bot_mention(event) if mentioned else event.message.text

    if not user_text:
        messages = [TextMessage(text=NEED_TEXT_HINT)]
    elif len(user_text) > MAX_TRANSLATE_LENGTH:
        messages = [TextMessage(text=TOO_LONG_HINT)]
    else:
        try:
            translated, tts_lang = translate(user_text)
            reply_text = f"{user_text}\n{translated}"
            messages = [TextMessage(text=reply_text[:5000])]  # LINE 單則上限 5000 字

            try:
                audio_url, duration_ms = text_to_speech(translated, tts_lang)
                messages.append(AudioMessage(original_content_url=audio_url, duration=duration_ms))
            except Exception as e:
                print("TTS error:", e)  # 語音合成失敗就只送文字,不影響翻譯結果
        except Exception as e:
            print("Translate error:", e)
            messages = [TextMessage(text=ERROR_HINT)]

    with ApiClient(line_config) as api_client:
        MessagingApi(api_client).reply_message(
            ReplyMessageRequest(reply_token=event.reply_token, messages=messages)
        )


if __name__ == "__main__":
    app.run(port=5000)
