"""Matching asks LibreNMS for the device of an object, in lookup order, and tells "no device" from "no answer"."""

import json
import time

import pytest

from netbox_librenms_plugin import matching
from netbox_librenms_plugin.identity_rule import Reason
from netbox_librenms_plugin.matching import Candidate, Conflict, Match, NoMatch, NotChecked, ProbeResult, Unreachable
from netbox_librenms_plugin.tests.conftest import bind_librenms_server, make_device
from netbox_librenms_plugin.tests.link_intent_helpers import give_primary_ip
from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping
from netbox_librenms_plugin.tests.view_test_helpers import domain_state

IP_PATH = "/api/v0/devices/192.0.2.1"
DNS_PATH = "/api/v0/devices/match-dns.example.net"


@pytest.fixture
def api(settings, librenms_server):
    return bind_librenms_server(settings, librenms_server, server_key="default")


def _take_all_probe_slots(timeout, url):
    """Take every probe slot of the server at *url* within *timeout* seconds; return the number taken."""
    from netbox_librenms_plugin import librenms_api

    slots = librenms_api._probe_slots(url)
    end = time.monotonic() + timeout
    taken = 0
    while taken < librenms_api.MATCH_PROBE_WORKERS and slots.acquire(timeout=max(0, end - time.monotonic())):
        taken += 1
    return taken


def _give_back_probe_slots(count, url):
    from netbox_librenms_plugin import librenms_api

    for _ in range(count):
        librenms_api._probe_slots(url).release()


def _wait_for_free_probe_slots(timeout=10, urls=None):
    """Return whether every probe slot of each server is free within *timeout* seconds: its probe workers ended."""
    from netbox_librenms_plugin import librenms_api

    end = time.monotonic() + timeout
    for url in urls if urls is not None else list(librenms_api._match_probe_slots):
        taken = _take_all_probe_slots(max(0, end - time.monotonic()), url)
        _give_back_probe_slots(taken, url)
        if taken != librenms_api.MATCH_PROBE_WORKERS:
            return False
    return True


@pytest.fixture(autouse=True)
def probe_workers_end(librenms_server):
    """After each test, end the answers still on the way and require every probe worker to have ended."""
    yield
    librenms_server.release_streams()
    assert _wait_for_free_probe_slots(), "a probe worker did not end after its answer stopped"


def _device(name="match-device", *, dns_name=""):
    device = make_device(name)
    ip = give_primary_ip(device, "192.0.2.1/24")
    if dns_name:
        ip.dns_name = dns_name
        ip.save()
    return type(device).objects.get(pk=device.pk)


def _found(device_id, hostname="matched", **facts):
    row = {"device_id": device_id, "hostname": hostname, "sysName": "sys", "ip": "192.0.2.200"}
    return {"status": "ok", "devices": [row | facts]}


def _paths(server):
    return [request["path"] for request in server.requests]


@pytest.mark.django_db
class TestLookupOrder:
    def test_the_primary_ip_answers_first_and_ends_the_lookup(self, api, librenms_server):
        device = _device(dns_name="match-dns.example.net")
        librenms_server.register(IP_PATH, _found(55))
        before = domain_state()

        result = matching.find_librenms_match(device, api)

        assert isinstance(result, Match)
        assert (result.librenms_id, result.candidate, result.hostname, result.sysname) == (
            55,
            Candidate.PRIMARY_IP4,
            "matched",
            "sys",
        )
        assert result.probes == (matching.Probe(Candidate.PRIMARY_IP4, "192.0.2.1", ProbeResult.MATCH),)
        assert _paths(librenms_server) == [IP_PATH]
        assert domain_state() == before

    @pytest.mark.parametrize("no_match", [(200, {"status": "ok", "devices": []}), (404, {"status": "error"})])
    def test_a_404_or_an_empty_list_moves_on_to_the_next_candidate(self, api, librenms_server, no_match):
        device = _device(dns_name="match-dns.example.net")
        status, body = no_match
        librenms_server.register(IP_PATH, body, status=status)
        librenms_server.register(DNS_PATH, {"status": "error"}, status=404)
        librenms_server.register(f"/api/v0/devices/{device.name}", _found("77"))

        result = matching.find_librenms_match(device, api)

        assert isinstance(result, Match)
        assert (result.librenms_id, result.candidate) == (77, Candidate.NAME)
        assert [probe.result for probe in result.probes] == [
            ProbeResult.NO_MATCH,
            ProbeResult.NO_MATCH,
            ProbeResult.MATCH,
        ]
        assert _paths(librenms_server) == [IP_PATH, DNS_PATH, f"/api/v0/devices/{device.name}"]

    def test_an_object_without_a_primary_ip_is_looked_up_by_name_only(self, api, librenms_server):
        device = make_device("match-name-only")

        result = matching.find_librenms_match(device, api)

        assert isinstance(result, NoMatch)
        assert result.probes == (matching.Probe(Candidate.NAME, "match-name-only", ProbeResult.NO_MATCH),)


IP6_PATH = "/api/v0/devices/2001%3Adb8%3A%3A1"


def _dual_stack_device(name, *, dns_names=("", "")):
    """Return a device with a primary IPv4 and a primary IPv6 address; NetBox's primary_ip returns the IPv6 one."""
    device = make_device(name)
    for address, dns_name in zip(("192.0.2.1/24", "2001:db8::1/64"), dns_names, strict=True):
        ip = give_primary_ip(type(device).objects.get(pk=device.pk), address)
        ip.dns_name = dns_name
        ip.save()
    return type(device).objects.get(pk=device.pk)


@pytest.mark.django_db
class TestDualStackLookupOrder:
    def test_an_ipv4_match_still_asks_the_ipv6_primary(self, api, librenms_server):
        device = _dual_stack_device("match-dual-stack")
        librenms_server.register(IP_PATH, _found(58))

        result = matching.find_librenms_match(device, api)

        assert _paths(librenms_server) == [IP_PATH, IP6_PATH]
        assert isinstance(result, Match)
        assert (result.librenms_id, result.candidate) == (58, Candidate.PRIMARY_IP4)

    def test_primaries_that_name_two_devices_are_a_conflict_and_end_the_lookup(self, api, librenms_server):
        device = _dual_stack_device("match-dual-conflict", dns_names=("v4.example.net", ""))
        librenms_server.register(IP_PATH, _found(58))
        librenms_server.register(IP6_PATH, _found(59))

        result = matching.find_librenms_match(device, api)

        assert _paths(librenms_server) == [IP_PATH, IP6_PATH]
        assert isinstance(result, Conflict)
        assert result.librenms_ids == (58, 59)
        assert [probe.result for probe in result.probes] == [ProbeResult.MATCH, ProbeResult.MATCH]

    def test_primaries_that_name_one_device_match_it(self, api, librenms_server):
        device = _dual_stack_device("match-dual-agree")
        librenms_server.register(IP_PATH, _found(58))
        librenms_server.register(IP6_PATH, _found("58"))

        result = matching.find_librenms_match(device, api)

        assert _paths(librenms_server) == [IP_PATH, IP6_PATH]
        assert isinstance(result, Match)
        assert (result.librenms_id, result.candidate) == (58, Candidate.PRIMARY_IP4)

    def test_an_unanswered_ipv6_probe_after_an_ipv4_match_is_unreachable(self, api, librenms_server):
        device = _dual_stack_device("match-dual-unanswered")
        librenms_server.register(IP_PATH, _found(58))
        librenms_server.register(IP6_PATH, {"message": "Server Error"}, status=500)

        assert isinstance(matching.find_librenms_match(device, api), Unreachable)

    def test_both_addresses_come_before_both_dns_names_and_the_name(self, api, librenms_server):
        device = _dual_stack_device("match-dual-order", dns_names=("v4.example.net", "v6.example.net"))

        result = matching.find_librenms_match(device, api)

        assert _paths(librenms_server)[:2] == [IP_PATH, IP6_PATH]
        assert isinstance(result, NoMatch)
        assert [probe.candidate for probe in result.probes] == [
            Candidate.PRIMARY_IP4,
            Candidate.PRIMARY_IP6,
            Candidate.DNS_NAME4,
            Candidate.DNS_NAME6,
            Candidate.NAME,
        ]

    @pytest.mark.parametrize(("second", "matches"), [(59, False), ("58", True)])
    def test_a_dns_name_match_still_asks_the_other_dns_name(self, api, librenms_server, second, matches):
        """The two DNS names are one candidate pair, as the two addresses are: names of two devices match none."""
        device = _dual_stack_device("match-dual-dns-pair", dns_names=("v4.example.net", "v6.example.net"))
        librenms_server.register("/api/v0/devices/v4.example.net", _found(58))
        librenms_server.register("/api/v0/devices/v6.example.net", _found(second))

        result = matching.find_librenms_match(device, api)

        assert [probe.candidate for probe in result.probes] == [
            Candidate.PRIMARY_IP4,
            Candidate.PRIMARY_IP6,
            Candidate.DNS_NAME4,
            Candidate.DNS_NAME6,
        ]
        assert isinstance(result, Match if matches else Conflict)

    def test_a_host_that_an_earlier_lookup_refused_still_takes_part_in_the_dns_conflict(self, api, librenms_server):
        """Another object owns the device of the address; the two DNS names then name it and a second host."""
        seed_mapping(make_device("match-refused-owner"), "default", own=58, save=True)
        device = _dual_stack_device("match-refused-dns", dns_names=("v4.example.net", "v6.example.net"))
        librenms_server.register(IP_PATH, _found(58))
        librenms_server.register("/api/v0/devices/v4.example.net", _found(58))
        librenms_server.register("/api/v0/devices/v6.example.net", _found(59))

        result = matching.find_librenms_match(device, api)

        assert isinstance(result, Conflict)
        assert result.librenms_ids == (58, 59)

    def test_a_dns_name_that_is_the_address_counts_its_answer_and_is_asked_once(self, api, librenms_server):
        """The refused device of the address answers for the first DNS name too, so it contradicts the second one."""
        seed_mapping(make_device("match-address-name-owner"), "default", own=58, save=True)
        device = _dual_stack_device("match-address-name", dns_names=("192.0.2.1", "v6.example.net"))
        librenms_server.register(IP_PATH, _found(58))
        librenms_server.register("/api/v0/devices/v6.example.net", _found(59))

        result = matching.find_librenms_match(device, api)

        assert isinstance(result, Conflict)
        assert result.librenms_ids == (58, 59)
        assert _paths(librenms_server) == [IP_PATH, IP6_PATH, "/api/v0/devices/v6.example.net"]

    def test_a_dns_name_that_is_the_address_does_not_replace_a_later_answer(self, api, librenms_server):
        """The second address answers later about the same ID, and it shows a host; the reused first answer is older."""
        seed_mapping(make_device("match-reused-answer-owner"), "default", own=58, save=True)
        device = _dual_stack_device("match-reused-answer", dns_names=("192.0.2.1", "v6.example.net"))
        librenms_server.register(IP_PATH, _found(58, os="drac"))
        librenms_server.register(IP6_PATH, _found(58, os="linux"))
        librenms_server.register("/api/v0/devices/v6.example.net", _found(59))

        result = matching.find_librenms_match(device, api)

        assert isinstance(result, Conflict)
        assert result.librenms_ids == (58, 59)

    def test_one_dns_name_on_both_primaries_is_asked_once(self, api, librenms_server):
        device = _dual_stack_device("match-dual-dns", dns_names=("same.example.net", "same.example.net"))

        result = matching.find_librenms_match(device, api)

        assert [probe.value for probe in result.probes] == [
            "192.0.2.1",
            "2001:db8::1",
            "same.example.net",
            "match-dual-dns",
        ]


@pytest.mark.django_db
class TestARefusedDevice:
    """The identity rule decides whether a found device can be the host; a refused one names no device."""

    def test_the_own_controller_on_one_address_is_no_conflict(self, api, librenms_server):
        device = _dual_stack_device("match-own-controller")
        seed_mapping(device, "default", oob=58, oob_type="idrac")
        librenms_server.register(IP_PATH, _found(58))
        librenms_server.register(IP6_PATH, _found(59))

        result = matching.find_librenms_match(device, api)

        assert isinstance(result, Match)
        assert (result.librenms_id, result.candidate, result.verdict.allowed) == (59, Candidate.PRIMARY_IP6, True)
        assert [other.librenms_id for other in result.refused] == [58]

    def test_a_refused_id_stays_refused_and_another_id_is_a_new_candidate(self, api, librenms_server):
        """The address finds a controller; the DNS name answers with less about the same ID, the name with the host."""
        device = _device(dns_name="match-dns.example.net")
        librenms_server.register(IP_PATH, _found(58, os="drac"))
        librenms_server.register(DNS_PATH, _found(58))
        librenms_server.register(f"/api/v0/devices/{device.name}", _found(59))

        result = matching.find_librenms_match(device, api)

        assert (result.librenms_id, result.candidate, result.verdict.allowed) == (59, Candidate.NAME, True)

    def test_a_refused_id_that_a_later_answer_shows_as_a_controller_contradicts_no_host(self, api, librenms_server):
        """Another object owns the device of the address; only the row of the DNS name tells that it is a controller."""
        seed_mapping(make_device("match-late-controller-owner"), "default", own=58, save=True)
        device = _dual_stack_device("match-late-controller", dns_names=("v4.example.net", "v6.example.net"))
        librenms_server.register(IP_PATH, _found(58))
        librenms_server.register("/api/v0/devices/v4.example.net", _found(58, os="drac"))
        librenms_server.register("/api/v0/devices/v6.example.net", _found(59))

        result = matching.find_librenms_match(device, api)

        assert (result.librenms_id, result.candidate) == (59, Candidate.DNS_NAME6)

    def test_the_first_refused_device_is_the_match_when_no_lookup_finds_a_host(self, api, librenms_server):
        device = _device()
        librenms_server.register(IP_PATH, _found(58, os="drac"))
        librenms_server.register(f"/api/v0/devices/{device.name}", _found(59, os="drac"))

        result = matching.find_librenms_match(device, api)

        assert (result.librenms_id, result.candidate) == (58, Candidate.PRIMARY_IP4)
        assert result.verdict.reasons == {Reason.CONTROLLER_TYPE}
        assert [probe.candidate for probe in result.probes] == [Candidate.PRIMARY_IP4, Candidate.NAME]

    def test_a_name_match_without_an_address_is_no_host(self, api, librenms_server):
        """Without an address nothing tells that the row is no controller, so the page offers no link."""
        device = make_device("match-no-address")
        librenms_server.register(f"/api/v0/devices/{device.name}", _found(58, ip=""))

        assert matching.find_librenms_match(device, api).verdict.reasons == {Reason.ADDRESS_UNKNOWN}

    @pytest.mark.parametrize("name", ["58", ".."])
    def test_a_name_that_librenms_does_not_read_as_a_name_is_not_asked(self, api, librenms_server, name):
        device = make_device(name)

        assert isinstance(matching.find_librenms_match(device, api), NoMatch)
        assert librenms_server.requests == []


@pytest.mark.django_db
class TestNoAnswer:
    @pytest.mark.parametrize(
        "answer",
        [
            (500, {"message": "Server Error"}),
            (401, {"status": "error"}),
            (200, {"status": "ok", "devices": [{"device_id": "not-an-id"}]}),
            (200, {"status": "ok"}),
        ],
        ids=["server-error", "unauthorized", "malformed-id", "no-devices-key"],
    )
    def test_an_unusable_answer_is_unreachable_and_stops_the_lookup(self, api, librenms_server, answer):
        device = _device()
        status, body = answer
        librenms_server.register(IP_PATH, body, status=status)

        result = matching.find_librenms_match(device, api)

        assert isinstance(result, Unreachable)
        assert _paths(librenms_server) == [IP_PATH]

    def test_a_dropped_connection_is_unreachable(self, api, librenms_server):
        device = _device()
        librenms_server.register_disconnect(IP_PATH)

        assert isinstance(matching.find_librenms_match(device, api), Unreachable)


@pytest.mark.django_db
class TestDeadline:
    def test_no_probe_is_sent_after_the_deadline(self, api, librenms_server, monkeypatch):
        now = [500.0]
        monkeypatch.setattr(matching, "_clock", lambda: now[0])
        deadline = matching.Deadline(15)
        now[0] += 15

        result = matching.find_librenms_match(_device(), api, deadline=deadline)

        assert isinstance(result, NotChecked)
        assert librenms_server.requests == []

    def test_a_probe_that_outlasts_the_deadline_is_not_checked_rather_than_unreachable(
        self, api, librenms_server, monkeypatch
    ):
        now = [500.0]
        monkeypatch.setattr(matching, "_clock", lambda: now[0])
        deadline = matching.Deadline(15)

        def outlast(**request):
            now[0] += 16
            return 500, {"message": "late"}

        librenms_server.register(IP_PATH, outlast)

        assert isinstance(matching.find_librenms_match(_device(), api, deadline=deadline), NotChecked)

    def test_a_match_that_arrives_after_the_deadline_is_not_accepted(self, api, librenms_server, monkeypatch):
        now = [500.0]
        monkeypatch.setattr(matching, "_clock", lambda: now[0])
        deadline = matching.Deadline(15)

        def late_match(**request):
            now[0] += 16
            return 200, _found(55)

        librenms_server.register(IP_PATH, late_match)

        assert isinstance(matching.find_librenms_match(_device(), api, deadline=deadline), NotChecked)

    def test_a_body_that_dribbles_in_ends_near_the_deadline_on_the_real_clock(self, api, librenms_server):
        """Each part arrives inside a socket timeout, so only the deadline stops the read."""
        body = json.dumps(_found(55)).encode()
        # A kept-alive connection, as a LibreNMS behind an HTTP/1.1 web server answers.
        librenms_server.register_streamed(
            IP_PATH, [body[:5], body[5:10], body[10:15], body[15:]], pause=0.8, headers={"Connection": "keep-alive"}
        )
        device = _device()
        started = time.perf_counter()

        result = matching.find_librenms_match(device, api, deadline=matching.Deadline(1))

        elapsed = time.perf_counter() - started
        assert isinstance(result, NotChecked)
        assert elapsed < 1.5
        assert _paths(librenms_server) == [IP_PATH]


def _dribbled(head, body=b""):
    """Return the parts of a raw response whose status line, headers and body arrive a few bytes at a time."""
    raw = head + body
    return [raw[index : index + 8] for index in range(0, len(raw), 8)]


_BODY = json.dumps(_found(55)).encode()


def _head(status_line, *headers):
    return ("\r\n".join([status_line, *headers]) + "\r\n\r\n").encode()


_SLOW_ANSWERS = {
    # The status line and the headers dribble in, so the request itself does not return.
    "slow-headers": _dribbled(
        _head("HTTP/1.1 200 OK", "Content-Type: application/json", f"Content-Length: {len(_BODY)}"), _BODY
    ),
    # A redirect whose body requests would read to prepare the redirect that it does not follow.
    "redirect-with-slow-body": [
        _head("HTTP/1.1 302 Found", "Location: /api/v0/devices/elsewhere", f"Content-Length: {len(_BODY)}"),
        *_dribbled(b"", _BODY),
    ],
    # A body that only the end of the connection delimits.
    "connection-close-body": [
        _head("HTTP/1.1 200 OK", "Content-Type: application/json", "Connection: close"),
        *_dribbled(b"", _BODY),
    ],
}


@pytest.mark.django_db
class TestTheDeadlineBoundsTheWholeRequest:
    """Each part arrives well inside a socket timeout; only the deadline may end the wait (1 s here)."""

    @pytest.mark.parametrize("answer", list(_SLOW_ANSWERS))
    def test_a_slow_answer_is_not_checked_within_the_deadline(self, api, librenms_server, answer):
        librenms_server.register_raw_stream(IP_PATH, _SLOW_ANSWERS[answer], pause=0.3)
        device = _device()
        started = time.perf_counter()

        result = matching.find_librenms_match(device, api, deadline=matching.Deadline(1))

        elapsed = time.perf_counter() - started
        # The redirect body is not read. Its same-origin target returns the server's ordinary 404.
        assert isinstance(result, NoMatch if answer == "redirect-with-slow-body" else NotChecked)
        assert elapsed < 1.5
        # The probe reached the server, so the answer path named by the case ran.
        paths = _paths(librenms_server)
        if answer == "redirect-with-slow-body":
            assert paths[0] == IP_PATH
            assert "/api/v0/devices/elsewhere" in paths
        else:
            assert paths == [IP_PATH]

    def test_a_connection_that_is_never_accepted_is_not_checked_within_the_deadline(self, api):
        """A full accept queue drops the connection request, so the connect itself waits."""
        import socket

        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen(0)
            host, port = listener.getsockname()
            # One waiting connection fills a queue of length zero.
            fillers = [socket.create_connection((host, port), timeout=1)]
            try:
                api.librenms_url = f"http://{host}:{port}"
                device = _device()
                started = time.perf_counter()

                result = matching.find_librenms_match(device, api, deadline=matching.Deadline(1))

                assert isinstance(result, NotChecked)
                assert time.perf_counter() - started < 1.5
            finally:
                for filler in fillers:
                    filler.close()

    def test_a_probe_finds_every_slot_taken_and_is_not_checked_at_once_then_runs_when_they_free(
        self, api, librenms_server
    ):
        """Slow answers hold every probe slot; a further probe waits for none, and runs again once they end."""
        import threading

        from netbox_librenms_plugin.librenms_api import MATCH_PROBE_WORKERS
        from netbox_librenms_plugin.matching import LookupInputs

        librenms_server.register_raw_stream(IP_PATH, _SLOW_ANSWERS["slow-headers"], pause=0.3)
        slow = _device()
        LookupInputs.of(slow)
        fast = make_device("match-fast")
        give_primary_ip(fast, "192.0.2.9/24")
        fast = type(fast).objects.get(pk=fast.pk)
        LookupInputs.of(fast)
        librenms_server.register("/api/v0/devices/192.0.2.9", _found(56))
        busy = [
            threading.Thread(
                target=matching.find_librenms_match, args=(slow, api), kwargs={"deadline": matching.Deadline(3)}
            )
            for _ in range(MATCH_PROBE_WORKERS)
        ]
        for thread in busy:
            thread.start()
        waited = time.perf_counter()
        while len(_paths(librenms_server)) < MATCH_PROBE_WORKERS and time.perf_counter() - waited < 2:
            time.sleep(0.01)
        assert len(_paths(librenms_server)) == MATCH_PROBE_WORKERS
        assert _take_all_probe_slots(0, api.librenms_url) == 0
        started = time.perf_counter()

        result = matching.find_librenms_match(fast, api, deadline=matching.Deadline(1))

        elapsed = time.perf_counter() - started
        assert isinstance(result, NotChecked)
        assert elapsed < 0.3
        assert "/api/v0/devices/192.0.2.9" not in _paths(librenms_server)
        librenms_server.release_streams()
        for thread in busy:
            thread.join(timeout=10)
        assert _wait_for_free_probe_slots()
        assert isinstance(matching.find_librenms_match(fast, api, deadline=matching.Deadline(1)), Match)

    def test_a_stalled_server_leaves_the_probes_of_another_server_free(self, api, librenms_server):
        """The slots belong to one server: a server that holds all of its own does not block a healthy one."""
        import copy
        import threading

        from netbox_librenms_plugin.librenms_api import MATCH_PROBE_WORKERS
        from netbox_librenms_plugin.matching import LookupInputs
        from netbox_librenms_plugin.tests.mock_librenms_server import librenms_mock_server

        librenms_server.register_raw_stream(IP_PATH, _SLOW_ANSWERS["slow-headers"], pause=0.3)
        slow = _device()
        LookupInputs.of(slow)
        stalled = [
            threading.Thread(
                target=matching.find_librenms_match, args=(slow, api), kwargs={"deadline": matching.Deadline(3)}
            )
            for _ in range(MATCH_PROBE_WORKERS)
        ]
        for thread in stalled:
            thread.start()
        waited = time.perf_counter()
        while len(_paths(librenms_server)) < MATCH_PROBE_WORKERS and time.perf_counter() - waited < 2:
            time.sleep(0.01)
        assert _take_all_probe_slots(0, api.librenms_url) == 0
        healthy = make_device("match-healthy")
        give_primary_ip(healthy, "192.0.2.9/24")
        healthy = type(healthy).objects.get(pk=healthy.pk)
        with librenms_mock_server() as other:
            other.register("/api/v0/devices/192.0.2.9", _found(57))
            other_api = copy.copy(api)
            other_api.librenms_url = other.url

            result = matching.find_librenms_match(healthy, other_api, deadline=matching.Deadline(1))

            assert isinstance(result, Match)
            assert _wait_for_free_probe_slots(urls=[other.url])

    def test_an_endless_body_stops_being_read_at_the_deadline_without_a_release(self, api, librenms_server):
        """After the caller gives up, the worker stops within the deadline and one read timeout, and frees its slot."""
        body = json.dumps(_found(55)).encode()
        parts = [body[:5], *([b" "] * 400)]
        librenms_server.register_streamed(IP_PATH, parts, pause=0.1, headers={"Connection": "keep-alive"})
        device = _device()
        started = time.monotonic()

        result = matching.find_librenms_match(device, api, deadline=matching.Deadline(1))

        assert isinstance(result, NotChecked)
        # The deadline (1 s) and one read timeout (1 s), and a margin.
        assert _wait_for_free_probe_slots(timeout=max(0, started + 2.5 - time.monotonic()), urls=[api.librenms_url])

    def test_an_answer_over_the_size_cap_is_unreachable(self, api, librenms_server, monkeypatch):
        from netbox_librenms_plugin import librenms_api

        monkeypatch.setattr(librenms_api, "MATCH_PROBE_MAX_BYTES", 200)
        librenms_server.register(IP_PATH, _found(55, hostname="x" * 400))

        result = matching.find_librenms_match(_device(), api, deadline=matching.Deadline(1))

        assert isinstance(result, Unreachable)

    def test_a_probe_asks_for_an_answer_that_is_not_encoded(self, api, librenms_server):
        librenms_server.register(IP_PATH, _found(55))

        matching.find_librenms_match(_device(), api, deadline=matching.Deadline(1))

        (request,) = librenms_server.requests
        assert {name.lower(): value for name, value in request["headers"].items()}["accept-encoding"] == "identity"

    def test_a_compressed_answer_is_unreachable_and_is_never_decompressed(self, api, librenms_server):
        """A small gzip body can expand to far more than the size cap; the probe refuses it unread."""
        import gzip
        import tracemalloc

        compressed = gzip.compress(b"a" * (32 << 20))
        librenms_server.register_streamed(IP_PATH, [compressed], headers={"Content-Encoding": "gzip"})
        device = _device()
        tracemalloc.start()
        try:
            result = matching.find_librenms_match(device, api, deadline=matching.Deadline(1))
            _peak_before, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()

        assert isinstance(result, Unreachable)
        assert peak < 4 << 20
        (request,) = librenms_server.requests
        assert {name.lower(): value for name, value in request["headers"].items()}["accept-encoding"] == "identity"

    def test_a_failed_probe_start_frees_its_slot(self, api, monkeypatch):
        """A failure between taking the slot and starting the thread gives the slot back."""
        import threading
        from types import SimpleNamespace

        from netbox_librenms_plugin import librenms_api

        class _NoAnswer:
            def __init__(self):
                raise MemoryError()

        class _NoThread:
            def __init__(self, *args, **kwargs):
                pass

            def start(self):
                raise RuntimeError("can't start new thread")

        device = _device()
        monkeypatch.setattr(librenms_api, "_ProbeAnswer", _NoAnswer)
        with pytest.raises(MemoryError):
            matching.find_librenms_match(device, api, deadline=matching.Deadline(1))
        monkeypatch.undo()
        monkeypatch.setattr(librenms_api, "threading", SimpleNamespace(**{**vars(threading), "Thread": _NoThread}))
        with pytest.raises(RuntimeError):
            matching.find_librenms_match(device, api, deadline=matching.Deadline(1))

        assert _take_all_probe_slots(0, api.librenms_url) == librenms_api.MATCH_PROBE_WORKERS
        _give_back_probe_slots(librenms_api.MATCH_PROBE_WORKERS, api.librenms_url)

    def test_an_error_that_arrives_after_the_deadline_is_not_checked(self, api, monkeypatch):
        """The caller gave up, so even an unexpected error of its probe is a late answer, not a failure."""
        from netbox_librenms_plugin import librenms_api

        now = [500.0]
        monkeypatch.setattr(matching, "_clock", lambda: now[0])

        def late_failure(session, *args, **kwargs):
            now[0] += 16
            raise RuntimeError("unexpected")

        monkeypatch.setattr(librenms_api._TokenScopedSession, "get", late_failure)

        assert isinstance(matching.find_librenms_match(_device(), api, deadline=matching.Deadline(15)), NotChecked)

    def test_an_unexpected_error_in_time_reaches_the_caller(self, api, monkeypatch):
        from netbox_librenms_plugin import librenms_api

        def failure(session, *args, **kwargs):
            raise RuntimeError("unexpected")

        monkeypatch.setattr(librenms_api._TokenScopedSession, "get", failure)

        with pytest.raises(RuntimeError, match="unexpected"):
            matching.find_librenms_match(_device(), api, deadline=matching.Deadline(1))

    def test_a_missing_ca_bundle_is_unreachable(self, api):
        """Requests refuses a missing CA bundle with a plain OSError before it connects; that is no server answer."""
        api.librenms_url = "https://127.0.0.1:9"
        api.verify_ssl = "/nonexistent/librenms-ca.pem"

        assert isinstance(matching.find_librenms_match(_device(), api, deadline=matching.Deadline(1)), Unreachable)

    def test_a_body_nested_deeper_than_the_decoder_allows_is_unreachable(self, api, librenms_server):
        """The body fits the size cap, but its nesting overflows the JSON decoder; the lookup goes on without it."""
        librenms_server.register_raw(IP_PATH, "[" * 200_000 + "]" * 200_000, content_type="application/json")

        result = matching.find_librenms_match(_device(), api, deadline=matching.Deadline(5))

        assert isinstance(result, Unreachable)
        assert _paths(librenms_server) == [IP_PATH]

    def test_a_finished_probe_frees_its_slot_before_its_caller_wakes(self, api, librenms_server, monkeypatch):
        """The caller starts its next probe at once; with every other slot taken, the slot of the last one must be free."""
        import threading

        from netbox_librenms_plugin import librenms_api

        class _SlowRelease(threading.BoundedSemaphore):
            def release(self, n=1):
                # A worker that frees its slot after it wakes its caller loses this race every time.
                time.sleep(0.3)
                super().release(n)

        monkeypatch.setitem(
            librenms_api._match_probe_slots, api.librenms_url, _SlowRelease(librenms_api.MATCH_PROBE_WORKERS)
        )
        librenms_server.register(IP_PATH, _found(55))
        held = _take_all_probe_slots(0, api.librenms_url) - 1
        _give_back_probe_slots(1, api.librenms_url)
        try:
            first = api.get_response_before(IP_PATH.removeprefix("/api/v0/"), lambda: 5.0)
            second = api.get_response_before(IP_PATH.removeprefix("/api/v0/"), lambda: 5.0)
        finally:
            _give_back_probe_slots(held, api.librenms_url)

        assert first == second == (200, _found(55))


_EXIT_CHILD = """
import socket
import sys
import threading
import time
from types import SimpleNamespace

import django

django.setup()
from netbox_librenms_plugin.librenms_api import LibreNMSAPI

listener = socket.create_server(("127.0.0.1", 0))


def never_finish():
    connection, _address = listener.accept()
    connection.recv(4096)
    while True:
        connection.sendall(b"H")
        time.sleep(0.2)


threading.Thread(target=never_finish, daemon=True).start()
client = SimpleNamespace(
    librenms_url=f"http://127.0.0.1:{listener.getsockname()[1]}", headers={}, verify_ssl=False
)
end = time.monotonic() + 1
answer = LibreNMSAPI.get_response_before(client, "devices/stalled", lambda: end - time.monotonic())
print("caller returned", answer, flush=True)
"""


def _first_line(child, *, timeout):
    """Return the first output line of *child*, or fail when it prints none within *timeout* seconds."""
    import threading

    lines = []
    reader = threading.Thread(target=lambda: lines.append(child.stdout.readline()), daemon=True)
    reader.start()
    reader.join(timeout)
    assert lines, f"the child printed nothing within {timeout} s"
    return lines[0]


def test_a_probe_that_never_ends_does_not_hold_the_process_open(monkeypatch):
    """The caller gave up on the probe; the interpreter must still exit while the server keeps sending."""
    import os
    import subprocess
    import sys

    # `make unittest` finds NetBox only through the pytest pythonpath setting, not through the environment.
    monkeypatch.delenv("PYTHONPATH", raising=False)
    child = subprocess.Popen(
        [sys.executable, "-c", _EXIT_CHILD],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env={**os.environ, "PYTHONPATH": os.pathsep.join(path for path in sys.path if path)},
    )
    try:
        # Django setup takes its own time; the exit is measured from the moment the caller gave up.
        returned = _first_line(child, timeout=60)
        child.wait(timeout=5)
    finally:
        child.kill()
        child.communicate()

    assert returned.strip() == "caller returned None"
    assert child.returncode == 0


@pytest.mark.django_db
def test_a_cross_origin_redirect_is_unreachable_and_is_not_followed(api, librenms_server):
    from netbox_librenms_plugin.tests.mock_librenms_server import librenms_mock_server

    device = _device()
    with librenms_mock_server() as other:
        other.register("/api/v0/devices/redirected", _found(56))
        librenms_server.register_redirect(IP_PATH, f"{other.url}/api/v0/devices/redirected")

        result = matching.find_librenms_match(device, api)

    assert isinstance(result, Unreachable)
    assert _paths(librenms_server) == [IP_PATH]
    assert other.requests == []


@pytest.mark.django_db
def test_a_redirect_that_two_url_parsers_read_as_two_hosts_is_not_followed(api, librenms_server):
    """The standard URL parser reads the LibreNMS host after the backslash; requests sends to the other server."""
    from urllib.parse import urlsplit

    from netbox_librenms_plugin.tests.mock_librenms_server import librenms_mock_server

    device = _device()
    with librenms_mock_server() as other:
        location = f"{other.url}\\@{urlsplit(librenms_server.url).netloc}/api/v0/devices/redirected"
        librenms_server.register_redirect(IP_PATH, location)

        result = matching.find_librenms_match(device, api)

    assert isinstance(result, Unreachable)
    assert _paths(librenms_server) == [IP_PATH]
    assert other.requests == []


@pytest.mark.django_db
def test_a_same_origin_redirect_can_supply_the_match(api, librenms_server):
    device = _device()
    librenms_server.register_redirect(IP_PATH, "/api/v0/devices/redirected")
    librenms_server.register("/api/v0/devices/redirected", _found(55))

    result = matching.find_librenms_match(device, api)

    assert isinstance(result, Match)
    assert result.librenms_id == 55
    assert _paths(librenms_server) == [IP_PATH, "/api/v0/devices/redirected"]
    tokens = [
        {name.lower(): value for name, value in request["headers"].items()}["x-auth-token"]
        for request in librenms_server.requests
    ]
    assert tokens[0] and tokens[0] == tokens[1]


@pytest.mark.django_db
def test_a_redirect_loop_stops_at_the_session_redirect_limit(api, librenms_server):
    from requests import Session

    librenms_server.register_redirect(IP_PATH, IP_PATH)

    result = matching.find_librenms_match(_device(), api, deadline=matching.Deadline(5))

    assert isinstance(result, Unreachable)
    assert _paths(librenms_server) == [IP_PATH] * (Session().max_redirects + 1)


@pytest.mark.django_db
def test_a_redirected_answer_still_has_the_probe_body_size_limit(api, librenms_server):
    from netbox_librenms_plugin.librenms_api import MATCH_PROBE_MAX_BYTES

    body = _found(55)
    body["devices"][0]["description"] = "x" * (MATCH_PROBE_MAX_BYTES + 1)
    librenms_server.register_redirect(IP_PATH, "/api/v0/devices/oversized")
    librenms_server.register("/api/v0/devices/oversized", body)

    result = matching.find_librenms_match(_device(), api)

    assert isinstance(result, Unreachable)
    assert _paths(librenms_server) == [IP_PATH, "/api/v0/devices/oversized"]


def test_the_package_requires_an_urllib3_version_that_supports_probe_reads():
    import tomllib
    from pathlib import Path

    from packaging.requirements import Requirement

    metadata = tomllib.loads((Path(__file__).parents[2] / "pyproject.toml").read_text())
    requirements = [Requirement(value) for value in metadata["project"]["dependencies"]]
    urllib3 = [requirement for requirement in requirements if requirement.name == "urllib3"]

    assert len(urllib3) == 1
    assert "2.1.0" not in urllib3[0].specifier
    assert "2.2.0" in urllib3[0].specifier


@pytest.mark.django_db
def test_a_refused_id_keeps_the_facts_of_its_latest_answer(api, librenms_server):
    """The confirmation signs these facts, so a first answer that a later one completes must not stay in the refusal."""
    device = _device("later-evidence", dns_name="match-dns.example.net")
    seed_mapping(make_device("later-evidence-owner"), "default", own=58)
    librenms_server.register(IP_PATH, _found(58, "shared"))
    librenms_server.register(DNS_PATH, _found(58, "shared", os="drac"))
    librenms_server.register(f"/api/v0/devices/{device.name}", _found(59, "host", ip="192.0.2.59"))

    result = matching.find_librenms_match(device, api)

    assert result.librenms_id == 59
    (refused,) = result.refused
    assert refused.facts.os == "drac"
    assert {Reason.IDENTITY_OWNED, Reason.CONTROLLER_TYPE} <= refused.verdict.reasons


@pytest.mark.django_db
@pytest.mark.parametrize("answers", [("drac", ""), ("", "drac")])
def test_a_second_answer_for_one_id_ends_no_controller_evidence(api, librenms_server, answers):
    device = _device("same-id-twice")
    device.primary_ip6 = give_primary_ip(device, "2001:db8::1/64")
    first, second = answers
    librenms_server.register(IP_PATH, _found(58, "shared", os=first))
    librenms_server.register("/api/v0/devices/2001%3Adb8%3A%3A1", _found(58, "shared", os=second))

    result = matching.find_librenms_match(type(device).objects.get(pk=device.pk), api)

    assert result.librenms_id == 58
    assert Reason.CONTROLLER_TYPE in result.verdict.reasons
