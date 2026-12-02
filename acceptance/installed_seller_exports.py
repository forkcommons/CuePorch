"""Verify the retired storefront's private archive on the installed runtime."""

from hashlib import sha256

import requests


def check_seller_exports(base, owner):
    path = f"{base}/api/migration/seller-exports"
    content = b"\xef\xbb\xbfreference,amount\r\n2026-01,10\r\n"
    digest = sha256(content).hexdigest()
    reference = {"storefront": "Arts shop", "purchase_reference": "January statement"}
    form = {"kind": "sales", "label": "Synthetic seller statement", **reference}

    def upload(headers):
        return requests.post(path, headers=headers, data=form, timeout=10,
                             files={"file": ("sales.csv", content, "text/csv")})

    assert upload({}).status_code == 403
    first = upload(owner)
    assert first.status_code == 201 and first.json() == {"digest": digest, "rows": 1}
    assert upload(owner).status_code == 200

    file_url = f"{path}/sales/{digest}"
    closure_url = f"{path}/closure.json"
    for url in (path, file_url, closure_url):
        assert requests.get(url, timeout=10).status_code == 403
    download = requests.get(file_url, headers=owner, timeout=10)
    assert download.ok and download.content == content
    assert "no-store" in download.headers["Cache-Control"]
    report = requests.get(closure_url, headers=owner, timeout=10)
    assert report.ok and "no-store" in report.headers["Cache-Control"]
    closure = report.json()
    assert closure["service"] == "Vimeo On Demand"
    assert closure["announced_shutdown_date"] == "2026-11-20"
    assert closure["retained_seller_reports"] == [{
        "kind": "sales", "digest": digest, "label": form["label"], "rows": 1,
        "bytes": len(content), "references": [reference],
    }]
    exceptions = {item["category"] for item in closure["transfer_exceptions"]
                  if item["status"] == "not_transferred" and item["reason"]}
    assert exceptions == {"purchases", "rentals", "subscriptions", "payouts", "refunds", "watch_history"}
    return {"retained_sha256": digest, "storefront_and_statement_retained": True,
            "anonymous_archive_access_denied": True, "announced_shutdown_date": closure["announced_shutdown_date"],
            "transfer_exceptions": sorted(exceptions)}
