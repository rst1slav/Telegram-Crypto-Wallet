"""
One-off: публикует Правила P2P Маркета (EN) в канал @SegmentBotP2P отдельными
сообщениями (sendMessage) от имени @SegmnBot. Адаптировано из правил
xRocket под реальность Segment (эскроу, комиссия 1% на продажу, без KYC,
споры разбирает поддержка). Согласовано с Terms/Privacy.

Telegram-HTML (parse_mode=HTML: только b/i/u/s/a/code/pre/blockquote; заголовки
= <b>, списки = "• "). Лимит — 4096 видимых символов на сообщение, поэтому текст
разбит маркером @@SPLIT@@ на части.

Запуск НА СЕРВЕРЕ (там прод-токен в .env):
  python3 scripts/post_p2p_rules.py --check   # длины частей
  python3 scripts/post_p2p_rules.py           # опубликовать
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
CHANNEL = "@SegmentBotP2P"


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

RULES = """🤝 <b>Segment — P2P Marketplace Rules</b>
<i>Last updated: 24 June 2026</i>

These Rules govern use of the P2P Marketplace inside the Telegram bot @SegmnBot, operated by Segment ("we", "us"). They supplement our <b>Terms of Use</b> and <b>Privacy Policy</b>; where they conflict on P2P matters, these Rules prevail. By using the P2P Marketplace you confirm you have read and accept these Rules. Continued use after changes means you accept the new version.
{sep}
<b>1. Definitions</b>
• <b>P2P Marketplace</b> — a Segment service providing the technical infrastructure for deals directly between users, buying and selling crypto for fiat.
• <b>User</b> — a person using the bot.
• <b>Maker</b> — a User who creates and posts an Ad.
• <b>Taker</b> — a User who selects an Ad and starts a Deal on its terms.
• <b>Buyer</b> — the party receiving crypto, who personally pays fiat to the Seller's details.
• <b>Seller</b> — the party giving crypto, who provides payment details and confirms receipt of the fiat payment.
• <b>Ad</b> — a Maker's offer (price, limits, payment methods and other terms).
• <b>Deal</b> — the agreement that starts once a Taker selects an Ad; the Seller's crypto is then locked in escrow for the Deal amount.
• <b>Escrow</b> — Segment holding the Seller's crypto until the Deal is settled.
• <b>Dispute</b> — a procedure to resolve disagreements over a Deal, handled by Segment support.

<b>2. Eligibility &amp; general requirements</b>
• You are at least 18 and of legal age where you live, with full capacity to enter into deals.
• You use the Marketplace only for lawful purposes, in line with applicable law and without infringing third parties.
• One active account per person; multi-accounting, proxy accounts and other ways of bypassing limits are prohibited.
• Your Telegram account is yours alone; keep it secure and do not give access to others. You are responsible for all actions from your account.
• You are not a sanctioned or otherwise restricted person, and do not act for one.

<b>3. No third-party participation</b>
• Fiat payment must be made <b>personally by the Buyer</b>, from a payment instrument the Buyer lawfully owns and controls. The Buyer confirms the funds are lawfully theirs and from a legal source.
• Payment by third parties, or receiving payment to third-party details, is prohibited.
• The payment method and details are used strictly as fixed in the Deal. Changing them after the Deal has started (including via chat) is not allowed.

<b>4. Maker — obligations &amp; rights</b>
• Do not post Ads that breach these Rules, our policies or the law; use only valid payment methods and details you personally own; be able to fulfil the Deal on the stated terms; keep your Ads up to date.
• You may publish or remove Ads at any time within the Rules, and decline a Taker's Deal at your discretion. Ad volume must be within the displayed range (currently the $2–$5000 equivalent).

<b>5. Taker — obligations &amp; rights</b>
• Start a Deal only with a genuine intention and the ability to complete it in full on the Ad's terms.
• You may choose any available Ad and deal on its terms.

<b>6. Buyer — obligations &amp; rights</b>
• Pay in full and within the time set in the Deal; pay in <b>one transfer for the exact amount</b> (no more, no less); use exactly the payment method and details fixed in the Deal — payment to other details is not proper performance.
• Confirm payment in the bot only <b>after</b> you have actually paid; premature confirmation is prohibited. Cancel before the timer if you cannot or do not intend to pay.
• You may open a Dispute if the Seller does not confirm receipt after you have paid and met all Deal terms.

@@SPLIT@@🤝 <b>Segment — P2P Marketplace Rules (continued)</b>

<b>7. Seller — obligations &amp; rights</b>
• Provide correct payment details through the bot (not via chat); verify that funds have actually arrived in your bank or payment account before confirming; after full payment, confirm and release the crypto without undue delay.
• You may open a Dispute on a Buyer's breach, suspected third-party involvement, or non-payment within the set time, and request proof that payment was made personally.

<b>8. Deal flow &amp; escrow</b>
• At Deal start, the Seller's crypto is locked in escrow for the Deal amount.
• All terms (amount, rate, volume, payment method, timing) are fixed at start and cannot be changed.
• <b>Payment timer:</b> pay within the time set in the Ad. If it expires with no confirmation, the Deal may be cancelled or moved to a Dispute.
• After the Buyer confirms payment, the Seller checks receipt and releases the crypto. <b>Releasing from escrow is final and irreversible.</b>
• A <b>1% fee is charged on the sell side</b> and deducted from the crypto released to the Buyer; buying is free. The current rate is shown before you confirm and in "Limits &amp; fees".

<b>9. Disputes</b>
• A Dispute may be opened by either party after payment is confirmed, or automatically on timeout.
• Segment support reviews Disputes based on the facts and the evidence the parties provide.
• On request, each party must give explanations and proof (payment confirmation, bank statements, screenshots, etc.) within a reasonable time. Failure to respond may be treated as lack of interest, and the Dispute decided on the available data.
• Support decisions are binding within the platform.

<b>10. Fiat payments are off-platform</b>
Fiat moves directly between Buyer and Seller via the chosen method. Segment is <b>not a party to the fiat leg</b>, is not a payment agent or processor, and does not hold, see, guarantee, refund or reverse fiat. We provide only the technical infrastructure, including escrow.

<b>11. Prohibited conduct</b>
• Profanity, insults or threats in communication.
• Settling Deals off-platform, spam, price manipulation, deals between accounts under common control, multi-accounting, hiding or distorting information, bypassing limits or technical controls.
• Any attempt to bypass Segment's security or the escrow system.
• Using the Marketplace for fraud, money laundering, terrorist financing, sanctions evasion or any other unlawful purpose.

<b>12. Enforcement</b>
On a breach, fraud indicators, or lawful requests from authorities, Segment may freeze crypto on your balance; restrict, suspend or terminate your access to the Marketplace and/or other features; request documents and information; or delay operations and set additional limits. Measures apply for a reasonably necessary period.

<b>13. Data</b>
Your data is processed under our Privacy Policy. By using the Marketplace you consent to processing needed to run Deals, prevent fraud and resolve Disputes. We may review Deal-related data and chat to prevent fraud and enforce these Rules.

<b>14. Fees</b>
A P2P fee (currently 1% on selling, 0% on buying) is shown in the bot and may change. Using the Marketplace means you accept the current fees.

<b>15. Liability</b>
The Marketplace and escrow are provided "as is" and "as available". Segment is not liable for the parties' acts or omissions in fiat settlement, for failures of banks, payment systems or third parties, for crypto rate changes, or for force majeure. See our Terms of Use.

<b>16. Support &amp; changes</b>
Support is available via the Support option inside @SegmnBot. We may update these Rules; the current version is published in this channel and continued use means you accept it — you monitor changes yourself. If translations differ, the English version prevails.
{sep}
<i>By using the Segment P2P Marketplace, you confirm that you have read and agree to these Rules.</i>""".replace("{sep}", SEP)

PARTS = RULES.split("@@SPLIT@@")


def _visible_len(s: str) -> int:
    return len(html.unescape(re.sub(r"<[^>]+>", "", s)))


def check() -> bool:
    ok = True
    for i, p in enumerate(PARTS, 1):
        vl = _visible_len(p)
        flag = "  !!! OVER 4096" if vl >= 4096 else ""
        print(f"  part {i}/{len(PARTS)}: visible_len={vl}{flag}")
        if vl >= 4096:
            ok = False
    return ok


def publish() -> None:
    uname = CHANNEL.lstrip("@")
    for i, txt in enumerate(PARTS, 1):
        r = call("sendMessage", chat_id=CHANNEL, text=txt,
                 parse_mode="HTML", disable_web_page_preview="true")
        if r.get("ok"):
            mid = r["result"]["message_id"]
            print(f"  part {i}/{len(PARTS)}: posted → https://t.me/{uname}/{mid}")
        else:
            print(f"  part {i}/{len(PARTS)}: FAILED — {r.get('description')}")


if __name__ == "__main__":
    if "--check" in sys.argv:
        print("Lengths:")
        print("OK — all fit" if check() else "TOO LONG — trim needed")
    else:
        if not check():
            raise SystemExit("A part exceeds 4096 visible chars. Aborting.")
        print("Publishing P2P rules:")
        publish()
