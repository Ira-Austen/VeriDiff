"""Phase 1 backend verification: multi-page visual DP alignment, visual similarity scoring, and UX APIs."""

from __future__ import annotations

import io
from pathlib import Path

from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

from backend.main import create_app


def _make_distinct_page(label: str, accent: tuple[int, int, int], *, alter_corner: bool = False) -> Image.Image:
    im = Image.new("RGB", (360, 480), "white")
    draw = ImageDraw.Draw(im)
    # Distinct geometric blocks so PDQ fingerprints are strongly separated across pages
    draw.rectangle((20, 20, 340, 460), outline=(40, 40, 40), width=3)
    if label == "P1":
        draw.rectangle((40, 50, 320, 170), fill=accent)
        draw.ellipse((60, 220, 180, 340), fill=(30, 30, 30))
        draw.rectangle((200, 220, 310, 420), fill=(110, 110, 110))
    elif label == "P2":
        draw.polygon([(180, 50), (320, 240), (40, 240)], fill=accent)
        draw.rectangle((40, 270, 320, 350), fill=(25, 25, 25))
        draw.rectangle((90, 370, 270, 430), fill=(130, 130, 130))
    elif label == "P3":
        draw.ellipse((50, 50, 310, 210), fill=accent)
        draw.rectangle((40, 240, 160, 430), fill=(20, 20, 20))
        draw.polygon([(200, 240), (320, 240), (260, 430)], fill=(90, 90, 90))
    else:
        # Inserted cover / divider page with bold diagonal stripes
        for k in range(0, 360, 40):
            draw.line((k, 20, 340 - k, 460), fill=(15, 15, 15), width=14)
        draw.rectangle((90, 180, 270, 300), fill=accent)
    if alter_corner:
        draw.rectangle((260, 390, 325, 445), fill=(220, 30, 30))
    return im


def _multipage_tiff_bytes(pages: list[Image.Image]) -> bytes:
    buf = io.BytesIO()
    pages[0].save(buf, format="TIFF", save_all=True, append_images=pages[1:])
    return buf.getvalue()


def _png_bytes(im: Image.Image) -> bytes:
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def _upload(client: TestClient, pid: str, filename: str, data: bytes, role: str = "target") -> dict:
    sess = client.post(
        f"/api/v1/projects/{pid}/uploads",
        json={"filename": filename, "original_relpath": filename, "role": role, "total_bytes": len(data)},
    )
    assert sess.status_code == 201, sess.text
    uid = sess.json()["upload_id"]
    put = client.put(f"/api/v1/projects/{pid}/uploads/{uid}/chunks/0", content=data)
    assert put.status_code == 200, put.text
    done = client.post(f"/api/v1/projects/{pid}/uploads/{uid}/complete")
    assert done.status_code == 201, done.text
    return done.json()


def test_multipage_visual_dp_alignment_handles_inserted_page(tmp_path: Path) -> None:
    app = create_app(data_dir=tmp_path / "data")
    with TestClient(app) as client:
        pid = client.post("/api/v1/projects", json={"name": "DP Align"}).json()["project_id"]

        p1 = _make_distinct_page("P1", (24, 98, 210))
        p2 = _make_distinct_page("P2", (20, 150, 90))
        p2_edited = _make_distinct_page("P2", (20, 150, 90), alter_corner=True)
        p3 = _make_distinct_page("P3", (180, 90, 20))
        p_inserted = _make_distinct_page("INSERT", (160, 40, 180))

        # A has [P1, P2, P3]; B has [P1, INSERT, P2_edited, P3]
        f_a = _upload(client, pid, "v1.tiff", _multipage_tiff_bytes([p1, p2, p3]), role="reference")
        f_b = _upload(client, pid, "v2.tiff", _multipage_tiff_bytes([p1, p_inserted, p2_edited, p3]), role="target")

        job = client.post(
            f"/api/v1/projects/{pid}/jobs",
            json={
                "compare_mode": "pair_diff",
                "profile_id": "contract_diff",
                "inputs": [
                    {"project_file_id": f_a["project_file_id"], "role": "reference"},
                    {"project_file_id": f_b["project_file_id"], "role": "target"},
                ],
                "required_channels": ["visual"],
                "execute_sync": True,
            },
        )
        assert job.status_code == 202, job.text
        rid = job.json()["result_id"]
        assert rid

        matrix = client.get(f"/api/v1/projects/{pid}/results/{rid}/matrix").json()
        pair = matrix["pairs"][0]
        assert pair["input_a_name"] == "v1.tiff"
        assert pair["input_b_name"] == "v2.tiff"
        assert pair["input_a_units"] == 3
        assert pair["input_b_units"] == 4

        vis_sum = pair["metrics"]["visual_summary"]
        assert vis_sum["used_dp_alignment"] is True
        assert vis_sum["aligned_pairs"] == [[1, 1], [2, 3], [3, 4]]
        assert vis_sum["only_in_a"] == []
        assert vis_sum["only_in_b"] == [2]

        # Only (2, 3) should emit a VISUAL_DIFF (pages 1==1 and 3==4 are pixel-identical!)
        ev = client.get(f"/api/v1/projects/{pid}/results/{rid}/pairs/{pair['pair_id']}/evidence").json()["evidence"]
        assert len(ev) == 1
        assert ev[0]["type"] == "VISUAL_DIFF"
        anchors = {a["side"]: a["unit_index"] for a in ev[0]["anchors"]}
        assert anchors == {"A": 2, "B": 3}

        # Inserted page 2 in B is honestly surfaced as UNPAIRED_VISUAL_PAGE gap
        unpaired = [g for g in pair["gaps"] if g["reason"] == "UNPAIRED_VISUAL_PAGE"]
        assert len(unpaired) == 1
        assert unpaired[0]["page"] == 2


def test_phase1_ux_apis_jobs_delete_document_thumbnail_and_visual_scores(tmp_path: Path) -> None:
    app = create_app(data_dir=tmp_path / "data")
    with TestClient(app) as client:
        pid = client.post("/api/v1/projects", json={"name": "UX APIs"}).json()["project_id"]

        # 1. File upload & soft delete
        f_del = _upload(client, pid, "temp.txt", b"temporary file", role="target")
        del_resp = client.delete(f"/api/v1/projects/{pid}/files/{f_del['project_file_id']}")
        assert del_resp.status_code == 204
        listed = client.get(f"/api/v1/projects/{pid}/files").json()["files"]
        assert all(f["project_file_id"] != f_del["project_file_id"] for f in listed)

        # 2. Pure text 1v1 job -> list_jobs + document endpoint
        f_t1 = _upload(client, pid, "contract_old.txt", "第一条 金额为100万元\n第二条 交付期30天".encode(), role="reference")
        f_t2 = _upload(client, pid, "contract_new.txt", "第一条 金额为120万元\n第二条 交付期30天".encode(), role="target")
        j1 = client.post(
            f"/api/v1/projects/{pid}/jobs",
            json={
                "compare_mode": "pair_diff",
                "profile_id": "contract_diff",
                "inputs": [
                    {"project_file_id": f_t1["project_file_id"], "role": "reference"},
                    {"project_file_id": f_t2["project_file_id"], "role": "target"},
                ],
                "required_channels": ["text", "critical_fields"],
                "execute_sync": True,
            },
        ).json()
        rid1 = j1["result_id"]

        jobs_list = client.get(f"/api/v1/projects/{pid}/jobs").json()["jobs"]
        assert len(jobs_list) == 1
        assert jobs_list[0]["job_id"] == j1["job_id"]
        assert jobs_list[0]["result_id"] == rid1
        assert jobs_list[0]["input_names"] == ["contract_old.txt", "contract_new.txt"]

        job_detail = client.get(f"/api/v1/projects/{pid}/jobs/{j1['job_id']}").json()
        assert job_detail["completed_units"] >= 2
        assert job_detail["latest_event"] is not None

        summary1 = client.get(f"/api/v1/projects/{pid}/results/{rid1}/summary").json()
        assert summary1["compare_mode"] == "pair_diff"
        assert len(summary1["inputs"]) == 2
        assert {v["display_name"] for v in summary1["inputs"].values()} == {"contract_old.txt", "contract_new.txt"}

        pair1 = client.get(f"/api/v1/projects/{pid}/results/{rid1}/matrix").json()["pairs"][0]
        doc = client.get(f"/api/v1/projects/{pid}/results/{rid1}/pairs/{pair1['pair_id']}/document").json()
        assert doc["side_a"]["display_name"] == "contract_old.txt"
        assert doc["side_b"]["display_name"] == "contract_new.txt"
        assert "100万元" in doc["side_a"]["units"][0]["text"]
        assert "120万元" in doc["side_b"]["units"][0]["text"]

        # 3. NvN image job -> visual_summary similarity score & thumbnail endpoint
        img1 = _make_distinct_page("P1", (24, 98, 210))
        img2 = _make_distinct_page("P1", (24, 98, 210), alter_corner=True)
        fi1 = _upload(client, pid, "shot_a.png", _png_bytes(img1), role="target")
        fi2 = _upload(client, pid, "shot_b.png", _png_bytes(img2), role="target")
        j2 = client.post(
            f"/api/v1/projects/{pid}/jobs",
            json={
                "compare_mode": "all_to_all",
                "profile_id": "archive_dedup",
                "inputs": [
                    {"project_file_id": fi1["project_file_id"], "role": "target"},
                    {"project_file_id": fi2["project_file_id"], "role": "target"},
                ],
                "required_channels": ["visual"],
                "execute_sync": True,
            },
        ).json()
        rid2 = j2["result_id"]
        pair2 = client.get(f"/api/v1/projects/{pid}/results/{rid2}/matrix").json()["pairs"][0]
        assert pair2["metrics"]["visual_summary"]["max_similarity"] > 0.8
        thumb = client.get(f"/api/v1/projects/{pid}/results/{rid2}/inputs/{pair2['input_a_id']}/thumbnail").json()
        assert thumb["thumbnail_data_uri"].startswith("data:image/png;base64,")

        # 4. Job status endpoint reports total_units, progress_pct, eta_seconds, current_phase
        st2 = client.get(f"/api/v1/projects/{pid}/jobs/{j2['job_id']}").json()
        assert st2["total_units"] == 2
        assert st2["progress_pct"] == 100.0
        assert st2["eta_seconds"] == 0
        assert st2["current_phase"] == "completed"


def test_job_progress_tracker_eta_and_phase_weights() -> None:
    from backend.core.progress import JobProgressTracker

    tracker = JobProgressTracker()
    tracker.start_job("job_demo", total_units=20, total_inputs=2)
    tracker.set_input("job_demo", input_index=1, input_name="bid_a.pdf", phase="mineru_extract")
    for _ in range(6):
        tracker.mark_visual_prepared("job_demo")
    snap_mid = tracker.snapshot("job_demo")
    assert snap_mid is not None
    assert snap_mid.total_units == 20
    assert snap_mid.progress_pct > 2.0
    assert snap_mid.current_input_name == "bid_a.pdf"
    assert snap_mid.phase_detail["visual_prepared_units"] == 6

    tracker.mark_upgraded_pages("job_demo", "basic", 3)
    tracker.mark_upgraded_pages("job_demo", "standard", 1)
    tracker.set_phase("job_demo", "match", stage="MATCH")
    snap_match = tracker.snapshot("job_demo")
    assert snap_match is not None
    assert snap_match.progress_pct >= 88.0
    assert snap_match.phase_detail["upgraded_pages_by_tier"] == {"basic": 3, "standard": 1}

    tracker.finish_job("job_demo", "SUCCEEDED")
    snap_done = tracker.snapshot("job_demo")
    assert snap_done is not None
    assert snap_done.progress_pct == 100.0
    assert snap_done.eta_seconds == 0
