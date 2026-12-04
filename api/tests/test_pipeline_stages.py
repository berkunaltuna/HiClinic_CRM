from __future__ import annotations

from app.db.models import ClinicSettings, Customer, User


def _reset(db):
    clinic = db.get(ClinicSettings, 1)
    if clinic is not None:
        clinic.pipeline_stages = None
        db.commit()


def test_defaults_include_online_consultation(client, db, auth_headers):
    _reset(db)
    r = client.get("/pipeline/stages", headers=auth_headers)
    assert r.status_code == 200, r.text
    keys = [s["key"] for s in r.json()["stages"]]
    assert keys.index("online_consultation") == keys.index("appointment_booked") + 1
    assert set(r.json()["protected"]) == {"new", "appointment_booked", "lost"}


def test_staff_cannot_customize(client, db, auth_headers):
    _reset(db)
    stages = client.get("/pipeline/stages", headers=auth_headers).json()["stages"]
    r = client.put("/pipeline/stages", json={"stages": stages}, headers=auth_headers)
    assert r.status_code == 403


def test_rename_add_delete_and_reassign(client, db, admin_headers):
    _reset(db)
    stages = client.get("/pipeline/stages", headers=admin_headers).json()["stages"]
    owner = db.query(User).filter(User.role == "admin").first()
    c = Customer(owner_user_id=owner.id, name="Stage Mover", stage="contacted")
    db.add(c)
    db.commit()

    kept = [s for s in stages if s["key"] != "contacted"]
    kept[0]["label"] = "Fresh Leads"  # rename "new"
    kept.append({"key": None, "label": "VIP Follow Up", "color": "#ec4899"})
    r = client.put(
        "/pipeline/stages",
        json={"stages": kept, "reassign": {"contacted": "interested"}},
        headers=admin_headers,
    )
    assert r.status_code == 200, r.text
    out = r.json()["stages"]
    assert out[0] == {"key": "new", "label": "Fresh Leads", "color": "#3b82f6"}
    assert out[-1]["key"] == "vip_follow_up"
    assert "contacted" not in [s["key"] for s in out]
    db.refresh(c)
    assert c.stage == "interested"
    _reset(db)


def test_protected_stage_cannot_be_deleted(client, db, admin_headers):
    _reset(db)
    stages = client.get("/pipeline/stages", headers=admin_headers).json()["stages"]
    r = client.put("/pipeline/stages", json={"stages": [s for s in stages if s["key"] != "lost"]}, headers=admin_headers)
    assert r.status_code == 422


def test_export_includes_notes_next_to_customer(client, db, admin_headers):
    from io import BytesIO

    from openpyxl import load_workbook

    _reset(db)
    owner = db.query(User).filter(User.role == "admin").first()
    a = Customer(owner_user_id=owner.id, name="Export Alpha", phone="+447700900001", stage="online_consultation")
    b = Customer(owner_user_id=owner.id, name="Export Beta", stage="new")
    db.add_all([a, b])
    db.commit()
    for text in ("Wants a video call on Friday", "Sent price list"):
        r = client.post(
            f"/customers/{a.id}/interactions",
            json={"channel": "meeting", "direction": "outbound", "content": text, "subject": "Internal note"},
            headers=admin_headers,
        )
        assert r.status_code in (200, 201), r.text
    # A real outreach message is not a note.
    client.post(
        f"/customers/{a.id}/interactions",
        json={"channel": "email", "direction": "outbound", "content": "Hello from the clinic", "subject": "Outreach"},
        headers=admin_headers,
    )

    r = client.post("/pipeline/export.xlsx", json={"ids": [str(a.id), str(b.id)]}, headers=admin_headers)
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith("application/vnd.openxmlformats")
    wb = load_workbook(BytesIO(r.content))
    ws = wb["Customers"]
    headers = [c.value for c in ws[1]]
    rows = {row[0]: dict(zip(headers, row)) for row in ws.iter_rows(min_row=2, values_only=True)}
    alpha = rows["Export Alpha"]
    assert alpha["Stage"] == "Online Consultation"
    assert alpha["Note count"] == 2
    assert "Wants a video call on Friday" in alpha["Notes"] and "Sent price list" in alpha["Notes"]
    assert "Hello from the clinic" not in alpha["Notes"]
    assert rows["Export Beta"]["Note count"] == 0
    notes = list(wb["Notes"].iter_rows(min_row=2, values_only=True))
    assert len(notes) == 2 and all(n[0] == "Export Alpha" for n in notes)
