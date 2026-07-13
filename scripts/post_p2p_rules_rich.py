"""
Переводит Правила P2P Маркета в новый формат Rich Messages (Bot API 10.1,
11.06.2026): настоящие заголовки <h1..h6>, списки <ul><li>, разделители <hr/>,
<footer>, <blockquote>. Лимит rich-сообщения — 32768 символов, поэтому все
правила помещаются в ОДНО сообщение (раньше били на 2 части из-за лимита 4096).

Отправка: sendRichMessage с rich_message={"html": ...} (InputRichMessage,
Rich HTML style). Запускать НА СЕРВЕРЕ (там прод-токен @SegmnBot).

Старые посты @SegmentBotP2P/3 и /4 (plain-текст, 2 части) удаляются ТОЛЬКО после
успешной отправки нового rich-сообщения. На канал ничто в коде не ссылается,
поэтому смена message_id безопасна.

  python3 scripts/post_p2p_rules_rich.py --test    # послать и удалить пробное rich-сообщение
  python3 scripts/post_p2p_rules_rich.py --check    # длина html
  python3 scripts/post_p2p_rules_rich.py            # опубликовать + удалить старые
"""
from __future__ import annotations

import sys
import pathlib
import urllib.parse
import urllib.request
import json

ROOT = pathlib.Path(__file__).resolve().parent.parent
CHANNEL = "@SegmentBotP2P"
OLD_IDS = [3, 4]  # старые plain-посты (часть 1 и 2)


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


# Rich HTML style. Настоящие <h1/h2>, <ul><li>, <hr/>, <footer>. Поддерживаемые
# именованные сущности ограничены — используем &amp;, остальное литералами (UTF-8).
RULES_HTML = """<h1>🤝 Segment — P2P Marketplace Rules</h1>
<p><i>Last updated: 1 July 2026</i></p>
<p>These Rules govern use of the P2P Marketplace inside the Telegram bot @SegmnBot, operated by Segment (“we”, “us”). They supplement our <b>Terms of Use</b> and <b>Privacy Policy</b>; where they conflict on P2P matters, these Rules prevail. By using the P2P Marketplace you confirm you have read and accept these Rules. Continued use after changes means you accept the new version.</p>
<hr/>
<h2>1. Definitions</h2>
<ul>
<li><b>P2P Marketplace</b> — a Segment service providing the technical infrastructure for deals directly between users, buying and selling crypto for fiat.</li>
<li><b>User</b> — a person using the bot.</li>
<li><b>Maker</b> — a User who creates and posts an Ad.</li>
<li><b>Taker</b> — a User who selects an Ad and starts a Deal on its terms.</li>
<li><b>Buyer</b> — the party receiving crypto, who personally pays fiat to the Seller’s details.</li>
<li><b>Seller</b> — the party giving crypto, who provides payment details and confirms receipt of the fiat payment.</li>
<li><b>Ad</b> — a Maker’s offer (price, limits, payment methods and other terms).</li>
<li><b>Deal</b> — the agreement that starts once a Taker selects an Ad; the Seller’s crypto is then locked in escrow for the Deal amount.</li>
<li><b>Escrow</b> — Segment holding the Seller’s crypto until the Deal is settled.</li>
<li><b>Dispute</b> — a procedure to resolve disagreements over a Deal, handled by Segment support.</li>
</ul>
<h2>2. Eligibility &amp; general requirements</h2>
<ul>
<li>You are at least 18 and of legal age where you live, with full capacity to enter into deals.</li>
<li>You use the Marketplace only for lawful purposes, in line with applicable law and without infringing third parties.</li>
<li>One active account per person; multi-accounting, proxy accounts and other ways of bypassing limits are prohibited.</li>
<li>Your Telegram account is yours alone; keep it secure and do not give access to others. You are responsible for all actions from your account.</li>
<li>You are not a sanctioned or otherwise restricted person, and do not act for one.</li>
</ul>
<h2>3. No third-party participation</h2>
<ul>
<li>Fiat payment must be made <b>personally by the Buyer</b>, from a payment instrument the Buyer lawfully owns and controls. The Buyer confirms the funds are lawfully theirs and from a legal source.</li>
<li>Payment by third parties, or receiving payment to third-party details, is prohibited.</li>
<li>The payment method and details are used strictly as fixed in the Deal. Changing them after the Deal has started (including via chat) is not allowed.</li>
</ul>
<h2>4. Maker — obligations &amp; rights</h2>
<ul>
<li>Do not post Ads that breach these Rules, our policies or the law; use only valid payment methods and details you personally own; be able to fulfil the Deal on the stated terms; keep your Ads up to date.</li>
<li>You may publish or remove Ads at any time within the Rules, and decline a Taker’s Deal at your discretion.</li>
<li>Ad volume must be within the displayed range (currently the $2–$5000 equivalent).</li>
</ul>
<h2>5. Taker — obligations &amp; rights</h2>
<ul>
<li>Start a Deal only with a genuine intention and the ability to complete it in full on the Ad’s terms.</li>
<li>You may choose any available Ad and deal on its terms.</li>
</ul>
<h2>6. Buyer — obligations &amp; rights</h2>
<ul>
<li>Pay in full and within the time set in the Deal; pay in <b>one transfer for the exact amount</b> (no more, no less); use exactly the payment method and details fixed in the Deal — payment to other details is not proper performance.</li>
<li>Confirm payment in the bot only <b>after</b> you have actually paid; premature confirmation is prohibited. Cancel before the timer if you cannot or do not intend to pay.</li>
<li>You may open a Dispute if the Seller does not confirm receipt after you have paid and met all Deal terms.</li>
</ul>
<h2>7. Seller — obligations &amp; rights</h2>
<ul>
<li>Provide correct payment details through the bot (not via chat); verify that funds have actually arrived in your bank or payment account before confirming; after full payment, confirm and release the crypto without undue delay.</li>
<li>You may open a Dispute on a Buyer’s breach, suspected third-party involvement, or non-payment within the set time, and request proof that payment was made personally.</li>
</ul>
<h2>8. Deal flow &amp; escrow</h2>
<ul>
<li>At Deal start, the Seller’s crypto is locked in escrow for the Deal amount.</li>
<li>All terms (amount, rate, volume, payment method, timing) are fixed at start and cannot be changed.</li>
<li><b>Payment timer:</b> pay within the time set in the Ad. If it expires with no confirmation, the Deal may be cancelled or moved to a Dispute.</li>
<li>After the Buyer confirms payment, the Seller checks receipt and releases the crypto. <b>Releasing from escrow is final and irreversible.</b></li>
<li>A <b>1% fee is charged on the sell side</b> and deducted from the crypto released to the Buyer; buying is free. The current rate is shown before you confirm and in “Limits &amp; fees”.</li>
</ul>
<h2>9. Disputes</h2>
<ul>
<li>A Dispute may be opened by either party after payment is confirmed, or automatically on timeout.</li>
<li>Segment support reviews Disputes based on the facts and the evidence the parties provide.</li>
<li>On request, each party must give explanations and proof (payment confirmation, bank statements, screenshots, etc.) within a reasonable time. Failure to respond may be treated as lack of interest, and the Dispute decided on the available data.</li>
<li>Support decisions are binding within the platform.</li>
</ul>
<h2>10. Fiat payments are off-platform</h2>
<p>Fiat moves directly between Buyer and Seller via the chosen method. Segment is <b>not a party to the fiat leg</b>, is not a payment agent or processor, and does not hold, see, guarantee, refund or reverse fiat. We provide only the technical infrastructure, including escrow.</p>
<h2>11. Prohibited conduct</h2>
<ul>
<li>Profanity, insults or threats in communication.</li>
<li><b>Moving a Deal off-platform.</b> Asking a counterparty to continue in direct messages, sharing personal contacts (Telegram @handles, phone/WhatsApp/other messengers) or posting external links in Ads, requisites, reviews or Deal chat is prohibited — it is the main channel for fraud, since off-platform activity is outside escrow protection.</li>
<li>Settling Deals off-platform, spam, price manipulation, deals between accounts under common control, multi-accounting, hiding or distorting information, bypassing limits or technical controls.</li>
<li>Any attempt to bypass Segment’s security or the escrow system.</li>
<li><b>Prohibited content</b> in any text field (Ads, requisites, reviews, Deal chat): anything related to drugs, weapons, stolen goods, cash-out/laundering schemes, child sexual abuse material, or any other illegal goods or services.</li>
<li>Using the Marketplace for fraud, money laundering, terrorist financing, sanctions evasion or any other unlawful purpose.</li>
</ul>
<h2>12. Content moderation &amp; enforcement</h2>
<p>Text you submit (Ads, requisites, reviews, Deal chat) is checked automatically and may be reviewed by Segment support. Enforcement is graduated:</p>
<ul>
<li><b>Off-platform contacts / external links</b> — you receive up to two warnings; on a further violation your access to the P2P Marketplace is revoked and your Ads are deactivated.</li>
<li><b>Prohibited/illegal content</b> — immediate ban, without warning.</li>
</ul>
<p>In addition, on a breach, fraud indicators, or lawful requests from authorities, Segment may freeze crypto on your balance; restrict, suspend or terminate your access to the Marketplace and/or other features; request documents and information; or delay operations and set additional limits. Measures apply for a reasonably necessary period. If you believe a measure was applied in error, contact Support.</p>
<h2>13. Data</h2>
<p>Your data is processed under our Privacy Policy. By using the Marketplace you consent to processing needed to run Deals, prevent fraud and resolve Disputes. We may review Deal-related data and chat to prevent fraud and enforce these Rules.</p>
<h2>14. Fees</h2>
<p>A P2P fee (currently 1% on selling, 0% on buying) is shown in the bot and may change. Using the Marketplace means you accept the current fees.</p>
<h2>15. Liability</h2>
<p>The Marketplace and escrow are provided “as is” and “as available”. Segment is not liable for the parties’ acts or omissions in fiat settlement, for failures of banks, payment systems or third parties, for crypto rate changes, or for force majeure. See our Terms of Use.</p>
<h2>16. Support &amp; changes</h2>
<p>Support is available via the Support option inside @SegmnBot. We may update these Rules; the current version is published in this channel and continued use means you accept it — you monitor changes yourself. If translations differ, the English version prevails.</p>
<hr/>
<footer>By using the Segment P2P Marketplace, you confirm that you have read and agree to these Rules.</footer>"""


def send_rich(html: str) -> dict:
    rich = json.dumps({"html": html})
    return call("sendRichMessage", chat_id=CHANNEL, rich_message=rich)


def main() -> None:
    if "--check" in sys.argv:
        print("html chars:", len(RULES_HTML), "(limit 32768)")
        return

    if "--test" in sys.argv:
        r = send_rich("<h2>Rich test</h2><p>Heading + <b>bold</b> + list:</p>"
                      "<ul><li>one</li><li>two</li></ul><hr/><footer>footer line</footer>")
        print("test send:", json.dumps(r.get("ok") and "OK" or r.get("description")))
        if r.get("ok"):
            mid = r["result"]["message_id"]
            print("  rendered at:", f"https://t.me/{CHANNEL.lstrip('@')}/{mid}")
            d = call("deleteMessage", chat_id=CHANNEL, message_id=mid)
            print("  cleanup delete:", d.get("ok"))
        return

    # Боевой режим: РЕДАКТИРУЕМ существующий пост /6 на месте (id не меняется,
    # чтобы ссылка t.me/.../6 в боте осталась рабочей). rich_message в
    # editMessageText (Bot API 10.1).
    EDIT_MSG_ID = 6
    rich = json.dumps({"html": RULES_HTML})
    r = call("editMessageText", chat_id=CHANNEL, message_id=EDIT_MSG_ID, rich_message=rich)
    uname = CHANNEL.lstrip("@")
    if r.get("ok"):
        print(f"Rich rules edited → https://t.me/{uname}/{EDIT_MSG_ID}")
    else:
        print(f"edit FAILED — {r.get('description')}")


if __name__ == "__main__":
    main()
