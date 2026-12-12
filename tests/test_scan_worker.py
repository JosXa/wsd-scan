"""
Scan worker against a fake device: one scan job for the whole ADF, a single image for the platen.

No physical scanner required.
"""

import os
import re
import sys
from types import SimpleNamespace

import pytest
import yaml
from PIL import Image

from wsd_scan import cli, wsd_scan__events, wsd_scan__operations
from wsd_scan.wsd_scan__structures import ScanTicket, DocumentParams, MediaSide


def make_ticket():
    ticket = ScanTicket()
    ticket.doc_params = DocumentParams()
    ticket.doc_params.front = MediaSide()
    ticket.doc_params.back = MediaSide()
    return ticket


class FakeDevice:
    """Hands out `pages` images per scan job, then Image.NONE (ClientErrorNoImagesAvailable)."""

    def __init__(self, pages):
        self.pages = pages
        self.jobs = []
        self.selections = []
        self.retrieved = 0

    def get_scanner_elements(self, host):
        return None, None, None, make_ticket()

    def create_scan_job(self, host, ticket, scan_identifier="", dest_token=""):
        self.jobs.append(ticket.doc_params.images_num)
        self.selections.append((scan_identifier, dest_token))
        return object()

    def retrieve_image(self, host, job, file_name):
        self.retrieved += 1
        if self.retrieved > self.pages:
            return Image.NONE
        return Image.new("RGB", (40, 60), (235, 235, 235))


@pytest.fixture
def device(monkeypatch):
    def make(pages):
        fake = FakeDevice(pages)
        monkeypatch.setattr(wsd_scan__operations, "wsd_get_scanner_elements", fake.get_scanner_elements)
        monkeypatch.setattr(wsd_scan__operations, "wsd_create_scan_job", fake.create_scan_job)
        monkeypatch.setattr(wsd_scan__operations, "wsd_retrieve_image", fake.retrieve_image)
        return fake
    return make


def make_profile(target, **extra):
    profile = {"id": "test", "name": "Test", "color": "RGB24", "format": "jfif", "image_format": "jpeg",
               "quality": 70, "target_folder": str(target), "send_email": False, "use_pdf": True,
               "paper_size": "A4", "resolution": 200, "input_src": "Auto"}
    profile.update(extra)
    return profile


def scan(monkeypatch, profile, input_source):
    monkeypatch.setitem(wsd_scan__events.host_map, "test", "host")
    monkeypatch.setitem(wsd_scan__events.token_map, "test", "token")
    monkeypatch.setitem(wsd_scan__events.profile_map, "test", profile)
    wsd_scan__events.device_initiated_scan_worker("test", "scan-1", "scan", input_source)


def pdf_pages(path):
    with open(path, "rb") as f:
        return len(re.findall(rb"/Type\s*/Page\b", f.read()))


class TestScanCommand:
    @pytest.fixture
    def configured(self, monkeypatch, tmp_path):
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
        monkeypatch.delenv("WSD_SCAN_PROFILES_DIR", raising=False)
        config = tmp_path / "wsd-scan"
        profiles = config / "profiles"
        profiles.mkdir(parents=True)
        (config / "target").write_text("http://printer/wsd\n")
        profile = make_profile(tmp_path / "inbox", input_src="ADF", use_pdf=False)
        (profiles / "document.yaml").write_text(yaml.safe_dump(profile))
        monkeypatch.setattr(cli.wsd_discovery__operations, "get_device", lambda url: SimpleNamespace())

        def metadata(target):
            assert target.xaddrs == {"http://printer/wsd"}
            return None, [SimpleNamespace(types=["wscn:ScannerServiceType"])]

        monkeypatch.setattr(cli.wsd_transfer__operations, "wsd_get", metadata)
        monkeypatch.setattr(sys, "argv", ["wsd-scan", "scan", "--profile", "test"])

    @pytest.mark.parametrize("override", [False, True])
    def test_one_page_without_panel_selection(self, configured, device, tmp_path, capsys, override):
        fake = device(pages=3)
        output = tmp_path / ("manual" if override else "inbox")
        if override:
            sys.argv.extend(["--out", str(output)])
        cli.main()
        assert fake.jobs == [1]
        assert fake.selections == [("", "")]
        assert fake.retrieved == 1
        pdf, = output.iterdir()
        assert pdf.suffix == ".pdf" and pdf_pages(pdf) == 1
        assert capsys.readouterr().out.strip() == str(pdf)
        if override:
            assert not (tmp_path / "inbox").exists()

    def test_no_image_is_a_failure(self, configured, device, tmp_path):
        device(pages=0)
        with pytest.raises(SystemExit, match="No page saved"):
            cli.main()
        assert not list((tmp_path / "inbox").iterdir())

    def test_unknown_id_fails_before_discovery(self, configured, monkeypatch):
        sys.argv[-1] = "missing"
        monkeypatch.setattr(cli, "_find_scanner_service", lambda args: pytest.fail("unexpected discovery"))
        with pytest.raises(SystemExit, match="Unknown profile: missing"):
            cli.main()


class TestMultiPage:
    def test_adf_fetches_all_pages_from_one_job(self, monkeypatch, device, tmp_path):
        fake = device(pages=3)
        scan(monkeypatch, make_profile(tmp_path), "ADF")
        assert fake.jobs == [0]                       # one job, ImagesToTransfer 0 = until the feeder is empty
        assert pdf_pages(str(tmp_path / "scan.pdf")) == 3

    def test_platen_takes_a_single_image(self, monkeypatch, device, tmp_path):
        fake = device(pages=3)
        scan(monkeypatch, make_profile(tmp_path), "Platen")
        assert fake.jobs == [1]
        assert fake.retrieved == 1
        assert pdf_pages(str(tmp_path / "scan.pdf")) == 1

    def test_pdf_page_size_follows_scan_resolution(self, monkeypatch, device, tmp_path):
        device(pages=1)
        scan(monkeypatch, make_profile(tmp_path, resolution=200), "Platen")
        with open(str(tmp_path / "scan.pdf"), "rb") as f:
            assert re.search(rb"/MediaBox\s*\[\s*0 0 14\.4 21\.6\s*\]", f.read())

    def test_images_kept_without_pdf(self, monkeypatch, device, tmp_path):
        device(pages=2)
        scan(monkeypatch, make_profile(tmp_path, use_pdf=False), "ADF")
        assert sorted(os.listdir(str(tmp_path))) == ["scan_0.jpeg", "scan_1.jpeg"]


class TestLevels:
    def test_grey_background_becomes_white(self, monkeypatch, device, tmp_path):
        device(pages=1)
        scan(monkeypatch, make_profile(tmp_path, use_pdf=False, image_format="png", levels=[64, 217]), "Platen")
        assert Image.open(str(tmp_path / "scan_0.png")).getpixel((0, 0)) == (255, 255, 255)

    def test_without_levels_the_image_is_unchanged(self, monkeypatch, device, tmp_path):
        device(pages=1)
        scan(monkeypatch, make_profile(tmp_path, use_pdf=False, image_format="png"), "Platen")
        assert Image.open(str(tmp_path / "scan_0.png")).getpixel((0, 0)) == (235, 235, 235)

    def test_levels_maps_endpoints_in_grayscale(self):
        img = Image.new("L", (3, 1))
        img.putdata([64, 140, 217])
        levelled = wsd_scan__events.apply_levels(img, 64, 217)
        assert [levelled.getpixel((x, 0)) for x in range(3)] == [0, 127, 255]


# --- work_folder


class TestWorkFolder:
    def test_only_the_pdf_lands_in_target_folder(self, monkeypatch, device, tmp_path):
        device(pages=2)
        target, work = tmp_path / "out", tmp_path / "work"
        target.mkdir()
        scan(monkeypatch, make_profile(target, work_folder=str(work)), "ADF")
        assert os.listdir(str(target)) == ["scan.pdf"]  # no page images, no leftover .part file
        assert os.listdir(str(work)) == []
        assert pdf_pages(str(target / "scan.pdf")) == 2

    def test_missing_target_folder_is_created(self, monkeypatch, device, tmp_path):
        device(pages=1)
        target, work = tmp_path / "out", tmp_path / "work"
        scan(monkeypatch, make_profile(target, work_folder=str(work)), "Platen")
        assert os.listdir(str(target)) == ["scan.pdf"]

    def test_images_moved_without_pdf(self, monkeypatch, device, tmp_path):
        device(pages=2)
        target, work = tmp_path / "out", tmp_path / "work"
        target.mkdir()
        scan(monkeypatch, make_profile(target, work_folder=str(work), use_pdf=False), "ADF")
        assert sorted(os.listdir(str(target))) == ["scan_0.jpeg", "scan_1.jpeg"]
        assert os.listdir(str(work)) == []
