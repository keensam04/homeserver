"""Reversible PII & secret masking core for OpenAI-compatible LLM payloads.

Pure functional core (no network or disk I/O):
- Masks structured PII, government IDs, and labelled/known secrets with
  deterministic per-value placeholders so multi-turn prompt caching stays intact.
- Partial masking for emails (preserves public domains), UPI IDs (preserves
  bank handles), and phone numbers / WhatsApp JIDs (preserves country code).
- Restores placeholders in plain JSON responses, tool_calls arguments, and
  chunked SSE streams (handling placeholders split across chunks).
"""

from __future__ import annotations

from collections import Counter
import hashlib
import re
from typing import Any

PUBLIC_EMAIL_DOMAINS: frozenset[str] = frozenset({
    "gmail.com", "googlemail.com", "outlook.com", "hotmail.com", "live.com",
    "msn.com", "yahoo.com", "yahoo.co.in", "yahoo.co.uk", "icloud.com",
    "me.com", "mac.com", "proton.me", "protonmail.com", "pm.me",
    "rediffmail.com", "aol.com", "zoho.com", "zohomail.in", "gmx.com",
    "mail.com", "fastmail.com", "tutanota.com", "tuta.io", "hey.com",
})

UPI_HANDLES: frozenset[str] = frozenset({
    "upi", "okaxis", "okhdfcbank", "okicici", "oksbi", "ybl", "ibl", "axl",
    "paytm", "apl", "rapl", "ikwik", "barodampay", "mahb", "cnrb", "kotak",
    "indus", "federal", "hdfcbank", "icici", "sbi", "axisbank", "airtel",
    "jio", "freecharge", "slice", "jupiteraxis", "naviaxis", "ptyes", "ptaxis",
    "pthdfc", "ptsbi", "waaxis", "wahdfcbank", "waicici", "wasbi",
})

# Verhoeff tables for Aadhaar (12-digit) & VID (16-digit) checksum validation.
_VERHOEFF_D = (
    (0, 1, 2, 3, 4, 5, 6, 7, 8, 9),
    (1, 2, 3, 4, 0, 6, 7, 8, 9, 5),
    (2, 3, 4, 0, 1, 7, 8, 9, 5, 6),
    (3, 4, 0, 1, 2, 8, 9, 5, 6, 7),
    (4, 0, 1, 2, 3, 9, 5, 6, 7, 8),
    (5, 9, 8, 7, 6, 0, 4, 3, 2, 1),
    (6, 5, 9, 8, 7, 1, 0, 4, 3, 2),
    (7, 6, 5, 9, 8, 2, 1, 0, 4, 3),
    (8, 7, 6, 5, 9, 3, 2, 1, 0, 4),
    (9, 8, 7, 6, 5, 4, 3, 2, 1, 0),
)
_VERHOEFF_P = (
    (0, 1, 2, 3, 4, 5, 6, 7, 8, 9),
    (1, 5, 7, 6, 2, 8, 3, 0, 9, 4),
    (5, 8, 0, 3, 7, 9, 6, 1, 4, 2),
    (8, 9, 1, 6, 0, 4, 3, 5, 2, 7),
    (9, 4, 5, 3, 1, 2, 6, 8, 7, 0),
    (4, 2, 8, 6, 5, 7, 3, 9, 0, 1),
    (2, 7, 9, 3, 8, 0, 6, 4, 1, 5),
    (7, 0, 4, 6, 9, 1, 3, 2, 5, 8),
)


def is_valid_verhoeff(digits: str) -> bool:
    if not digits.isdigit():
        return False
    c = 0
    for i, ch in enumerate(reversed(digits)):
        c = _VERHOEFF_D[c][_VERHOEFF_P[i % 8][int(ch)]]
    return c == 0


def is_valid_luhn(digits: str) -> bool:
    if not digits.isdigit() or not (13 <= len(digits) <= 19):
        return False
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch)
        if i % 2 == 1:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def is_valid_iban(iban: str) -> bool:
    cleaned = re.sub(r"\s+", "", iban).upper()
    if not (15 <= len(cleaned) <= 34) or not cleaned[:2].isalpha() or not cleaned[2:4].isdigit():
        return False
    rearranged = cleaned[4:] + cleaned[:4]
    numeric = "".join(str(ord(ch) - 55) if ch.isalpha() else ch for ch in rearranged)
    return int(numeric) % 97 == 1


# --- Compiled patterns ---
_RE_PEM = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
    r"|-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"
)
_RE_B64_PEM = re.compile(r"\bLS0tLS1CRUdJTi[A-Za-z0-9+/=]{8,}\b")
_RE_KNOWN_TOKEN = re.compile(
    r"\b(?:"
    r"sk-or-v1-[A-Za-z0-9]{20,}"
    r"|sk-(?:proj-|ant-)?[A-Za-z0-9_-]{20,}"
    r"|gh[pousr]_[A-Za-z0-9]{20,}"
    r"|github_pat_[A-Za-z0-9_]{22,}"
    r"|AKIA[0-9A-Z]{16}"
    r"|xox[baprs]-[A-Za-z0-9-]{10,}"
    r"|AIza[0-9A-Za-z_-]{35}"
    r"|eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"
    r")\b"
)
_RE_URL_CRED = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://[^/\s:@]+:)([^/\s@]+)(@)")
_RE_BEARER = re.compile(r"(\bBearer\s+)([A-Za-z0-9\-._~+/]{12,}=*)", re.IGNORECASE)
_RE_LABELLED_SECRET = re.compile(
    r"(\b(?:password|passwd|pwd|secret|api[_-]?key|access[_-]?token|refresh[_-]?token"
    r"|client[_-]?secret|auth[_-]?token|private[_-]?key|otp|mpin|tpin|pin)\b"
    r"\s*(?:[:=]|is\b)\s*['\"]?)([^\s'\",;]{4,})",
    re.IGNORECASE,
)

_RE_WHATSAPP_JID = re.compile(r"\b(91|1|44|61|65|971)(\d{9,11})(@s\.whatsapp\.net)\b")
_RE_EMAIL = re.compile(r"\b([A-Za-z0-9._%+-]+)@([A-Za-z0-9.-]+\.[A-Za-z]{2,})\b")
_RE_UPI = re.compile(r"\b([A-Za-z0-9._-]{2,})@([a-zA-Z]{2,20})\b")
_RE_PHONE_CC = re.compile(r"(?<!\w)(\+\d{1,3}|00\d{1,3})([\s-]?)(\d[\d\s-]{7,12}\d)(?!\w)")
_RE_IN_MOBILE = re.compile(r"(?<!\d)(0?)([6-9]\d{4}[\s-]?\d{5})(?!\d)")

_RE_GSTIN = re.compile(r"\b[0-3][0-9][A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]\b")
_RE_PAN = re.compile(r"\b[A-Z]{3}[PCHFATBLJG][A-Z][0-9]{4}[A-Z]\b")
_RE_TAN = re.compile(r"\b[A-Z]{4}[0-9]{5}[A-Z]\b")
_RE_IN_DL = re.compile(r"\b[A-Z]{2}[0-9]{2}[\s-]?(?:19|20)[0-9]{2}[0-9]{7}\b")
_RE_US_SSN = re.compile(r"\b(?!000|666|9\d\d)\d{3}-(?!00)\d{2}-(?!0000)\d{4}\b")
_RE_UK_NINO = re.compile(r"\b[A-CEGHJ-PR-TW-Z]{2}\s?\d{2}\s?\d{2}\s?\d{2}\s?[A-D]\b")
_RE_IBAN = re.compile(r"\b[A-Z]{2}\d{2}(?:\s?[A-Z0-9]{4}){3,7}(?:\s?[A-Z0-9]{1,4})?\b")
_RE_CARD = re.compile(r"(?<!\d)(?:\d[ -]?){13,19}(?!\d)")
_RE_AADHAAR_VID = re.compile(r"\b[2-9]\d{3}[\s-]?\d{4}[\s-]?\d{4}[\s-]?\d{4}\b")
_RE_AADHAAR = re.compile(r"\b[2-9]\d{3}[\s-]?\d{4}[\s-]?\d{4}\b")

# Context-gated patterns (only mask when a label word appears nearby).
_RE_PASSPORT = re.compile(
    r"(\bpassport\b[^A-Za-z0-9]{0,20})([A-PR-WY][0-9]{7})\b", re.IGNORECASE
)
_RE_VOTER = re.compile(
    r"(\b(?:voter(?:\s*id)?|epic)\b[^A-Za-z0-9]{0,20})([A-Z]{3}[0-9]{7})\b", re.IGNORECASE
)
_RE_UAN = re.compile(
    r"(\b(?:uan|epf|pf(?:\s*no)?)\b[^0-9]{0,20})(\d{12})\b", re.IGNORECASE
)
_RE_ABHA = re.compile(
    r"(\b(?:abha|health\s*id)\b[^0-9]{0,20})(\d{2}-?\d{4}-?\d{4}-?\d{4})\b", re.IGNORECASE
)
_RE_BANK_ACCT = re.compile(
    r"(\b(?:account(?:\s*no\.?|\s*number)?|a/c(?:\s*no\.?)?|acct(?:\s*no\.?)?)\b[^0-9]{0,15})(\d{9,18})\b",
    re.IGNORECASE,
)
_RE_VEHICLE = re.compile(
    r"\b(?:AN|AP|AR|AS|BR|CG|CH|DD|DL|DN|GA|GJ|HP|HR|JH|JK|KA|KL|LA|LD|MH|ML|MN|MP|MZ|NL|OD|OR|PB|PY|RJ|SK|TN|TR|TS|UK|UP|WB)"
    r"[\s-]?\d{1,2}[\s-]?[A-Z]{1,3}[\s-]?\d{4}\b"
)

_PLACEHOLDER_PREFIX_RE = re.compile(r"<[A-Za-z0-9_]*$")
_MAX_PLACEHOLDER_LEN = 24


def _short_id(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:6]


class MaskSession:
    """Per-request reversible masking state."""

    def __init__(self) -> None:
        self._orig_to_ph: dict[str, str] = {}
        self._ph_to_orig: dict[str, str] = {}
        self.counts: Counter[str] = Counter()
        self.image_count: int = 0

    def _token(self, tag: str, original: str) -> str:
        if original in self._orig_to_ph:
            return self._orig_to_ph[original]
        ph = f"<{tag}_{_short_id(original)}>"
        # Guard against theoretical hash collision
        while ph in self._ph_to_orig and self._ph_to_orig[ph] != original:
            ph = f"<{tag}_{_short_id(original + ph)}>"
        self._orig_to_ph[original] = ph
        self._ph_to_orig[ph] = original
        self.counts[tag] += 1
        return ph

    def mask_text(self, text: str) -> str:
        if not text:
            return text

        # 1. Secrets & private keys first (before other regexes can nibble pieces)
        text = _RE_PEM.sub(lambda m: self._token("SECRET", m.group(0)), text)
        text = _RE_B64_PEM.sub(lambda m: self._token("SECRET", m.group(0)), text)
        text = _RE_KNOWN_TOKEN.sub(lambda m: self._token("SECRET", m.group(0)), text)
        text = _RE_URL_CRED.sub(
            lambda m: f"{m.group(1)}{self._token('SECRET', m.group(2))}{m.group(3)}", text
        )
        text = _RE_BEARER.sub(
            lambda m: f"{m.group(1)}{self._token('SECRET', m.group(2))}", text
        )
        text = _RE_LABELLED_SECRET.sub(self._sub_labelled_secret, text)

        # 2. WhatsApp JIDs, emails, UPI IDs
        text = _RE_WHATSAPP_JID.sub(
            lambda m: f"{m.group(1)}{self._token('PHONE', m.group(2))}{m.group(3)}", text
        )
        text = _RE_EMAIL.sub(self._sub_email, text)
        text = _RE_UPI.sub(self._sub_upi, text)

        # 3. Government IDs & financial identifiers (longest / most specific first)
        text = _RE_GSTIN.sub(lambda m: self._token("GSTIN", m.group(0)), text)
        text = _RE_IN_DL.sub(lambda m: self._token("DL", m.group(0)), text)
        text = _RE_PAN.sub(lambda m: self._token("PAN", m.group(0)), text)
        text = _RE_TAN.sub(lambda m: self._token("TAN", m.group(0)), text)
        text = _RE_US_SSN.sub(lambda m: self._token("SSN", m.group(0)), text)
        text = _RE_UK_NINO.sub(lambda m: self._token("NINO", m.group(0)), text)
        text = _RE_IBAN.sub(self._sub_iban, text)
        text = _RE_PASSPORT.sub(
            lambda m: f"{m.group(1)}{self._token('PASSPORT', m.group(2))}", text
        )
        text = _RE_VOTER.sub(
            lambda m: f"{m.group(1)}{self._token('VOTER', m.group(2))}", text
        )
        text = _RE_UAN.sub(
            lambda m: f"{m.group(1)}{self._token('UAN', m.group(2))}", text
        )
        text = _RE_ABHA.sub(
            lambda m: f"{m.group(1)}{self._token('ABHA', m.group(2))}", text
        )
        text = _RE_BANK_ACCT.sub(
            lambda m: f"{m.group(1)}{self._token('BANK_ACCT', m.group(2))}", text
        )
        text = _RE_AADHAAR_VID.sub(self._sub_aadhaar_vid, text)
        text = _RE_CARD.sub(self._sub_card, text)
        text = _RE_AADHAAR.sub(self._sub_aadhaar, text)
        text = _RE_VEHICLE.sub(lambda m: self._token("VEHICLE", m.group(0)), text)

        # 4. Phone numbers (preserve country code if provided)
        text = _RE_PHONE_CC.sub(self._sub_phone_cc, text)
        text = _RE_IN_MOBILE.sub(self._sub_in_mobile, text)

        return text

    def _sub_labelled_secret(self, m: re.Match[str]) -> str:
        val = m.group(2)
        if val.startswith("<") and val.endswith(">"):
            return m.group(0)
        return f"{m.group(1)}{self._token('SECRET', val)}"

    def _sub_email(self, m: re.Match[str]) -> str:
        local, domain = m.group(1), m.group(2)
        if domain.lower() in PUBLIC_EMAIL_DOMAINS:
            return f"{self._token('EMAIL', local)}@{domain}"
        return self._token("EMAIL", m.group(0))

    def _sub_upi(self, m: re.Match[str]) -> str:
        local, handle = m.group(1), m.group(2)
        if handle.lower() in UPI_HANDLES:
            return f"{self._token('UPI', local)}@{handle}"
        return m.group(0)

    def _sub_iban(self, m: re.Match[str]) -> str:
        val = m.group(0)
        return self._token("IBAN", val) if is_valid_iban(val) else val

    def _sub_aadhaar_vid(self, m: re.Match[str]) -> str:
        val = m.group(0)
        digits = re.sub(r"[\s-]", "", val)
        return self._token("AADHAAR_VID", val) if is_valid_verhoeff(digits) else val

    def _sub_aadhaar(self, m: re.Match[str]) -> str:
        val = m.group(0)
        digits = re.sub(r"[\s-]", "", val)
        return self._token("AADHAAR", val) if is_valid_verhoeff(digits) else val

    def _sub_card(self, m: re.Match[str]) -> str:
        val = m.group(0)
        digits = re.sub(r"[\s-]", "", val)
        return self._token("CARD", val) if is_valid_luhn(digits) else val

    def _sub_phone_cc(self, m: re.Match[str]) -> str:
        cc, sep, num = m.group(1), m.group(2), m.group(3)
        digits = re.sub(r"[\s-]", "", num)
        if not (7 <= len(digits) <= 12):
            return m.group(0)
        return f"{cc}{sep}{self._token('PHONE', num)}"

    def _sub_in_mobile(self, m: re.Match[str]) -> str:
        val = m.group(0)
        return self._token("PHONE", val)

    def unmask_text(self, text: str) -> str:
        if not text or not self._ph_to_orig:
            return text
        for ph, orig in self._ph_to_orig.items():
            if ph in text:
                text = text.replace(ph, orig)
        return text

    def mask_messages(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Return a shallow-copied payload with all message text masked."""
        messages = payload.get("messages")
        if not isinstance(messages, list):
            return payload
        new_payload = dict(payload)
        new_payload["messages"] = [self._mask_message(msg) for msg in messages]
        return new_payload

    def _mask_message(self, msg: Any) -> Any:
        if not isinstance(msg, dict):
            return msg
        out = dict(msg)
        content = out.get("content")
        if isinstance(content, str):
            out["content"] = self.mask_text(content)
        elif isinstance(content, list):
            out["content"] = [self._mask_content_part(p) for p in content]
        if isinstance(out.get("tool_calls"), list):
            out["tool_calls"] = [self._mask_tool_call(tc) for tc in out["tool_calls"]]
        return out

    def _mask_content_part(self, part: Any) -> Any:
        if not isinstance(part, dict):
            return part
        if part.get("type") == "text" and isinstance(part.get("text"), str):
            p = dict(part)
            p["text"] = self.mask_text(p["text"])
            return p
        if part.get("type") == "image_url":
            self.image_count += 1
        return part

    def _mask_tool_call(self, tc: Any) -> Any:
        if not isinstance(tc, dict):
            return tc
        fn = tc.get("function")
        if isinstance(fn, dict) and isinstance(fn.get("arguments"), str):
            tc_copy = dict(tc)
            fn_copy = dict(fn)
            fn_copy["arguments"] = self.mask_text(fn["arguments"])
            tc_copy["function"] = fn_copy
            return tc_copy
        return tc

    def unmask_response(self, data: Any) -> Any:
        """Restore placeholders in a non-streaming chat completion JSON."""
        if not isinstance(data, dict) or not self._ph_to_orig:
            return data
        choices = data.get("choices")
        if not isinstance(choices, list):
            return data
        for choice in choices:
            if not isinstance(choice, dict):
                continue
            msg = choice.get("message")
            if not isinstance(msg, dict):
                continue
            for key in ("content", "reasoning", "reasoning_content"):
                if isinstance(msg.get(key), str):
                    msg[key] = self.unmask_text(msg[key])
            if isinstance(msg.get("tool_calls"), list):
                for tc in msg["tool_calls"]:
                    fn = tc.get("function") if isinstance(tc, dict) else None
                    if isinstance(fn, dict) and isinstance(fn.get("arguments"), str):
                        fn["arguments"] = self.unmask_text(fn["arguments"])
        return data


class StreamUnmasker:
    """Rolling-buffer unmasker for a single streamed text field (content/args)."""

    def __init__(self, session: MaskSession) -> None:
        self._session = session
        self._buf = ""

    def feed(self, chunk: str) -> str:
        if not chunk:
            return ""
        text = self._session.unmask_text(self._buf + chunk)
        # Hold back a trailing partial placeholder like "<EMAIL_a1"
        m = _PLACEHOLDER_PREFIX_RE.search(text)
        if m and len(m.group(0)) < _MAX_PLACEHOLDER_LEN:
            self._buf = m.group(0)
            return text[: m.start()]
        self._buf = ""
        return text

    def flush(self) -> str:
        if not self._buf:
            return ""
        out = self._session.unmask_text(self._buf)
        self._buf = ""
        return out
