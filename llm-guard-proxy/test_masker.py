"""Unit tests for reversible PII & secret masking."""

import unittest

from masker import MaskSession, StreamUnmasker, is_valid_luhn, is_valid_verhoeff


def _make_verhoeff_12(prefix11: str) -> str:
    """Append a valid Verhoeff check digit to an 11-digit string."""
    for d in "0123456789":
        cand = prefix11 + d
        if is_valid_verhoeff(cand):
            return cand
    raise RuntimeError("No Verhoeff digit found")


class TestMasker(unittest.TestCase):
    def test_public_email_keeps_domain(self) -> None:
        s = MaskSession()
        masked = s.mask_text("Email rahul.sharma@gmail.com about the plan")
        self.assertIn("@gmail.com", masked)
        self.assertNotIn("rahul.sharma", masked)
        self.assertEqual(s.unmask_text(masked), "Email rahul.sharma@gmail.com about the plan")

    def test_private_email_masked_fully(self) -> None:
        s = MaskSession()
        masked = s.mask_text("Contact me at rahul@sharmafamily.in")
        self.assertNotIn("sharmafamily.in", masked)
        self.assertNotIn("rahul", masked)
        self.assertEqual(s.unmask_text(masked), "Contact me at rahul@sharmafamily.in")

    def test_upi_keeps_handle(self) -> None:
        s = MaskSession()
        masked = s.mask_text("Pay rahul.s@okaxis Rs 500")
        self.assertIn("@okaxis", masked)
        self.assertNotIn("rahul.s", masked)
        self.assertEqual(s.unmask_text(masked), "Pay rahul.s@okaxis Rs 500")

    def test_phone_keeps_country_code(self) -> None:
        s = MaskSession()
        masked = s.mask_text("Call +91 98765 43210 or 9876543210")
        self.assertIn("+91 <PHONE_", masked)
        self.assertNotIn("98765", masked)
        self.assertEqual(s.unmask_text(masked), "Call +91 98765 43210 or 9876543210")

    def test_whatsapp_jid_masked_and_restored(self) -> None:
        s = MaskSession()
        jid = "919876543210@s.whatsapp.net"
        masked = s.mask_text(f"Send to {jid}")
        self.assertIn("91<PHONE_", masked)
        self.assertIn("@s.whatsapp.net", masked)
        self.assertNotIn("9876543210", masked)
        self.assertEqual(s.unmask_text(masked), f"Send to {jid}")

    def test_aadhaar_verhoeff_only(self) -> None:
        valid_aadhaar = _make_verhoeff_12("23456789012")
        formatted = f"{valid_aadhaar[:4]} {valid_aadhaar[4:8]} {valid_aadhaar[8:]}"
        invalid = valid_aadhaar[:-1] + str((int(valid_aadhaar[-1]) + 1) % 10)
        s = MaskSession()
        masked = s.mask_text(f"Aadhaar {formatted}, order {invalid}")
        self.assertNotIn(formatted, masked)
        self.assertIn("<AADHAAR_", masked)
        self.assertIn(invalid, masked)  # non-Verhoeff 12-digit order ID untouched
        self.assertEqual(s.unmask_text(masked), f"Aadhaar {formatted}, order {invalid}")

    def test_pan_gstin_card_and_context_ids(self) -> None:
        s = MaskSession()
        text = (
            "PAN ABCPM1234F, GSTIN 27ABCPM1234F1Z5, card 4111 1111 1111 1111, "
            "passport A1234567, UAN 100123456789, account no 1234567890123"
        )
        self.assertTrue(is_valid_luhn("4111111111111111"))
        masked = s.mask_text(text)
        for secret in ("ABCPM1234F", "27ABCPM1234F1Z5", "4111 1111", "A1234567", "100123456789", "1234567890123"):
            self.assertNotIn(secret, masked)
        self.assertEqual(s.unmask_text(masked), text)

    def test_secrets_and_passwords(self) -> None:
        s = MaskSession()
        text = (
            "key=sk-1234567890abcdefghijklmnop "
            "postgres://alice:s3cr3tP@ss@db.local/app "
            "password=myRouterPass99 "
            "Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcDEF1234567890"
        )
        masked = s.mask_text(text)
        for secret in ("sk-1234567890", "s3cr3tP", "myRouterPass99", "eyJhbGci"):
            self.assertNotIn(secret, masked)
        self.assertIn("password=<SECRET_", masked)
        self.assertEqual(s.unmask_text(masked), text)

    def test_deterministic_placeholders_across_turns(self) -> None:
        s1, s2 = MaskSession(), MaskSession()
        self.assertEqual(s1.mask_text("a@gmail.com"), s2.mask_text("a@gmail.com"))

    def test_tool_calls_round_trip(self) -> None:
        s = MaskSession()
        payload = {
            "model": "deepseek/deepseek-v4.1-flash-1214",
            "messages": [{"role": "user", "content": "Text +91 98765 43210"}],
        }
        masked_payload = s.mask_messages(payload)
        ph = masked_payload["messages"][0]["content"].split("+91 ")[1]
        resp = {
            "choices": [{
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [{
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "send_message", "arguments": f'{{"to": "+91 {ph}"}}'},
                    }],
                }
            }]
        }
        restored = s.unmask_response(resp)
        self.assertEqual(
            restored["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"],
            '{"to": "+91 98765 43210"}',
        )

    def test_stream_unmasker_split_placeholder(self) -> None:
        s = MaskSession()
        masked = s.mask_text("Hi rahul@gmail.com!")
        # Split every 3 characters to force placeholders across chunk boundaries
        u = StreamUnmasker(s)
        parts = [u.feed(masked[i : i + 3]) for i in range(0, len(masked), 3)]
        parts.append(u.flush())
        self.assertEqual("".join(parts), "Hi rahul@gmail.com!")


if __name__ == "__main__":
    unittest.main()
