"""Errors the API answers with: a stable code, an HTTP status and a Hebrew message.

The workspace frontend switches on ``code``; the message is what the employee sees and, for
voice commands, hears. Messages never contain customer details, tokens or provider text.
"""

from collections.abc import Mapping
from typing import Any

MESSAGES: dict[str, tuple[int, str]] = {
    # Sign-in.
    "invalid_session": (401, "צריך להתחבר מחדש למערכת."),
    "forbidden": (403, "אין לך הרשאה לפעולה הזו."),
    "admin_required": (403, "רק מנהל יכול לבצע את הפעולה הזו."),
    "workspace_auth_unavailable": (503, "שירות ההתחברות לא זמין כרגע. נסו שוב בעוד רגע."),
    # Packing units.
    "fulfillment_not_found": (404, "ההזמנה לא נמצאה."),
    "fulfillment_locked": (409, "עובד אחר אורז את ההזמנה הזו כרגע."),
    "not_claimed": (409, "ההזמנה לא פתוחה אצלך. פתחו אותה מחדש."),
    "invalid_state": (409, "אי אפשר לבצע את הפעולה במצב הנוכחי של ההזמנה."),
    "order_finished": (409, "ההזמנה כבר הושלמה. אפשר רק לצפות בה או להדפיס מדבקה שוב."),
    "line_not_found": (404, "המוצר לא נמצא בהזמנה הזו."),
    "note_not_found": (404, "ההערה לא נמצאה בהזמנה הזו."),
    "quantity_invalid": (422, "הכמות לא תקינה."),
    "quantity_exceeds_required": (422, "הכמות גדולה ממה שנדרש בהזמנה."),
    "nothing_to_undo": (409, "אין אישור לבטל."),
    "line_already_confirmed": (409, "המוצר הזה כבר אושר במלואו."),
    "line_removed": (409, "המוצר הוסר מההזמנה בקונימבו. הוציאו אותו מהקופסה."),
    "note_required": (422, "יש כמה הערות פתוחות. אמרו איזו מהן בוצעה."),
    "no_open_notes": (409, "אין הוראות אריזה פתוחות."),
    "already_packed": (409, "ההזמנה כבר נארזה. אפשר רק להדפיס מדבקה."),
    "reopen_blocked": (409, "ההזמנה כבר בתהליך סיום מול קונימבו ואי אפשר לפתוח אותה מחדש."),
    "line_missing": (409, "המוצר סומן כחסר במלאי. בטלו את הדיווח לפני שמאשרים אותו."),
    "incomplete_order": (409, "יש עוד מוצרים או הוראות אריזה שלא אושרו."),
    "missing_reason_required": (422, "צריך לכתוב סיבה."),
    "skip_reason_required": (422, "צריך לכתוב למה מדלגים על ההזמנה."),
    "no_next_order": (404, "אין עוד הזמנות בתור."),
    "no_previous_order": (404, "אין הזמנה קודמת."),
    "order_not_finished": (
        409,
        "ההזמנה עוד לא נארזה עד הסוף. סמנו את כל המוצרים וההערות, דווחו על חסר, או השהו או "
        "דלגו עם סיבה.",
    ),
    "order_not_completed": (
        409,
        "כל המוצרים וההערות סומנו. סיימו את ההזמנה לפני שעוברים להזמנה אחרת.",
    ),
    "not_awaiting_inventory": (409, "ההזמנה לא ממתינה למלאי."),
    "action_unknown": (422, "הפעולה לא מוכרת."),
    "idempotency_conflict": (409, "הבקשה כבר נשלחה עם תוכן אחר."),
    "batch_empty": (422, "לא נבחרו הזמנות לאצווה."),
    # Duplicate review.
    "review_not_found": (404, "הבדיקה לא נמצאה."),
    "review_decided": (409, "כבר הוחלט על הקבוצה הזו."),
    "review_orders_changed": (409, "ההזמנות בקבוצה השתנו. רעננו ונסו שוב."),
    "consolidation_blocked": (
        409,
        "אי אפשר לאחד הזמנות שכבר נארזו, נשלחו או נפתחו אצל עובד אחר.",
    ),
    "duplicate_shares_package": (
        409,
        "ההזמנה נארזת יחד עם הזמנה אחרת שלא סומנה ככפולה. סמנו את שתיהן, או השאירו אותן נפרדות.",
    ),
    # Shipping addresses.
    "address_contact_customer": (
        409,
        'ההזמנה מחכה לתשובה מהלקוח על הכתובת. כשהכתובת מתוקנת מסמנים "הכתובת תקינה".',
    ),
    "address_order_not_found": (404, "ההזמנה הזו לא שייכת לחבילה."),
    # Shipments.
    "shipment_not_required": (409, "להזמנה הזו לא נדרש משלוח עם Cargo."),
    "shipments_by_konimbo": (
        409,
        "המשלוחים נוצרים ב-Cargo דרך קונימבו. קשרו את מספר המשלוח אם הוא לא נמצא לבד.",
    ),
    "shipment_exists": (409, "כבר יש משלוח להזמנה הזו."),
    "shipment_pending": (409, "המשלוח עדיין נוצר ב-Cargo. רגע אחד."),
    "shipment_uncertain": (
        409,
        "לא ברור אם המשלוח נוצר ב-Cargo. בדקו באתר Cargo וקשרו את מספר המשלוח, "
        "או אשרו שלא נוצר כדי לנסות שוב.",
    ),
    "shipment_missing": (409, "עוד אין משלוח להזמנה הזו."),
    "shipment_not_found": (404, "המשלוח לא נמצא ב-Cargo."),
    "shipment_number_invalid": (422, "מספר המשלוח לא תקין."),
    "shipment_cancelled": (409, "המשלוח בוטל ב-Cargo."),
    "cargo_not_configured": (503, "החיבור ל-Cargo לא הוגדר."),
    "cargo_writes_disabled": (
        409,
        "יצירת משלוחים ב-Cargo כבויה במצב בדיקה. קשרו מספר משלוח קיים.",
    ),
    "cargo_customer_code_missing": (503, "חסר קוד לקוח של Cargo לסוג המשלוח הזה."),
    "cargo_sender_incomplete": (503, "חסרים פרטי השולח (כתובת וטלפון) בהגדרות Cargo."),
    "cargo_rejected": (422, "Cargo דחתה את המשלוח. בדקו את פרטי ההזמנה."),
    "cargo_unavailable": (503, "Cargo לא זמינה כרגע. ננסה שוב."),
    "cargo_unexpected_response": (502, "Cargo החזירה תשובה לא צפויה."),
    "address_incomplete": (422, "כתובת המשלוח חסרה או לא מלאה."),
    "phone_missing": (422, "חסר טלפון ללקוח, ו-Cargo דורשת אותו."),
    "shipment_number_ambiguous": (
        409,
        "בהיסטוריה של ההזמנה בקונימבו יש כמה מספרי משלוח. קשרו את המספר הנכון ידנית.",
    ),
    "shipment_not_in_store": (
        409,
        "מספר המשלוח עוד לא הופיע בקונימבו. בדקו ב-Cargo וקשרו אותו ידנית.",
    ),
    "transmit_not_configured": (
        409,
        "לא הוגדר מצב ההזמנה ששולח אותה ל-Cargo. הגדירו אותו במסך ההגדרות או קשרו מספר משלוח.",
    ),
    "pickup_point_unknown": (
        422,
        "קונימבו לא מוסר לאיזו נקודת איסוף לשלוח, ולכן המשלוח לא נוצר מכאן. "
        "שדרו את ההזמנה מקונימבו, ומספר המשלוח ייקרא משם או יוקלד כאן.",
    ),
    # Labels.
    "printer_not_configured": (503, "מדפסת המדבקות לא הוגדרה."),
    "label_printing_unavailable": (
        503,
        "הדפסת מדבקות Cargo עוד לא מחוברת. הדפיסו את המדבקה כמו היום.",
    ),
    "label_not_ready": (409, "המדבקה עדיין לא מוכנה. המשלוח נוצר ב-Cargo."),
    "label_mismatch": (409, "המדבקה ש-Cargo החזירה לא שייכת למשלוח הזה. לא הודפס דבר."),
    "label_unavailable": (502, "לא הצלחנו לקבל את המדבקה מ-Cargo."),
    "print_failed": (502, "ההדפסה נכשלה. בדקו את המדפסת ונסו שוב."),
    "print_outcome_unknown": (
        502,
        "לא ברור אם המדבקה הודפסה. בדקו את המדפסת ואת תור ההדפסה לפני שמדפיסים שוב.",
    ),
    "printer_unavailable": (503, "שירות ההדפסה לא זמין כרגע."),
    "already_printed": (409, "המדבקה כבר הודפסה. כדי להדפיס שוב בקשו הדפסה חוזרת."),
    # Konimbo.
    "konimbo_not_configured": (503, "החיבור לקונימבו לא הוגדר."),
    "konimbo_unavailable": (503, "קונימבו לא זמינה כרגע. ננסה שוב."),
    "konimbo_mock_unavailable": (503, "קונימבו המדומה לא ענתה. נסו שוב בעוד רגע."),
    "konimbo_rate_limited": (503, "הגענו למכסת הבקשות של קונימבו. ננסה שוב בעוד כמה דקות."),
    "konimbo_unauthorized": (503, "קונימבו דחתה את מפתח ה-API."),
    "konimbo_rejected": (422, "קונימבו דחתה את העדכון."),
    "konimbo_unexpected_response": (502, "קונימבו החזירה תשובה לא צפויה."),
    "konimbo_order_not_found": (404, "ההזמנה לא נמצאה בקונימבו."),
    "konimbo_unverified": (502, "קונימבו לא אישרה שהעדכון נשמר."),
    "konimbo_writes_disabled": (409, "עדכונים לקונימבו כבויים במצב בדיקה."),
    "konimbo_read_only": (409, "מצב בטוח: אסור לכתוב לקונימבו, והעדכון לא נשלח."),
    "konimbo_status_unknown": (
        409,
        "קונימבו רשמה את העדכון אבל מצב ההזמנה לא השתנה. בדקו ששם המצב בהגדרות זהה לשם בקונימבו.",
    ),
    "store_changed": (
        409,
        "במסד הנתונים יש הזמנות מחנות אחרת (חנות הבדיקה או קונימבו). לכל חנות מסד נתונים משלה.",
    ),
    "order_left_scope": (
        409,
        "ההזמנה עברה בקונימבו למצב שהמחסן לא מטפל בו. בדקו מול המשרד לפני שממשיכים.",
    ),
    # The import (a sync run's error, shown on the settings page).
    "orders_not_imported": (
        500,
        "חלק מההזמנות לא נשמרו, והשאר יובאו. הפרטים ביומן המערכת.",
    ),
    "orders_pending_verification": (409, "חלק מההזמנות ממתינות לאימות מול קונימבו בסנכרון הבא."),
    "sync_failed": (500, "הסנכרון עם קונימבו נכשל. הפרטים ביומן המערכת."),
    "konimbo_listing_too_long": (
        503,
        "באחד השלבים בקונימבו יש יותר הזמנות ממה שהסנכרון קורא בפעם אחת. ההזמנות שנקראו יובאו.",
    ),
    "stock_read_failed": (500, "קריאת המלאי מקונימבו נכשלה. הפרטים ביומן המערכת."),
    # Settings.
    "settings_invalid": (422, "ההגדרות לא נשמרו."),
    "cargo_send_not_ready": (
        409,
        "האתר עוד לא יכול לשלוח הזמנות ל-Cargo: חסרים בשרת קוד הלקוח של Cargo ופרטי השולח."
        " עד שיוגדרו, המשרד ממשיך ללחוץ 'שידור' בקונימבו.",
    ),
    "store_switch_unavailable": (409, "קונימבו המדומה לא מוגדר בשירות, אז אין למה לעבור."),
    "store_switched": (409, "המחסן עבר לחנות אחרת. המסך מתעדכן, נסו שוב."),
    "store_unavailable": (409, "אי אפשר לעבור למצב הזה: הוא לא מוגדר בשירות."),
    "trial_other_order": (
        409,
        "מצב רגיל פועל כרגע בניסיון על הזמנה אחת, וההזמנה הזו לא חלק ממנו. היא נעולה, ושום דבר "
        "לא נשלח עבורה לקונימבו, עד שמנהל יפתח את המצב הרגיל לכל ההזמנות.",
    ),
    "trial_orders_invalid": (
        422,
        "מספר ההזמנה לניסיון לא תקין. הקלידו מספר הזמנה מקונימבו (ספרות בלבד), או כמה מספרים "
        "מופרדים בפסיק אם הן נארזות יחד.",
    ),
    "trial_needs_normal_mode": (422, "ניסיון על הזמנה אחת אפשרי רק במצב רגיל."),
    "trial_status_invalid": (
        422,
        "ניסיון לפי סטטוס אפשרי רק עם הסטטוס של הזמנה שנארזת, כפי שהוא רשום בהגדרות המחסן. "
        "רעננו את המסך ונסו שוב.",
    ),
    "store_write_unconfirmed": (
        409,
        "הפעולה תשנה את החנות האמיתית. צריך לאשר אותה לפני שהיא נשלחת.",
    ),
    # Jobs.
    "job_not_found": (404, "המשימה לא נמצאה."),
    "job_not_retryable": (409, "אי אפשר לנסות שוב את המשימה הזו."),
    "job_superseded": (
        409,
        "עדכון מאוחר יותר של ההזמנה כבר נרשם בקונימבו, ולכן העדכון הישן הזה לא יישלח.",
    ),
    "store_undo_unavailable": (409, "אפשר לבטל עדכונים רק במצב הפעיל, כשכתיבה לחנות מופעלת."),
    "store_undo_not_confirmed": (409, "אין תיעוד מאומת של הסטטוס לפני העדכון ואחריו."),
    "store_undo_note": (409, "קונימבו מאפשרת להוסיף הערות להיסטוריה. אי אפשר למחוק הערה שנשלחה."),
    "store_undo_no_change": (409, "העדכון לא שינה את הסטטוס של ההזמנה."),
    "store_undo_shipping": (409, "העדכון קשור למשלוח או לתווית ודורש טיפול ידני."),
    "store_undo_newer": (409, "יש עדכון מאוחר יותר או עדכון ממתין להזמנה הזו."),
    "store_undo_conflict": (409, "ההזמנה או ההיסטוריה שלה השתנו בקונימבו. הביטול נעצר."),
    # Voice.
    "stt_not_configured": (503, "זיהוי הדיבור המקומי לא הוגדר."),
    "stt_unavailable": (503, "זיהוי הדיבור לא זמין כרגע."),
    "audio_invalid": (422, "ההקלטה לא תקינה."),
    "audio_too_large": (413, "ההקלטה ארוכה מדי."),
    "transcript_invalid": (422, "הטקסט שזוהה לא תקין."),
    "ai_unavailable": (503, "העוזר החכם לא זמין כרגע."),
    "ai_refused": (422, "העוזר החכם לא ענה על הבקשה הזו."),
    "ai_unexpected_response": (502, "העוזר החכם החזיר תשובה לא צפויה."),
    # Packing recordings.
    "storage_not_configured": (
        503,
        "אחסון הסרטונים והתמונות לא הוגדר בשירות. מנהל צריך להריץ את סקריפט ההתקנה.",
    ),
    "storage_unavailable": (503, "אחסון הסרטונים לא זמין כרגע. הסרטון נשמר במסך וישלח שוב."),
    "storage_not_found": (404, "הקובץ לא נמצא באחסון."),
    "storage_range": (416, "החלק המבוקש של הקובץ לא קיים."),
    "storage_key_invalid": (422, "שם הקובץ באחסון לא תקין."),
    "recording_off": (409, "צילום האריזה כבוי בהגדרות המחסן."),
    "recording_type_invalid": (422, "הדפדפן מצלם בפורמט שהשירות לא שומר."),
    "recording_too_old": (409, "הסרטון התחיל לפני יותר מיממה ולא יישמר."),
    "recording_conflict": (409, "הסרטון הזה כבר רשום עם פרטים אחרים."),
    "recording_not_yours": (403, "אפשר לצלם רק הזמנה שאתם אורזים."),
    "recording_not_found": (404, "הסרטון לא נמצא."),
    "recording_piece_invalid": (422, "חלק הסרטון לא תקין."),
    "recording_piece_too_large": (413, "חלק הסרטון גדול מדי."),
    "recording_piece_conflict": (409, "חלק הסרטון הזה כבר התקבל עם תוכן אחר."),
    "recording_closed": (409, "הסרטון כבר נסגר ולא מקבל עוד חלקים."),
    "recording_no_video": (404, "עוד לא הגיע וידאו לסרטון הזה."),
    "recording_range_invalid": (416, "החלק המבוקש של הסרטון לא קיים."),
    # Package photos and the customer's e-mail.
    "photos_off": (409, "צילום החבילה כבוי בהגדרות המחסן."),
    "photo_not_found": (404, "התמונה לא נמצאה."),
    "photo_invalid": (422, "התמונה לא תקינה. צלמו שוב."),
    "photo_too_large": (413, "התמונה גדולה מדי."),
    "photo_missing": (409, 'עוד לא צולמה תמונה של החבילה. אמרו "צלם" או לחצו על צלם חבילה.'),
    "photo_decided": (409, "כבר אושרה תמונה לחבילה הזו."),
    "photo_reason_required": (422, "צריך לכתוב למה אין תמונה."),
    "photo_required": (
        409,
        "צריך לצלם את החבילה ולאשר את התמונה לפני שמסיימים, או לכתוב למה אין תמונה.",
    ),
    "mail_not_configured": (503, "שליחת המיילים לא הוגדרה בשירות."),
    "mail_unavailable": (503, "שרת המייל לא זמין כרגע. ננסה שוב."),
    "mail_auth_failed": (503, "שרת המייל דחה את פרטי ההתחברות."),
    "mail_refused": (422, "שרת המייל דחה את ההודעה או את הכתובת."),
    "mail_uncertain": (
        502,
        "לא ברור אם המייל נשלח ללקוח. הוא לא יישלח שוב בלי שמנהל יחליט.",
    ),
    "customer_no_email": (409, "אין כתובת מייל תקינה ללקוח בהזמנה בקונימבו."),
    # Aliases.
    "alias_invalid": (422, "הכינוי לא תקין."),
    "alias_target_required": (422, "צריך לבחור מוצר לכינוי."),
    "alias_not_found": (404, "הכינוי לא נמצא."),
    # General.
    "request_invalid": (422, "הבקשה לא תקינה."),
    "not_found": (404, "הדף לא נמצא."),
    "internal_error": (500, "אירעה שגיאה פנימית."),
    "service_unavailable": (503, "השירות לא זמין כרגע."),
}


class ServiceError(Exception):
    """A failure the caller should see. ``code`` is stable; ``message`` is safe to show."""

    def __init__(
        self,
        code: str,
        *,
        status: int | None = None,
        message: str | None = None,
        headers: Mapping[str, str] | None = None,
        extra: Mapping[str, Any] | None = None,
    ) -> None:
        default_status, default_message = MESSAGES.get(code, MESSAGES["internal_error"])
        self.code = code
        self.status = status or default_status
        self.message = message or default_message
        self.headers = dict(headers or {})
        # More fields of the answer, next to code and detail (never customer details).
        self.extra = dict(extra or {})
        super().__init__(code)


def message_for(code: str) -> str:
    return MESSAGES.get(code, MESSAGES["internal_error"])[1]


class ProviderError(Exception):
    """A provider call failed. ``code`` is one of the codes above.

    ``retryable``: trying again later may work. ``sent``: the request may have reached the
    provider, so a write may have happened even though no answer came back.
    """

    def __init__(self, code: str, *, retryable: bool = False, sent: bool = True) -> None:
        self.code = code
        self.retryable = retryable
        self.sent = sent
        super().__init__(code)
