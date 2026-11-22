"""
Unit tests for passive mode: SSDP presence tracking and the subscribe/renew/lapse cycle.

No physical scanner required: SSDP messages, WS-Eventing calls and the scan counters are faked.
"""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import lxml.etree as etree
import pytest

from wsd_scan import cli, ssdp_presence, wsd_eventing__operations, wsd_scan__events

PRINTER = "192.168.178.29"
ALIVE = (b"NOTIFY * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\nCACHE-CONTROL: max-age=60\r\n"
         b"NTS: ssdp:alive\r\nNT: urn:schemas-upnp-org:device:Printer:1\r\n\r\n")
BYEBYE = ALIVE.replace(b"ssdp:alive", b"ssdp:byebye")


class TestSsdpPresence:
    def test_absent_until_the_device_announces_itself(self):
        presence = ssdp_presence.SsdpPresence(PRINTER, absent_after_s=120)
        assert not presence.is_present(0)
        presence.observe(PRINTER, ALIVE, 10)
        assert presence.is_present(10)

    def test_other_devices_are_ignored(self):
        presence = ssdp_presence.SsdpPresence(PRINTER, absent_after_s=120)
        presence.observe("192.168.178.1", ALIVE, 10)
        assert not presence.is_present(10)

    def test_silence_means_switched_off(self):
        presence = ssdp_presence.SsdpPresence(PRINTER, absent_after_s=120)
        presence.observe(PRINTER, ALIVE, 10)
        assert presence.is_present(129)
        assert not presence.is_present(130)

    def test_byebye_means_switched_off_at_once(self):
        presence = ssdp_presence.SsdpPresence(PRINTER, absent_after_s=120)
        presence.observe(PRINTER, ALIVE, 10)
        presence.observe(PRINTER, BYEBYE, 11)
        assert not presence.is_present(11)


class FakePresence:
    def __init__(self):
        self.on = False

    def is_present(self, now):
        return self.on


@pytest.fixture
def device(monkeypatch):
    calls = SimpleNamespace(connects=0, renews=0, unsubscribes=0, finished=0, active=0, connect_result=True)

    def connect(args, listen_addr):
        calls.connects += 1
        return ("scanner", ["sub-all", "sub-doc"]) if calls.connect_result else None

    def renew_all(hosted_service, subscription_ids):
        calls.renews += 1
        return "ok"

    def unsubscribe_all(hosted_service, subscription_ids):
        calls.unsubscribes += 1

    monkeypatch.setattr(cli, "_connect", connect)
    monkeypatch.setattr(cli, "_renew_all", renew_all)
    monkeypatch.setattr(cli, "_unsubscribe_all", unsubscribe_all)
    monkeypatch.setattr(cli.wsd_scan__events, "finished_scans", lambda: calls.finished)
    monkeypatch.setattr(cli.wsd_scan__events, "active_scans", lambda: calls.active)
    return calls


def switched_on_receiver(device, presence):
    receiver = cli.PassiveReceiver(SimpleNamespace(), "http://pc/wsd", presence)
    presence.on = True
    receiver.tick(0)
    receiver.tick(cli.POWER_ON_DELAY_S)
    return receiver


class TestPassiveReceiver:
    def test_nothing_is_sent_while_the_device_is_off(self, device):
        receiver = cli.PassiveReceiver(SimpleNamespace(), "http://pc/wsd", FakePresence())
        for now in range(0, 7200, 2):
            receiver.tick(now)
        assert device.connects == 0

    def test_subscribes_after_the_device_has_booted(self, device):
        presence = FakePresence()
        receiver = cli.PassiveReceiver(SimpleNamespace(), "http://pc/wsd", presence)
        presence.on = True
        receiver.tick(0)
        assert device.connects == 0
        receiver.tick(cli.POWER_ON_DELAY_S)
        assert device.connects == 1
        assert receiver.subscribed(cli.POWER_ON_DELAY_S)

    def test_never_renews_without_a_scan(self, device):
        presence = FakePresence()
        receiver = switched_on_receiver(device, presence)
        for now in range(cli.POWER_ON_DELAY_S, 4 * 3600, 2):
            receiver.tick(now)
        assert device.renews == 0
        assert device.connects == 1
        assert not receiver.subscription_ids

    def test_renews_once_a_scan_has_finished(self, device):
        presence = FakePresence()
        receiver = switched_on_receiver(device, presence)
        device.active = 1
        device.finished = 0
        receiver.tick(600)
        assert device.renews == 0
        device.active = 0
        device.finished = 1
        receiver.tick(602)
        assert device.renews == 1
        assert receiver.subscribed(602 + receiver.lifetime_s - 1)

    def test_switching_off_and_on_subscribes_afresh(self, device):
        presence = FakePresence()
        receiver = switched_on_receiver(device, presence)
        presence.on = False
        receiver.tick(100)
        assert not receiver.subscription_ids
        presence.on = True
        receiver.tick(200)
        receiver.tick(200 + cli.POWER_ON_DELAY_S)
        assert device.connects == 2

    def test_retries_while_the_device_is_still_booting_then_gives_up(self, device):
        device.connect_result = False
        presence = FakePresence()
        receiver = cli.PassiveReceiver(SimpleNamespace(), "http://pc/wsd", presence)
        presence.on = True
        for now in range(0, 3600, 2):
            receiver.tick(now)
        assert device.connects == cli.SUBSCRIBE_ATTEMPTS

    def test_stop_unsubscribes_only_live_subscriptions(self, device):
        presence = FakePresence()
        receiver = switched_on_receiver(device, presence)
        receiver.stop(100)
        assert device.unsubscribes == 1
        receiver.stop(cli.POWER_ON_DELAY_S + receiver.lifetime_s)
        assert device.unsubscribes == 1


class TestScanCounters:
    def test_a_failed_scan_still_counts_as_finished(self):
        before = wsd_scan__events.finished_scans()
        with pytest.raises(KeyError):
            wsd_scan__events.device_initiated_scan_worker("no-such-profile", "scan-1", "scan")
        assert wsd_scan__events.finished_scans() == before + 1
        assert wsd_scan__events.active_scans() == 0


class TestGetStatus:
    def test_expiry_given_as_a_duration(self, monkeypatch):
        response = etree.fromstring(
            '<soap:Envelope xmlns:soap="http://www.w3.org/2003/05/soap-envelope" '
            'xmlns:wse="http://schemas.xmlsoap.org/ws/2004/08/eventing"><soap:Body>'
            '<wse:GetStatusResponse><wse:Expires>PT1H</wse:Expires></wse:GetStatusResponse>'
            '</soap:Body></soap:Envelope>')
        monkeypatch.setattr(wsd_eventing__operations.wsd_common, "submit_request", lambda *a: response)
        expires = wsd_eventing__operations.wsd_get_status(SimpleNamespace(ep_ref_addr="urn:x"), "sub-a")
        assert abs(expires - (datetime.now(timezone.utc) + timedelta(hours=1))) < timedelta(seconds=5)
