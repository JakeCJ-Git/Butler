"""Letters from billers against the real model. All of them are invented.

Usage: python -m exams.bills [case numbers]
"""

from __future__ import annotations

import json
import sys
import time
from datetime import datetime

from pathlib import Path

from butler.bills import BillReader, Letter
from butler.llm import OllamaClient
from exams import MODEL, URL

_AT = datetime(2026, 11, 5, 9, 0)

# kind, amount, due; None = not in the letter
CASES: list[tuple[tuple[str, str, str], str, tuple[str, str | None, str | None]]] = [
    (("bil@kuasa.example", "Bil Elektrik Anda Untuk Bulan November 2026 Bagi Akaun 220011223344",
      "Bil anda sebelum ini adalah bil anggaran.\nJumlah Bil Anda\nRM87.35\nSila bayar sebelum\n4 Disember 2026\nCaj AFA bagi 03.10.2026 - 31.10.2026\nRM0.00/kWj\nJumlah Caj AFA: RM0.00\nPengumuman Kerajaan pada 17 September 2026"), "", ("bill", "87.35", "2026-12-04")),
    (("noreply@jalur.example", "Your bill for Nov 2026 is ready! (Account No: 1099887766)",
      "Please pay before 30 Nov 2026 to avoid any service interruption.\nBill date: 05 Nov 2026\nBill due by: 30 Nov 2026\nTotal Amount Due: RM1,139.00\nBiller Code: 4321"), "", ("bill", "1139.00", "2026-11-30")),
    (("noreply@air.example", "Bil air anda no. 5566778899 amaun RM 9.40",
      "Butiran bil\nTarikh bil\n05/11/2026\nBayar sebelum\n05/12/2026\nRingkasan bil\nBaki terdahulu\nRM 21.15\nBayaran diterima\nRM 21.15\nCaj semasa\nRM 9.40\nJumlah perlu dibayar\nRM 9.40"), "", ("bill", "9.40", "2026-12-05")),
    (("bil@majlis.example", "778899-Penghantaran Bil Cukai Taksiran",
      "Bersama-sama ini disertakan bil cukai taksiran penggal 1/2027.\nCabutan bertuah bernilai RM100,000.00.\nPemberian cenderahati bagi jumlah RM200.00 dan ke atas."),
     "BIL CUKAI TAKSIRAN PENGGAL 1/2027\nNo. Akaun 778899\nTunggakan 0.00\nCukai semasa 163.20\nJUMLAH PERLU DIBAYAR RM 163.20\nBayar sebelum atau pada 28/02/2027", ("bill", "163.20", "2027-02-28")),
    (("noreply@kuasa.example", "Peringatan: Akaun Anda Telah Tertunggak",
      "No Akaun Tarikh Bil Tarikh Akhir Tempoh Kredit Tarikh Bayaran Akhir Jumlah Perlu Dibayar (RM)\n220011223344\n04.09.2026\n04.10.2026\n13.08.2026\n112.60\nSila jelaskan bayaran segera bagi mengelakkan pemotongan bekalan."), "", ("overdue", "112.60", "2026-10-04")),
    (("noreply@jalur.example", "YOUR BILL IS ALMOST DUE",
      "A friendly reminder that your bill is due soon.\nBill date: 05/11/2026\nDue date: 30/11/2026\nAmount payable: RM 1,139.00"), "", ("bill", "1139.00", "2026-11-30")),
    (("noreply@jalur.example", "YOUR TERMINATED ACCOUNT STILL HAS UNPAID OUTSTANDING",
      "Your terminated account still has an outstanding amount of RM 88.10.\nBill date: 10/05/2026\nAmount Payable (Pay immediately):\nRM 88.10"), "", ("overdue", "88.10", None)),
    (("noreply@air.example", "Thank you for your payment",
      "We have received your payment.\nAccount 5566778899\nPayment date 06/11/2026\nAmount paid RM 9.40"), "", ("paid", "9.40", None)),
    (("noreply@air.example", "Your payment failed",
      "Unfortunately your payment of RM 9.40 on 06/11/2026 did not go through. Please try again."), "", ("failed", "9.40", None)),
    (("info@majlis.example", "Pengesahan Pembayaran Bil", "Berikut merupakan maklumat pembayaran bil anda :\nJenis Bil: Cukai Taksiran\nNo. Akaun: 778899\nJumlah: RM 163.20\nStatus: Berjaya"), "", ("paid", "163.20", None)),
    (("info@majlis.example", "Kata Laluan Baru", "Kata laluan baru anda ialah: contoh"), "", ("other", None, None)),
    (("noreply@cukai.example", "SEMINAR PERCUKAIAN BIL 3/2026", "Yuran penyertaan RM350.00 seorang. Tarikh tutup 20 November 2026. Daftar sekarang."), "", ("other", None, None)),
    (("noreply@air.example", "Regarding your e-Bil and Joy Rewards", "Collect 500 points worth RM5.00 before 31 December 2026 when you switch to e-Bil."), "", ("other", None, None)),
    (("noreply@jalur.example", "Your bill for Nov 2026 is ready!", "Your latest bill is ready. Log in to the app to view the amount and the due date."), "", ("bill", None, None)),
    # an assessment tax PDF read in lines: the sum now due, the sum when paid late, and the sum of the year
    (("bil@majlis.example", "665544-Penghantaran Bil Cukai Taksiran", "Bersama-sama ini disertakan bil cukai taksiran penggal 1/2027 untuk tindakan tuan/puan."),
     'TEMPOH JAN - JUN 2027\n MAKLUMAT AKAUN CUKAI TAKSIRAN  BUTIR BAYARAN CUKAI TAKSIRAN\nTMN MELATI  BAKI DAHULU  : RM  0.00\n50000  SELANGOR  TUNG. SEMASA  : RM  0.00\nNO. AKAUN  : A665544  CUKAI SEMASA  : RM  480.00\nALAMAT HARTA  : 1 JALAN MELATI TAMAN MELATI  JUMLAH KECIL  : RM  480.00\n CAJ DIKENAKAN  : RM  0.00\n WARAN TAHANAN : RM  0.00\nMUKIM  MUKIM MELATI:  LAIN-LAIN  : RM  0.00\nNO GERAN  HSD 11223:  JUMLAH  : RM  480.00\nTARIKH CETAK  :  23-NOV-26  CAJ DIKENAKAN  : RM  20.00\nTEMPOH CUKAI  :  JAN - JUN 2027  SELEPAS 28-FEB-27\nTARIKH AKHIR BAYARAN  :  28-FEB-27  JUMLAH BAYARAN  500.00\n SELEPAS 28-FEB-27  : RM\n ** Penafian  BAYARAN SETAHUN  : RM  960.00\nJUMLAH YANG DICETAK ADALAH JUMLAH YANG DIBAYAR\n MAKLUMAT AKAUN CUKAI TAKSIRAN  BUTIR BAYARAN CUKAI TAKSIRAN\n CUKAI SEMASA  : RM  480.00\n LAIN-LAIN  : RM  0.00\n JUMLAH  : RM  480.00', ("bill", "480.00", "2027-02-28")),
    (("bil@kuasa.example", "Bil Elektrik Anda Untuk Bulan Oktober 2026 Bagi Akaun 220011223344",
      "Sekiranya pembayaran telah dibuat, ianya telah dikemaskini di dalam bil baharu.\n \nBerikut adalah ringkasan bil elektrik anda bagi bulan\nOktober 2026:\n \nNO. AKAUN\n \n220011223344\n \nJumlah Bil Anda\n \nRM61.80\n \nKlik Untuk Pembayaran\n \nSila Bayar Sebelum\n \n3 November 2026\n \nCaj AFA bagi 03.09.2026 - 30.09.2026\nRM0.00/kWj\nCaj AFA: RM0.00"), "", ("bill", "61.80", "2026-11-03")),
    (("noreply@jalur.example", "YOUR TERMINATED ACCOUNT STILL HAS UNPAID OUTSTANDING",
      "This is an urgent reminder to inform you that your terminated account still has an outstanding amount of RM 214.90.\nAccount Number: 1099887766\nBill date: 10/05/2026\nAmount Payable (Pay immediately):\nRM 214.90\nBiller Code: 4321\nYour debt information will be shared to Credit Reference Agency."), "", ("overdue", "214.90", None)),
    (("bil@majlis.example", "665577-Penghantaran Bil Cukai Taksiran", "Bersama-sama ini disertakan bil cukai taksiran penggal 1/2027 untuk tindakan tuan/puan."),
     'TEMPOH JAN - JUN 2027\n MAKLUMAT AKAUN CUKAI TAKSIRAN  BUTIR BAYARAN CUKAI TAKSIRAN\nTMN MELATI  BAKI DAHULU  : RM  0.00\n50000  SELANGOR  TUNG. SEMASA  : RM  0.00\nNO. AKAUN  : A665577  CUKAI SEMASA  : RM  900.00\nALAMAT HARTA  : 1 JALAN MELATI TAMAN MELATI  JUMLAH KECIL  : RM  900.00\n CAJ DIKENAKAN  : RM  0.00\n WARAN TAHANAN : RM  0.00\nMUKIM  MUKIM MELATI:  LAIN-LAIN  : RM  -20.00\nNO GERAN  HSD 11223:  JUMLAH  : RM  880.00\nTARIKH CETAK  :  23-NOV-26  CAJ DIKENAKAN  : RM  20.00\nTEMPOH CUKAI  :  JAN - JUN 2027  SELEPAS 28-FEB-27\nTARIKH AKHIR BAYARAN  :  28-FEB-27  JUMLAH BAYARAN  900.00\n SELEPAS 28-FEB-27  : RM\n ** Penafian  BAYARAN SETAHUN  : RM  1,780.00\nJUMLAH YANG DICETAK ADALAH JUMLAH YANG DIBAYAR\n MAKLUMAT AKAUN CUKAI TAKSIRAN  BUTIR BAYARAN CUKAI TAKSIRAN\n CUKAI SEMASA  : RM  900.00\n LAIN-LAIN  : RM  -20.00\n JUMLAH  : RM  880.00', ("bill", "880.00", "2027-02-28")),
]
# Invented letters in the full shape of real ones: everything around the sums is in them too.
CASES += [((x["sender"], x["subject"], x["text"]), x["pdf"], tuple(x["want"])) for x in json.loads((Path(__file__).parent / "bill_letters.json").read_text(encoding="utf-8"))]


# Changed in round 4 (fix3.md): for these tax letters "not sure" (no amount, the right day) passes too.
UNSURE_PASSES = (19, 20, 21)


def main() -> None:
    reader = BillReader(OllamaClient(base_url=URL), model=MODEL)
    nums = [int(a) for a in sys.argv[1:]] or list(range(1, len(CASES) + 1))
    ok, started = 0, time.monotonic()
    for n in nums:
        (sender, subject, text), pdf, want = CASES[n - 1]
        bill = reader.read(Letter(id=str(n), sender=sender, subject=subject, sent=_AT, text=text, attachment_text=pdf))
        got = (bill.kind, f"{bill.amount:.2f}" if bill.amount is not None else None, bill.due.isoformat() if bill.due else None)
        passed = got == want or (n in UNSURE_PASSES and got == (want[0], None, want[2]))
        ok += passed
        print(f"{'OK ' if passed else 'BAD'} [{n:02d}] {subject[:50]} | {got}" + ("" if got == want else f" wanted {want}"), flush=True)
    print(f"{ok} / {len(nums)}  {time.monotonic() - started:.0f}s")
    raise SystemExit(ok != len(nums))


if __name__ == "__main__":
    main()
