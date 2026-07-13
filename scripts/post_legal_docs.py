"""
One-off: РЕДАКТИРУЕТ существующие посты Terms/Privacy (добавлен раздел P2P) в
каналах @SegmentTerms (msg 4) и @SegmentPrivacy (msg 3). Посты были отправлены
самим ботом @SegmnBot, поэтому editMessageText работает (бот — админ с
can_edit). Запускать НА СЕРВЕРЕ — там в .env прод-токен @SegmnBot.

Текст — Telegram-HTML (parse_mode=HTML: только b/i/u/s/a/code/pre/blockquote;
заголовки = <b>, списки = "• ", разделители = "➖"). Лимит одного сообщения —
4096 ВИДИМЫХ символов (без тегов), поэтому Terms ужат в один пост.

Запуск:
  python3 scripts/post_legal_docs.py --check   # только длины, ничего не менять
  python3 scripts/post_legal_docs.py           # отредактировать посты
"""
from __future__ import annotations

import sys
import re
import html
import pathlib
import urllib.parse
import urllib.request
import json

ROOT = pathlib.Path(__file__).resolve().parent.parent


def _token() -> str:
    for line in (ROOT / ".env").read_text(encoding="utf-8").splitlines():
        if line.startswith("BOT_TOKEN="):
            return line.split("=", 1)[1].strip().strip('"').strip()
    raise SystemExit("BOT_TOKEN not found in .env")


TOKEN = _token()
API = f"https://api.telegram.org/bot{TOKEN}"


def call(method: str, **params) -> dict:
    data = urllib.parse.urlencode(params).encode()
    try:
        with urllib.request.urlopen(f"{API}/{method}", data=data, timeout=30) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        return json.loads(e.read().decode())


SEP = "➖➖➖➖➖➖➖➖➖➖"

TERMS = """📄 <b>Segment — Terms of Use</b>
<i>Last updated: 1 July 2026</i>

Segment ("we", "us") operates the Telegram bot @SegmnBot — a non-custodial TON cryptocurrency wallet. By using the bot, you agree to these Terms. If you do not agree, do not use the bot.
{sep}
<b>1. Eligibility</b>
You confirm that you are of legal age in your country, have full capacity to accept these Terms, and that using a crypto wallet is not prohibited where you live. You use the bot at your own risk.

<b>2. The service</b>
The bot lets you create or import TON wallets; store, send and receive TON and jettons; swap tokens; create cheques and invoices; set up paid subscriptions; and buy and sell crypto with other users on the P2P marketplace, with crypto held in escrow during a deal. Features may change at any time without notice.

<b>3. Non-custodial wallet &amp; keys</b>
The bot is non-custodial. Your seed phrases and private keys are stored only in encrypted form and remain under your control — <b>we cannot recover them for you</b>. You are responsible for keeping your Telegram account and keys secure; if you lose them, we cannot restore your funds. <b>Never share your seed phrase with anyone.</b>

<b>4. Transactions</b>
All blockchain transactions are <b>final and irreversible</b>. You are responsible for the accuracy of every address, amount, memo and asset you submit. Funds sent to a wrong address may be lost permanently. Network (gas) fees and our service fees are shown before you confirm; by confirming, you accept them.

<b>5. Swap &amp; third parties</b>
Swaps run through the TON blockchain and third-party liquidity providers we do not control. Quoted rates are estimates and may change. We are not responsible for any third-party protocol and provide such features "as is".

<b>6. P2P marketplace &amp; escrow</b>
On the P2P marketplace you trade crypto directly with other users. We are <b>not a party to your trade</b> — we only provide the platform and an automated escrow that holds the seller's crypto until the deal settles (released to the buyer once the seller confirms fiat payment, or returned if cancelled before payment). <b>Fiat is off-platform:</b> it moves directly between buyer and seller; we never touch, hold, see, refund or reverse it. A P2P fee may apply and is shown before you confirm (buying is free, selling has a fee). Releasing crypto from escrow is final. You deal with counterparties at your own risk — we do not guarantee their conduct or solvency and provide no chargeback protection. Fraud, chargeback abuse, paying outside the agreed method, or settling off-platform to evade escrow are prohibited. Detailed P2P rules are published separately and form part of these Terms.

<b>7. Acceptable use &amp; content</b>
You agree not to use the bot for any unlawful purpose, including money laundering, terrorist financing, fraud, sanctions evasion or other unlawful acts, and confirm your funds are lawfully yours. In any text you enter you must not post illegal content or promotion of illegal goods/services (drugs, weapons, stolen goods, laundering, CSAM), solicit contact/payment outside the bot, spam or post misleading links. Such text is filtered automatically; we may warn you, remove content, or restrict or terminate access — with an immediate ban for prohibited content.

<b>8. Risks</b>
Cryptocurrencies are volatile, experimental and high-risk. You acknowledge that <b>you may lose some or all of your funds</b>. We do not provide financial, legal or tax advice; nothing here is a recommendation. Consult a qualified professional if you are unsure.

<b>9. Disclaimer &amp; liability</b>
The bot and all features are provided "as is" and "as available", without warranties of any kind. To the maximum extent permitted by law, we are not liable for any loss arising from your use of the bot, including loss of funds or third-party/blockchain failures.

<b>10. Changes</b>
We may update these Terms at any time. The current version is published in this channel; continued use means you accept the latest version.

<b>11. Contact</b>
Questions? Reach us through the Support option inside @SegmnBot.
{sep}
<i>By using @SegmnBot, you confirm that you have read and agree to these Terms of Use.</i>""".replace("{sep}", SEP)

PRIVACY = """🔒 <b>Segment — Privacy Policy</b>
<i>Last updated: 1 July 2026</i>

This Privacy Policy explains what data Segment ("we", "us") processes when you use the Telegram bot @SegmnBot — a non-custodial TON wallet — and how we handle it. By using the bot, you agree to this Policy.
{sep}
<b>1. Who we are</b>
Segment operates the @SegmnBot Telegram bot. The bot runs on top of Telegram; your use of Telegram itself is also governed by Telegram's own privacy policy, which we do not control.

<b>2. What we collect</b>
• <b>Telegram account data:</b> your Telegram user ID, and — if available — username and language, to identify your account and operate the bot.
• <b>Wallet data:</b> public TON addresses, balances and on-chain transactions linked to your wallets. Seed phrases and private keys are stored only in <b>encrypted</b> form; we cannot read them in plaintext.
• <b>In-bot activity:</b> cheques, invoices, subscriptions, swaps and settings (base currency, timezone, notifications) needed to provide the features.
• <b>P2P marketplace data:</b> your marketplace nickname, ads, deals, escrow operations, ratings, reviews, blocklist/favourites, and the <b>payment details you add</b> (e.g. card number or SBP phone) so they can be shown to your counterparty during a deal. We do <b>not</b> collect or process the fiat payments themselves.
• <b>Technical data:</b> minimal logs and timestamps needed to run the service and prevent abuse.

<b>3. What we do NOT collect</b>
We do not ask for your real name, address, documents or KYC. We do not have access to your plaintext keys, and we do not see, hold or process the fiat money exchanged in P2P deals.

<b>4. How we use your data</b>
• to create and operate your wallets and execute the actions you request;
• to run the P2P marketplace — match you with counterparties, show your nickname, ads and payment details to the other party, hold crypto in escrow, and display ratings and reviews;
• to calculate balances, fees and statistics, and send you notifications you enabled;
• to keep the service secure, prevent fraud and abuse, and comply with the law.

<b>5. Sharing &amp; visibility</b>
• <b>On-chain data is public.</b> Blockchain transactions are recorded on the public TON network and are visible to anyone — outside our control.
• <b>P2P counterparties.</b> When you open a deal, your nickname, the relevant payment details and your rating/reviews are shown to the other party. Your reviews and rating are visible to other marketplace users.
• <b>Third-party providers.</b> Swaps and on-chain operations use the TON blockchain and third-party protocols; the technical data needed to perform an operation is shared with them.
• We do <b>not</b> sell your personal data. We may disclose data if required by applicable law.

<b>6. Retention</b>
We keep data while your account is active and as needed to provide the service, resolve disputes, meet legal obligations and prevent abuse. Some records (e.g. completed deals and reviews) may be kept for integrity of the marketplace history.

<b>7. Security</b>
Keys and seed phrases are stored encrypted and remain under your control. No system is perfectly secure: you are responsible for the security of your Telegram account, and <b>you must never share your seed phrase with anyone</b>.

<b>8. Your choices</b>
You can manage your notifications and marketplace settings inside the bot, remove saved payment details, and stop using the bot at any time. On-chain data already published to the blockchain cannot be deleted by us.

<b>9. Children</b>
The bot is not intended for persons under the legal age in their country. Do not use it if you are below that age.

<b>10. Changes</b>
We may update this Policy at any time. The current version is always published in this channel, and your continued use of the bot means you accept the latest version.

<b>11. Contact</b>
Questions about privacy? Reach us through the Support option inside @SegmnBot.
{sep}
<i>By using @SegmnBot, you confirm that you have read and agree to this Privacy Policy.</i>""".replace("{sep}", SEP)

# (channel, message_id существующего поста, текст, метка)
EDIT_TARGETS = [
    ("@SegmentTerms", 4, TERMS, "Terms"),
    ("@SegmentPrivacy", 3, PRIVACY, "Privacy"),
]


def _visible_len(s: str) -> int:
    return len(html.unescape(re.sub(r"<[^>]+>", "", s)))


def check() -> bool:
    ok = True
    for chan, mid, txt, name in EDIT_TARGETS:
        vl = _visible_len(txt)
        flag = "  !!! OVER 4096" if vl >= 4096 else ""
        print(f"  {chan}/{mid} ({name}): visible_len={vl}{flag}")
        if vl >= 4096:
            ok = False
    return ok


def edit() -> None:
    for chan, mid, txt, name in EDIT_TARGETS:
        r = call("editMessageText", chat_id=chan, message_id=mid, text=txt,
                 parse_mode="HTML", disable_web_page_preview="true")
        uname = chan.lstrip("@")
        if r.get("ok"):
            print(f"  {name}: edited → https://t.me/{uname}/{mid}")
        else:
            print(f"  {name}: FAILED — {r.get('description')}")


if __name__ == "__main__":
    if "--check" in sys.argv:
        print("Lengths:")
        print("OK — all fit" if check() else "TOO LONG — trim needed")
    else:
        if not check():
            raise SystemExit("A message exceeds 4096 visible chars. Aborting.")
        print("Editing posts:")
        edit()
