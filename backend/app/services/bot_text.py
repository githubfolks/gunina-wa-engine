"""Every message the WhatsApp bot sends to customers, in English ("en") and Hinglish ("hi":
Hindi written in English letters, the way most retailers type).

These are the defaults. A tenant can replace any of them from the console (Bot replies);
``t()`` uses the tenant's text once ``use_tenant_texts`` has been called for the message
being handled. Keep the ``{placeholders}`` of a message the same in both languages. Meta
limits that apply: button titles 20 characters, list row titles 24, row descriptions 72
(``tests/test_hindi_replies.py`` checks them; ``check_custom_text`` checks a tenant's).
"""

import string
from contextvars import ContextVar
from typing import Any

LANGUAGES = ("en", "hi")
DEFAULT_LANGUAGE = "en"

TEXT: dict[str, dict[str, str]] = {
    # ---- failures and unknown numbers
    "ai_failure": {
        "en": "Sorry, we couldn't process your message just now. "
        "Our team has been notified and will get back to you shortly.",
        "hi": "Maaf kijiye, abhi aapka message process nahi ho paaya. "
        "Hamari team ko bata diya gaya hai, woh jaldi aapse sampark karegi.",
    },
    "media_failure": {
        "en": "Sorry, we couldn't open the photo or voice note you sent (files must be under "
        "25 MB). Please send it again, or type your order as a message. Our team has also "
        "been notified.",
        "hi": "Maaf kijiye, aapki bheji photo ya voice note khul nahi paayi (file 25 MB se "
        "chhoti honi chahiye). Kripya dobara bhejein, ya order message mein type karke "
        "bhejein. Hamari team ko bhi bata diya gaya hai.",
    },
    # ---- registration of numbers not in Tally
    "reg_ask": {
        "en": "Welcome! This WhatsApp number isn't registered with us yet. To register, "
        "reply with your shop name, city and GSTIN (if you have one), for example: "
        "Sharma Kirana, Jaipur, 08ABCDE1234F1Z5",
        "hi": "Namaste! Yeh WhatsApp number abhi hamare paas registered nahi hai. Register "
        "karne ke liye apni dukaan ka naam, shehar aur GSTIN (agar hai) bhejiye, jaise: "
        "Sharma Kirana, Jaipur, 08ABCDE1234F1Z5",
    },
    "reg_need_details": {
        "en": "Please type your shop name and city (and GSTIN if you have one) to register.",
        "hi": "Register karne ke liye apni dukaan ka naam aur shehar likh kar bhejiye "
        "(GSTIN ho to woh bhi).",
    },
    "reg_received": {
        "en": "Thank you, {shop}! Our team will set up your account and message you here "
        "once you can order.",
        "hi": "Dhanyavaad, {shop}! Hamari team aapka account bana degi aur order kar sakne "
        "par aapko yahin message karegi.",
    },
    "reg_pending": {
        "en": "Your registration is with our team. We'll message you here once you can order.",
        "hi": "Aapka registration hamari team ke paas hai. Order kar sakne par hum aapko "
        "yahin message karenge.",
    },
    "reg_done": {
        "en": "Your account is ready, {name}! Send \"hi\" to see the menu and place your "
        "first order.",
        "hi": "Aapka account taiyaar hai, {name}! Menu dekhne aur pehla order dene ke liye "
        "\"hi\" bhejiye.",
    },
    "reg_declined": {
        "en": "Sorry, we couldn't register this number. Please contact our sales desk.",
        "hi": "Maaf kijiye, yeh number register nahi ho saka. Kripya hamare sales desk se "
        "sampark karein.",
    },
    # ---- opt-out and language
    "opt_out": {
        "en": "You will no longer receive order update messages from us. You can still "
        "message us to order anytime. Reply START to turn updates back on.",
        "hi": "Ab aapko order update messages nahi bheje jayenge. Order dene ke liye aap "
        "kabhi bhi message kar sakte hain. Updates dobara chalu karne ke liye START likhein.",
    },
    "opt_in": {
        "en": "Order update messages are turned back on. Reply STOP to turn them off.",
        "hi": "Order update messages dobara chalu kar diye gaye hain. "
        "Band karne ke liye STOP likhein.",
    },
    "language_prompt": {
        "en": "Which language should we reply in?",
        "hi": "Hum kis bhasha mein reply karein?",
    },
    "language_set": {
        "en": "Okay, we'll reply in English from now on.",
        "hi": "Theek hai, ab hum Hinglish mein reply karenge.",
    },
    # ---- menu
    "welcome": {
        "en": "Namaste! How can we help you today?\n"
        "Tap Menu below, or just send your order as a message, voice note or photo.",
        "hi": "Namaste! Aaj hum aapki kya madad kar sakte hain?\n"
        "Neeche Menu dabayein, ya seedha apna order message, voice note ya photo mein bhejein.",
    },
    "menu_button": {"en": "Menu", "hi": "Menu"},
    "menu_order": {"en": "Place an order", "hi": "Order karein"},
    "menu_order_desc": {
        "en": "Type it, send a voice note or a photo of your list",
        "hi": "Type karein, voice note ya list ki photo bhejein",
    },
    "menu_reorder": {"en": "Repeat last order", "hi": "Pichhla order dobara"},
    "menu_reorder_desc": {
        "en": "Same items as your last order, at today's rates",
        "hi": "Pichhle order ke items, aaj ke rate par",
    },
    "menu_status": {"en": "My orders", "hi": "Mere orders"},
    "menu_status_desc": {
        "en": "Status of your recent orders",
        "hi": "Haal ke orders ka status",
    },
    "menu_staff": {"en": "Talk to our team", "hi": "Team se baat karein"},
    "menu_staff_desc": {
        "en": "Someone from our team will reply here",
        "hi": "Hamari team ka koi member yahin reply karega",
    },
    "menu_language": {"en": "Language / Bhasha", "hi": "Language / Bhasha"},
    "menu_language_desc": {"en": "English or Hinglish", "hi": "English ya Hinglish"},
    "order_how_to": {
        "en": "Send your item list with quantities, for example: Desi Ghee 1L 10 tin.\n"
        "You can type it, send a voice note, or send a photo of a handwritten list.",
        "hi": "Apni item list quantity ke saath bhejein, jaise: Desi Ghee 1L 10 tin.\n"
        "Aap type kar sakte hain, voice note bhej sakte hain, ya haath se likhi list ki "
        "photo bhej sakte hain.",
    },
    "staff": {
        "en": "I've asked our team to get in touch. They will reply to you here shortly.",
        "hi": "Hamari team ko bata diya gaya hai. Woh jaldi yahin aapko reply karenge.",
    },
    "send_list_prompt": {
        "en": "Please send your item list (text, voice note, or photo) to place an order.",
        "hi": "Order dene ke liye apni item list bhejein (message, voice note ya photo).",
    },
    # ---- order status
    "no_recent_orders": {
        "en": "I couldn't find any orders from your number in the last 30 days. "
        "Send your item list anytime to place a new order.",
        "hi": "Pichhle 30 din mein aapke number se koi order nahi mila. "
        "Naya order dene ke liye kabhi bhi item list bhejein.",
    },
    "recent_orders_header": {"en": "Your recent orders:", "hi": "Aapke haal ke orders:"},
    "status_pending_approval": {
        "en": "awaiting credit approval",
        "hi": "credit approval baaki hai",
    },
    "status_confirmed": {
        "en": "confirmed, being prepared",
        "hi": "confirm, taiyaar ho raha hai",
    },
    "status_packed": {
        "en": "packed, ready to dispatch",
        "hi": "pack ho gaya, dispatch ke liye taiyaar",
    },
    "status_dispatched": {
        "en": "dispatched, on the way",
        "hi": "dispatch ho gaya, raste mein hai",
    },
    "status_delivered": {"en": "delivered", "hi": "deliver ho gaya"},
    "status_rejected": {"en": "not approved", "hi": "approve nahi hua"},
    "status_cancelled": {"en": "cancelled", "hi": "cancel ho gaya"},
    # ---- order summary and buttons
    "summary_header": {
        "en": "Order Summary (verified catalog rates):",
        "hi": "Order Summary (verified rates):",
    },
    "summary_subtotal": {
        "en": "Subtotal: Rs.{subtotal} (+ GST as applicable)",
        "hi": "Subtotal: Rs.{subtotal} (+ GST lagu hoga)",
    },
    "low_stock_header": {"en": "Low stock notice:", "hi": "Stock kam hai:"},
    "low_stock_line": {
        "en": "- {name}: requested {requested} {unit}, currently synced stock "
        "{available} {unit}.",
        "hi": "- {name}: aapne {requested} {unit} maange, abhi stock {available} {unit} hai.",
    },
    "summary_cta_low_stock": {
        "en": "Tap Edit to change quantities, or Confirm to proceed.",
        "hi": "Quantity badalne ke liye Badlein dabayein, ya aage badhne ke liye Confirm.",
    },
    "summary_cta": {
        "en": "Tap Confirm to place this order, Edit to change it, or Cancel.",
        "hi": "Order place karne ke liye Confirm dabayein, badalne ke liye Badlein, ya Cancel.",
    },
    "summary_typed": {
        "en": "(You can also reply CONFIRM or CANCEL.)",
        "hi": "(Aap CONFIRM ya CANCEL likh kar bhi bhej sakte hain.)",
    },
    "btn_confirm": {"en": "Confirm", "hi": "Confirm"},
    "btn_edit": {"en": "Edit", "hi": "Badlein"},
    "btn_cancel": {"en": "Cancel", "hi": "Cancel"},
    "short_button_prompt": {"en": "Place this order?", "hi": "Yeh order place karein?"},
    "confirm_prompt": {
        "en": "Please reply CONFIRM to place your order, or CANCEL to discard it.",
        "hi": "Order place karne ke liye CONFIRM likhein, ya cancel karne ke liye CANCEL.",
    },
    "price_changed_prefix": {
        "en": "Prices have changed since your last summary. Updated order:",
        "hi": "Pichhli summary ke baad rates badal gaye hain. Naya order:",
    },
    "stale_button": {
        "en": "That order summary is no longer open (it was already placed, cancelled or "
        "has expired).",
        "hi": "Yeh order summary ab open nahi hai (order place, cancel ya expire ho chuka hai).",
    },
    "old_summary": {
        "en": "That button is from an earlier order summary. "
        "Please use the buttons on your latest summary.",
        "hi": "Yeh button pichhli order summary ka hai. "
        "Kripya sabse nayi summary ke buttons use karein.",
    },
    # ---- drafts
    "draft_expired": {
        "en": "Your earlier draft order has expired, so nothing was placed. "
        "Please send your item list again.",
        "hi": "Aapka pichhla draft order expire ho gaya, isliye koi order place nahi hua. "
        "Kripya apni item list dobara bhejein.",
    },
    "draft_cancelled": {
        "en": "Your draft order has been cancelled. Send a new list anytime.",
        "hi": "Aapka draft order cancel kar diya gaya hai. Nayi list kabhi bhi bhejein.",
    },
    "draft_items_inactive": {
        "en": "One or more items in your draft are no longer active in our catalog. "
        "Please re-submit your order or contact our team.",
        "hi": "Aapke draft ke kuch items ab catalog mein active nahi hain. "
        "Kripya order dobara bhejein ya hamari team se sampark karein.",
    },
    "unclear_input": {
        "en": "Your message/image was slightly unclear. Please resend clearly.",
        "hi": "Aapka message/photo thoda saaf nahi tha. Kripya dobara saaf bhejein.",
    },
    "unmatched_items": {
        "en": "I could not match these item(s) in our verified catalog: {items}. "
        "Please clarify the exact product name(s), or our sales team will help.",
        "hi": "Yeh item(s) hamare catalog mein nahi mile: {items}. "
        "Kripya sahi product naam batayein, ya hamari sales team madad karegi.",
    },
    # ---- placed orders
    "order_pending_approval": {
        "en": "Order {ref} (Rs.{total} + GST as applicable) has been received and is "
        "awaiting credit approval. We will notify you once approved.",
        "hi": "Order {ref} (Rs.{total} + GST lagu hoga) mil gaya hai aur credit approval ke "
        "liye ruka hai. Approve hote hi hum aapko batayenge.",
    },
    "order_confirmed": {
        "en": "Order {ref} (Rs.{total} + GST as applicable) is confirmed and queued for "
        "dispatch.",
        "hi": "Order {ref} (Rs.{total} + GST lagu hoga) confirm ho gaya hai aur dispatch ki "
        "line mein hai.",
    },
    # ---- price and policy questions
    "price_line": {
        "en": "- {name} ({sku}): Rs.{price} / {unit} (+ GST as applicable)",
        "hi": "- {name} ({sku}): Rs.{price} / {unit} (+ GST lagu hoga)",
    },
    "price_not_found": {
        "en": "I could not find verified catalog pricing for the requested item(s). "
        "Our sales team will assist you shortly.",
        "hi": "Maangi gayi item(s) ka verified rate nahi mila. "
        "Hamari sales team jaldi madad karegi.",
    },
    "unverified_items": {
        "en": "Unverified items (staff will confirm): {items}",
        "hi": "Inke rate hamari team confirm karegi: {items}",
    },
    "no_policy": {
        "en": "I don't have a verified policy on file for that. Escalating to staff.",
        "hi": "Iske baare mein hamare paas verified jaankari nahi hai. "
        "Hamari team aapko jawab degi.",
    },
    # ---- repeat last order and edits
    "no_previous_order": {
        "en": "I couldn't find an earlier order to repeat. "
        "Send your item list to place a new order.",
        "hi": "Repeat karne ke liye koi pichhla order nahi mila. "
        "Naya order dene ke liye apni item list bhejein.",
    },
    "reorder_none_available": {
        "en": "None of the items from order {ref} are available now. "
        "Please send a new item list.",
        "hi": "Order {ref} ka koi bhi item abhi uplabdh nahi hai. Kripya nayi item list bhejein.",
    },
    "reorder_prefix": {
        "en": "Repeat of order {ref} at today's rates.",
        "hi": "Order {ref} dobara, aaj ke rate par.",
    },
    "left_out": {
        "en": "Left out (no longer available): {items}",
        "hi": "Hata diye gaye (ab uplabdh nahi): {items}",
    },
    "edit_draft": {
        "en": "Tell me what to change, for example: \"ghee 5 kar do\", \"oil hatao\" or "
        "\"add 2 sugar\". You can type it or send a voice note.\n"
        "Or send a complete new list to replace this order.",
        "hi": "Batayein kya badalna hai, jaise: \"ghee 5 kar do\", \"oil hatao\" ya "
        "\"2 sugar aur\". Aap type kar sakte hain ya voice note bhej sakte hain.\n"
        "Ya is order ki jagah poori nayi list bhejein.",
    },
    "no_open_draft": {
        "en": "You don't have an order waiting for confirmation. "
        "Send your item list to start one.",
        "hi": "Abhi koi order confirmation ke liye pending nahi hai. "
        "Naya order shuru karne ke liye apni item list bhejein.",
    },
    "unclear_change": {
        "en": "I'm not sure what to change. Tell me the item and the new quantity, for "
        "example: \"ghee 5 kar do\" or \"oil hatao\". Your order is unchanged.",
        "hi": "Samajh nahi aaya kya badalna hai. Item aur nayi quantity batayein, jaise: "
        "\"ghee 5 kar do\" ya \"oil hatao\". Aapka order waisa hi hai.",
    },
    "all_items_removed": {
        "en": "You removed every item, so this order has been cancelled.",
        "hi": "Aapne saare items hata diye, isliye yeh order cancel kar diya gaya hai.",
    },
    "edit_unknown": {
        "en": "I couldn't find {items} in our catalog.",
        "hi": "{items} hamare catalog mein nahi mila.",
    },
    "edit_needs_qty": {
        "en": "How many {items} do you want?",
        "hi": "{items} kitne chahiye?",
    },
    "edit_unchanged": {"en": "Your order is unchanged.", "hi": "Aapka order waisa hi hai."},
    "edit_none_available": {
        "en": "None of the items in your order are available now. "
        "Please send a new item list.",
        "hi": "Aapke order ka koi bhi item abhi uplabdh nahi hai. "
        "Kripya nayi item list bhejein.",
    },
    "updated_order": {"en": "Updated order.", "hi": "Order update ho gaya."},
    "not_in_order": {
        "en": "Not in your order, so nothing removed: {items}",
        "hi": "Yeh aapke order mein nahi tha, kuch nahi hataya: {items}",
    },
    # ---- balance and bills
    "menu_balance": {"en": "My balance", "hi": "Mera baaki"},
    "menu_balance_desc": {
        "en": "How much is outstanding on your account",
        "hi": "Aapke account par kitna baaki hai",
    },
    "menu_bills": {"en": "My bills", "hi": "Mere bill"},
    "menu_bills_desc": {
        "en": "Your recent bills, with a PDF where we have one",
        "hi": "Aapke haal ke bill, PDF ke saath jahan uplabdh ho",
    },
    "balance_due": {
        "en": "Outstanding as per our books: Rs.{amount}",
        "hi": "Hamare hisaab se aapka baaki: Rs.{amount}",
    },
    "balance_none": {
        "en": "You have no outstanding balance with us.",
        "hi": "Aapka koi baaki nahi hai.",
    },
    "balance_unbilled": {
        "en": "Orders placed but not billed yet: Rs.{amount} (+ GST as applicable)",
        "hi": "Order diye gaye, abhi bill nahi bana: Rs.{amount} (+ GST lagu hoga)",
    },
    "balance_as_of": {
        "en": "(As per Tally on {when}. Payments made after that may not show yet.)",
        "hi": "({when} ke Tally record ke hisaab se. Uske baad ki payment shayad abhi na "
        "dikhe.)",
    },
    "balance_unavailable": {
        "en": "Your balance isn't available here yet. Our team will share it with you.",
        "hi": "Aapka baaki abhi yahan uplabdh nahi hai. Hamari team aapko bata degi.",
    },
    "bills_none": {
        "en": "We don't have any bills for your account yet.",
        "hi": "Aapke account ka abhi koi bill nahi hai.",
    },
    "bills_header": {"en": "Your recent bills:", "hi": "Aapke haal ke bill:"},
    "bill_line": {
        "en": "- Bill {number} ({date}): Rs.{amount}",
        "hi": "- Bill {number} ({date}): Rs.{amount}",
    },
    "bill_not_found": {
        "en": "I couldn't find bill {number}.",
        "hi": "Bill {number} nahi mila.",
    },
    "bill_pdf_attached": {
        "en": "The PDF of bill {number} is attached below.",
        "hi": "Bill {number} ki PDF neeche bheji gayi hai.",
    },
    "bill_pdf_missing": {
        "en": "Ask our team if you need a PDF copy.",
        "hi": "PDF copy chahiye to hamari team se kahein.",
    },
    "bill_caption": {"en": "Bill {number}", "hi": "Bill {number}"},
    # ---- staff actions (approvals, rejections, cancellations)
    "update_approved": {
        "en": "Good news: your order {ref} (Rs.{total} + GST as applicable) has been "
        "approved and will be dispatched soon.",
        "hi": "Khushkhabri: aapka order {ref} (Rs.{total} + GST lagu hoga) approve ho gaya "
        "hai aur jaldi dispatch hoga.",
    },
    "update_rejected": {
        "en": "Sorry, your order {ref} could not be approved on credit. "
        "Our team will contact you to discuss it.",
        "hi": "Maaf kijiye, aapka order {ref} credit par approve nahi ho paaya. "
        "Hamari team is baare mein aapse baat karegi.",
    },
    "update_cancelled": {
        "en": "Your order {ref} has been cancelled. "
        "Please contact us if you have any questions.",
        "hi": "Aapka order {ref} cancel kar diya gaya hai. "
        "Koi sawaal ho to hamse sampark karein.",
    },
    # Status text for the order-update template (its {{2}}), in the template's language.
    "template_status_approved": {
        "en": "approved and will be dispatched soon",
        "hi": "approve ho gaya hai aur jald dispatch hoga",
    },
    "template_status_rejected": {
        "en": "could not be approved; our team will contact you",
        "hi": "approve nahi ho saka; hamari team aapse sampark karegi",
    },
    "template_status_cancelled": {
        "en": "cancelled",
        "hi": "cancel ho gaya hai",
    },
}


def normalize_language(lang: str | None) -> str:
    return lang if lang in LANGUAGES else DEFAULT_LANGUAGE


# The tenant's own texts ({key: {lang: text}}) for the message being handled. Set by each
# entry point that sends bot texts once it knows the tenant; every asyncio task (API request,
# worker job) has its own copy.
_tenant_texts: ContextVar[dict[str, dict[str, str]] | None] = ContextVar(
    "tenant_texts", default=None
)

# WhatsApp limits: button titles 20 characters, list row titles 24, row descriptions 72,
# message bodies 4096.
MENU_ROW_KEYS = ("menu_order", "menu_reorder", "menu_status", "menu_balance", "menu_bills",
                 "menu_staff", "menu_language")


def max_length(key: str) -> int:
    if key.startswith("btn_") or key == "menu_button":
        return 20
    if key in MENU_ROW_KEYS:
        return 24
    if key.endswith("_desc") and key.removesuffix("_desc") in MENU_ROW_KEYS:
        return 72
    return 4096


def placeholders(text: str) -> set[str]:
    return {name for _, name, _, _ in string.Formatter().parse(text) if name is not None}


def check_custom_text(key: str, text: str) -> str | None:
    """Why ``text`` can't replace message ``key`` (None if it can): it must keep exactly the
    default's placeholders and fit WhatsApp's limit for that kind of text."""
    if not text.strip():
        return "Text is empty"
    limit = max_length(key)
    if len(text) > limit:
        return f"At most {limit} characters for this text"
    wanted = placeholders(TEXT[key]["en"])
    if not wanted:
        # Sent as written, never formatted: a brace would look like a missing value.
        return "Curly braces aren't allowed in this text" if "{" in text or "}" in text else None
    try:
        used = placeholders(text)
    except ValueError:
        return "Unmatched { or }: write {{ and }} for literal braces"
    if used != wanted:
        names = ", ".join("{" + n + "}" for n in sorted(wanted)) or "none"
        return f"Placeholders must be exactly: {names}"
    return None


def use_tenant_texts(overrides: dict[str, dict[str, str]] | None) -> None:
    """Use a tenant's own texts for the rest of the current task (None or {}: defaults)."""
    _tenant_texts.set(overrides or {})


def t(key: str, lang: str | None = None, **params: Any) -> str:
    """The message ``key`` in ``lang`` (English if unknown), with ``params`` filled in: the
    tenant's own text if it set one, otherwise the default."""
    lang = normalize_language(lang)
    default = TEXT[key][lang]
    custom = (_tenant_texts.get() or {}).get(key, {}).get(lang)
    if custom:
        try:
            return custom.format(**params) if params else custom
        except (KeyError, IndexError, ValueError):
            pass  # saved before a placeholder changed: never send a broken message
    return default.format(**params) if params else default


def customer_language(customer: Any) -> str:
    return normalize_language(getattr(customer, "reply_language", None))


_KEY_BY_ENGLISH = {v["en"]: k for k, v in TEXT.items() if "{" not in v["en"]}


def localize(english_text: str, lang: str | None) -> str:
    """Translate a fixed English message (e.g. a failure reply chosen by the worker) into
    ``lang``; text that isn't one of ours is returned unchanged."""
    key = _KEY_BY_ENGLISH.get(english_text)
    return t(key, lang) if key else english_text


def has_devanagari(text: str | None) -> bool:
    return bool(text) and any("\u0900" <= ch <= "\u097f" for ch in text or "")
