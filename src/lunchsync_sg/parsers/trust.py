"""Trust Bank credit card statement (PDF) parser."""

import re
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import ClassVar

from lunchsync_sg.models import Transaction
from lunchsync_sg.parsers.base import BankParser, DetectedAccount, ParserRegistry
from lunchsync_sg.utils import parse_amount

# Lines repeated at the top of every page, between transactions.
_PAGE_NOISE = re.compile(
    r"^(Trust Bank Singapore Limited|GST Reg No:.*|Page \d+ of \d+|Transaction|date|"
    r"Posting date Description Amount in FCY Amount in SGD)$"
)
_DAY = r"\d{2} [A-Z][a-z]{2}"
_RECORD = re.compile(rf"(?:^| )({_DAY}) ({_DAY}) ")
_AMOUNTS = re.compile(r"(?: ([\d,]+\.\d{2}) ([A-Z]{3}))? (\+?[\d,]+\.\d{2})$")
_RATE = re.compile(r" ?1 [A-Z]{3} = [\d.]+ SGD")
_CYCLE = re.compile(r"Statement cycle (\d{1,2} \w{3} \d{4}) - (\d{1,2} \w{3} \d{4})")
_BALANCE = re.compile(r"Statement balance S\$([\d,]+\.\d{2})")


@ParserRegistry.register
class TrustCreditParser(BankParser):
    """Parser for Trust credit card statements, as text extracted from the PDF.

    Each line has a transaction date, a posting date, a description, an
    optional foreign amount ("25.87 USD") with its rate, and the SGD amount.
    Charges have no sign; credits are shown as "+1.00".

    Lines are dated on the posting date. The transaction date and foreign
    amount go into raw_data ("txn_date", "fcy") so reconciling can match
    the alert rows, which carry the transaction date and foreign amount.
    The statement carries no card number; "Trust Freedom" is the account.
    """

    bank_name: ClassVar[str] = "Trust"
    account_type: ClassVar[str] = "credit_card"
    file_patterns: ClassVar[list[str]] = ["*.pdf"]

    ACCOUNT_IDENTIFIER = "Trust Freedom"

    @classmethod
    def can_parse(cls, content: str, filepath: Path | None = None) -> bool:
        return "Trust Bank Singapore Limited" in content and "Credit card statement" in content

    @classmethod
    def detect_account(cls, content: str) -> DetectedAccount | None:
        if not cls.can_parse(content):
            return None
        return DetectedAccount(
            card_number=cls.ACCOUNT_IDENTIFIER,
            bank=cls.bank_name,
            account_type=cls.account_type,
            display_hint="Trust Credit Card",
        )

    def get_account_name(self, identifier: str) -> str:
        # Trust is mapped by account name in config.json, not by card number.
        return self._account_name or identifier

    def parse(self, content: str) -> list[Transaction]:
        cycle = _CYCLE.search(content)
        balance = _BALANCE.search(content)
        if not cycle or not balance or "TRANSACTION DETAILS" not in content:
            raise ValueError("not a Trust statement: cycle, balance or details missing")
        end = datetime.strptime(cycle.group(2), "%d %b %Y").date()

        details = content.split("TRANSACTION DETAILS", 1)[1]
        lines = [ln.strip() for ln in details.splitlines()]
        text = " ".join(ln for ln in lines if ln and not _PAGE_NOISE.match(ln))

        starts = list(_RECORD.finditer(text))
        account = self.get_account_name(self.ACCOUNT_IDENTIFIER)
        transactions: list[Transaction] = []
        previous: Decimal | None = None
        total = Decimal(0)
        for i, m in enumerate(starts):
            body = text[m.end() : starts[i + 1].start() if i + 1 < len(starts) else len(text)]
            amounts = _AMOUNTS.search(" " + body.strip())
            if not amounts:
                raise ValueError(f"no amount on statement line: {m.group(0)}{body.strip()}")
            desc = " ".join(_RATE.sub("", body.strip()[: amounts.start()].strip()).split())
            sgd = parse_amount(amounts.group(3).lstrip("+"))
            if sgd is None:
                raise ValueError(f"bad amount: {amounts.group(3)}")

            if desc == "Previous balance":
                previous = sgd
                continue
            if desc == "Total outstanding balance":
                continue

            amount = sgd if amounts.group(3).startswith("+") else -sgd
            total += amount
            raw: dict[str, object] = {"txn_date": self._date(m.group(1), end).isoformat()}
            if amounts.group(1):
                fcy = parse_amount(amounts.group(1))
                raw["fcy"] = (fcy, amounts.group(2))
            transactions.append(
                Transaction(
                    date=self._date(m.group(2), end),
                    description=desc,
                    amount=amount,
                    account=account,
                    raw_data=raw,
                )
            )

        expected = parse_amount(balance.group(1))
        if previous is None or expected is None or previous - total != expected:
            raise ValueError(
                f"lines do not add up: previous {previous} + charges {-total} "
                f"!= statement balance {expected}"
            )
        return transactions

    @staticmethod
    def _date(day_month: str, end: date) -> date:
        """A "22 Oct" date in the cycle ending on `end` (cycles can span New Year)."""
        d = datetime.strptime(f"{day_month} {end.year}", "%d %b %Y").date()
        return d.replace(year=end.year - 1) if d > end else d
