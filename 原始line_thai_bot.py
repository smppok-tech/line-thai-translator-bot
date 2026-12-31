"""
LINE 中泰雙向翻譯 + AI 助理機器人

行為:
  - 群組裡每一句話:自動雙向翻譯(中文 -> 泰文、泰文 -> 繁體中文)
  - 群組裡 @機器人:AI 回覆,並同時給中文與泰文兩個版本
  - 一對一聊天:一律 AI 回覆(中泰雙語)

安裝:
    pip install flask line-bot-sdk anthropic

環境變數:
    LINE_CHANNEL_SECRET
    LINE_CHANNEL_ACCESS_TOKEN
    ANTHROPIC_API_KEY

執行:
    python line_thai_bot.py
    ngrok http 5000   # 把 https://xxx.ngrok.app/callback 填到 LINE Webhook URL
"""
import json
import os

import anthropic
from flask import Flask, abort, request
from linebot.v3 import WebhookHandler
from linebot.v3.exceptions import InvalidSignatureError
from linebot.v3.messaging import (
    ApiClient,
    Configuration,
    MessagingApi,
    ReplyMessageRequest,
    TextMessage,
)
from linebot.v3.webhooks import MessageEvent, TextMessageContent

app = Flask(__name__)

handler = WebhookHandler(os.environ["LINE_CHANNEL_SECRET"])
line_config = Configuration(access_token=os.environ["LINE_CHANNEL_ACCESS_TOKEN"])
claude = anthropic.Anthropic()  # 讀取 ANTHROPIC_API_KEY

MODEL = "claude-haiku-4-5-20251001"  # 想要更高翻譯品質可換 claude-sonnet-5-5

# 群組裡「沒被 @」的訊息是否自動雙向翻譯(True = 翻譯,False = 完全不理)
TRANSLATE_GROUP_MESSAGES = True

FLAG = {"zh": "🇹🇼", "th": "🇹🇭"}

SYSTEM_TRANSLATE = """你是中文(繁體)與泰文的雙向口譯。先判斷使用者那句話的語言:
- 中文 -> 翻成泰文
- 泰文 -> 翻成繁體中文
- 其他語言 -> 同時翻成繁體中文與泰文
翻譯要自然口語、保留原本語氣,不要加任何解釋。
只輸出 JSON,不要有其他文字或 markdown:
{"lang": "zh" | "th" | "other", "zh": "...", "th": "..."}
lang 是原文語言;與原文語言相同的欄位請填空字串 ""。"""

SYSTEM_CHAT = """你是 LINE 上的友善助理,使用者會用中文或泰文跟你說話。
先判斷使用者的語言,再自然、簡短地回覆他,並同時提供繁體中文與泰文兩個版本
(兩個版本內容相同、口語自然,不要逐字硬翻)。
只輸出 JSON,不要有其他文字或 markdown:
{"lang": "zh" | "th" | "other", "zh": "...", "th": "..."}
lang 是使用者那句話的語言。"""


def call_json(system: str, user_text: str) -> dict:
    resp = claude.messages.create(
        model=MODEL,
        max_tokens=1000,
        system=system,
        messages=[{"role": "user", "content": user_text}],
    )
    raw = resp.content[0].text.strip().replace("```json", "").replace("```", "")
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        # 模型沒照格式輸出時的保底:直接當成中文顯示
        return {"lang": "other", "zh": raw, "th": ""}


def fmt_translation(d: dict) -> str:
    """翻譯模式:只顯示「另一種語言」(原文已經在聊天室裡了)。"""
    return "\n".join(f"{FLAG[k]} {d[k]}" for k in ("zh", "th") if d.get(k))


def fmt_chat(d: dict) -> str:
    """AI 回覆模式:使用者的語言排前面,另一種語言接在後面。"""
    order = ("th", "zh") if d.get("lang") == "th" else ("zh", "th")
    return "\n\n".join(f"{FLAG[k]} {d[k]}" for k in order if d.get(k))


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

    try:
        if in_group and not mentioned:
            # 群組一般訊息:只做雙向翻譯,不聊天
            if not TRANSLATE_GROUP_MESSAGES:
                return
            text = fmt_translation(call_json(SYSTEM_TRANSLATE, event.message.text))
        else:
            # 一對一聊天,或群組裡被 @:AI 回覆(中泰雙語)
            user_text = strip_bot_mention(event) if mentioned else event.message.text
            text = fmt_chat(call_json(SYSTEM_CHAT, user_text or "你好 / สวัสดี"))
    except Exception as e:
        print("AI error:", e)
        text = "抱歉,系統暫時忙碌,請稍後再試。\nขออภัย ระบบไม่ว่างชั่วคราว กรุณาลองใหม่อีกครั้ง"

    if not text:
        return

    with ApiClient(line_config) as api_client:
        MessagingApi(api_client).reply_message(
            ReplyMessageRequest(
                reply_token=event.reply_token,
                messages=[TextMessage(text=text[:5000])],  # LINE 單則上限 5000 字
            )
        )


if __name__ == "__main__":
    app.run(port=5000)
