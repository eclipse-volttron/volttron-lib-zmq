"""The ZAP authentication loop must survive a failed authentication.

Before the fix, the first connection with a key not in the credential store raised out of the loop (KeyError from the
store, then NameError in the dead failure branch), the greenlet died, and the platform authenticated nothing more.
"""

import types

import gevent
import pytest
import zmq.green as zmq

from volttron.auth.zap.zap_authenticator import ZapAuthenticator
from volttron.messagebus.zmq.keystore import encode_key


class FakeStore:
    """Returns a credential for known keys; raises KeyError for unknown ones, as the real store does."""

    def __init__(self):
        self.known = {}  # encoded public key -> identity

    def add(self, public_z85, identity):
        self.known[encode_key(public_z85)] = identity

    def retrieve_credentials(self, *, publickey, domain=None, address=None):
        if publickey in self.known:
            return types.SimpleNamespace(identity=self.known[publickey])
        raise KeyError(publickey)


@pytest.fixture
def server():
    ctx = zmq.Context.instance()
    store = FakeStore()
    auth = ZapAuthenticator(options=types.SimpleNamespace(auth_enabled=True), credentials_store=store)
    gevent.sleep(0.1)
    srv_pub, srv_sec = zmq.curve_keypair()
    sock = ctx.socket(zmq.ROUTER)
    sock.curve_server = True
    sock.curve_secretkey = srv_sec
    sock.zap_domain = b"vip"
    port = sock.bind_to_random_port("tcp://127.0.0.1")
    yield types.SimpleNamespace(ctx=ctx, store=store, auth=auth, srv_pub=srv_pub, addr=f"tcp://127.0.0.1:{port}")
    auth.stop()
    sock.close(linger=0)


def test_known_key_authenticates(server):
    pub, sec = zmq.curve_keypair()
    server.store.add(pub, "agent.known")
    # Drive one ZAP request directly to assert the result, independent of socket timing.
    assert server.auth.zap_authenticate("vip", "127.0.0.1", encode_key(pub)) == "agent.known"


def test_unknown_key_returns_none_not_raises(server):
    pub, sec = zmq.curve_keypair()
    assert server.auth.zap_authenticate("vip", "127.0.0.1", encode_key(pub)) is None


def test_loop_survives_an_unknown_key_and_keeps_serving(server):
    known_pub, known_sec = zmq.curve_keypair()
    server.store.add(known_pub, "agent.known")

    greenlet = server.auth._zap_greenlet
    assert not greenlet.dead

    # A ZAP request for an unknown key, delivered the way libzmq delivers one, must not end the loop.
    unknown_pub, _ = zmq.curve_keypair()
    zap = server.ctx.socket(zmq.DEALER)
    zap.connect("inproc://zeromq.zap.01")
    zap.send_multipart([b"", b"1.0", b"rid", b"vip", b"127.0.0.1:5000", b"", b"CURVE", unknown_pub])
    gevent.sleep(0.3)
    assert not greenlet.dead, getattr(greenlet, "exception", None)

    # The loop still answers afterward: a known key authenticates.
    assert server.auth.zap_authenticate("vip", "127.0.0.1", encode_key(known_pub)) == "agent.known"
    gevent.sleep(0.1)
    assert not greenlet.dead
    zap.close(linger=0)


# ---------------------------------------------------------------------------------------------------------------------
# End-to-end tests over real CURVE handshakes and the real file-based credential store. The first test is from the
# independent report GHSA-cj84-r6pr-4xqp (Eclipse Foundation Security Team, reporter AleNard), used as written.

import os

from zmq.utils.monitor import recv_monitor_message

from volttron.auth.zap.credential_store import FileBasedCredentialStore
from volttron.auth.zap.credentials_creator import encode_key as _encode_key
from volttron.types.auth import VolttronCredentials

class _Options:
    auth_enabled = True


def _curve_client(ctx, serverkey, pub, sec, port):
    sock = ctx.socket(zmq.DEALER)
    sock.linger = 0
    sock.curve_serverkey = serverkey
    sock.curve_publickey = pub
    sock.curve_secretkey = sec
    monitor = sock.get_monitor_socket(zmq.EVENT_HANDSHAKE_FAILED_AUTH | zmq.EVENT_HANDSHAKE_SUCCEEDED)
    sock.connect(f"tcp://127.0.0.1:{port}")
    sock.send(b"hello")
    return sock, monitor


def _handshake_event(monitor, seconds=5):
    if monitor.poll(seconds * 1000):
        return recv_monitor_message(monitor)
    return None


def test_unknown_curve_key_does_not_kill_zap_loop(tmp_path):
    os.environ["VOLTTRON_HOME"] = str(tmp_path)
    store = FileBasedCredentialStore(tmp_path / "credentials_store")
    good_pub, good_sec = zmq.curve_keypair()
    store.store_credentials(credentials=VolttronCredentials(identity="good-agent",
                                                            publickey=_encode_key(good_pub),
                                                            secretkey=_encode_key(good_sec)))

    auth = ZapAuthenticator(options=_Options(), credentials_store=store)
    gevent.sleep(0.1)
    ctx = zmq.Context.instance()
    srv_pub, srv_sec = zmq.curve_keypair()
    router = ctx.socket(zmq.ROUTER)
    router.linger = 0
    router.zap_domain = b"vip"
    router.curve_server = True
    router.curve_secretkey = srv_sec
    router.curve_publickey = srv_pub
    port = router.bind_to_random_port("tcp://127.0.0.1")
    socks = []
    try:
        # A key that is not in the credential store must be rejected with 400 FAIL ...
        bad_pub, bad_sec = zmq.curve_keypair()
        bad, bad_mon = _curve_client(ctx, srv_pub, bad_pub, bad_sec, port)
        socks += [bad, bad_mon]
        event = _handshake_event(bad_mon)
        assert event is not None and event["event"] == zmq.EVENT_HANDSHAKE_FAILED_AUTH
        assert event["value"] == 400
        assert not router.poll(500)

        # ... without killing the authenticator, so a known key still authenticates afterwards.
        assert not auth._zap_greenlet.dead, auth._zap_greenlet.exception
        good, good_mon = _curve_client(ctx, srv_pub, good_pub, good_sec, port)
        socks += [good, good_mon]
        event = _handshake_event(good_mon)
        assert event is not None and event["event"] == zmq.EVENT_HANDSHAKE_SUCCEEDED
        assert router.poll(5000)
        assert router.recv_multipart()[-1] == b"hello"
    finally:
        for sock in socks:
            sock.close()
        router.close()
        auth._zap_greenlet.kill()
        auth.zap_socket.close()


class _BrokenStore:
    """A credential store that fails in a way the authenticator does not expect."""

    def retrieve_credentials(self, **kwargs):
        raise RuntimeError("credential store unreadable")


def test_a_failing_store_is_answered_500_at_once_and_the_loop_survives(tmp_path):
    os.environ["VOLTTRON_HOME"] = str(tmp_path)
    auth = ZapAuthenticator(options=_Options(), credentials_store=_BrokenStore())
    gevent.sleep(0.1)
    ctx = zmq.Context.instance()
    srv_pub, srv_sec = zmq.curve_keypair()
    router = ctx.socket(zmq.ROUTER)
    router.linger = 0
    router.zap_domain = b"vip"
    router.curve_server = True
    router.curve_secretkey = srv_sec
    router.curve_publickey = srv_pub
    port = router.bind_to_random_port("tcp://127.0.0.1")
    socks = []
    try:
        for _ in range(2):    # twice: the loop must still answer after the first failure
            pub, sec = zmq.curve_keypair()
            client, mon = _curve_client(ctx, srv_pub, pub, sec, port)
            socks += [client, mon]
            event = _handshake_event(mon, seconds=2)    # well inside libzmq's 30 s handshake timeout
            assert event is not None and event["event"] == zmq.EVENT_HANDSHAKE_FAILED_AUTH, event
            assert event["value"] == 500
            assert not auth._zap_greenlet.dead, auth._zap_greenlet.exception
    finally:
        for sock in socks:
            sock.close()
        router.close()
        auth._zap_greenlet.kill()
        auth.zap_socket.close()
