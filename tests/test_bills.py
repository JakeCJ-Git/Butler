"""Bills from Gmail with a pretend Google, a pretend model and a pretend clock."""

from __future__ import annotations

import base64
import io
import json
import tempfile
import unittest
import urllib.error
import urllib.parse
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from butler.app import build_app_runtime, load_app_settings
from butler.bills import Bill, BillReader, BillStore, BillWatcher, GmailClient, Letter
from butler.lists import ListStore
from butler.identity import PeopleStore
from butler.message_store import MessageStore
from butler.reminders import TZ_PLUS8

START = datetime(2026, 11, 5, 10, 0, tzinfo=TZ_PLUS8)


def bill(amount: str = "", due: str = "", account: str = "1234", kind: str = "bill") -> Bill:
    return Bill(kind, Decimal(amount) if amount else None, date.fromisoformat(due) if due else None, account)


def _b64(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode("utf-8")).decode("ascii").rstrip("=")


class PretendGoogle:
    """Stands where urlopen stands."""

    def __init__(self) -> None:
        self.letters: list[tuple[str, str, str]] = []  # id, sender, text; newest first, as Gmail lists them
        self.asked: list[str] = []
        self.trouble: int | str = ""
        self.pdf = ""

    def add(self, letter_id: str, sender: str = "Kuasa <bil@kuasa.example>", text: str = "text") -> None:
        self.letters.insert(0, (letter_id, sender, text))

    def __call__(self, request, timeout=None):
        url = urllib.parse.urlsplit(request.full_url)
        query = urllib.parse.parse_qs(url.query)
        self.asked.append(urllib.parse.unquote_plus(request.full_url))
        if self.trouble == "away":
            raise urllib.error.URLError("no network")
        if url.netloc == "token.example":
            if self.trouble:
                raise urllib.error.HTTPError(request.full_url, self.trouble, "refused", {}, io.BytesIO(b""))
            return self._answer({"access_token": "pretend", "expires_in": 0})
        if url.path.endswith("/messages"):
            return self._answer({"messages": [{"id": i} for i, _, _ in self.letters]})
        if "/attachments/" in url.path:
            return self._answer({"data": self.pdf})
        letter_id = url.path.rsplit("/", 1)[1]
        sender, text = next((s, t) for i, s, t in self.letters if i == letter_id)
        headers = [{"name": "From", "value": sender}, {"name": "Subject", "value": "secret subject"}]
        if query["format"] == ["metadata"]:
            return self._answer({"payload": {"headers": headers}})
        attached = [{"mimeType": "application/pdf", "filename": "bil.pdf", "body": {"attachmentId": "x", "size": 9}}]
        return self._answer({
            "internalDate": str(int(START.timestamp() * 1000)),
            "payload": {"headers": headers, "mimeType": "multipart/alternative", "parts": [
                {"mimeType": "text/html", "headers": [], "body": {"data": _b64(f"<style>x</style><p>{text}</p>")}},
            ] + (attached if self.pdf else [])},
        })

    @staticmethod
    def _answer(body):
        return io.BytesIO(json.dumps(body).encode("utf-8"))


class PretendReader:
    def __init__(self) -> None:
        self.bills: dict[str, Bill | Exception] = {}
        self.read_letters: list[Letter] = []

    def read(self, letter: Letter) -> Bill:
        self.read_letters.append(letter)
        answer = self.bills[letter.id]
        if isinstance(answer, Exception):
            raise answer
        return answer


class PretendWaha:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []
        self.broken = False

    def send_text(self, chat_id, text):
        if self.broken:
            raise RuntimeError("WhatsApp is down")
        self.sent.append((chat_id, text))
        return {"id": f"wa{len(self.sent)}"}


class BillWatcherTest(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = Path(folder.name) / "butler.db"
        self.google = PretendGoogle()
        self.reader = PretendReader()
        self.waha = PretendWaha()
        self.clock = START
        self.lists = ListStore(self.db, now_fn=lambda: self.clock)
        self.messages = MessageStore(db_path=self.db)
        self.addCleanup(self.lists.close)
        self.addCleanup(self.messages.close)
        self.watcher = self.start()

    def start(self, **settings) -> BillWatcher:
        gmail = GmailClient(
            client_id="id", client_secret="hush", token_uri="https://token.example/t", refresh_token="hush",
            opener=self.google,
        )
        store = BillStore(self.db)
        self.addCleanup(store.close)
        values = {"senders": ["kuasa.example=Kuasa"], "days_before": [7, 1], "people": ["ming"]}
        values.update(settings)
        return BillWatcher(
            gmail=gmail, reader=self.reader, store=store, list_store=self.lists, waha_client=self.waha,
            message_store=self.messages, chat_of=lambda p: f"{p}@c.us", owners=lambda: ["owner"],
            now_fn=lambda: self.clock, **values,
        )

    def arrives(self, letter_id: str, what: Bill | Exception, **mail) -> None:
        self.google.add(letter_id, **mail)
        self.reader.bills[letter_id] = what

    def later(self, **delta) -> None:
        self.clock += timedelta(**delta)
        self.watcher.tick()

    def texts(self) -> list[str]:
        return [text for _, text in self.waha.sent]

    def open_lines(self) -> list[str]:
        return [r["text"] for r in self.lists.list_items("bills")[0]]

    def test_a_bill_is_listed_and_told_before_the_day_once(self) -> None:
        self.arrives("a", bill("87.35", "2026-12-04"))
        self.watcher.tick()
        self.assertEqual(self.open_lines(), ["Kuasa（尾号1234） RM87.35，2026年12月4日前付"])
        self.assertEqual(self.waha.sent, [])
        self.later(days=22)  # 27 November, a week before
        self.later(hours=2)
        self.assertEqual(self.texts(), ["🧾 *Kuasa（尾号1234）*\n💰 RM87.35\n📅 12月4日 周五 前付，还有 7 天\n不急，心里先有个数"])
        self.later(days=6)
        self.later(hours=1)
        self.assertEqual(len(self.waha.sent), 2)
        self.assertIn("还有 1 天", self.texts()[1])

    def test_a_group_is_told_on_each_of_the_days_and_only_then(self) -> None:
        watcher = self.start(people=["bills@g.us"], days_before=[7, 5, 3, 1])
        due = (START + timedelta(days=9)).date()
        self.arrives("m1", bill("59.20", due.isoformat()))
        told = {}
        for day in range(12):
            self.clock = START.replace(hour=10) + timedelta(days=day)
            before = len(self.waha.sent)
            watcher.tick()
            watcher.tick()
            for chat, text in self.waha.sent[before:]:
                self.assertEqual(chat, "bills@g.us")
                told.setdefault((due - self.clock.date()).days, []).append(text)
        self.assertEqual({left: len(texts) for left, texts in told.items()}, {7: 1, 5: 1, 3: 1, 1: 1})
        self.assertIn("还有 5 天", told[5][0])

    def test_a_countdown_waits_for_the_morning_and_covers_the_earlier_one(self) -> None:
        self.clock = datetime(2026, 12, 3, 1, 0, tzinfo=TZ_PLUS8)
        self.arrives("a", bill("87.35", "2026-12-04"))
        self.watcher.tick()
        self.assertEqual(self.waha.sent, [])
        self.later(hours=9)
        self.later(hours=1)
        self.assertEqual(len(self.waha.sent), 1)

    def test_each_letter_is_handled_once_also_after_a_restart(self) -> None:
        self.arrives("a", bill("87.35", "2026-11-12"))
        self.watcher.tick()
        self.later(hours=2)
        self.watcher = self.start()
        self.watcher.tick()
        self.assertEqual(len(self.reader.read_letters), 1)
        self.assertEqual(len(self.open_lines()), 1)
        self.assertEqual(len(self.waha.sent), 1)

    def test_gmail_is_asked_once_an_hour(self) -> None:
        self.watcher.tick()
        asked = len(self.google.asked)
        self.later(minutes=59)
        self.assertEqual(len(self.google.asked), asked)
        self.later(minutes=1)
        self.assertGreater(len(self.google.asked), asked)

    def test_two_reminders_are_one_bill(self) -> None:
        self.arrives("a", bill("87.35", "2026-12-04"))
        self.arrives("b", bill("87.35", "2026-12-04"))
        self.arrives("c", bill("87.35"), sender="noreply@kuasa.example")
        self.watcher.tick()
        self.assertEqual(len(self.open_lines()), 1)
        self.assertEqual(self.waha.sent, [])

    def test_the_next_bill_takes_the_older_ones_place(self) -> None:
        self.arrives("a", bill("87.35", "2026-12-04"))
        self.arrives("b", bill("40.00", "2027-01-04"))  # smaller: something was paid
        self.watcher.tick()
        self.assertEqual(self.open_lines(), ["Kuasa（尾号1234） RM40.00，2027年1月4日前付"])

    def test_two_accounts_keep_a_bill_each_and_an_unnumbered_one_stays_by_itself(self) -> None:
        self.arrives("b", bill("87.35", "2026-12-04", account="1111"))
        self.arrives("c", bill("40.00", "2027-01-04", account="2222"))
        self.arrives("a", bill("10.00", "2026-10-04", account=""))
        self.watcher.tick()
        self.assertEqual(len(self.open_lines()), 3)

    def test_a_payment_ticks_the_bill_off(self) -> None:
        self.arrives("a", bill("87.35", "2026-11-12"))
        self.watcher.tick()
        self.arrives("b", bill("87.35", kind="paid"))
        self.later(hours=1)
        self.assertEqual(self.open_lines(), [])
        self.assertEqual(len(self.lists.list_items("bills")[1]), 1)
        self.arrives("c", bill("87.35", "2026-11-12"))  # a late reminder for what is paid
        self.later(days=6)
        self.assertEqual(self.open_lines(), [])
        self.assertEqual(len(self.waha.sent), 1)

    def test_a_part_payment_does_not_tick_it_off(self) -> None:
        self.arrives("a", bill("87.35", "2026-12-04"))
        self.arrives("b", bill("20.00", kind="paid"))
        self.watcher.tick()
        self.assertEqual(len(self.open_lines()), 1)

    def test_a_payment_that_fits_two_accounts_ticks_neither(self) -> None:
        self.arrives("a", bill("87.35", "2026-12-04", account="1111"))
        self.arrives("b", bill("87.35", "2026-12-04", account="2222"))
        self.arrives("c", bill("87.35", account="", kind="paid"))
        self.watcher.tick()
        self.assertEqual(len(self.open_lines()), 2)

    def test_a_later_bill_takes_over_what_was_not_paid(self) -> None:
        self.arrives("a", bill("6.50", "2026-11-12"))
        self.watcher.tick()
        self.arrives("b", bill("13.65", "2026-12-12"))
        self.later(hours=1)
        self.arrives("c", bill("6.50", "2026-11-12", kind="overdue"))
        self.arrives("d", bill("6.50", account="", kind="overdue"))
        self.later(hours=1)
        self.assertEqual(self.open_lines(), ["Kuasa（尾号1234） RM13.65，2026年12月12日前付"])
        self.assertEqual(self.lists.list_items("bills")[1], [])
        self.assertEqual(len(self.waha.sent), 1)  # the first bill's countdown, before the second came

    def test_an_old_unnumbered_overdue_letter_is_about_the_one_account(self) -> None:
        self.arrives("a", bill("28.15", "2026-10-04", account="", kind="overdue"))
        self.arrives("b", bill("59.20", "2027-01-03"))
        self.watcher.tick()
        self.assertEqual(self.open_lines(), ["Kuasa（尾号1234） RM59.20，2027年1月3日前付"])
        self.assertEqual(self.waha.sent, [])

    def test_a_failed_payment_without_a_sum_says_only_that(self) -> None:
        self.watcher.tick()
        self.arrives("a", bill(kind="failed"))
        self.later(hours=1)
        self.later(hours=1)
        self.assertEqual(self.texts(), ["❌ *Kuasa（尾号1234）：有一次付款没有成功*\n得空看一下邮件"])
        self.assertEqual(self.open_lines(), [])

    def test_an_old_failed_payment_without_a_sum_is_not_brought_up(self) -> None:
        self.arrives("a", bill(kind="failed"))
        self.watcher.tick()
        self.assertEqual(self.waha.sent, [])

    def test_a_failed_payment_without_a_sum_belongs_to_the_open_bill(self) -> None:
        self.arrives("a", bill("87.35", "2026-12-04"))
        self.watcher.tick()
        self.arrives("b", bill(kind="failed"))
        self.later(hours=1)
        self.assertIn("❌ *Kuasa（尾号1234）：付款没有成功*\n💰 RM87.35", self.texts()[0])

    def test_senders_with_one_name_are_one_biller(self) -> None:
        self.watcher = self.start(senders=["bil@kuasa.example=电费", "ingat@other.example=电费"])
        self.arrives("a", bill("87.35", "2026-12-04"), sender="DoNotReply <bil@kuasa.example>")
        self.arrives("b", bill("87.35", account=""), sender="ingat@other.example")
        self.watcher.tick()
        self.assertEqual(self.open_lines(), ["电费（尾号1234） RM87.35，2026年12月4日前付"])
        listing = next(u for u in self.google.asked if "/messages?" in u)
        self.assertIn("from:(bil@kuasa.example OR ingat@other.example)", listing)

    def test_a_reminder_with_a_hidden_number_finds_the_row(self) -> None:
        self.arrives("a", bill("87.35", "2026-12-04"))
        self.arrives("b", bill("87.35", account=""))
        self.arrives("c", bill(due="2026-12-04", account=""))
        self.watcher.tick()
        self.assertEqual(len(self.open_lines()), 1)

    def test_a_receipt_under_another_number_pays_the_only_bill_of_that_sum(self) -> None:
        self.arrives("a", bill("87.35", "2026-12-04"))
        self.arrives("b", bill("40.00", "2026-12-04", account="2222"))
        self.arrives("c", bill("87.35", account="9999", kind="paid"))
        self.watcher.tick()
        self.assertEqual(self.open_lines(), ["Kuasa（尾号2222） RM40.00，2026年12月4日前付"])

    def test_the_first_reading_gives_one_message_for_each_open_bill(self) -> None:
        self.arrives("a", bill("88.10", "2026-11-06", kind="overdue"))
        self.arrives("b", bill("88.10", "2026-11-06", kind="failed"))
        self.arrives("c", bill("20.00", "2026-10-01", account="2222"))  # its day has long passed
        self.watcher.tick()
        self.later(hours=1)
        self.assertEqual([t.split()[0] for t in self.texts()], ["❌"])

    def test_nothing_is_said_until_the_old_letters_are_all_read(self) -> None:
        self.arrives("a", bill("88.10", kind="overdue"))
        self.arrives("b", RuntimeError("model busy"))
        self.watcher.tick()
        self.assertEqual(self.waha.sent, [])
        self.reader.bills["b"] = bill("88.10", kind="paid")
        self.later(hours=1)
        self.assertEqual(self.waha.sent, [])
        self.assertEqual(self.open_lines(), [])

    def test_a_pdf_is_read_line_by_line(self) -> None:
        from reportlab.pdfgen import canvas

        pdf = io.BytesIO()
        page = canvas.Canvas(pdf)
        for y, label in ((780, "JUMLAH"), (760, "TARIKH AKHIR BAYARAN")):
            page.drawString(50, y, label)
        for y, value in ((780, "480.00"), (760, "28-FEB-27")):
            page.drawString(300, y, value)
        page.save()
        self.google.pdf = base64.urlsafe_b64encode(pdf.getvalue()).decode("ascii")
        self.arrives("a", bill("480.00", "2027-02-28"))
        self.watcher.tick()
        self.assertEqual(
            self.reader.read_letters[0].attachment_text, "JUMLAH  480.00\nTARIKH AKHIR BAYARAN  28-FEB-27"
        )

    def test_ticking_it_on_the_list_means_paid(self) -> None:
        self.arrives("a", bill("87.35", "2026-11-12"))
        self.clock = START.replace(hour=8)
        self.watcher.tick()
        item = self.lists.list_items("bills")[0][0]
        self.lists.mark_done(board="bills", item_id=item["item_id"], done_by_id="ming", done_by_name="阿明")
        self.later(hours=2)
        self.assertEqual(self.waha.sent, [])
        self.assertTrue(self.watcher.store.rows()[0]["paid_at"])

    def test_overdue_and_failed_are_told_at_once_and_once(self) -> None:
        self.clock = START.replace(hour=2)
        self.arrives("a", bill("88.10", kind="overdue"))
        self.watcher.tick()
        self.arrives("b", bill("88.10", kind="overdue"))
        self.arrives("c", bill("88.10", kind="failed"))
        self.later(hours=1)
        self.later(hours=1)
        self.assertEqual([t.split()[0] for t in self.texts()], ["🔴", "❌"])

    def test_a_bill_that_cannot_be_read_asks_to_be_looked_at(self) -> None:
        self.arrives("a", bill(account=""))
        self.watcher.tick()
        self.later(hours=1)
        self.assertEqual(self.texts(), ["🧾 *Kuasa：来了新账单*\n🤔 金额和最后付款日我看不清楚，劳您看一下邮件"])

    def test_without_people_nothing_is_said(self) -> None:
        self.watcher = self.start(people=[], days_before=[])
        self.arrives("a", bill("88.10", kind="overdue"))
        self.watcher.tick()
        self.assertEqual(self.waha.sent, [])
        self.assertEqual(len(self.open_lines()), 1)

    def test_a_message_that_did_not_go_out_is_tried_again(self) -> None:
        self.waha.broken = True
        self.arrives("a", bill("88.10", kind="overdue"))
        self.watcher.tick()
        self.waha.broken = False
        self.later(minutes=1)
        self.later(minutes=1)
        self.assertEqual(len(self.waha.sent), 1)

    def test_only_the_listed_senders_are_asked_for_and_opened(self) -> None:
        self.arrives("a", bill("1.00"), sender='"bil@kuasa.example" <someone@elsewhere.example>')
        self.watcher.tick()
        listing = next(u for u in self.google.asked if "/messages?" in u)
        self.assertIn("from:(kuasa.example)", listing)
        self.assertFalse([u for u in self.google.asked if "format=full" in u])
        self.assertEqual(self.watcher.store.rows(), [])

    def test_nothing_of_another_letter_is_stored(self) -> None:
        self.arrives("a", Bill("other"), text="password hunter2")
        self.watcher.tick()
        self.watcher.store.close()
        stored = b"".join(p.read_bytes() for p in self.db.parent.iterdir())
        for secret in (b"hunter2", b"secret subject"):
            self.assertNotIn(secret, stored)

    def test_a_letter_that_could_not_be_read_is_tried_again(self) -> None:
        self.arrives("a", RuntimeError("model busy"))
        self.watcher.tick()
        self.reader.bills["a"] = bill("87.35", "2026-12-04")
        self.later(hours=1)
        self.assertEqual(len(self.open_lines()), 1)

    def test_a_refused_login_reaches_the_owner_once(self) -> None:
        self.google.trouble = 400
        self.watcher.tick()
        self.later(hours=1)
        self.watcher = self.start()
        self.watcher.tick()
        self.assertEqual([c for c, _ in self.waha.sent], ["owner@c.us"])
        self.assertIn("重新授权", self.texts()[0])
        self.google.trouble = ""
        self.later(hours=1)
        self.google.trouble = "away"
        self.later(hours=1)
        self.later(hours=1)
        self.assertEqual(len(self.waha.sent), 2)
        self.assertIn("连不上 Google", self.texts()[1])

    def test_the_html_is_read_as_a_person_sees_it(self) -> None:
        self.arrives("a", bill("87.35", "2026-12-04"), text="Amount<br>RM87.35")
        self.watcher.tick()
        self.assertEqual(self.reader.read_letters[0].text, "Amount\nRM87.35")

    def test_off_without_the_login_files(self) -> None:
        self.assertIsNone(GmailClient.from_folder(self.db.parent))

    def test_the_app_starts_the_watcher_when_set_up(self) -> None:
        home = self.db.parent / "app"
        home.mkdir()
        people = PeopleStore(home / "butler.db")
        people.add_person("ming", "阿明", "owner")
        people.close()
        app = {"client_id": "id", "client_secret": "hush", "token_uri": "https://token.example/t"}
        (home / "gmail_client.json").write_text(json.dumps({"installed": app}), encoding="utf-8")
        (home / "gmail_token.json").write_text(json.dumps({"refresh_token": "hush"}), encoding="utf-8")
        settings = load_app_settings(
            env={"BUTLER_DATA_DIR": str(home), "WHATSAPP_HOOK_HMAC_KEY": "k", "BUTLER_WEBHOOK_PORT": "0",
                 "BUTLER_BILL_SENDERS": "kuasa.example"},
            env_file=home / "none",
        )
        runtime = build_app_runtime(settings, waha_client=PretendWaha(), stt=object())
        self.addCleanup(runtime.close)
        self.assertEqual(runtime.bill_watcher.owners(), ["ming"])

    def test_the_settings(self) -> None:
        empty = load_app_settings(env={}, env_file=self.db.parent / "none")
        self.assertEqual((empty.bill_senders, empty.bill_days_before, empty.bill_people), ((), (), ()))
        full = load_app_settings(
            env={"BUTLER_BILL_SENDERS": "a.example, b@c.example", "BUTLER_BILL_DAYS_BEFORE": "7,1",
                 "BUTLER_BILL_PEOPLE": "ming"},
            env_file=self.db.parent / "none",
        )
        self.assertEqual(full.bill_days_before, (7, 1))
        self.assertEqual(full.bill_senders, ("a.example", "b@c.example"))


class FilledForm:
    """The first form, then the copied amount, then what the model points at if it is asked once more."""

    def __init__(self, pick: str = "none", amount: str = "", **filled: str) -> None:
        self.filled, self.copied, self.pick = filled, amount, pick
        self.offered: list[str] = []

    def fill(self, model, messages, form):
        if list(form["properties"]) != ["amount"]:
            return self.filled
        if "enum" not in form["properties"]["amount"]:
            return {"amount": self.copied}
        self.offered = form["properties"]["amount"]["enum"]
        return {"amount": self.pick}


class BillReaderTest(unittest.TestCase):
    def read(self, text: str, pick: str = "none", **filled: str) -> Bill:
        self.form = FilledForm(pick, **filled)
        letter = Letter("a", "bil@kuasa.example", "Bil", START, text)
        return BillReader(self.form, model="m").read(letter)

    def amount(self, text: str, copied: str, pick: str = "none") -> str:
        got = self.read(text, pick, kind="bill", amount=copied, last_day_to_pay="", account="").amount
        return "" if got is None else str(got)

    def test_a_copy_without_its_cents_is_put_right(self) -> None:
        self.assertEqual(self.amount("Bil RM52.45", "52"), "52.45")
        self.assertEqual(self.amount("RM52.45 dan RM52.10", "52"), "")

    def test_a_sum_with_a_late_charge_is_not_taken(self) -> None:
        text = "Cukai 480.00\nJumlah 480.00\nCaj 20.00\nLewat 500.00"
        self.assertEqual(self.amount(text, "500.00", "480.00"), "480.00")
        self.assertEqual(self.amount(text, "500.00", "500.00"), "")
        self.assertEqual(self.amount(text, "500.00", "20.00"), "")

    def test_the_sum_before_a_credit_is_not_taken(self) -> None:
        text = "Semasa 900.00\nKredit RM -20.00\nJumlah 880.00"
        self.assertEqual(self.amount(text, "900.00", "880.00"), "880.00")
        self.assertEqual(self.amount(text, "900.00", "900.00"), "")
        self.assertEqual(self.amount(text, "880.00"), "880.00")
        self.assertEqual(self.form.offered, [])

    def test_a_total_of_parts_is_taken_without_a_second_question(self) -> None:
        self.assertEqual(self.amount("Caj 1074.53\nCukai 64.47\nJumlah 1139.00\nBayar RM1,139.00", "1139"), "1139.00")
        self.assertEqual(self.form.offered, [])

    def test_the_sum_in_the_subject_settles_the_doubt(self) -> None:
        text = "Baki 6.50\nBaki 6.50\nBil semasa 7.15\nJumlah 13.65"
        self.assertEqual(self.amount(text, "13.65"), "")
        self.form = FilledForm(kind="bill", amount="13.65", last_day_to_pay="", account="")
        letter = Letter("a", "bil@air.example", "Bil air amaun RM 13.65", START, text)
        self.assertEqual(str(BillReader(self.form, model="m").read(letter).amount), "13.65")

    def test_what_stands_in_the_letter_is_kept(self) -> None:
        got = self.read(
            "Akaun 2200 1122 3344. Jumlah RM1,139.00 sebelum 4 Disember 2026",
            kind="bill", amount="1139.00", last_day_to_pay="4 Disember 2026", account="220011223344",
        )
        self.assertEqual(got, Bill("bill", Decimal("1139.00"), date(2026, 12, 4), "3344"))

    def test_nothing_is_guessed(self) -> None:
        got = self.read(
            "Jumlah RM 9.40. Tarikh 05/12/2026",
            kind="bill", amount="94.00", last_day_to_pay="12/05/2026", account="99999999",
        )
        self.assertEqual(got, Bill("bill"))

    def test_a_day_as_printed_forms_write_it(self) -> None:
        got = self.read("Sebelum 28-FEB-27", kind="bill", last_day_to_pay="28-FEB-27", account="")
        self.assertEqual(got.due, date(2027, 2, 28))

    def test_a_hidden_number_is_no_account(self) -> None:
        for shown, filled in (("##########45", "45"), ("######7788", "7788"), ("XXXXXX7788", "XXXXXX7788")):
            got = self.read(f"Akaun {shown}", kind="bill", last_day_to_pay="", account=filled)
            self.assertEqual(got.account, "", shown)

    def test_another_letter_gives_nothing_away(self) -> None:
        got = self.read("RM5.00", kind="other", amount="5.00", last_day_to_pay="1/1/2027", account="1")
        self.assertEqual(got, Bill("other"))


if __name__ == "__main__":
    unittest.main()
